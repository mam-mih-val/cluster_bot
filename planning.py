"""Saved monthly spending targets. Only explicit owner instructions can edit them."""
from calendar import month_abbr, month_name
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from itertools import groupby

import lorry

HELP = "Nothing changed. Use /plan AMOUNT CURRENCY CATEGORY monthly or /plan AMOUNT CURRENCY CATEGORY YYYY-MM."


@dataclass(frozen=True)
class Request:
    action: str
    currency: str = ""
    category: str = ""
    cents: int = 0
    period: str = ""


def amount_cents(value):
    value = value.casefold().replace(",", "").replace(" ", "")
    return int(Decimal(value.rstrip("k")) * (100000 if value.endswith("k") else 100))


def amount_stated(text, cents):
    """Verify a bound value against owner text without inferring an amount or intent."""
    # Keep adjacent digits together so 34 cannot match part of 34 000.
    words = (word.lstrip("([{").rstrip(".,!?;:)]}") for word in text.casefold().split())
    literals = {" ".join(group) for numeric, group in groupby(words, lambda w: w[:1].isdecimal()) if numeric}
    # Render only exact equivalents of the model's value.
    for unit, suffix in ((100, ""), (100000, "k")):
        value = Decimal(cents) / unit
        for precision in range(3):
            number = f"{value:,.{precision}f}"
            if amount_cents(number + suffix) == cents and any(
                    number.replace(",", sep) + suffix in literals for sep in (",", " ", "")):
                return True
    return False


def command(text):
    import routing
    if not routing.valid_command(text) or not text.startswith("/plan "):
        raise ValueError("Invalid plan command")
    _, amount, currency, *parts, period = text.split()
    category = " ".join(parts)
    if category not in lorry.CATEGORIES | {"total"}:
        return Request("invalid")
    if amount == "remove":
        return Request("remove", currency, category, period=period)
    cents = amount_cents(amount)
    if not 0 < cents < 10**14:
        return Request("invalid")
    return Request("set", currency, category, cents, period)


def draft_period(period, today):
    """Resolve the month shown to the owner. A bare month means its next occurrence."""
    value = period.strip().casefold()
    if value == "monthly":
        return value
    if value == "this month":
        return today.isoformat()[:7]
    if value == "next month":
        return (today.replace(day=28) + timedelta(days=4)).isoformat()[:7]
    if len(value) == 7:
        try:
            return date.fromisoformat(value + "-01").isoformat()[:7]
        except ValueError:
            pass
    names = {label.lower(): n for n in range(1, 13) for label in (month_name[n], month_abbr[n])}
    if value in names:
        month = names[value]
        return f"{today.year + (month < today.month):04d}-{month:02d}"


def draft(con, category, cents, currency="", period="", today=None):
    """Return a copyable owner instruction. Model interpretations never edit a plan."""
    available = currencies(con)
    currency = currency or (available[0] if len(available) == 1 else "")
    if not currency or (available and currency not in available):
        choices = " (" + ", ".join(available) + ")" if available else ""
        return f"No change made. Which currency should I use for {lorry.fmt(cents)}{choices}?"
    scope = draft_period(period, today or date.today())
    amount = f"{lorry.fmt(cents)} {currency}"
    if not scope:
        return f"No change made. Should I budget {amount} for {category} every month or for one specific month?"
    instruction = f"/plan {cents//100}.{cents%100:02d} {currency} {category} {scope}"
    if not 0 < cents < 10**14 or category not in lorry.CATEGORIES | {"total"}:
        return "No change made. What amount, category, currency and month should I use?"
    label = "every month" if scope == "monthly" else f"{scope} only"
    return f"No change made. To confirm {amount} for {category} ({label}), send the following message.\n{instruction}"


def currencies(con):
    return [r[0] for r in con.execute("""SELECT currency FROM entries UNION SELECT currency FROM budgets
                                        UNION SELECT currency FROM spending_plans ORDER BY currency""")]


def saved(con, currency, month):
    # Apply the latest recurring revision first, then the selected month's exceptions.
    rows = con.execute("""SELECT category,cents FROM spending_plans WHERE currency=?
        AND ((recurring=1 AND month<=?) OR month=?) ORDER BY recurring DESC,month""", (currency, month, month))
    amounts = {key: value for key, value in rows}
    return {key: value for key, value in amounts.items() if value}


def limit(con, currency, month):
    return con.execute("""SELECT cents FROM budgets WHERE currency=? AND month=?
        UNION ALL SELECT cents FROM (SELECT cents FROM spending_plans WHERE currency=? AND category='total'
            AND recurring=1 AND month<=? ORDER BY month DESC LIMIT 1) WHERE cents>0 LIMIT 1""",
                       (currency, month, currency, month)).fetchone()


