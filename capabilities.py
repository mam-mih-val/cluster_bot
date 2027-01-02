"""Typed, read-only views of the real data sources. All dates use the owner's local day."""
from calendar import monthrange
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import islice
import re

import lorry
import planning
import secretary

PAGE = {"type": "integer", "minimum": 1, "maximum": 1000}
MONTH = {"type": "string", "pattern": r"[0-9]{4}-(?:0[1-9]|1[0-2])"}
DAY = {"type": "string", "pattern": r"[0-9]{4}-[0-9]{2}-[0-9]{2}"}
CURRENCY = {"type": "string", "pattern": "[A-Z]{3}"}
CATEGORY = {"type": "string", "enum": sorted(lorry.CHARGE_CATEGORIES)}
TEXT = {"type": "string", "maxLength": 80}
AMOUNT = {"type": "number", "minimum": 0.01, "maximum": 10**12, "multipleOf": 0.01}
SIZE = 10


def to_cents(amount):
    """Model amounts use the owner's currency units. Only the ledger uses cents."""
    cents = Decimal(str(amount)) * 100
    if not cents.is_finite() or cents != int(cents) or not 0 < cents <= 10**14:
        raise ValueError("Invalid monetary amount")
    return int(cents)


def page_of(rows, page, source, *, size=SIZE, **coverage):
    return {"source": source, **coverage, "page": page, "rows": rows[:size],
            "next_page": page + 1 if len(rows) > size else None}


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
    result = page_of(data, page, "imported ledger", currency=currency, matched=count,
                     signed_total=lorry.fmt(total), scope=include,
                     start=start or "all imported", end=last.isoformat())
    # A category, merchant or transfer filter can hide a real debit. Keep
    # the independent cross-check separate from the exact count and sum.
    if first == last and amount_cents and (include != "all" or not count):
        result["payment_check"] = dated_payment(con, currency, first, amount_cents)
    return result


def dated_payment(con, currency, day, cents):
    """Compare posting dates without inferring a payee or changing classification."""
    start = date.fromordinal(max(1, day.toordinal() - 3))
    end = date.fromordinal(min(date.max.toordinal(), day.toordinal() + 3))
    rows = con.execute("""SELECT id, day, category FROM entries
        WHERE currency=? AND cents=? AND day BETWEEN ? AND ?
        ORDER BY abs(julianday(day)-julianday(?)),day,id LIMIT 4""",
        (currency, -cents, start.isoformat(), end.isoformat(), day.isoformat())).fetchall()
    return dict(day=day.isoformat(), currency=currency, amount=lorry.fmt(cents),
                start=start.isoformat(), end=end.isoformat(),
                scope="All imported debits including transfers. Matching amounts cannot establish purpose.",
                candidates=[dict(id=i, day=d, category=k) for i, d, k in rows[:3]],
                more=len(rows) > 3)


def payment_summary(check):
    amount = f"{check['amount']} {check['currency']}"
    day = check["day"]
    rows = check["candidates"]
    if not rows:
        return (f"I found no imported debit for {amount} on {day} or within three days of it, "
                "including transfers. Could it have posted on a different date or account?")
    same = rows[0]["day"] == day
    lead = (f"I found a debit for {amount} on {day}." if same else
            f"No imported debit for {amount} on {day}. I found the same amount within three days.")
    details = ", ".join(f"#{r['id']} ({r['day']}, {r['category']})" for r in rows)
    return f"{lead} Please check {details}. The amount alone cannot confirm the purpose."


def transaction_summary(data):
    if "needs" in data:
        return "Please specify the currency or import a statement."
    if "payment_check" in data:
        return payment_summary(data["payment_check"])
    if not data["matched"]:
        scope = {"spending": "spending excluding transfers", "debits": "debits including transfers",
                 "all": "debits and credits"}[data["scope"]]
        period = data["end"] if data["start"] == data["end"] else (
            f"through {data['end']}" if data["start"] == "all imported" else f"{data['start']} to {data['end']}")
        return (f"No imported records matched those filters ({data['currency']}, {period}, {scope}). "
                "The statement may be incomplete or the posting date may differ.")


# Only these expressions can enter the query. All filters are bound parameters.
PERIODS = {"week": "date(day,'weekday 0','-6 days')", "month": "substr(day,1,7)", "year": "substr(day,1,4)"}
SERIES_SIZE = 36


