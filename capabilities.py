"""Typed, read-only views of the real data sources. All dates use the owner's local day."""
from calendar import monthrange
from datetime import date, datetime, timedelta
from itertools import islice
import re

import lorry
import planning
import secretary

PAGE = {"type": "integer", "minimum": 1, "maximum": 1000}
DAY = {"type": "string", "pattern": r"[0-9]{4}-[0-9]{2}-[0-9]{2}"}
CURRENCY = {"type": "string", "pattern": "[A-Z]{3}"}
CATEGORY = {"type": "string", "enum": sorted(lorry.CHARGE_CATEGORIES)}
TEXT = {"type": "string", "maxLength": 80}
AMOUNT = {"type": "integer", "minimum": 1, "maximum": 10**14}
SIZE = 10


def page_of(rows, page, source, **coverage):
    return {"source": source, **coverage, "page": page, "rows": rows[:SIZE],
            "next_page": page + 1 if len(rows) > SIZE else None}


def interval(start, end, default_start, default_end):
    first = date.fromisoformat(start) if start else default_start
    last = date.fromisoformat(end) if end else default_end
    if last < first:
        raise ValueError("Inverted date range")
    return first, last


def transactions(con, *, currency=None, start=None, end=None, merchant=None,
                 category=None, amount_cents=None, page=1, include="spending"):
    currencies = planning.currencies(con)
    if not currency and len(currencies) == 1:
        currency = currencies[0]
    if not currency or currency not in currencies:
        return {"available_currencies": currencies, "needs": "currency or statement import"}
    first, last = interval(start, end, date.min, date.today())
    filters = ["currency=?", "day BETWEEN ? AND ?"]
    params = [currency, first.isoformat(), last.isoformat()]
    if include == "spending":
        filters.extend(["cents<0", "category!='transfer'"])
    elif include == "debits":
        filters.append("cents<0")
    if category:
        filters.append("category=?")
        params.append(category)
    if amount_cents:
        filters.append("abs(cents)=?")
        params.append(amount_cents)
    if merchant:
        # SQLite's built-in lower() only handles ASCII.
        con.create_function("contains_label", 1, lambda label: merchant.casefold() in (label or "").casefold())
        filters.append("contains_label(description)")
    where = " AND ".join(filters)
    count, total = con.execute("SELECT count(*),coalesce(sum(cents),0) FROM entries WHERE " + where,
                               params).fetchone()
    rows = con.execute("SELECT id,day,cents,description,category,account FROM entries WHERE " + where
                       + " ORDER BY day DESC,id DESC LIMIT ? OFFSET ?", [*params, SIZE+1, (page-1)*SIZE])
    data = [dict(id=i, day=d, signed_amount=lorry.fmt(c), label=lorry.label(label or ""),
                 category=k, account=(a or "")[:40]) for i, d, c, label, k, a in rows]
    return page_of(data, page, "imported ledger", currency=currency, matched=count,
                   signed_total=lorry.fmt(total), scope=include,
                   start=start or "all imported", end=last.isoformat())


