"""Evidence requirements declared by a lead, independent of the text of the request."""
from calendar import monthrange
from collections import defaultdict
from dataclasses import replace
from datetime import date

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
