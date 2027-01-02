"""Bounded records for specialist handoffs and resuming read-only investigations."""
from calendar import month_abbr, month_name
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import re


# Never serialize argument labels, transaction rows, event handles, raw mail or logs.
# A tool's coverage is distinct from the specialist's interpretation of it.
def source(label, value):
    result = {"tool": label.partition(" ")[0]}
    if not isinstance(value, dict):
        return result
    for key in ("start", "end", "month", "day"):
        field = value.get(key)
        if isinstance(field, str) and re.fullmatch(r"\d{4}-\d\d(?:-\d\d)?", field):
            result[key] = field
    currency = value.get("currency")
    if isinstance(currency, str) and re.fullmatch("[A-Z]{3}", currency):
        result["currency"] = currency
    for key in ("matched", "page", "next_page", "omitted_rows"):
        if type(value.get(key)) is int:
            result[key] = value[key]
    if isinstance(value.get("rows"), list):
        result["page_size"] = len(value["rows"])
        if value.get("source") == "Slurm":
            states = {"RUNNING", "PENDING", "COMPLETED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY",
                      "PREEMPTED", "CANCELLED", "NODE_FAIL", "COMPLETING", "SUSPENDED"}
            result["page_states"] = dict(Counter(row[1] for row in value["rows"]
                                                 if isinstance(row, list) and len(row) > 1
                                                 and isinstance(row[1], str) and row[1] in states))
    if value.get("scope") in ("spending", "debits", "all"):
        result["scope"] = value["scope"]
    if value.get("source") == "monthly spending":
        result["scope"] = "Imported spending excluding transfers. Coverage may be incomplete."
    for key in ("signed_total", "total", "essentials"):
        amount = value.get(key)
        if isinstance(amount, str) and re.fullmatch(r"-?[0-9,. ]{1,32}", amount):
            result[key] = amount
    return result


def current_context(context):
    """Keep the owner's intent, exclude prior results and citation IDs at verification and composition."""
    if "investigation" not in context:
        return context
    intent = {k: v for k, v in context["investigation"].items()
              if k in ("request", "follow_ups", "goals", "gap", "outstanding", "clarification")}
    return dict(context, investigation=intent)


def snapshot(turn, status):
    review = turn.supervisor
    sources = {f"R{i}": source(k, value) for i, (k, value) in enumerate(turn.observations.items(), 1)
               if k in turn.usable}
    result = dict(status=status, checked_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  sources=sources, failed=list(turn.failures), outstanding=turn.remaining())
    if turn.department:
        result["final_approved"] = bool(turn.department.approved and turn.department.approved == turn.checked_answer)
    if turn.read_limits:
        result["read_coverage"] = turn.read_limits
    if turn.uncertainty:
        result["gap"] = turn.uncertainty
    if review:
        result.update(goals=review.goals, verdict=review.verdict, coverage=review.coverage)
        if review.gap and not turn.uncertainty:
            result["gap"] = review.gap
    return result


def checkpoint(turn, status, answer):
    """Only the owner's question and bounded evidence metadata survive the turn."""
    prior = turn.context.get("investigation", {})
    result = snapshot(turn, status)
    result["answer_checked"] = bool(answer and turn.checked_answer == answer)
    if "read_scope" in turn.context:
        result["read_scope"] = turn.context["read_scope"]
    result["request"] = prior.get("request", turn.question[:1200])
    result["required_sources"] = {goal: sorted(keys) for goal, keys in turn.requirements.items()
                                  if goal != "fresh evidence"}
    if prior:
        result["follow_ups"] = [*prior.get("follow_ups", [])[-2:], turn.question[:400]]
    if status == "clarify":
        result["clarification"] = answer[:400]
    # Carry unresolved objectives through an interrupted review, never its proof.
    if not result.get("goals") and prior.get("goals"):
        result["goals"] = prior["goals"]
    if status != "finish" and not result.get("gap") and prior.get("gap"):
        result["gap"] = prior["gap"]
    return result


