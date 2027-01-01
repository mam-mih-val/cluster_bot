"""Saved monthly spending targets. Only explicit owner instructions can edit them."""
from calendar import month_abbr, month_name
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import re

import lorry

HELP = ("Nothing changed. Try “Lorry, plan 40000 RUB for housing”, "
        "“Lorry, set my budget to 200000 RUB for this month” or “Lorry, show my plan”.")
NUMBER = r"(?P<amount>(?:[0-9]{1,3}(?:[, ][0-9]{3})+|[0-9]{1,12})(?:\.[0-9]{1,2})?k?)"
AMOUNT = NUMBER + r"(?: (?P<cur>[a-z]{3}|₽))?"
CATEGORY = r"(?P<category>public transport|[a-z]+)"
PERIOD = r"(?: (?:for |in )?((?:this|next) month|[0-9]{4}-(?:0[1-9]|1[0-2])|monthly|every month|per month))$"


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


def numeric_literals(text):
    return list(re.finditer(r"(?<![\w.+-])" + NUMBER + r"(?![\w.])", text, re.I))


def stated_amounts(text):
    return {amount_cents(match["amount"]) for match in numeric_literals(text.rstrip(".!"))}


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
    cents = amount_cents(match["amount"])
    if not 0 < cents <= 10**14:
        return Request("help")
    return Request(action, (match["cur"] or "").upper().replace("₽", "RUB"), category, cents, period)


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


def month_request(text, today=None, *, literal=...):
    """Bind unambiguous month, money and category slots for reads and drafts only."""
    # Keep the literal write grammar separate. In particular, normalizing a
    # conversational prefix must never turn the resulting text into a write.
    q = " ".join(text.casefold().replace("’", "'").split()).strip(" .!?")
    tokens = q.replace(",", " ").split()
    if not {"budget", "plan", "allocate", "reserve"}.intersection(tokens):
        return None
    if literal is ...:
        literal = parse(text)
    if literal and literal.action in ("set", "remove"):
        return None
    today = today or date.today()
    names = {label.lower(): n for n in range(1, 13) for label in (month_name[n], month_abbr[n])}
    periods = []
    words = q.replace("public transport", "public_transport").split()
    rest = []
    while words:
        word = words.pop(0).strip(",")
        if word in names:
            if words and re.fullmatch(r"[12][0-9]{3}", words[0].strip(",")):
                periods.append(f"{words.pop(0).strip(',')}-{names[word]:02d}")
            else:
                periods.append(draft_period(word, today))
        elif word in ("this", "next") and words and words[0] == "month":
            periods.append(draft_period(word + " " + words.pop(0), today))
        elif re.fullmatch(r"[12][0-9]{3}-(?:0[1-9]|1[0-2])", word):
            periods.append(word)
        else:
            rest.append(word)
    if len(periods) != 1:
        return None
    # Consume only known slots. Unknown modifiers, negations, comparisons,
    # multiple amounts and additional instructions stay with the selector.
    remaining = " ".join(rest)
    amounts = list(numeric_literals(remaining))
    if len(amounts) > 1:
        return None
    if amounts:
        amount = amounts[0]
        remaining = remaining[:amount.start()] + " " + remaining[amount.end():]
    terms = set(remaining.split())
    currencies_found = terms & {"rub", "₽", "usd", "eur", "gbp", "cny", "inr", "cad", "jpy", "chf"}
    if len(currencies_found) > 1:
        return None
    currency = next(iter(currencies_found), "").upper().replace("₽", "RUB")
    terms -= currencies_found
    terms -= set("okay ok please could can would you me i my a an the as for in on to of".split())
    if not amounts:
        if terms & {"plan", "budget"} and terms <= set("plan budget show tell review check what what's is saved".split()):
            return Request("show", currency, period=periods[0])
        return None
    categories = terms & (lorry.CATEGORIES | {"public_transport", "total"})
    if len(categories) != 1 or not terms & {"plan", "allocate", "reserve", "budget"}:
        return None
    if terms - categories - {"plan", "allocate", "reserve", "budget", "towards", "expense", "expenses"}:
        return None
    cents = amount_cents(amounts[0]["amount"])
    if 0 < cents <= 10**14:
        return Request("draft", currency, categories.pop().replace("_", " "), cents, periods[0])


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
    command = f"plan {amount} for {category} {scope}"
    # The displayed instruction must round-trip through the literal owner parser.
    if parse(command) != Request("set", currency, category, cents, scope):
        return "No change made. What amount, category, currency and month should I use?"
    label = "every month" if scope == "monthly" else f"{scope} only"
    return f"No change made. To confirm {amount} for {category} ({label}), send the following message.\nLorry, {command}"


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


def rent_declaration(text):
    """Restrict automatic saves to a single, unqualified owner declaration.

    Other statements can still produce a proposal requiring owner confirmation.
    """
    q = " ".join(text.strip().rstrip(".!").split())
    amounts = numeric_literals(q)
    if len(amounts) != 1:
        return None
    amount = amounts[0]
    rest = q[:amount.start()] + " " + q[amount.end():]
    words = rest.casefold().replace(",", " ").split()
    # Inverted questions can arrive without punctuation, especially in dictated text.
    if not words or words[0] in {"is", "pay", "spend"}:
        return None
    allowed = set("i my me pay spend rent housing cost costs is each every monthly per a month for on in".split())
    extra = [word for word in words if word not in allowed]
    # Never interpret a stray word such as "not", "may" or "was" as currency.
    if extra and (len(extra) != 1 or extra[0] not in {
            "rub", "₽", "usd", "eur", "gbp", "cad", "aud", "jpy", "cny", "chf", "inr", "kzt", "gel", "aed"}
            or not q[amount.end():].strip().casefold().startswith(extra[0])):
        return None
    tokens = set(words)
    recurring = "monthly" in tokens or ("month" in tokens and {"each", "every", "per", "a"} & tokens)
    if not (recurring and {"rent", "housing"} & tokens and {"i", "my", "me"} & tokens
            and {"pay", "spend", "costs", "is"} & tokens):
        return None
    value = amount["amount"] + (" " + extra[0] if extra else "")
    request = parse(f"plan {value} for housing")
    if request and request.action == "set":
        return request


def rent_check(con, request, *, save, today=None, job_id=None):
    """Audit recent payments, then atomically add a missing recurring target."""
    today = today or date.today()
    month = today.isoformat()[:7]
    with con:
        if save:
            con.execute("BEGIN IMMEDIATE")
            if job_id is not None:
                prior_result = con.execute("SELECT receipt FROM plan_receipts WHERE message=?", (job_id,)).fetchone()
                if prior_result:
                    return prior_result[0]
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
            if current:
                receipt += f" Existing recurring housing target: {lorry.fmt(current)} {cur}."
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
        if save and job_id is not None:
            con.execute("INSERT INTO plan_receipts VALUES(?,?)", (job_id, receipt))
    return "\n".join([receipt, *evidence])


def rent_history(con):
    """Recheck the saved target against actual debits for a follow-up."""
    month = date.today().isoformat()[:7]
    plans = []
    for cur in currencies(con):
        target = saved(con, cur, month).get("housing")
        if target:
            plans.append(rent_check(con, Request("show", cur, "housing", target), save=False))
    return "\n".join(plans) or "No saved housing target. Payments may still appear in the ledger."