def spending_overview(con, currency=None, month=None):
    """Actual debits grouped across categories, with no budget estimates mixed in."""
    available = planning.currencies(con)
    currency = currency or (available[0] if len(available) == 1 else None)
    if currency not in available:
        return {"needs": "currency or statement import", "available_currencies": available}
    month = month or date.today().strftime("%Y-%m")
    first = date.fromisoformat(month + "-01")
    end = first.replace(day=monthrange(first.year, first.month)[1])
    prefs = dict(con.execute("SELECT category,essential FROM needs"))
    rows = con.execute("""SELECT category, -sum(cents), count(*) FROM entries
        WHERE currency=? AND day BETWEEN ? AND ? AND cents<0 AND category!='transfer'
        GROUP BY category ORDER BY -sum(cents) DESC""", (currency, first.isoformat(), end.isoformat()))
    total = essential = 0
    breakdown = {}
    for category, cents, count in rows:
        need = bool(lorry.essential_preference(prefs, category, category in lorry.DEFAULT_NEEDS))
        total += cents
        if need:
            essential += cents
        breakdown[category] = dict(amount=lorry.fmt(cents), charges=count, essential=need)
    largest = con.execute("""SELECT id,category,-cents FROM entries WHERE currency=? AND day BETWEEN ? AND ?
        AND cents<0 AND category!='transfer' ORDER BY cents,id LIMIT 1""",
        (currency, first.isoformat(), end.isoformat())).fetchone()
    return dict(source="monthly spending", month=month, currency=currency,
                scope="Imported debits excluding transfers. Essentials use category preferences. Coverage may be partial.",
                total=lorry.fmt(total), essentials=lorry.fmt(essential), categories=breakdown,
                largest=dict(id=largest[0], category=largest[1], amount=lorry.fmt(largest[2])) if largest else None)


def payment_matches(con, amount, currency=None, tolerance_percent=10):
    """Compare a stated amount with debits across all accounts, independent of any plan."""
    available = planning.currencies(con)
    currency = currency or (available[0] if len(available) == 1 else None)
    if currency not in available:
        return {"needs": "currency or statement import", "available_currencies": available}
    today = date.today()
    start = today.replace(day=1)
    months = [start.isoformat()[:7]]
    for _ in range(6):
        start = (start - timedelta(days=1)).replace(day=1)
        months.append(start.isoformat()[:7])
    cents = amount * 100
    margin = amount * tolerance_percent
    # Rank within each month. One busy month must not displace the others.
    rows = con.execute("""SELECT id, day, category, -cents FROM entries
        WHERE currency=? AND day BETWEEN ? AND ? AND cents BETWEEN ? AND ?
        ORDER BY abs(cents+?), day DESC, id DESC""",
        (currency, start.isoformat(), today.isoformat(), -cents-margin, -cents+margin, cents))
    candidates = {month: {"count": 0, "closest": []} for month in months}
    for entry, day, category, cost in rows:
        group = candidates[day[:7]]
        group["count"] += 1
        if len(group["closest"]) < 2:
            group["closest"].append(dict(id=entry, day=day, category=category, amount=lorry.fmt(cost)))
    return dict(source="payment candidates", currency=currency, amount=lorry.fmt(cents),
                tolerance_percent=tolerance_percent, months=candidates,
                scope="All imported debits including transfers. A match cannot prove purpose. Missing imports are possible.")


def overview_summary(data):
    if "needs" in data:
        return "Please specify the currency or import a statement."
    if not data["categories"]:
        return f"No matching imported spending for {data['month']} in {data['currency']}."
    return (f"{data['month']} · {data['currency']} · imported spending {data['total']} excluding transfers. "
            f"Essential categories total {data['essentials']}. Coverage may be incomplete.")


def matches_summary(data):
    if "needs" in data:
        return "Please specify the currency or import a statement."
    months = [key for key, group in data["months"].items() if group["count"]]
    return (f"Debits within {data['tolerance_percent']}% of {data['amount']} {data['currency']} "
            f"including transfers in {len(months)} of {len(data['months'])} months. "
            "The amount alone cannot confirm the purpose.")


