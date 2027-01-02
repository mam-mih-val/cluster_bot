"""Evidence requirements declared by a lead, independent of the text of the request."""
from calendar import monthrange
from collections import defaultdict
from dataclasses import replace
from datetime import date, timedelta

# A replacement must still provide the same kind of evidence. Never infer intent
# from user wording. Capabilities without a declared substitute are distinct.
SPENDING = frozenset(("aggregate", "spending", "spending_overview"))
DIMENSIONS = {"month", "currency", "account", "category"}
TARGET = dict(type="object", additionalProperties=False,
              properties={name: dict(type="string", minLength=1, maxLength=80) for name in sorted(DIMENSIONS)})


def alternatives(task, available, parameters, *, split=False):
    if task.requirement in SPENDING and not task.target:
        for key in SPENDING.intersection(available):
            if not split or "by_account" in parameters[key]:
                yield key


MONTH_SCOPES = ("other", "previous_month", "previous_months", "specified_months")
MONTH_GUIDANCE = (
    " Set month_scope for spending. previous_month means the one preceding calendar month. "
    "previous_months means a monthly history before the current month, with no stated count or start. "
    "Use one source that groups by month. For both relative scopes leave months empty. "
    "Only use specified_months for a breakdown over an explicit count, range or named months. "
    "List those YYYY-MM values in months. Never invent a count or use a budget lookback for spending. "
    "Use other for everything else, including one combined total over a range."
)


# The lead specifies the dimensions. Only the selected read's binder
# supplies parameter values, validated against the original owner request.
FILTERS = ("category", "currency", "merchant", "account", "months")
GROUPS = ("none", "week", "month", "year")
DIRECT_GUIDANCE = (
    " For spending choose aggregate for a time series or peak, spending for one total. "
    "Set group_by to the requested output interval. Independently set month_scope: "
    "previous_month for the single preceding calendar month, previous_months for previous months "
    "without a count, date_range for explicit bounds, specified_months with months for a list "
    "of named months. Default other (no date bounds), including grouping alone. "
    "List only filters requested by the owner. A type of purchase or activity is category. "
    "merchant means a named business, account means a single named account. "
    "currency for a requested monetary unit in any language, including a spelled-out currency. "
    "Use by_account=true only for separate figures per account. "
    "Pool accounts by default. For budget use the currency and months filters only for an explicit "
    "currency or history length. For other tasks use none, other, false and an empty list. "
    "Omit the months array except for specified_months."
)


def direct_finance(source, result):
    """Validate the lead's choice of dimensions before accepting any filter values."""
    if source not in SPENDING and source != "budget":
        return {}
    filters = result.get("filters")
    grouping = result.get("group_by")
    mode = result.get("month_scope")
    months = result.get("months", [])
    if (not isinstance(filters, list) or any(k not in FILTERS for k in filters)
            or len(set(filters)) != len(filters) or grouping not in GROUPS
            or type(result.get("by_account")) is not bool or not isinstance(months, list)
            or mode not in (*MONTH_SCOPES, "date_range")):
        raise ValueError("Invalid financial dimensions.")
    if source == "budget":
        if set(filters) - {"currency", "months"}:
            raise ValueError("Unsupported budget filter.")
        return dict(filters=filters)
    return dict(compare_accounts=result["by_account"], grouping=grouping, filters=filters,
                month_scope=mode, months=months)


def monthly_series(fields):
    return "month" in fields.get("group_by", {}).get("enum", ())


def month_requirements(mode, months, now):
    """Resolve a model-selected calendar scope once, independently of tool arguments."""
    if mode not in MONTH_SCOPES or not isinstance(months, list):
        raise ValueError("Choose a valid monthly scope.")
    if mode == "specified_months":
        if (not 1 <= len(months) <= 12 or not all(valid_target({"month": m}) for m in months)
                or len(set(months)) != len(months)):
            raise ValueError("List distinct YYYY-MM periods only for an explicit comparison.")
        return dict(months=months)
    if mode in ("previous_month", "previous_months"):
        last = date.fromisoformat(now[:10]).replace(day=1) - timedelta(days=1)
        if mode == "previous_month":
            return dict(months=[last.isoformat()[:7]])
        return dict(months=[], history_end=last.isoformat())
    if months:
        raise ValueError("Use specified_months only for owner-specified periods.")
    return dict(months=[])