def aggregate(con, *, group_by, category, operation="sum", start=None, end=None, currency=None,
              account=None, merchant=None, page=1, by_account=False):
    """Group debits in integer cents. Preserve the difference between zero and no coverage."""
    first, last = interval(start, end, date.min, date.max)
    if merchant:
        con.create_function("matches_merchant", 1, lambda s: merchant.casefold() in (s or "").casefold())
    match = " AND matches_merchant(description)" if merchant else ""
    # Compute windows before paging so changes and ties at the peak survive page boundaries.
    rows = con.execute(f"""
        WITH totals AS (
            SELECT {PERIODS[group_by]} AS period, currency, CASE WHEN :split THEN account END AS ledger,
                sum(CASE WHEN cents<0 AND category!='transfer' AND (:category='all' OR category=:category)
                         {match} THEN -cents ELSE 0 END) AS amount
            FROM entries WHERE day BETWEEN :first AND :last
                AND (:currency IS NULL OR currency=:currency) AND (:account IS NULL OR account=:account)
            GROUP BY period, currency, ledger
        ), series AS (
            SELECT *, max(amount) OVER (PARTITION BY currency, ledger) AS peak,
                   lag(period) OVER timeline AS previous_period, lag(amount) OVER timeline AS previous_amount
            FROM totals WINDOW timeline AS (PARTITION BY currency, ledger ORDER BY period)
        )
        SELECT period,currency,ledger,amount,previous_period,previous_amount FROM series
        WHERE :operation!='peak' OR amount=peak
        ORDER BY period DESC,currency,ledger LIMIT :size OFFSET :offset""",
        dict(category=category, first=first.isoformat(), last=last.isoformat(), currency=currency, account=account,
             operation=operation, split=by_account, size=SERIES_SIZE+1, offset=(page-1)*SERIES_SIZE))
    result = []
    for period, cur, ledger, amount, previous, prior in rows:
        row = dict(period=period, currency=cur, amount=lorry.fmt(amount))
        if by_account:
            row["account"] = ledger
        if operation == "change" and previous:
            row.update(previous_period=previous, previous_amount=lorry.fmt(prior), change=lorry.fmt(amount-prior))
        result.append(row)
    return page_of(result, page, "spending series", size=SERIES_SIZE, group_by=group_by,
                   category=category, operation=operation, currency=currency, account=account, merchant=merchant,
                   start=start, end=end, by_account=by_account, scope="Imported debits excluding transfers. Weeks start Monday. "
                   "Zero means no matches. Missing periods are unknown. Changes use the previous recorded "
                   "period in that currency. Statements and boundary periods may be incomplete.")


def series_summary(data):
    if not data["rows"]:
        return "No imported entries for these filters or page. Check statement coverage."
    subject = "All" if data["category"] == "all" else data["category"].title()
    lines = [f'{subject} spending by {data["group_by"]} · {data["operation"]}']
    if data["start"] or data["end"]:
        lines.append(f'{data["start"] or "First import"} to {data["end"] or "last import"}')
    if data["account"] or data["merchant"]:
        lines.append("Filtered by " + " and ".join(k for k in ("account", "merchant") if data[k]))
    for row in data["rows"]:
        change = f' (change {row["change"]} since {row["previous_period"]})' if "change" in row else ""
        account = f' · {row["account"]}' if row.get("account") else ""
        lines.append(f'{row["period"]}{account} · {row["amount"]} {row["currency"]}{change}')
    if data["next_page"]:
        lines.append(f'More periods on page {data["next_page"]}.')
    return "\n".join([*lines, data["scope"]])