def verified(facts):
    """Reject inconsistent or incomplete handoffs before model synthesis."""
    if (not isinstance(facts, dict) or facts.get("status") != "finish"
            or facts.get("gap") or facts.get("answer_checked") is not True
            or not isinstance(facts.get("sources"), dict) or not facts["sources"]
            or facts.get("failed") != [] or facts.get("outstanding") != []):
        return False
    if "final_approved" in facts and (facts["final_approved"] is not True or "verdict" not in facts):
        return False
    limits = facts.get("read_coverage", {})
    if not isinstance(limits, dict) or any(not isinstance(item, dict) or item.get("status") not in ("ok", "empty")
                                           for item in limits.values()):
        return False
    if "verdict" not in facts:
        return "goals" not in facts and "coverage" not in facts
    coverage, goals = facts.get("coverage"), facts.get("goals")
    return (facts["verdict"] == "complete" and isinstance(goals, dict) and bool(goals)
            and isinstance(coverage, dict) and coverage.keys() == goals.keys()
            and all(isinstance(refs, list) and refs and all(isinstance(ref, str) and ref in facts["sources"]
                                                          for ref in refs)
                    for refs in coverage.values()))


def report(turn, status, answer):
    facts = snapshot(turn, status)
    facts["answer_checked"] = bool(answer and turn.checked_answer == answer)
    return dict(answer=answer[:3200], verified=bool(answer) and verified(facts), evidence=facts)


def _cents(value):
    """Parse the exact decimal format produced by lorry.fmt."""
    if not isinstance(value, str) or not re.fullmatch(r"-?\d{1,3}(?:,\d{3})*\.\d{2}", value):
        raise ValueError("Invalid monetary total")
    return int(value.replace(",", "").replace(".", ""))


def _valid_series(value, arguments):
    filters = ("category", "group_by", "currency", "start", "end", "account", "merchant")
    if (value.get("by_account", False) != arguments.get("by_account", False)
            or any(value[k] != arguments.get(k) for k in filters)
            or value["operation"] != arguments.get("operation", "sum")):
        return False
    width = {"week": 10, "month": 7, "year": 4}[value["group_by"]]
    seen = set()
    for row in value["rows"]:
        period, currency = row["period"], row["currency"]
        account = row.get("account")
        if (account is not None and (not isinstance(account, str) or not account)
                or bool(account) != bool(value.get("by_account"))
                or len(period) != width or (period, currency, account) in seen or _cents(row["amount"]) < 0
                or not re.fullmatch("[A-Z]{3}", currency)
                or value["currency"] and currency != value["currency"]):
            return False
        seen.add((period, currency, account))
        if "change" in row and (value["operation"] != "change" or row["previous_period"] >= period
                                or _cents(row["amount"]) - _cents(row["previous_amount"]) != _cents(row["change"])):
            return False
    return True


