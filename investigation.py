"""Read-only Lorry investigations using imported debits and saved plans."""
from calendar import monthrange
from datetime import date, timedelta
import re

import capabilities
from evidence import MONTH_NAMES, NAMED_MONTH
import lorry
import routing


CATEGORY = re.compile(r"\b(?:" + "|".join(sorted(lorry.CATEGORIES | lorry.CATEGORY_ALIASES.keys(), key=len, reverse=True)) + r")\b")
MERCHANT = re.compile(r'\bat (?:"([^"]+)"|([\w.&+-]+)(?= (?:each|every|per|by|and at|in|for|last|this)\b|[?!.,]*$))', re.I)


def categories(text):
    return list(dict.fromkeys(lorry.CATEGORY_ALIASES.get(k, k) for k in CATEGORY.findall(text.casefold())))


def comparison_months(question, *, include_single=False):
    """Explicit monthly comparisons only. Keep the year when specified."""
    question = lorry.period_text(routing.unquoted(question))
    periods = set(re.findall(r"\b\d{4}-(?:0[1-9]|1[0-2])\b", question))
    for name, year in NAMED_MONTH.findall(question.casefold()):
        periods.add((year or "*") + f"-{MONTH_NAMES[name.casefold()]:02d}")
    years = {m[:4] for m in periods if not m.startswith("*")}
    if len(years) == 1:
        year = years.pop()
        periods = {m.replace("*", year) for m in periods}
    return periods if include_single or len(periods) > 1 else set()


def spending_year(text):
    """Recognize a standalone reporting year, excluding ranges and monetary amounts."""
    words = [word.strip(",.?!") for word in routing.unquoted(text).split()]
    if set(words).intersection({"since", "until", "after", "before", "from", "through", "between"}):
        return None
    positions = [i for i, word in enumerate(words) if re.fullmatch(r"[12]\d{3}", word)]
    if len(positions) != 1:
        return None
    i = positions[0]
    if not i or words[i-1] not in {"in", "during", "for"}:
        return None
    if words[i-1] == "for" and i+1 < len(words) and words[i+1] in lorry.CURRENCY_CODES:
        return None
    return words[i]


def constraints(question, purchase=None):
    """Bind unambiguous owner filters independently of the model's proposed arguments."""
    if purchase:
        result = {k: v for k, v in vars(purchase).items() if v}
        if purchase.group_by:
            result.update(category=purchase.category or "all", operation="sum")
        return result
    q = " ".join(question.casefold().split()).rstrip(".!?")
    result = {}
    months = comparison_months(q, include_single=True)
    for relative in re.findall(r"\b(this|last) month\b", q):
        first = date.today().replace(day=1)
        months.add((first - timedelta(days=int(relative == "last"))).isoformat()[:7])
    if len(months) == 1 and "*" not in next(iter(months)) and not re.search(
            r"\b(?:since|until|after|before|from|through)\b|\d{4}-\d\d-\d\d", q):
        result["month"] = next(iter(months))
    if re.search(r"\b(?:spend|spent|spending|costs?|expenses?|charges?)\b", q):
        if not months and (year := spending_year(q)):
            result["year"] = year
        merchants = list(dict.fromkeys(a or b for a, b in MERCHANT.findall(q)))
        if merchants:
            result["merchants"] = merchants
        units = {unit for unit, _ in lorry.intervals(q)}
        if len(units) == 1 and "month" not in result and not re.search(r"\b(?:average|typical|budget|target|limit|plan)\b", q):
            result["group_by"] = units.pop()
    return result


def requested(text):
    return (re.search(r"\b(?:investigate|audit|why|unusual|suspiciously|unexpectedly|too (?:low|high)|"
                      r"doesn't add up|missing payments?)\b", text, re.I)
            and (categories(text) or re.search(r"\b(?:expenses?|spending|budget|charges?|payments?|forecast)\b", text, re.I)))


