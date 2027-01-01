"""Read-only Lorry investigations using imported debits and saved plans."""
from datetime import date, timedelta

import capabilities
import lorry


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


def add_tools(turn, con):
    """Expose ledger reads with model-bound months and currencies."""
    selected = turn.context["available_currencies"]
    if not selected:
        return
    cur = selected[0] if len(selected) == 1 else None
    anchor = date.today().isoformat()[:7]
    fields = dict(category=dict(type="string", enum=sorted(lorry.CATEGORIES), required=True),
                  month=capabilities.MONTH)
    if not cur:
        fields["currency"] = dict(type="string", enum=selected, required=True)
    for name, callback in (("forecast", lambda currency=cur: lorry.monthly(con, currency, anchor)),
                           ("recurring", lambda currency=cur: lorry.review(con, currency) or "No unclear recurring charges.")):
        turn.register(name, turn.tools[name][0], callback, **({"currency": fields["currency"]} if not cur else {}))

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