def validate_report(value, arguments):
    """Cross-check structured facts before marking a read usable."""
    if not isinstance(value, dict):
        return True
    try:
        if "category_detail" in value:
            whole = value["whole_month"]
            return (isinstance(value["category_detail"], str) and isinstance(whole, dict)
                    and whole.get("source") == "monthly spending"
                    and whole.get("month") == value["month"] and whole.get("currency") == value["currency"]
                    and value["category"] == arguments["category"] and validate_report(whole, arguments))
        if value.get("source") == "spending series":
            return _valid_series(value, arguments)
        if value.get("source") == "spending totals":
            defaults = dict(month="", currency="", merchant="", category="all", start=None, end=None, by_account=False)
            if any(value[k] != arguments.get(k, v) for k, v in defaults.items()):
                return False
            seen = set()
            for row in value["rows"]:
                key = row["currency"], row["account"]
                if (key in seen or not re.fullmatch("[A-Z]{3}", row["currency"])
                        or value["currency"] and row["currency"] != value["currency"]
                        or row["account"] is not None and (not isinstance(row["account"], str) or not row["account"])
                        or bool(row["account"]) != value["by_account"]
                        or type(row["purchases"]) is not int or row["purchases"] < 1 or _cents(row["amount"]) <= 0):
                    return False
                seen.add(key)
            return True
        if value.get("source") in ("monthly spending", "imported ledger"):
            if not isinstance(value["currency"], str):
                return False
        if value.get("source") == "monthly spending":
            if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", value["month"]):
                return False
            if value.get("largest"):
                _cents(value["largest"]["amount"])
            if (arguments.get("month", value["month"]) != value["month"]
                    or arguments.get("currency", value["currency"]) != value["currency"]
                    or not set(arguments.get("categories", ())).issubset(value["categories"])):
                return False
            categories = value["categories"].values()
            total = sum(_cents(row["amount"]) for row in categories)
            needs = sum(_cents(row["amount"]) for row in categories if row["essential"])
            if arguments.get("by_account") and "accounts" not in value:
                return False
            if "accounts" in value:
                grouped = defaultdict(int)
                for account, spending in value["accounts"].items():
                    if not isinstance(account, str) or not account:
                        return False
                    for key, amount in spending.items():
                        grouped[key] += _cents(amount)
                if dict(grouped) != {k: _cents(v["amount"]) for k, v in value["categories"].items()}:
                    return False
            if total != _cents(value["total"]) or needs != _cents(value["essentials"]):
                return False
        elif value.get("source") == "imported ledger":
            rows = value["rows"]
            _cents(value["signed_total"])
            subtotal = sum(_cents(r["signed_amount"]) for r in rows)
            if any(arguments.get(k) and arguments[k] != value[k] for k in ("start", "end")):
                return False
            if value["matched"] < len(rows) or len({r["id"] for r in rows}) != len(rows):
                return False
            if value["page"] == 1 and not value.get("next_page"):
                if (len(rows) != value["matched"] or
                        subtotal != _cents(value["signed_total"])):
                    return False
        else:
            return True
        return not arguments.get("currency") or arguments["currency"] == value["currency"]
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def page_conflicts(pages):
    """Compare only pages of the same filtered read. Never expose filter contents."""
    for group in pages.values():
        if len(group) < 2:
            continue
        first = group[0]
        for name in ("matched", "signed_total", "currency", "start", "end", "scope"):
            if any(page.get(name) != first.get(name) for page in group):
                return ["Page totals or scope changed during the lookup."]
        if first.get("source") == "spending series":
            keys = [(row["period"], row["currency"], row.get("account")) for page in group for row in page["rows"]]
            if len(keys) != len(set(keys)):
                return ["Duplicate spending periods across pages."]
        if first.get("source") == "imported ledger":
            rows = [row for page in group for row in page["rows"]]
            if len({row["id"] for row in rows}) != len(rows):
                return ["Duplicate ledger records across pages."]
            numbers = {p["page"] for p in group}
            if numbers == set(range(1, len(group) + 1)) and any(not p.get("next_page") for p in group):
                try:
                    if (len(rows) != first["matched"] or
                            sum(_cents(row["signed_amount"]) for row in rows) != _cents(first["signed_total"])):
                        return ["Ledger pages do not reconcile with the reported total."]
                except (KeyError, TypeError, ValueError):
                    return ["Ledger totals could not be validated."]
    return []


class ReadResult(str):
    """Keep command output printable while exposing read coverage to the agent."""
    def __new__(cls, text, *, requested, inspected, clipped=False, empty=False):
        result = super().__new__(cls, text)
        failed = requested - inspected
        status = ("unavailable" if requested and not inspected else "partial" if failed or clipped
                  else "empty" if empty else "ok")
        result.coverage = dict(status=status, requested=requested, inspected=inspected,
                               failed=failed, clipped=clipped)
        return result


def read_coverage(value):
    if isinstance(value, ReadResult):
        return value.coverage
    if isinstance(value, dict):
        status = value.get("status")
        if "error" in value or "needs" in value or status in ("unavailable", "error", "failed"):
            return dict(status="unavailable")
        if value.get("truncated") or status in ("partial", "incomplete", "truncated"):
            return dict(status="partial")
        if status == "empty" or value.get("rows") == []:
            return dict(status="empty")
    if value is None or isinstance(value, str) and not value.strip():
        return dict(status="unavailable")
    if isinstance(value, str) and ("\n[truncated]" in value or "\n[partial result]" in value):
        return dict(status="partial")
    return dict(status="ok")


