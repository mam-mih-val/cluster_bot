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


def validate_report(value, arguments):
    """Cross-check structured facts before marking a read usable."""
    if not isinstance(value, dict):
        return True
    try:
        if value.get("source") in ("monthly spending", "imported ledger"):
            if not isinstance(value["currency"], str):
                return False
        if value.get("source") == "monthly spending":
            if not re.fullmatch(r"\d{4}-(?:0[1-9]|1[0-2])", value["month"]):
                return False
            if value.get("largest"):
                _cents(value["largest"]["amount"])
            if arguments.get("month", value["month"]) != value["month"]:
                return False
            categories = value["categories"].values()
            total = sum(_cents(row["amount"]) for row in categories)
            needs = sum(_cents(row["amount"]) for row in categories if row["essential"])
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


JOB = re.compile(r"\b(?:job|задани[ея]|задача)\s*(?:id\s*[=:]?\s*)?[#№]?(\d+(?:_\d+)?)\b", re.I)
STATES = {
    "OUT_OF_MEMORY": r"out[ _-]of[ _-]memory|oom|memory limit (?:was )?exceeded|exceeded (?:its |the )?memory limit",
    "TIMEOUT": r"timeout|timed out|time limit (?:was )?(?:expired|exceeded)|exceeded (?:its |the )?time limit",
    "PENDING": r"pending|queued|ожидает|в очереди",
    "RUNNING": r"running|выполняется|запущено?",
    "COMPLETED": r"completed(?: successfully)?|succeeded|завершено",
    "CANCELLED": r"cancelled|canceled|отменено",
    "FAILED": r"failed",
    "NODE_FAIL": r"node_fail",
    "PREEMPTED": r"preempted",
    "COMPLETING": r"completing",
    "SUSPENDED": r"suspended",
}
MONEY = re.compile(r"(?<!\d-)(?<![\w.,])(-?(?:\d{1,3}(?:[,\s]\d{3})+|\d+)(?:[.,]\d{1,2})?)\s*"
                   r"(RUB|USD|EUR|GBP|CAD|CNY|JPY|INR|CHF)\b", re.I)


def _money(match):
    number = "".join(match[1].split())
    if re.search(r",\d{1,2}$", number):
        number = ".".join(number.rsplit(",", 1))
    return Decimal(number.replace(",", "")), match[2].upper()


def money_mentions(text):
    for match in MONEY.finditer(text):
        yield _money(match)


# Match explicit job-state pairs even in compact tabular replies. A lone
# "failed" is less specific than a Slurm failure code such as TIMEOUT.
STATE = re.compile(r"\b(?:" + "|".join(f"(?P<{key}>{pattern})" for key, pattern in STATES.items()) + r")\b", re.I)
JOB_PAIR = re.compile(r"\b(\d+(?:_\d+)?)\b[ \t]*(?:(?:is|was|has|ran|state|status|remains)\b\s*)?"
                      r"(?:[|:·=—–-]\s*)?" + STATE.pattern, re.I)
FAILURE = {"TIMEOUT", "OUT_OF_MEMORY", "CANCELLED", "PREEMPTED", "NODE_FAIL", "FAILED"}


