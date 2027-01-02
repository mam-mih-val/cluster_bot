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
GAP = "I couldn't verify the requested count across complete, consistent pages."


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
    pagination: dict = field(default_factory=dict)
    job_ids: list = field(default_factory=list, repr=False)
    gap: str = ""
    windows: dict = field(default_factory=dict)

    def count_table(self):
        rows = []
        for (start, end), count in sorted(self.windows.items()):
            date_range = start if start == end else f"{start} – {end}"
            rows.append(f"{date_range} · {count} calendar event{'s' if count != 1 else ''}")
        return "\n".join(rows)

    def view(self, question, observations, context, *, goals=None, owner=None):
        """Return a prompt view, never replacing the evidence used for local checks."""
        self.raw = dict(observations)
        self.counts = {}
        self.windows = {}
        self.gap = ""
        scope = context.get("read_scope", {})
        self.pagination = {}
        self.job_ids = []
        counting = scope.get("intent") == "count"
        steps = scope.get("steps", ())
        # Even a single requested page may be the entire snapshot.
        tools = {s["source"] for s in steps if s["source"] in SOURCES}
        exhaustive = {s["source"] for s in steps if s.get("all_pages")}
        groups = defaultdict(dict)
        for label, page in observations.items():
            key = label.partition(" ")[0]
            if key in tools:
                groups[key, owner(label) if owner else key][label] = page
        if not groups:
            return observations, context
        observed = Counter(tool for tool, _ in groups)
        if counting and not context.get("consultation") and tools - observed.keys():
            self.gap = GAP
        result = dict(observations)
        for (tool, assignment), pages in sorted(groups.items()):
            if tool == "jobs" and pages == {"jobs": "No records returned for /jobs."}:
                pages = {"jobs": dict(source="Slurm", page=1, next_page=None, rows=[])}
            ids = _pages(tool, pages)
            if ids is None:
                if counting:
                    self.gap = GAP
                continue
            total = sum(map(len, ids.values()))
            if not counting:
                ordered = [ids[label] for label in sorted(pages, key=lambda k: pages[k]["page"])]
                self.pagination[assignment] = dict(source=tool, page_sizes=list(map(len, ordered)),
                                                   distinct_records=total, terminal_page=len(pages), omitted_rows=0)
                if tool == "jobs" and observed[tool] == 1 and total:
                    self.pagination[assignment].update(first_id=ordered[0][0], last_id=ordered[-1][-1])
                    if tool in exhaustive:
                        self.job_ids = [job for page in ordered for job in page]
                continue
            if observed[tool] == 1:
                self.counts[tool] = total
            elif tool == "calendar":
                page = next(iter(pages.values()))
                window = (page["start"], page["end"])
                if window in self.windows:
                    self.gap = GAP
                self.windows[window] = total
            else:
                self.gap = GAP
            for label, page in pages.items():
                summary = {k: v for k, v in page.items() if k != "rows"}
                summary.update(matched=total, page_count=len(ids[label]),
                               projection="count only", ids=ids[label])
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
        counts = dict(self.counts)
        if self.windows:
            table = self.count_table()
            if not text.endswith(table):
                return GAP
            text = text[:-len(table)]
            counts["calendar"] = None  # The worker supplies all window totals.
        for tool, expected in counts.items():
            noun = NOUNS[tool]
            matches = re.findall(rf"(?<![#№.+,-]){QUANTITY}\s+(?:{noun})\b", text, re.I)
            matches += re.findall(rf"\b(?:{noun})\b\s*(?:count|total)?\s*(?:[:=–—-]|are|is)\s*{QUANTITY}", text, re.I)
            if expected is None:
                if matches:
                    return GAP
                continue
            if not matches or any((int(n) if n.isdigit() else QUANTITIES[n.casefold()]) != expected for n in matches):
                return GAP
        return ""
