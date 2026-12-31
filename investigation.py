"""Read-only Lorry investigations using imported debits and saved plans."""
from datetime import date, timedelta
import re

import capabilities
import lorry
import planning


def categories(text):
    return list(dict.fromkeys(re.findall(r"\b(?:public transport|" + "|".join(sorted(lorry.CATEGORIES))
                                        + r")\b", re.sub(r"\brent\b", "housing", text.lower()))))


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


def add_tools(turn, con):
    """Expose the same evidence for ordinary queries and deeper investigations."""
    question = turn.question
    currencies = planning.currencies(con)
    selected = [c for c in currencies if re.search(r"\b" + re.escape(c) + r"\b", question, re.I)] or currencies
    if len(selected) != 1:
        return
    cur = selected[0]
    now = date.today().isoformat()[:7]
    named = categories(question)
    turn.tools.update({
        "forecast": ("Income, expenses and estimated reserves", lambda: lorry.monthly(con, cur, now)),
        "plan": ("Saved limits and actual spending", lambda: planning.overview(con, cur, now)),
        "recurring": ("Unclear recurring merchants", lambda: lorry.review(con, cur) or "No unclear recurring charges."),
    })
    category = {"type": "string", "enum": sorted(lorry.CATEGORIES), "required": True}
    def breakdown(category):
        # Keep the requested subset distinct from the cost of living as a whole.
        return {"category_detail": lorry.category_report(con, category, None, cur, now),
                "whole_month": capabilities.spending_overview(con, cur, now)}

    def brief_category(value):
        heading = value["category_detail"].splitlines()[0]
        return heading + "\n" + capabilities.overview_summary(value["whole_month"])

    turn.register("category_summary", "One category's history and recent charges alongside monthly spending",
                  breakdown, category=category)
    turn.short_reports["category_summary"] = brief_category
    turn.register("trace", "Compare labels and amounts across categories including transfers",
                  lambda category: trace(con, cur, category, now), category=category)
    for key in named if len(named) == 1 and requested(question) else []:
        turn.tools["monthly_" + key] = ("Monthly totals and recent charges",
                                        lambda k=key: lorry.category_report(con, k, None, cur, now))
        turn.tools["trace_" + key] = ("Compare labels and amounts across categories and transfers",
                                      lambda k=key: trace(con, cur, k, now))
    if requested(question):
        turn.instructions += (" Check trace for missing or low costs. Cite IDs. Similar amounts are "
                              "only candidates. Missing imports are possible.")
        if len(named) == 1:
            turn.initial.extend(["monthly_" + named[0], "trace_" + named[0]])
        else:
            turn.fallback.extend(["forecast", "recurring"])