def overview(con, currency, month, *, include_example=True):
    targets = saved(con, currency, month)
    targets.pop("total", None)
    cap = limit(con, currency, month)
    if not targets and not cap:
        example = f" Try “Lorry, plan 40000 {currency} for housing”." if include_example else ""
        return f"No saved plan for {month} · {currency}." + example
    actual = dict(con.execute("""SELECT category,-sum(cents) FROM entries WHERE currency=? AND cents<0
                    AND category!='transfer' AND substr(day,1,7)=? GROUP BY category""", (currency, month)))
    spent = sum(actual.values())
    lines = [f"Spending plan · {month} · {currency} · Spent {lorry.fmt(spent)}"]
    remaining = 0
    for category, amount in sorted(targets.items()):
        paid = actual.get(category, 0)
        left = amount - paid
        remaining += max(0, left)
        lines.append(f"{category.title()} · planned {lorry.fmt(amount)} · spent {lorry.fmt(paid)} · "
                     + ("left " if left >= 0 else "over by ") + lorry.fmt(abs(left)))
    if targets:
        lines.append(f"Planned categories · {lorry.fmt(sum(targets.values()))} · still reserved {lorry.fmt(remaining)}")
    if cap:
        room = cap[0] - spent - remaining
        lines.append(f"Limit {lorry.fmt(cap[0])} · " + ("Unallocated " if room >= 0 else "Shortfall ")
                     + lorry.fmt(abs(room)))
    return "\n".join(lines)


def handle(con, req, today=None):
    if req.action == "draft":
        return draft(con, req.category, req.cents, req.currency, req.period, today)
    if req.action not in ("show", "set", "remove"):
        return HELP
    available = currencies(con)
    if req.action == "show" and not available and not req.currency:
        return "No saved budgets or imported currencies yet."
    if req.action == "show" and not req.currency and len(available) > 1:
        # A read can present separate plans. Never choose a write currency this way.
        return "\n\n".join(handle(con, Request("show", cur, period=req.period), today) for cur in available)
    currency = req.currency or (available[0] if len(available) == 1 else "")
    if not currency or (available and currency not in available):
        return "Nothing changed. Specify one currency after the amount or plan. " + ", ".join(available)
    today = today or date.today()
    month = today.isoformat()[:7]
    if req.period == "next month":
        month = (today.replace(day=28) + timedelta(days=4)).isoformat()[:7]
    elif req.period[:1].isdigit():
        month = req.period
    if req.action == "show":
        return overview(con, currency, month)
    recurring = req.period in ("", "monthly", "every month", "per month")
    key = req.category
    with con:
        if key == "total" and not recurring:
            if req.action == "remove":
                con.execute("DELETE FROM budgets WHERE currency=? AND month=?", (currency, month))
            else:
                con.execute("INSERT OR REPLACE INTO budgets(month,currency,cents) VALUES(?,?,?)",
                            (month, currency, req.cents))
        elif not recurring and req.action == "remove":
            con.execute("DELETE FROM spending_plans WHERE currency=? AND month=? AND category=? AND recurring=0",
                        (currency, month, key))
        else:
            con.execute("""INSERT OR REPLACE INTO spending_plans(currency,month,category,recurring,cents)
                           VALUES(?,?,?,?,?)""", (currency, month, key, int(recurring), req.cents))
    scope = f"monthly from {month}" if recurring else f"{month} only"
    label = "overall limit" if key == "total" else key
    change = "Removed" if req.action == "remove" else f"Saved {lorry.fmt(req.cents)} {currency} for"
    return f"{change} {label} · {scope}. Month-specific amounts take priority.\n" + overview(con, currency, month)


def rent_check(con, request, *, today=None):
    """Audit recent payments against a saved recurring target."""
    today = today or date.today()
    month = today.isoformat()[:7]
    with con:
        available = currencies(con)
        cur = request.currency or (available[0] if len(available) == 1 else "")
        if not cur or (available and cur not in available):
            choices = ", ".join(available) or "include the currency after the amount"
            return f"Nothing saved. Which currency is the rent in? Please repeat the amount with its currency ({choices})."
        start = today.replace(day=1)
        for _ in range(6):
            start = (start - timedelta(days=1)).replace(day=1)
        rows = con.execute("""SELECT id,day,category,description FROM entries
            WHERE currency=? AND cents=? AND day BETWEEN ? AND ? ORDER BY day DESC,id DESC""",
            (cur, -request.cents, start.isoformat(), today.isoformat())).fetchall()
        months = sorted({r["day"][:7] for r in rows})
        amount = f"{lorry.fmt(request.cents)} {cur}"
        evidence = [f"Exact {amount} debits across all accounts since {start}: {len(rows)} "
                    f"in {len(months)} distinct months ({', '.join(months) or 'none'}).",
                    "Amounts alone do not identify the landlord. Transfers are excluded from spending."]
        evidence.extend(f"#{r['id']} · {r['day']} · {r['category']} · {lorry.label(r['description'])}"
                        for r in rows[:10])
        prior = con.execute("""SELECT cents FROM spending_plans WHERE currency=? AND category='housing'
            AND recurring=1 AND month<=? ORDER BY month DESC LIMIT 1""", (cur, month)).fetchone()
        current = prior[0] if prior else 0
        receipt = "No plan changes."
        if current:
            receipt += f" Existing recurring housing target: {lorry.fmt(current)} {cur}."
        override = con.execute("""SELECT cents FROM spending_plans WHERE currency=? AND category='housing'
            AND recurring=0 AND month=?""", (cur, month)).fetchone()
        if override:
            receipt += f" This month's override still applies ({lorry.fmt(override[0])} {cur})."
    return "\n".join([receipt, *evidence])


def rent_history(con):
    """Recheck the saved target against actual debits for a follow-up."""
    month = date.today().isoformat()[:7]
    plans = []
    for cur in currencies(con):
        target = saved(con, cur, month).get("housing")
        if target:
            plans.append(rent_check(con, Request("show", cur, "housing", target)))
    return "\n".join(plans) or "No saved housing target. Payments may still appear in the ledger."