def finance(turn, con, *, proposals=True):
    turn.register("spending_overview",
                  "Broad living expenses, category totals and essentials. Defaults to this month. Optional YYYY-MM.",
                  lambda **args: spending_overview(con, **args), currency=CURRENCY,
                  month={"type": "string", "pattern": r"[0-9]{4}-(?:0[1-9]|1[0-2])"})
    turn.register("payment_matches",
                  "Check recurring payments across categories and transfers, no saved plan needed. "
                  "Use amount in whole currency units, not cents. Default ±10%, current and six prior months.",
                  lambda **args: payment_matches(con, **args), currency=CURRENCY,
                  amount={"type": "integer", "required": True, "minimum": 1, "maximum": 10**12},
                  tolerance_percent={"type": "integer", "minimum": 0, "maximum": 20})
    turn.short_reports.update(spending_overview=overview_summary, payment_matches=matches_summary)
    turn.register("transactions",
                  "Search all accounts. Inclusive ISO dates, exact amount_cents or merchant substring. "
                  "Default spending excludes transfers. debits includes transfers. all includes credits. "
                  "Use signed_total across pages. Do not infer missing payments from missing imports.",
                  lambda **args: transactions(con, **args), start=DAY, end=DAY, merchant=TEXT,
                  currency=CURRENCY, category=CATEGORY, page=PAGE, amount_cents=AMOUNT,
                  include={"type": "string", "enum": ["spending", "debits", "all"]})

    def propose(category, amount_cents, currency):
        # Proposal only. The owner must send the displayed instruction themselves.
        amount = lorry.fmt(amount_cents)
        return f"No change made. To confirm the monthly target, send “Lorry, plan {amount} {currency} for {category}”."

    if proposals and not turn.context.get("consultation"):
        turn.register("propose_target", "Draft a monthly budget change for confirmation only. Use owner-specified values.",
                      propose, category=dict(CATEGORY, required=True, enum=sorted(lorry.CATEGORIES)),
                      amount_cents=dict(AMOUNT, required=True), currency=dict(CURRENCY, required=True))
        turn.stops.add("propose_target")


def collect_events(turn, reference):
    handles = []
    for event_id, title in reference.pop("event_titles", []):
        handle = next((k for k, pair in turn.events.items() if pair[0] == event_id), None)
        if not handle:
            handle = f"E{len(turn.events)+1}"
            turn.events[handle] = (event_id, title)
        handles.append(handle)
    reference["agenda"] = [pair[0] for pair in turn.events.values()]
    turn.context["event_handles"] = {k: pair[1] for k, pair in turn.events.items()}
    return handles


def agenda_order(turn, answer, reference):
    if not turn.events:
        return
    # Where titles are quoted, use actual presentation order. A model may also
    # supply opaque handles when it paraphrases titles.
    positions = [(answer.casefold().find(title.casefold()), key)
                 for key, (_, title) in turn.events.items() if title]
    mentioned = [key for pos, key in sorted(positions) if pos >= 0]
    order = turn.event_order or mentioned or list(turn.events)
    reference["agenda"] = [turn.events[key][0] for key in order]


def calendar(turn, reference, *, start=None, end=None, page=1):
    zone = secretary.zone()
    today = datetime.now(zone).date()
    first, last = interval(start, end, today, date.fromisoformat(start) if start else today)
    if (last - first).days > 31 or last == date.max:
        return {"error": "Use at most 32 days per calendar lookup."}
    lo = datetime.combine(first, datetime.min.time(), tzinfo=zone).timestamp()
    hi = datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=zone).timestamp()
    meetings = secretary.meetings(lo, hi-lo)
    events = list(islice(meetings, (page-1)*SIZE, page*SIZE+1))
    reference["event_titles"] = [(e[0], e[3]) for e in events[:SIZE]]
    handles = collect_events(turn, reference)
    rows = []
    for handle, (_, ts, day, title, *ends) in zip(handles, events):
        rows.append(dict(handle=handle, title=title, start=secretary.local(ts) if ts is not None else day,
                         end=ends[0] if ends else None, all_day=ts is None))
    result = page_of(rows, page, "Google Calendar", start=first.isoformat(), end=last.isoformat())
    result["next_page"] = page + 1 if len(events) > SIZE else None
    return result


def queue_page(report, page):
    rows = []
    for line in report.splitlines():
        if re.match(r"^[0-9]", line) and "|" in line:
            rows.append(line.split("|"))
    if not rows:
        return report
    return page_of(rows, page, "Slurm", columns=report.splitlines()[0], snapshot="live at each query")
