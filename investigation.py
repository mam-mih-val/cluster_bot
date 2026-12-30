"""Read-only Lorry investigations using imported debits and saved plans."""
from datetime import date, timedelta
import re

import lorry
import planning
import reasoning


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
    for row in rows:
        if row["category"] == category:
            continue
        same = lorry.merchant(row["description"]) in names
        near = any(abs(row["cost"] - amount) * 10 <= amount for amount in amounts)
        if same or near:
            matches.append((not same, f"#{row['id']} · {row['day']} · {lorry.fmt(row['cost'])} · "
                            f"{row['category']} · {lorry.label(row['description'])} · "
                            + ("similar label" if same else "amount only")))
    lines.append(f"{len(matches)} candidates in other categories. Transfers are excluded from spending. "
                 "Verify labels and amounts before correcting anything.")
    lines.extend(line for _, line in sorted(matches, key=lambda item: item[0])[:10])
    return "\n".join(lines)


def run(con, question, ask):
    currencies = planning.currencies(con)
    if not currencies:
        return "No statements loaded. Send /lorry to import one."
    selected = [c for c in currencies if re.search(r"\b" + re.escape(c) + r"\b", question, re.I)] or currencies
    if len(selected) != 1:
        return "Specify one currency for the investigation. " + ", ".join(currencies)
    cur = selected[0]
    now = date.today().isoformat()[:7]
    named = categories(question)
    tools = {
        "forecast": ("Income, expenses and estimated reserves", lambda: lorry.monthly(con, cur, now)),
        "plan": ("Saved limits and actual spending", lambda: planning.overview(con, cur, now)),
        "recurring": ("Unclear recurring merchants", lambda: lorry.review(con, cur) or "No unclear recurring charges."),
    }
    for key in named or sorted(lorry.CATEGORIES):
        tools["monthly_" + key] = ("Monthly totals and recent charges including zero months",
                                   lambda k=key: lorry.category_report(con, k, None, cur, now))
        tools["trace_" + key] = ("Compare merchant labels and amounts across categories and transfers",
                                 lambda k=key: trace(con, cur, k, now))
    first = ["monthly_" + named[0]] if named else []
    fallback = ["trace_" + named[0]] if named else ["forecast", "recurring"]
    summary, evidence = reasoning.investigate(
        question, tools, ask, initial=first, fallback=fallback,
        instructions="Check trace for missing or low costs. Cite charge IDs. Similar amounts are only candidates. "
                     "Missing imports are possible. Never claim a change or recommend commands.")
    lines = [("Lorry’s interpretation · " + summary) if summary else "Local analysis incomplete. Showing ledger checks.",
             "Read-only · imported data only. Similar amounts do not prove a match."]
    for key, report in evidence.items():
        size = 3000 // len(evidence)
        lines.append(key.replace("_", " ") + "\n" + (report if len(report) < size else report[:size-1] + "…"))
    return "\n\n".join(lines)