def spending_overview(con, currency=None, month=None, *, categories=(), by_account=False):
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
    for key in sorted(categories):
        if key not in breakdown:
            need = bool(lorry.essential_preference(prefs, key, key in lorry.DEFAULT_NEEDS))
            breakdown[key] = dict(amount="0.00", charges=0, essential=need)
    extra = {}
    if by_account:
        # Include accounts with zero imported spending for this month. Reconcile
        # the partition with the independent totals above before using it.
        accounts = {name: {key: "0.00" for key in sorted(categories)}
                    for (name,) in con.execute("SELECT DISTINCT account FROM entries WHERE currency=? ORDER BY account",
                                               (currency,))}
        for name, key, cents in con.execute("""SELECT account,category,-sum(cents) FROM entries
                WHERE currency=? AND day BETWEEN ? AND ? AND cents<0 AND category!='transfer'
                GROUP BY account,category""", (currency, first.isoformat(), end.isoformat())):
            accounts.setdefault(name, {})[key] = lorry.fmt(cents)
        extra["accounts"] = accounts
    largest = con.execute("""SELECT id,category,-cents FROM entries WHERE currency=? AND day BETWEEN ? AND ?
        AND cents<0 AND category!='transfer' ORDER BY cents,id LIMIT 1""",
        (currency, first.isoformat(), end.isoformat())).fetchone()
    return dict(source="monthly spending", month=month, currency=currency,
                scope="Imported debits excluding transfers. Essentials use category preferences. Coverage may be partial.",
                total=lorry.fmt(total), essentials=lorry.fmt(essential), categories=breakdown,
                largest=dict(id=largest[0], category=largest[1], amount=lorry.fmt(largest[2])) if largest else None, **extra)


def payment_matches(con, amount, currency=None, tolerance_percent=10, day=None):
    """Compare a stated amount with debits across all accounts, independent of any plan."""
    available = planning.currencies(con)
    currency = currency or (available[0] if len(available) == 1 else None)
    if currency not in available:
        return {"needs": "currency or statement import", "available_currencies": available}
    cents = to_cents(amount)
    if day:
        return {"payment_check": dated_payment(con, currency, date.fromisoformat(day), cents)}
    today = date.today()
    start = today.replace(day=1)
    months = [start.isoformat()[:7]]
    for _ in range(6):
        start = (start - timedelta(days=1)).replace(day=1)
        months.append(start.isoformat()[:7])
    margin = cents * tolerance_percent // 100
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
    if "payment_check" in data:
        return payment_summary(data["payment_check"])
    if "needs" in data:
        return "Please specify the currency or import a statement."
    months = [key for key, group in data["months"].items() if group["count"]]
    return (f"Debits within {data['tolerance_percent']}% of {data['amount']} {data['currency']} "
            f"including transfers in {len(months)} of {len(data['months'])} months. "
            "The amount alone cannot confirm the purpose.")


def finance(turn, con, *, proposals=True):
    prior_month_end = date.today().replace(day=1) - timedelta(days=1)
    turn.register("aggregate",
                  "Spending by month, week or year across all accounts, each currency separately. "
                  "Choose group_by and category (all = all spending excluding transfers). "
                  "Default sum per period, change for trends, peak for highest periods. Optional inclusive ISO "
                  "start/end, currency, exact account and merchant substring. Accounts are pooled by default. "
                  "Set by_account=true to split each period by account. "
                  f"For previous calendar months use end={prior_month_end} and omit start unless specified.",
                  lambda **args: aggregate(con, **args),
                  group_by=dict(type="string", enum=list(PERIODS), required=True),
                  category=dict(type="string", enum=sorted(lorry.CATEGORIES | {"all"}), required=True),
                  operation=dict(type="string", enum=["sum", "change", "peak"]),
                  currency=CURRENCY, start=DAY, end=DAY, account=TEXT, merchant=TEXT, page=PAGE,
                  by_account=dict(type="boolean"))
    turn.short_reports["aggregate"] = series_summary
    turn.register("spending_overview",
                  "Monthly category totals and essentials. Defaults to this month. Optional YYYY-MM. "
                  "Set by_account=true for a breakdown by account. Category includes zero activity.",
                  lambda category=None, categories=(), **args: spending_overview(
                      con, categories=categories or ([category] if category else ()), **args),
                  currency=CURRENCY, month=MONTH, category=CATEGORY, by_account=dict(type="boolean"))
    turn.register("payment_matches",
                  "Check a past payment across categories and transfers. Give amount in currency units. "
                  "For a specific date supply day (YYYY-MM-DD) to compare exact debits within 3 days. "
                  "Without day check recurring payments ±10% over seven months.",
                  lambda **args: payment_matches(con, **args), currency=CURRENCY, day=DAY,
                  amount=dict(AMOUNT, required=True),
                  tolerance_percent={"type": "integer", "minimum": 0, "maximum": 20})
    turn.short_reports.update(spending_overview=overview_summary, payment_matches=matches_summary,
                              transactions=transaction_summary)

    def search(amount=None, **args):
        cents = to_cents(amount) if amount is not None else None
        return transactions(con, amount_cents=cents, **args)

    turn.register("transactions",
                  "Search all accounts. Inclusive ISO dates, amount in currency units or merchant substring. "
                  "Default spending excludes transfers. debits includes transfers. all includes credits. "
                  "Use signed_total across pages. Do not infer missing payments from missing imports.",
                  search, start=DAY, end=DAY, merchant=TEXT,
                  currency=CURRENCY, category=CATEGORY, page=PAGE, amount=AMOUNT,
                  include={"type": "string", "enum": ["spending", "debits", "all"]})

    if proposals and not turn.context.get("consultation"):
        plan_tool(turn, con)


