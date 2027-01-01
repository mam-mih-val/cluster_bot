"""Turn-local projections of complete, typed evidence. Never persist this store."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
import json
import re

import capabilities
from evidence import QUANTITIES, QUANTITY, read_coverage
from secretary import TASK_PAGE_SIZE


# These are lists of records, not estimates (in particular, an array range in
# one Slurm row cannot establish how many individual jobs it represents).
SOURCES = {"tasks": "tasks", "calendar": "Google Calendar", "jobs": "Slurm"}
NOUNS = {
    "tasks": r"(?:active )?tasks?|задач(?:а|и|у)?",
    "calendar": r"(?:calendar )?(?:events?|meetings?)|событи(?:е|я|й)|встреч(?:а|и)?",
    "jobs": r"(?:slurm )?jobs?|задани(?:е|я|й)",
}
COUNT = re.compile(r"\b(?:how many|counts?|numbers? of|totals?|сколько|количеств\w*|посчитай)\b")
# A count request with an additional obligation or filter must retain all
# the original records. Only compact a narrow, unambiguous vocabulary.
COUNT_WORDS = set("""
please how many count counts number numbers of total totals compare versus vs with to
do i have are there all my the and in on for task tasks calendar event events meeting meetings job jobs slurm
today tomorrow from through this week
пожалуйста сколько посчитай количество количества сравни у меня все мои моих и в на с
за задач задачи календаре календаря события событий встреч встречи заданий задания сегодня завтра
""".split())
LOOKUP = re.compile(
    r"(?:show|check|compare|what is the status of|give me details for|покажи|проверь|сравни) "
    r"(?:my )?(?P<kind>tasks?|jobs?|events?|задач[уи]|задани[ея]|событи[ея]) "
    r"(?P<ids>[#№]?(?:e?\d+(?:_\d+)?)(?:\s*(?:,|and|и)\s*[#№]?e?\d+(?:_\d+)?)*)")
GAP = "I couldn't verify the requested count across complete, consistent pages."


def _scope(question, goals):
    text = " ".join(question.casefold().split()).rstrip("?.!")
    match = LOOKUP.fullmatch(text)
    if match:
        kind = match["kind"]
        key = ("tasks" if kind.startswith(("task", "задач")) else
               "calendar" if kind.startswith(("event", "событи")) else "jobs")
        return {key}, set(re.findall(r"E?\d+(?:_\d+)?", match["ids"].upper()))
    words = set(re.findall(r"[\w-]+", text))
    if any(w not in COUNT_WORDS and not re.fullmatch(r"\d{4}-\d\d-\d\d", w) for w in words):
        return set(), set()
    if not COUNT.search(text):
        # A lead may interpret "compare all my tasks and calendar events"
        # as comparing totals. A goal about conflicts needs the full rows.
        if (not words.intersection({"compare", "сравни"}) or not goals
                or not all(COUNT.search(g.casefold()) and
                           set(re.findall(r"[\w-]+", g.casefold())) <= COUNT_WORDS for g in goals.values())):
            return set(), set()
    tools = {key for key, noun in NOUNS.items() if re.search(rf"\b(?:{noun})\b", text)}
    # Neither the task adapter nor the live queue filters by date.
    if (tools - {"calendar"} and (words.intersection({"today", "tomorrow", "week", "сегодня", "завтра"})
                                  or any(re.search(r"\d", word) for word in words))):
        return set(), set()
    return tools, set()


def count_tools(question, goals=None):
    """Only explicit totals and count-only comparisons require automatic paging."""
    tools, wanted = _scope(question, goals)
    return set() if wanted else tools


def _id(tool, row):
    if tool == "jobs":
        if (isinstance(row, list) and len(row) >= 2 and isinstance(row[1], str) and row[1].strip()
                and re.fullmatch(r"\d+(?:_\d+)?", str(row[0]))):
            return str(row[0])
    elif isinstance(row, dict):
        if tool == "tasks" and type(row.get("id")) is int and row["id"] > 0:
            return row["id"]
        if tool == "calendar" and isinstance(row.get("handle"), str) and re.fullmatch(r"E[1-9]\d*", row["handle"]):
            return row["handle"]
    return None


def _pages(tool, pages):
    """Validate page chain, returned scope and stable IDs before claiming a total."""
    expected = set(range(1, len(pages) + 1))
    if not pages or any(not isinstance(p, dict) or type(p.get("page")) is not int for p in pages.values()):
        return None
    if {p["page"] for p in pages.values()} != expected:
        return None
    ids = {}
    scopes = set()
    seen = set()
    for label, page in pages.items():
        number = page["page"]
        following = page.get("next_page")
        rows = page.get("rows")
        if (page.get("source") != SOURCES[tool] or not isinstance(rows, list)
                or page.get("status", "ok") not in ("ok", "empty") or page.get("status") == "empty" and rows
                or read_coverage(page)["status"] not in ("ok", "empty") or page.get("omitted_rows")
                or "next_page" not in page or following is not None and type(following) is not int
                or following != (number + 1 if number < len(pages) else None)):
            return None
        size = (TASK_PAGE_SIZE if tool == "tasks" else capabilities.SIZE if tool == "calendar"
                else capabilities.queue_window(number)[1])
        if len(rows) > size or following and len(rows) != size or number > 1 and not rows:
            return None
        try:
            args = json.loads(label.partition(" ")[2] or "{}")
            if (not isinstance(args, dict) or type(args.get("page", 1)) is not int or args.get("page", 1) != number
                    or set(args) - ({"start", "end", "page"} if tool == "calendar" else {"page"})):
                return None
            if tool == "calendar":
                start, end = page["start"], page["end"]
                if (date.fromisoformat(start) > date.fromisoformat(end)
                        or args.get("start", start) != start or args.get("end", end) != end):
                    return None
                scopes.add((start, end))
        except (KeyError, ValueError, TypeError):
            return None
        ids[label] = [_id(tool, row) for row in rows]
        for key in ids[label]:
            if key is None or key in seen:
                return None
            seen.add(key)
    for page in pages.values():
        if "matched" in page or tool == "tasks":
            if type(page.get("matched")) is not int or page["matched"] != len(seen):
                return None
    return ids if len(scopes) <= 1 else None


@dataclass
class Store:
    raw: dict = field(default_factory=dict, repr=False)
    counts: dict = field(default_factory=dict)
    gap: str = ""

    def view(self, question, observations, context, *, goals=None):
        """Return a prompt view, never replacing the evidence used for local checks."""
        self.raw = dict(observations)
        self.counts = {}
        self.gap = ""
        tools, wanted = _scope(question, goals)
        scope = context.get("read_scope", {})
        # A model can request complete counts for unfamiliar phrasing. Only
        # trusted, explicit count-only requests allow dropping the original rows.
        compact = bool(tools)
        if scope.get("intent") == "count" and not wanted:
            tools.update(s["source"] for s in scope["steps"] if s["source"] in SOURCES)
        groups = defaultdict(dict)
        for label, page in observations.items():
            key = label.partition(" ")[0]
            if key in tools:
                groups[key][label] = page
        if not groups:
            return observations, context
        if groups.get("jobs") == {"jobs": "No records returned for /jobs."}:
            # This is cluster_read's fixed empty-queue report after a successful squeue.
            groups["jobs"] = {"jobs": dict(source="Slurm", page=1, next_page=None, rows=[])}
        if context.get("consultation"):
            tools = set(groups)
        result = dict(observations)
        for tool in sorted(tools):
            pages = groups[tool]
            ids = _pages(tool, pages)
            if ids is None:
                self.gap = GAP
                continue
            total = sum(map(len, ids.values()))
            if wanted:
                if not wanted <= {str(key) for keys in ids.values() for key in keys}:
                    self.gap = "I couldn't find the requested IDs in the checked records."
                    continue
            else:
                self.counts[tool] = total
            if not compact:
                continue
            for label, page in pages.items():
                summary = {k: v for k, v in page.items() if k != "rows"}
                summary.update(matched=total, page_count=len(ids[label]),
                               projection="requested IDs only" if wanted else "count only")
                if wanted:
                    summary["rows"] = [row for key, row in zip(ids[label], page["rows"]) if str(key) in wanted]
                else:
                    summary["ids"] = ids[label]
                if tool == "jobs":
                    summary["page_states"] = dict(Counter(r[1].strip().split()[0].rstrip("+") for r in page["rows"]))
                result[label] = summary
            if tool == "calendar" and "event_handles" in context:
                context = {k: v for k, v in context.items() if k != "event_handles"}
        return result, context

    def claim_gap(self, text):
        """Count answers must bind each requested total to the correct source."""
        if self.gap:
            return self.gap
        for tool, expected in self.counts.items():
            noun = NOUNS[tool]
            matches = re.findall(rf"(?<![#№.+,-]){QUANTITY}\s+(?:{noun})\b", text, re.I)
            matches += re.findall(rf"\b(?:{noun})\b\s*(?:count|total)?\s*(?:[:=–—-]|are|is)\s*{QUANTITY}", text, re.I)
            if not matches or any((int(n) if n.isdigit() else QUANTITIES[n.casefold()]) != expected for n in matches):
                return GAP
        return ""
