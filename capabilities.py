"""Typed, read-only views of the real data sources. All dates use the owner's local day."""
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


def finance(turn, con, *, proposals=True):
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
