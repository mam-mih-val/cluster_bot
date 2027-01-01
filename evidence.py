"""Bounded records for specialist handoffs and resuming read-only investigations."""
from collections import Counter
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
            if not isinstance(value["month"], str):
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


JOB = re.compile(r"\bjob\s*(?:id\s*[=:]?\s*)?#?(\d+(?:_\d+)?)\b", re.I)
STATES = {
    "OUT_OF_MEMORY": r"out[ _-]of[ _-]memory|oom|memory limit (?:was )?exceeded|exceeded (?:its |the )?memory limit",
    "TIMEOUT": r"timeout|timed out|time limit (?:was )?(?:expired|exceeded)|exceeded (?:its |the )?time limit",
    "PENDING": r"pending|queued",
    "RUNNING": r"running",
    "COMPLETED": r"completed successfully|succeeded",
    "CANCELLED": r"cancelled|canceled",
}
MONEY = re.compile(r"(?<![\w.,])(-?(?:\d{1,3}(?:[,\s]\d{3})+|\d+)(?:[.,]\d{1,2})?)\s*"
                   r"(RUB|USD|EUR|GBP|CAD|CNY|JPY|INR|CHF)\b", re.I)


def money_mentions(text):
    for match in MONEY.finditer(text):
        number = "".join(match[1].split())
        if re.search(r",\d{1,2}$", number):
            number = ".".join(number.rsplit(",", 1))
        yield Decimal(number.replace(",", "")), match[2].upper()


def job_gap(text, sources):
    ids, states = set(), set()
    for label, value in sources.items():
        if isinstance(value, dict) and value.get("source") == "Slurm":
            rows = value.get("rows", [])
        elif isinstance(value, str) and label.split()[0] in ("detail", "job", "jobs", "failed", "history", "Austin"):
            ids.update(JOB.findall(value))
            rows = [line.split("|") for line in value.splitlines()]
            states.update(re.findall(r"\b(?:OUT_OF_MEMORY|TIMEOUT|CANCELLED|PENDING|RUNNING|COMPLETED)\b", value))
        else:
            continue
        for row in rows:
            if isinstance(row, list) and len(row) >= 2 and re.fullmatch(r"\d+(?:_\d+)?", str(row[0])):
                ids.add(str(row[0]))
                states.add(str(row[1]).strip().rstrip("+"))
    if ids and set(JOB.findall(text)) - ids:
        return "I couldn't verify the job ID against the retrieved records."
    if len(ids) != 1 or len(states) != 1:
        return ""
    state = next(iter(states))
    if state not in STATES:
        return ""
    for other, pattern in STATES.items():
        if other == state:
            continue
        for match in re.finditer(r"\b(?:" + pattern + r")\b", text, re.I):
            if not re.search(r"\b(?:not|never|no|without|might|could|if|possibly)\b[^.!?\n]{0,35}$",
                             text[:match.start()], re.I):
                return f"The retrieved state for job {next(iter(ids))} is {state}. I couldn't verify the explanation."
    return ""


def claim_gap(text, sources):
    """Check explicit claims only where current records provide a bounded reference."""
    gap = job_gap(text, sources)
    if gap:
        return gap
    amounts, periods = set(), set()
    for label, value in sources.items():
        if label == "category" and isinstance(value, str):
            amounts.update(money_mentions(value))
            periods.update(re.findall(r"\b\d{4}-\d\d\b", value))
        elif isinstance(value, dict) and value.get("source") == "monthly spending":
            totals = [value["total"], value["essentials"], *(v["amount"] for v in value["categories"].values())]
            if value.get("largest"):
                totals.append(value["largest"]["amount"])
            periods.add(value["month"])
            amounts.update((Decimal(_cents(t)) / 100, value["currency"]) for t in totals)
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
