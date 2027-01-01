"""Bounded records for specialist handoffs and resuming read-only investigations."""
from collections import Counter
from datetime import datetime, timezone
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
    if review:
        result.update(goals=review.goals, verdict=review.verdict, coverage=review.coverage)
        if review.gap:
            result["gap"] = review.gap
    return result


def checkpoint(turn, status, answer):
    """Only the owner's question and bounded evidence metadata survive the turn."""
    prior = turn.context.get("investigation", {})
    result = snapshot(turn, status)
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
            or not isinstance(facts.get("sources"), dict) or not facts["sources"]
            or facts.get("failed") != [] or facts.get("outstanding") != []):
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
        if value.get("source") == "monthly spending":
            if arguments.get("month", value["month"]) != value["month"]:
                return False
            categories = value["categories"].values()
            total = sum(_cents(row["amount"]) for row in categories)
            needs = sum(_cents(row["amount"]) for row in categories if row["essential"])
            if total != _cents(value["total"]) or needs != _cents(value["essentials"]):
                return False
        elif value.get("source") == "imported ledger":
            rows = value["rows"]
            if any(arguments.get(k) and arguments[k] != value[k] for k in ("start", "end")):
                return False
            if value["matched"] < len(rows) or len({r["id"] for r in rows}) != len(rows):
                return False
            if value["page"] == 1 and not value.get("next_page"):
                if (len(rows) != value["matched"] or
                        sum(_cents(r["signed_amount"]) for r in rows) != _cents(value["signed_total"])):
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
