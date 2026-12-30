"""Saved monthly spending targets. Only explicit owner instructions can edit them."""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import re

import lorry

HELP = ("Nothing changed. Try “Lorry, plan 40000 RUB for housing”, "
        "“Lorry, set my budget to 200000 RUB for this month” or “Lorry, show my plan”.")
AMOUNT = r"(?P<amount>(?:[0-9]{1,3}(?:[, ][0-9]{3})+|[0-9]{1,12})(?:\.[0-9]{1,2})?k?)(?: (?P<cur>[a-z]{3}|₽))?"
CATEGORY = r"(?P<category>public transport|[a-z]+)"
PERIOD = r"(?: (?:for |in )?((?:this|next) month|[0-9]{4}-(?:0[1-9]|1[0-2])|monthly|every month|per month))$"


@dataclass(frozen=True)
class Request:
    action: str
    currency: str = ""
    category: str = ""
    cents: int = 0
    period: str = ""


def parse(text):
    q = " ".join(text.casefold().replace("’", "'").split()).rstrip(".!")
    q = q.removeprefix("please ")
    period = ""
    if suffix := re.search(PERIOD, q.rstrip("?")):
        period = suffix[1]
        q = q[:suffix.start()]
    read = re.fullmatch(r"(?:(?:show(?: me)?|what is|what's|review) (?:my )?)?"
                        r"(?:monthly |spending )?plan(?: ([a-z]{3}))?", q.rstrip("?"))
    if read:
        return Request("show", (read[1] or "").upper(), period=period)
    if "?" in text or "？" in text:
        return None
    match = re.fullmatch(r"plan " + AMOUNT + " for " + CATEGORY, q)
    if not match:
        match = re.fullmatch(r"(?:set|change|update|correct|adjust) (?:my |the )?(?:monthly )?"
                             r"(?:" + CATEGORY + r" )?(?:budget|plan|limit) (?:to|at) " + AMOUNT, q)
    if not match:
        match = re.fullmatch(r"plan " + CATEGORY + r" (?:at |for )?" + AMOUNT, q)
    action = "set"
    if not match:
        action = "remove"
        match = re.fullmatch(r"remove (?:my |the )?(?:monthly )?(?:" + CATEGORY +
                             r" )?(?:plan|budget|limit)(?: ([a-z]{3}))?", q)
    if not match:
        if re.match(r"^(?:plan |(?:set|adjust|update|change|correct|remove) (?:my |the )?.*\b(?:budget|plan|limit)\b)", q):
            return Request("help")
        return None
    category = match["category"] or "total"
    if category not in lorry.CATEGORIES | {"total", "overall"}:
        return Request("help")
    if category == "overall":
        category = "total"
    if action == "remove":
        return Request(action, (match[2] or "").upper(), category, period=period)
    amount = match["amount"].replace(",", "").replace(" ", "")
    cents = int(Decimal(amount.rstrip("k")) * (100000 if amount.endswith("k") else 100))
    if not 0 < cents <= 10**14:
        return Request("help")
    return Request(action, (match["cur"] or "").upper().replace("₽", "RUB"), category, cents, period)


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


def overview(con, currency, month):
    targets = saved(con, currency, month)
    targets.pop("total", None)
    cap = limit(con, currency, month)
    if not targets and not cap:
        return f"No saved plan for {month} · {currency}. Try “Lorry, plan 40000 {currency} for housing”."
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
    if req.action == "help":
        return HELP
    available = currencies(con)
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


def rent_declaration(text):
    """Bind the amount to an affirmative first-person statement, never to model text."""
    q = " ".join(text.casefold().replace("’", "'").split()).rstrip(".!")
    frequency = r"(?:each month|every month|monthly|a month|per month)"
    purpose = r"(?:for|on) (?:my )?(?:rent|housing)"
    for pattern in (
        r"i (?:pay|spend) " + AMOUNT + rf" (?:{frequency} {purpose}|{purpose} {frequency})",
        r"my (?:rent is|rent costs me) " + AMOUNT + " " + frequency,
        r"my monthly rent is " + AMOUNT,
    ):
        if match := re.fullmatch(pattern, q):
            # Use the same decimal conversion and range checks as explicit plans.
            amount = match["amount"] + (" " + match["cur"] if match["cur"] else "")
            request = parse(f"plan {amount} for housing")
            if request and request.action == "set":
                return request


def rent_check(con, request, *, save, today=None):
    """Audit recent payments, then atomically add a missing recurring target."""
    today = today or date.today()
    month = today.isoformat()[:7]
    with con:
        if save:
            con.execute("BEGIN IMMEDIATE")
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
        if not save:
            receipt = "No plan changes."
        elif current == request.cents:
            receipt = f"Already planned · {amount} monthly for housing."
        elif current:
            receipt = (f"Kept the existing {lorry.fmt(current)} {cur} monthly housing target. "
                       f"Replace it with {amount}? To confirm, send “Lorry, plan {amount} for housing”.")
        else:
            con.execute("""INSERT OR REPLACE INTO spending_plans(currency,month,category,recurring,cents)
                VALUES(?,?,'housing',1,?)""", (cur, month, request.cents))
            receipt = f"Saved {amount} monthly for housing from {month}."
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
            plans.append(rent_check(con, Request("show", cur, "housing", target), save=False))
    return "\n".join(plans) or "No current housing target. Ask for the amount and currency."