JOB_WORD = r"(?:job|задани[еяю]|задач[аеу])(?:\s*id\s*[=:]?)?\s*[#№]?\s*"
ID = r"\d{1,18}(?:_\d{1,10})?"
JOB = re.compile(rf"\b{JOB_WORD}({ID})\b", re.I)
STATES = {
    "OUT_OF_MEMORY": r"out[ _-]of[ _-]memory|oom|memory limit (?:was )?exceeded|exceeded (?:its |the )?memory limit",
    "TIMEOUT": r"timeout|timed out|time limit (?:was )?(?:expired|exceeded)|exceeded (?:its |the )?time limit",
    "PENDING": r"pending|queued|ожида(?:ет|ют)|в очереди|в ожидании",
    "RUNNING": r"running|выполня(?:ется|ются)|запущен[аоы]?|работа(?:ет|ют)",
    "COMPLETED": r"completed(?: successfully)?|succeeded|завершен[аоы]?",
    "CANCELLED": r"cancelled|canceled|отменен[аоы]?",
    "FAILED": r"failed",
    "NODE_FAIL": r"node_fail",
    "PREEMPTED": r"preempted",
    "COMPLETING": r"completing",
    "SUSPENDED": r"suspended",
}
AMOUNT = r"-?(?:\d{1,3}(?:[, \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d{1,2})?"
CURRENCY = r"(?:RUB|USD|EUR|GBP|CAD|CNY|JPY|INR|CHF|руб(?:ль|ля|лей)?)\b|[₽$€£]"
MONEY = re.compile(rf"(?<!\d-)(?<![\w.,])({AMOUNT})\s*({CURRENCY})|"
                   rf"(?<!\w)({CURRENCY})\s*({AMOUNT})(?![\w-])", re.I)


def _money(match):
    number = "".join((match[1] or match[4]).split())
    code = (match[2] or match[3]).upper()
    if re.search(r",\d{1,2}$", number):
        number = ".".join(number.rsplit(",", 1))
    currency = {"₽": "RUB", "$": "USD", "€": "EUR", "£": "GBP"}.get(code, code)
    return Decimal(number.replace(",", "")), "RUB" if currency.startswith("РУБ") else currency


def money_mentions(text):
    for match in MONEY.finditer(text):
        yield _money(match)