def plan_tool(turn, con):
    def propose(category, amount, currency="", period=""):
        cents = to_cents(amount)
        original = turn.context.get("open_task", {}).get("request", "")
        if not (planning.amount_stated(turn.question, cents) or planning.amount_stated(original, cents)):
            return "No change made. What exact amount should I budget?"
        return planning.draft(con, category, cents, currency, period)

    turn.register("propose_target",
                  "Draft a spending target for owner confirmation. Never records payments. "
                  "Use the stated amount in currency units. "
                  "Preserve period as month name, YYYY-MM, this month, next month or monthly. "
                  "Omit unknown fields. A single known currency is automatic.",
                  propose, category=dict(CATEGORY, required=True, enum=sorted(lorry.CATEGORIES | {"total"})),
                  amount=dict(AMOUNT, required=True), currency=CURRENCY,
                  period={"type": "string", "maxLength": 20})
    turn.stops.add("propose_target")


def reminder_tool(turn):
    """Build a preview only. The owner must submit the literal /task command."""
    def preview(day, clock, title):
        if title.casefold() not in turn.question.casefold() or "/" in title:
            return "No task created. What exact reminder text should I use?"
        when = day + " " + clock
        try:
            due = secretary.stamp(when)
            if due <= datetime.now(secretary.zone()).timestamp() or secretary.local(due) != when:
                raise ValueError
        except (ValueError, OverflowError):
            return "No task created. Which future local date and time should I use?"
        return f"Reminder draft. To create it, send\n/task {when} {title}"

    turn.register("propose_task", "Draft a local reminder for confirmation. Copy its title from the request.",
                  preview, day=dict(DAY, required=True),
                  clock=dict(type="string", pattern=r"(?:[01]\d|2[0-3]):[0-5]\d", required=True),
                  title=dict(type="string", maxLength=140, required=True))
    turn.stops.add("propose_task")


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


def queue_window(page):
    """Keep quick snapshots small. Spend subsequent read slots on larger pages."""
    if page == 1:
        return 1, SIZE
    size = 2 * SIZE
    return SIZE + 1 + (page - 2) * size, size


def queue_page(report, page, boundaries=None):
    rows = []
    for line in report.splitlines():
        if re.match(r"^[0-9]", line) and "|" in line:
            rows.append(line.split("|"))
    _, size = queue_window(page)
    if boundaries is not None:
        # Keep the extra row's ID local. A queue that shifted at this boundary
        # cannot establish complete coverage, even if every command succeeded.
        if page in boundaries and (not rows or rows[0][0] != boundaries[page]):
            return {"status": "partial", "reason": "Slurm queue changed between reads."}
        if len(rows) > size:
            boundaries[page + 1] = rows[size][0]
    if not rows:
        return report
    result = page_of(rows, page, "Slurm", size=size, columns=report.splitlines()[0], snapshot="live at each query")
    if report.endswith("[truncated]"):
        result["truncated"] = True
    return result


def queue_summary(value):
    """Report counts for visible Slurm rows only. Arrays may occupy one row."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict) or value.get("source") != "Slurm":
        return ""
    rows = value["rows"]
    states = Counter(row[1].strip().partition(" ")[0].lower() for row in rows)
    counts = " · ".join(f"{count} {state}" for state, count in states.items())
    lines = [f"Slurm page {value['page']} · {counts}"]
    if value.get("next_page"):
        lines.append("More rows available. Counts cover this page only.")
    lines.extend(" · ".join(field.strip() for field in row if field.strip()) for row in rows)
    return "\n".join(lines)