def trace(con, currency, category, now):
    """Compare recurring debits across all accounts, including excluded transfers."""
    start = date.fromisoformat(now + "-01")
    months = [now]
    for _ in range(6):
        start = (start - timedelta(days=1)).replace(day=1)
        months.append(start.strftime("%Y-%m"))
    rows = list(con.execute("""SELECT id,day,description,-cents AS cost,category FROM entries
        WHERE currency=? AND cents<0 AND day>=? AND substr(day,1,7)<=? ORDER BY day DESC,id DESC""",
        (currency, start.isoformat(), now)))
    seeds = [r for r in rows if r["category"] == category]
    names = {lorry.merchant(r["description"]) for r in seeds} - {""}
    amounts = sorted({r["cost"] for r in seeds}, reverse=True)[:3]
    lines = [f"{category.title()} cross-check · {start:%Y-%m} to {now} · {currency}"]
    recorded = {r["day"][:7] for r in rows}
    active = {r["day"][:7] for r in seeds}
    for title, missing in [("No category charges", recorded - active),
                           ("No imported debits", set(months) - recorded)]:
        if missing:
            lines.append(title + " · " + ", ".join(sorted(missing)))
    if not seeds:
        return "\n".join(lines) + "\nNo category debits to compare in this window."
    matches = []
    merchants = {}
    for row in rows:
        if row["category"] == category:
            continue
        description = row["description"]
        if description not in merchants:
            merchants[description] = lorry.merchant(description)
        same = merchants[description] in names
        near = any(abs(row["cost"] - amount) * 10 <= amount for amount in amounts)
        if same or near:
            exact = row["cost"] in amounts
            priority = (not same, not exact, -row["cost"] if exact else 0)
            matches.append((priority, f"#{row['id']} · {row['day']} · {lorry.fmt(row['cost'])} · "
                            f"{row['category']} · {lorry.label(row['description'])} · "
                            + ("similar label" if same else "exact amount only" if exact else "similar amount only")))
    lines.append(f"{len(matches)} candidates in other categories. Transfers are excluded from spending. "
                 "Verify labels and amounts before correcting anything.")
    lines.extend(line for _, line in sorted(matches, key=lambda item: item[0])[:10])
    return "\n".join(lines)


def add_tools(turn, con, filters):
    """Expose the same evidence for ordinary queries and deeper investigations."""
    question = turn.question
    if filters:
        turn.context["constraints"] = filters
    if "group_by" in filters:
        turn.restrict("aggregate", "group_by", [filters["group_by"]])
    if "year" in filters:
        year = filters["year"]
        for tool in ("aggregate", "transactions"):
            turn.restrict(tool, "start", [year + "-01-01"])
            turn.restrict(tool, "end", [year + "-12-31"])
    for tool in ("aggregate", "transactions"):
        if "merchants" in filters:
            turn.restrict(tool, "merchant", filters["merchants"])
        if "month" in filters:
            month = filters["month"]
            last = monthrange(*map(int, month.split("-")))[1]
            turn.restrict(tool, "start", [month + "-01"])
            turn.restrict(tool, "end", [f"{month}-{last}"])
    if "month" in filters:
        turn.restrict("spending_overview", "month", [filters["month"]], required=False)
    if "operation" in filters:
        # A complete literal series permits only the requested dimensions.
        fields = turn.parameters["aggregate"]
        for key in ("category", "operation", "currency"):
            if key in filters:
                turn.restrict("aggregate", key, [filters[key]], required=key != "operation")
        for key in ("account", "merchant", "start", "end", "currency"):
            if "enum" not in fields[key]:
                del fields[key]
    currencies = turn.context["available_currencies"]
    selected = [c for c in currencies if re.search(r"\b" + re.escape(c) + r"\b", question, re.I)] or currencies
    if not selected:
        return
    cur = selected[0] if len(selected) == 1 else None
    anchor = filters.get("month", date.today().isoformat()[:7])
    if cur:
        turn.tools.update({
            "forecast": ("Income, expenses and estimated reserves", lambda: lorry.monthly(con, cur, anchor)),
            "recurring": ("Unclear recurring merchants", lambda: lorry.review(con, cur) or "No unclear recurring charges."),
        })

    fields = dict(category=dict(type="string", enum=sorted(lorry.CATEGORIES), required=True),
                  month=capabilities.MONTH)
    if "month" in filters:
        fields["month"] = dict(capabilities.MONTH, enum=[anchor])
    if not cur:
        fields["currency"] = dict(type="string", enum=selected, required=True)

    def breakdown(category, month=anchor, currency=cur):
        return {"month": month, "currency": currency, "category": category,
                "category_detail": lorry.category_report(con, category, None, currency, month, concise=True),
                "whole_month": capabilities.spending_overview(con, currency, month)}

    def brief_category(value):
        return value["category_detail"] + "\n" + capabilities.overview_summary(value["whole_month"])

    turn.register("category_summary", "One category vs prior average and household total for the requested month.",
                  breakdown, **fields)
    turn.short_reports["category_summary"] = brief_category
    turn.register("trace", "Compare labels and amounts including transfers over seven months ending in month.",
                  lambda category, month=anchor, currency=cur: trace(con, currency, category, month), **fields)
    turn.selection_guidance += (" For missing or low costs compare category_summary and trace. "
                                "Use the requested month, or this month if unspecified.")
    turn.instructions += (" Cite IDs for candidates. Similar amounts alone do not prove a match. "
                          "Missing imports are possible.")