STATE = re.compile(r"\b(?:" + "|".join(f"(?P<{key}>{pattern})" for key, pattern in STATES.items()) + r")\b", re.I)
FAILURE = {"TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "PREEMPTED", "NODE_FAIL", "FAILED"}
# Resolve the subject on either side of each status. "1 pending" is a count
# even when there is a job with ID 1. "1: PENDING" is a job row.
LINK = r"(?:\s*(?:is|was|has|ran|state|status|remains|currently|still|now|сейчас|пока|статус)\b){0,4}"
SEPARATOR = r"\s*[|:·=—–(-]?\s*"
BEFORE_STATE = re.compile(rf"(?:(\b{JOB_WORD}|[#№])|(?<![\w.]))({ID})\b({LINK}{SEPARATOR})$", re.I)
AFTER_STATE = re.compile(rf"{SEPARATOR}(?:{JOB_WORD}|[#№])({ID})\b", re.I)
QUANTITIES = {word: i for group in ("zero one two three four five six seven eight nine ten",
                                    "ноль один два три четыре пять шесть семь восемь девять десять")
              for i, word in enumerate(group.split())}
QUANTITIES.update({"no": 0, "нет": 0, "одна": 1, "одно": 1, "две": 2, "both": 2, "оба": 2, "обе": 2})
QUANTITY = r"\b(\d{1,10}|" + "|".join(QUANTITIES) + r")\b"
COUNT_BEFORE = re.compile(QUANTITY + r"\s+(?:(?:jobs?|задани[еяй]|задач[аи]?)\s+(?:(?:is|are|were)\s+)?)?"
                          r"(?:(?:currently|now|сейчас)\s+)?$", re.I)
COUNT_AFTER = re.compile(r"\s*(?:jobs?|задани[еяй]|задач[аи]?)?\s*[:=—–-]\s*" + QUANTITY, re.I)


def _job_claims(text):
    for state in STATE.finditer(text):
        before = text[max(0, state.start()-80):state.start()]
        after = text[state.end():state.end()+80]
        if re.search(r"\b(?:not|never|without|might|could|if|possibly|не|возможно)\b[^.!?,;\n]{0,35}$", before, re.I):
            continue
        left = BEFORE_STATE.search(before)
        right = AFTER_STATE.match(after)
        if left and (left[1] or left[3].strip() or "_" in left[2]):
            yield "id", left[2], state.lastgroup
        elif right:
            yield "id", right[1], state.lastgroup
        elif count := COUNT_BEFORE.search(before) or COUNT_AFTER.match(after):
            n = count[1].casefold()
            yield "count", int(n) if n.isdigit() else QUANTITIES[n], state.lastgroup
        else:
            yield "implicit", None, state.lastgroup


def _jobs(sources):
    """Index job bindings. Only complete listings support counts, never mixed scopes."""
    records, counts = defaultdict(set), Counter()
    tools, pages, seen = set(), {}, set()
    complete = True
    running = None
    for label, value in sources.items():
        tool = label.partition(" ")[0]
        if tool == "n_jobs" and isinstance(value, str):
            match = re.fullmatch(r"Running jobs on [\w.-]+: (\d{1,10}) \(array tasks counted separately\)", value)
            if match:
                running = int(match[1])
            continue
        if isinstance(value, dict) and value.get("source") == "Slurm":
            rows = value.get("rows", [])
            summary = value.get("page_states")
            page = value.get("page", 1)
            if page in pages or value.get("omitted_rows") or read_coverage(value)["status"] not in ("ok", "empty"):
                complete = False
            pages[page] = value.get("next_page")
            tools.add("jobs" if re.fullmatch("R[0-9]+", tool) else tool)
            if summary is not None:
                # Compact views already carry counts across all rows on this page.
                if (not isinstance(summary, dict)
                        or not all(k in STATES and type(n) is int and n >= 0 for k, n in summary.items())
                        or sum(summary.values()) != value.get("page_count")):
                    complete = False
                else:
                    counts.update(summary)
        elif isinstance(value, str) and tool in ("detail", "job", "jobs", "failed", "history", "Austin"):
            tools.add(tool)
            rows = [line.split("|") for line in value.splitlines() if "|" in line]
            summary = None
            if tool == "jobs" and value == "No records returned for /jobs.":
                continue
            if not rows or read_coverage(value)["status"] != "ok":
                complete = False
            if not rows:
                # In team synthesis the specialist's checked answer can be prose.
                for job in JOB.findall(value):
                    records.setdefault(job, set())
                for kind, job, state in _job_claims(value):
                    if kind == "id":
                        records[job].add(state)
        else:
            continue
        for row in rows:
            if not isinstance(row, list) or len(row) < 2 or not re.fullmatch(ID, str(row[0]).strip()):
                if not (isinstance(row, list) and row and str(row[0]).strip() == "Job"):
                    complete = False
                continue
            state = str(row[1]).strip().partition(" ")[0].rstrip("+")
            job = str(row[0]).strip()
            if job in seen:
                complete = False
            seen.add(job)
            if state not in STATES:
                complete = False
                records.setdefault(job, set())
                continue
            records[job].add(state)
            if summary is None:
                counts[state] += 1
    if not tools and running is not None:
        # The standalone count covers running array tasks only. No queue IDs
        # or counts for other states were retrieved.
        return records, {"RUNNING": running}
    chain = {n: n + 1 if n < len(pages) else None for n in range(1, len(pages) + 1)}
    if len(tools) != 1 or not tools <= {"jobs", "failed", "history"} or pages != chain:
        complete = False
    return records, counts if complete else None


def excerpt_terms(text):
    """Words for ranking excerpts of records that have already been read."""
    return "".join(c if c.isalnum() or c == "_" else " " for c in text.casefold()).split()


def literal(value, text):
    """Check a supplied value without guessing its meaning or a destination."""
    if not value:
        return False

    def boundary(char):
        return not char.isalnum() and char != "_"

    start = text.find(value)
    while start >= 0:
        end = start + len(value)
        if (not start or boundary(text[start - 1])) and (end == len(text) or boundary(text[end])):
            return True
        start = text.find(value, start + 1)
    return False


def known_jobs(sources):
    """Job IDs in the specialist's usable observations."""
    jobs, _ = _jobs(sources)
    return jobs.keys()


def job_gap(text, sources):
    records, counts = _jobs(sources)
    if not records and counts is None:
        return ""
    unknown = "I couldn't verify the job ID against the retrieved records."
    if set(JOB.findall(text)) - records.keys():
        return unknown
    for kind, job, state in _job_claims(text):
        if kind == "count":
            if counts is not None:
                # A complete queue Counter returns zero for an absent state.
                # A standalone running count cannot establish any other state.
                try:
                    expected = counts[state]
                except KeyError:
                    return f"No count was retrieved for {state}."
                if expected != job:
                    return f"The retrieved count for {state} is {expected}."
            continue
        if kind == "implicit":
            if len(records) != 1:
                continue
            job = next(iter(records))
        if job not in records:
            return unknown
        states = records[job]
        if len(states) > 1:
            return f"The retrieved states disagree for job {job}."
        if not states:
            return f"The retrieved state for job {job} is unknown."
        if state in states or state == "FAILED" and states <= FAILURE:
            continue
        return f"The retrieved state for job {job} is {' / '.join(sorted(states))}. I couldn't verify the explanation."
    return ""


def _monthly(sources):
    """Index exact amounts by currency, period and metric. Never average duplicate reads."""
    months = defaultdict(dict)
    for value in sources.values():
        if isinstance(value, dict) and "category_detail" in value:
            value = value.get("whole_month")
        if not isinstance(value, dict) or value.get("source") != "monthly spending":
            continue
        if not validate_report(value, {}):
            continue
        metrics = {k: _cents(row["amount"]) for k, row in value["categories"].items()}
        for account, amounts in value.get("accounts", {}).items():
            name = "account " + account
            metrics[name] = sum(_cents(v) for v in amounts.values())
            for key, amount in amounts.items():
                metrics[f"{name} / {key}"] = _cents(amount)
        metrics.update(total=_cents(value["total"]), essentials=_cents(value["essentials"]))
        if value.get("largest"):
            metrics["largest"] = _cents(value["largest"]["amount"])
        entries = months[value["currency"]]
        if entries.setdefault(value["month"], metrics) != metrics:
            entries[value["month"]] = None
    return months


def checked_facts(sources):
    """Prompt-only values. Project validated bindings without copying logs, descriptions or history."""
    facts = {}
    jobs, counts = _jobs(sources)
    by_state = defaultdict(list)
    for job, states in jobs.items():
        if len(states) == 1:
            by_state[next(iter(states))].append(job)
    if by_state:
        facts["job_states"] = dict(by_state)
    if counts is not None:
        facts["job_counts"] = dict(counts)
    spending = {}
    for currency, entries in _monthly(sources).items():
        if None not in entries.values():
            spending[currency] = {month: {key: f"{Decimal(cents) / 100:.2f}" for key, cents in amounts.items()}
                                  for month, amounts in sorted(entries.items())}
    if spending:
        facts["monthly_spending"] = spending
    return facts


def _changes(months):
    for currency, entries in sorted(months.items()):
        periods = sorted(entries)
        for start, end in zip(periods, periods[1:]):
            earlier, later = entries[start], entries[end]
            if earlier and later:
                yield currency, start, end, {key: later[key] - earlier[key]
                                              for key in sorted(earlier.keys() & later.keys())}


def comparisons(sources):
    """Compact signed differences for adjacent observed months, in currency units."""
    changes = [dict(currency=currency, from_month=start, to_month=end,
                    change={k: f"{Decimal(v) / 100:.2f}" for k, v in values.items()})
               for currency, start, end, values in _changes(_monthly(sources))]
    return {"monthly_changes": changes} if changes else {}


PERIOD = re.compile(r"\b\d{4}-\d\d\b")
UP = re.compile(r"\b(?:increas\w*|rose|up|more|higher|grew|вырос\w*|рост|больше)\b", re.I)
DOWN = re.compile(r"\b(?:decreas\w*|fell|down|less|lower|dropped|сниз\w*|упал\w*|меньше)\b", re.I)
DIFFERENCE = re.compile(r"\b(?:change\w*|difference|delta|разниц\w*|изменени\w*)\b|Δ", re.I)


MONTH_NAMES = {name.casefold(): i for i in range(1, 13) for name in (month_name[i], month_abbr[i])}
# Include the Russian nominative, genitive and prepositional forms.
for i, variants in enumerate(("январь января январе", "февраль февраля феврале", "март марта марте",
                              "апрель апреля апреле", "май мая мае", "июнь июня июне", "июль июля июле",
                              "август августа августе", "сентябрь сентября сентябре", "октябрь октября октябре",
                              "ноябрь ноября ноябре", "декабрь декабря декабре"), 1):
    MONTH_NAMES.update(dict.fromkeys(variants.split(), i))
NAMED_MONTH = re.compile(r"\b(" + "|".join(MONTH_NAMES) + r")\b(?:\s+(\d{4})\b)?", re.I)


def _periods(fragment, entries):
    periods = set(PERIOD.findall(fragment))
    for name, year in NAMED_MONTH.findall(fragment.casefold()):
        suffix = f"-{MONTH_NAMES[name.casefold()]:02d}"
        if year:
            periods.add(year + suffix)
        else:
            periods.update({m for m in entries if m.endswith(suffix)} or {"*" + suffix})
    return periods


def _trend_gap(text, months):
    """Check unqualified total-spending trends only for a single interval."""
    if any(len(entries) != 2 for entries in months.values()):
        return ""
    changes = [values["total"] for _, _, _, values in _changes(months)]
    for sentence in re.split(r"[.!?;\n]", text.casefold()):
        match = re.fullmatch(
            r"\s*(?:total |overall |общие )?(?:spending|expenses|расходы|траты) "
            r"(rose|increased|fell|decreased|dropped|was unchanged|were unchanged|выросли|упали|снизились|не изменились)"
            r"( in (?:both|all) currencies| в (?:обеих|обоих|всех) валютах)?\s*", sentence)
        if not match or len(changes) > 1 and not match[2]:
            continue
        direction = 1 if UP.search(match[1]) else -1 if DOWN.search(match[1]) else 0
        if any((change > 0) - (change < 0) != direction for change in changes):
            return "The stated spending trend conflicts with the monthly totals."
    return ""


def _monthly_gap(text, months, amounts, *, mixed):
    """Check explicit local claims. A difference is not a new monthly total."""
    for entries in months.values():
        if None in entries.values():
            return "The monthly reports disagree. Please recheck the underlying records."
    if not mixed and (gap := _trend_gap(text, months)):
        return gap
    previous = 0
    for match in MONEY.finditer(text):
        amount, currency = _money(match)
        entries = months.get(currency)
        before = re.split(r"[.!?;\n]", text[previous:match.start()].replace(" г.", " г"))[-1]
        previous = match.end()
        if not entries:
            if mixed:
                continue
            return "I couldn't match the stated currency to the monthly reports."
        cents = amount * 100
        periods = _periods(before, entries)
        if not periods:
            suffix = re.match(r"\s+(?:in|for|в|за)\s+([\w-]+(?:\s+\d{4})?)", text[previous:], re.I)
            if suffix:
                periods = _periods(suffix[1], entries)
                if periods:
                    previous += suffix.end()
        # "Total housing" and "housing total" both refer to housing.
        # Prefer specific metrics and keep "public transport" intact.
        keys = set().union(*(v.keys() for v in entries.values())) - {"total"}
        names = "|".join(map(re.escape, sorted(keys, key=len, reverse=True)))
        fragment = re.sub(r"\bessential (?:categories|spending)\b", "essentials", before.casefold())
        matched = re.findall(rf"\b(?:{names})\b", fragment, re.I)
        metrics = [key for term in matched for key in keys if key.casefold() == term.casefold()]
        metric = metrics[-1] if metrics else "total" if re.search(r"\b(?:total|итого|всего)\b", fragment) else None
        up, down = UP.search(before), DOWN.search(before)
        delta = (up or down or DIFFERENCE.search(before)) and not re.search(r"\b(?:from|to|с|до)\s*$", before, re.I)
        if mixed and not (periods & entries.keys() or metric or delta and len(entries) > 1):
            # Other tools may supply valid additional figures, e.g. a forecast.
            continue
        if delta:
            expected = -abs(cents) if down else abs(cents) if up else cents
            for _, start, end, changes in _changes({currency: entries}):
                if periods and not periods <= {start, end}:
                    continue
                change = changes.get(metric or "total")
                if change is not None and (expected == change or not up and not down and cents == abs(change)):
                    amounts.add((amount, currency))
                    break
            else:
                return "I couldn't verify the stated change against the monthly reports."
        elif not any((not periods or period in periods) and
                     (values.get(metric) == cents if metric else cents in values.values())
                     for period, values in entries.items()):
            return "I couldn't match the amount to its month, category and currency."
    return ""


def claim_gap(text, sources):
    """Check explicit claims only where current records provide a bounded reference."""
    for value in sources.values():
        if isinstance(value, ReadResult) and hasattr(value, "check_claim"):
            if reason := value.check_claim(text):
                return reason
    gap = job_gap(text, sources)
    if gap:
        return gap
    if sources and all(isinstance(v, dict) and v.get("source") == "spending series" for v in sources.values()):
        supported = defaultdict(set)
        for value in sources.values():
            for row in value["rows"]:
                cur = row["currency"]
                supported[row["period"]].add((Decimal(_cents(row["amount"])) / 100, cur))
                if "change" in row:
                    delta = Decimal(_cents(row["change"])) / 100
                    supported[row["period"]].update(((delta, cur), (abs(delta), cur)))
                    supported[row["previous_period"]].add((Decimal(_cents(row["previous_amount"])) / 100, cur))
        for line in text.splitlines():
            periods = set(re.findall(r"\b[0-9]{4}(?:-[0-9]{2}){0,2}\b", MONEY.sub("", line)))
            expected = set().union(*(supported[p] for p in periods)) if periods else set().union(*supported.values())
            if set(money_mentions(line)) - expected:
                return "I couldn't verify a spending amount for the reported period and currency."
        return ""
    amounts, periods = set(), set()
    monthly = _monthly(sources)
    if monthly:
        mixed = any(not isinstance(v, dict) or v.get("source") != "monthly spending" for v in sources.values())
        if not mixed and set(PERIOD.findall(text)) - set().union(*(v.keys() for v in monthly.values())):
            return "I couldn't match the stated month to the retrieved report."
        gap = _monthly_gap(text, monthly, amounts, mixed=mixed)
        if gap or not mixed:
            return gap
    for label, value in sources.items():
        if isinstance(value, dict) and value.get("source") == "spending totals":
            if value["month"]:
                periods.add(value["month"])
            amounts.update((Decimal(_cents(row["amount"])) / 100, row["currency"]) for row in value["rows"])
        elif label in ("category", "spending") and isinstance(value, str):
            amounts.update(money_mentions(value))
            periods.update(re.findall(r"\b\d{4}-\d\d\b", value))
        elif isinstance(value, dict) and "category_detail" in value and "whole_month" in value:
            detail = value["category_detail"]
            amounts.update(money_mentions(detail))
            periods.update(PERIOD.findall(detail))
            for currency, entries in _monthly({"overview": value["whole_month"]}).items():
                periods.update(entries)
                for metrics in entries.values():
                    amounts.update((Decimal(v) / 100, currency) for v in metrics.values())
        elif isinstance(value, dict) and value.get("source") == "monthly spending":
            totals = monthly.get(value.get("currency"), {}).get(value.get("month"))
            if not totals:
                return "I couldn't verify the monthly report."
            periods.add(value["month"])
            amounts.update((Decimal(t) / 100, value["currency"]) for t in totals.values())
        elif isinstance(value, dict) and value.get("source") == "imported ledger":
            if "payment_check" in value or value.get("next_page") or value["page"] != 1:
                return ""
            totals = [value["signed_total"], *(row["signed_amount"] for row in value["rows"])]
            for total in totals:
                amount = Decimal(_cents(total)) / 100
                amounts.update(((amount, value["currency"]), (abs(amount), value["currency"])))
            if value.get("start") == value.get("end") and isinstance(value.get("start"), str):
                periods.add(value["start"][:7])
        else:
            return ""
    if periods and set(re.findall(r"\b\d{4}-\d\d\b", text)) - periods:
        return "I couldn't match the stated month to the retrieved report."
    if sources and set(money_mentions(text)) - amounts:
        return "I couldn't match the stated amount and currency to the retrieved report."
    return ""