def job_gap(text, sources):
    records = defaultdict(set)
    for label, value in sources.items():
        if isinstance(value, dict) and value.get("source") == "Slurm":
            rows = value.get("rows", [])
        elif isinstance(value, str) and label.partition(" ")[0] in ("detail", "job", "jobs", "failed", "history", "Austin"):
            rows = [line.split("|") for line in value.splitlines()]
            explicit = set(JOB.findall(value))
            for job in explicit:
                records.setdefault(job, set())
            for pair in JOB_PAIR.finditer(value):
                if pair[1] in explicit:
                    records[pair[1]].add(pair.lastgroup)
            if len(explicit) == 1:
                job = next(iter(explicit))
                if not records[job]:
                    records[job].update(m.lastgroup for m in STATE.finditer(value) if m[0].isupper())
        else:
            continue
        for row in rows:
            if isinstance(row, list) and len(row) >= 2 and re.fullmatch(r"\d+(?:_\d+)?", str(row[0])):
                state = str(row[1]).strip().partition(" ")[0].rstrip("+")
                job = str(row[0])
                if state in STATES:
                    records[job].add(state)
                else:
                    records.setdefault(job, set())
    if records and set(JOB.findall(text)) - records.keys():
        return "I couldn't verify the job ID against the retrieved records."
    if not records:
        return ""
    # For a single job the owner can omit its ID. With multiple jobs only
    # enforce explicit associations. Counts and unrelated text are ambiguous.
    explicit_ids = {match.end() for match in JOB.finditer(text)}
    for match in (STATE if len(records) == 1 else JOB_PAIR).finditer(text):
        # "1 pending" can be a count even if there happens to be a job 1.
        if (len(records) > 1 and match.end(1) not in explicit_ids
                and not text[match.end(1):match.start(match.lastgroup)].strip()):
            continue
        job = next(iter(records)) if len(records) == 1 else match[1]
        states = records.get(job)
        if not states or match.lastgroup in states or match.lastgroup == "FAILED" and states <= FAILURE:
            continue
        if re.search(r"\b(?:not|never|no|without|might|could|if|possibly|не|возможно)\b[^.!?\n]{0,35}$",
                     text[:match.start()], re.I):
            continue
        return f"The retrieved state for job {job} is {' / '.join(sorted(states))}. I couldn't verify the explanation."
    return ""


def _monthly(sources):
    """Index exact amounts by currency, period and metric. Never average duplicate reads."""
    months = defaultdict(dict)
    for value in sources.values():
        if not isinstance(value, dict) or value.get("source") != "monthly spending":
            continue
        if not validate_report(value, {}):
            continue
        metrics = {k: _cents(row["amount"]) for k, row in value["categories"].items()}
        metrics.update(total=_cents(value["total"]), essentials=_cents(value["essentials"]))
        if value.get("largest"):
            metrics["largest"] = _cents(value["largest"]["amount"])
        entries = months[value["currency"]]
        if entries.setdefault(value["month"], metrics) != metrics:
            entries[value["month"]] = None
    return months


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
NAMED_MONTH = re.compile(r"\b(" + "|".join(MONTH_NAMES) + r")\b(?:\s+(\d{4})\b)?", re.I)


def _periods(fragment, entries):
    periods = set(PERIOD.findall(fragment))
    for name, year in NAMED_MONTH.findall(fragment):
        suffix = f"-{MONTH_NAMES[name.casefold()]:02d}"
        if year:
            periods.add(year + suffix)
        else:
            periods.update(m for m in entries if m.endswith(suffix))
    return periods


def _monthly_gap(text, months, amounts, *, mixed):
    """Check explicit local claims. A difference is not a new monthly total."""
    for entries in months.values():
        if None in entries.values():
            return "The monthly reports disagree. Please recheck the underlying records."
    previous = 0
    for match in MONEY.finditer(text):
        amount, currency = _money(match)
        entries = months.get(currency)
        before = re.split(r"[.!?;\n]", text[previous:match.start()])[-1]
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
        metrics = re.findall(rf"\b(?:{names})\b", fragment)
        metric = metrics[-1] if metrics else "total" if re.search(r"\btotal\b", fragment) else None
        up, down = UP.search(before), DOWN.search(before)
        delta = (up or down or DIFFERENCE.search(before)) and not re.search(r"\b(?:from|to)\s*$", before, re.I)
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
    gap = job_gap(text, sources)
    if gap:
        return gap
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
        if label == "category" and isinstance(value, str):
            amounts.update(money_mentions(value))
            periods.update(re.findall(r"\b\d{4}-\d\d\b", value))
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
    if amounts and set(money_mentions(text)) - amounts:
        return "I couldn't match the stated amount and currency to the retrieved report."
    return ""