def calendar_arguments(scope, fields):
    """Return fixed arguments and excluded fields for one monthly spending read."""
    months = sorted(scope.get("months", ()))
    if end := scope.get("history_end"):
        if not monthly_series(fields):
            raise ValueError("One combined total cannot show previous months separately.")
        return dict(group_by="month", end=end), {"start"}
    if not months:
        return {}, set()
    if len(months) == 1 and "month" in fields:
        return dict(month=months[0]), {"start", "end"}
    if monthly_series(fields):
        first = date.fromisoformat(months[0] + "-01")
        last = date.fromisoformat(months[-1] + "-01")
        if (last.year - first.year) * 12 + last.month - first.month + 1 != len(months):
            raise ValueError("Use separate assignments for nonconsecutive months.")
        end = last.replace(day=monthrange(last.year, last.month)[1])
        return dict(group_by="month", start=first.isoformat(), end=end.isoformat()), set()
    raise ValueError("One total cannot establish a breakdown by month.")


def full_month(period, value):
    """A label on a partial boundary bucket does not prove a whole month."""
    first = date.fromisoformat(period + "-01")
    last = first.replace(day=monthrange(first.year, first.month)[1])
    return ((not value.get("start") or value["start"] <= first.isoformat())
            and (not value.get("end") or value["end"] >= last.isoformat()))


def valid_target(target):
    if (not isinstance(target, dict) or target.keys() - DIMENSIONS or
            any(not isinstance(v, str) or not v.isprintable() or not 0 < len(v) <= 80 for v in target.values())):
        return False
    if "month" in target:
        try:
            if len(target["month"]) != 7 or not full_month(target["month"], {}):
                return False
        except ValueError:
            return False
    return True


def assign_goals(tasks, goals):
    """A single goal can need several checks. Ambiguous mappings require a decision."""
    result = []
    for task in tasks:
        goal = task.goal or ("G1" if len(goals) == 1 else "")
        if goal not in goals:
            raise ValueError("Choose an existing goal ID for each step.")
        result.append(replace(task, goal=goal))
    if {t.goal for t in result if not t.optional} != goals.keys():
        raise ValueError("Assign a required check to each goal. Optional checks support an existing goal.")
    return result


def goal_sources(department, usable):
    by_task = defaultdict(set)
    for label in usable:
        by_task[department.owner(label)].add(label)
    groups = defaultdict(list)
    for task in department.assignments.values():
        if by_task[task.id]:
            groups[task.goal].append(by_task[task.id])
    return dict(groups)


def validate_targets(tasks, scope, previous):
    targets = {t.id: (t.source, t.target) for t in tasks if t.target}
    for old in previous.get("steps", []):
        if old.get("target") and (old["source"], old["target"]) not in targets.values():
            raise ValueError("Restore the original comparison targets from the saved investigation.")
    if targets:
        if any(t.source in SPENDING and not t.target for t in tasks):
            raise ValueError("Include the exact target for each spending step in a paired comparison.")
        scope["intent"] = "compare"
        for dimension, field in (("month", "months"), ("account", "accounts"),
                                 ("category", "categories"), ("currency", "currencies")):
            values = {t[dimension] for _, t in targets.values() if dimension in t}
            if not isinstance(scope.get(field, []), list):
                raise ValueError("Use lists for comparison fields.")
            if scope.get(field) and values and values != {v for v in scope[field] if isinstance(v, str)}:
                raise ValueError("Cover every declared comparison dimension in the assigned targets.")
    return targets
