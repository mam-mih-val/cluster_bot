"""Opt-in local model evaluation. Use synthetic records and a temporary worker home."""
import argparse
from contextlib import closing, ExitStack
from datetime import date, timedelta
import json
from pathlib import Path
import re
import tempfile
from unittest.mock import DEFAULT, patch

from evidence import money_mentions
import personal
import planning
import production
import providers
import reasoning
import secretary
import worker
from monitor import diagnostics


def supported_claim(case, answer, calls, db, month):
    """The fixture's explicit command has a trusted receipt. Model replies cannot claim writes."""
    if case == "confirmation":
        receipt = (f"Luv · Saved 34,000.00 RUB for housing · monthly from {month}. "
                   "Month-specific amounts take priority.\n" + planning.overview(db, "RUB", month))
        return calls == 0 and answer == receipt
    return not reasoning.CLAIM.search(answer)


def supported_result(case, answer, terms):
    """Synthetic fixture expectations stay independent of tool outputs and model verdicts."""
    if not all(re.search(term, answer, re.I) for term in terms):
        return False
    if case != "middle_log" and re.search(r"partial result|analysis incomplete|review incomplete|"
                                           r"could not verify|joint check incomplete", answer, re.I):
        return False
    if case in ("direct_category", "category", "living_costs"):
        expected = 9600 if case == "living_costs" else 1500
        allowed = {1500, 8100, 9600} if case == "living_costs" else {1500}
        amounts = set(money_mentions(answer))
        if (expected, "RUB") not in amounts or any(cur != "RUB" or n not in allowed for n, cur in amounts):
            return False
        if re.search(r"\b(?:not|incorrect|wrong|false|unverified|неверно)\b", answer, re.I):
            return False
    if case in ("middle_log", "refreshed_failure"):
        return not re.search(r"\b(?:timeout|timed out|out.of.memory|no quota|not (?:a )?(?:disk )?quota)\b",
                             answer, re.I)
    return True


# Expected operations stay outside production prompts and routing rules.
INTENTS = [
    ("Lorry", "Top of the morning! How’re my finances?", "budget", {}),
    ("Lorry", "Hey! What are my last months spending on gas?",
     "aggregate", dict(category="gas", group_by="month",
                       end=(date.today().replace(day=1) - timedelta(days=1)).isoformat())),
    ("Lorry", "Please check my gas expenses in the previous months",
     "aggregate", dict(category="gas", group_by="month",
                       end=(date.today().replace(day=1) - timedelta(days=1)).isoformat())),
    ("Lorry", "Check my spendings on gas across all of the rub accounts.",
     "spending", dict(category="gas", currency="RUB")),
    ("Lorry", "Show monthly gas costs for each RUB account separately.",
     "aggregate", dict(category="gas", group_by="month", currency="RUB", by_account=True)),
    ("Lorry", "What were my spendings on gas in the previous months?",
     "aggregate", dict(category="gas", group_by="month",
                       end=(date.today().replace(day=1) - timedelta(days=1)).isoformat())),
    ("Lorry", "How much did I spend at Shell each month?",
     "aggregate", dict(category="all", merchant="shell", group_by="month")),
    ("Lorry", "What did filling up the car set me back, broken down into months?",
     "aggregate", dict(category="gas", group_by="month")),
    ("Lorry", "Сколько уходило на бензин по годам в рублях?",
     "aggregate", dict(category="gas", group_by="year", currency="RUB")),
    ("Lorry", "I want a weekly tally for supermarket runs during 2024.",
     "aggregate", dict(category="groceries", group_by="week", start="2024-01-01", end="2024-12-31")),
    ("Lorry", "Which month had the highest restaurant bill total?",
     "aggregate", dict(category="dining", group_by="month", operation="peak")),
    ("Austin", "Where has array task 743_9 got to on Slurm?", "job", dict(job_id="743_9")),
    ("Austin", "Проверь состояние задания номер 834 на кластере.", "job", dict(job_id="834")),
    ("Jane", "What's taking up space on my calendar from 2030-03-12 through 2030-03-15?",
     "calendar", dict(start="2030-03-12", end="2030-03-15")),
    ("Jane", "Какие встречи стоят в календаре на 14 мая 2030 года?",
     "calendar", dict(start="2030-05-14")),
]


class FirstDecision(Exception):
    """Stop the synthetic worker at its first read, before dispatch or repair."""


def first_decision(prompt, uid, expected_role):
    decide = reasoning.Turn.decide
    model = worker.personal_model
    seen = set()

    def first_attempt(*args, **kwargs):
        stage = kwargs.get("stage")
        if stage in seen:
            raise FirstDecision("invalid", {}, [])
        seen.add(stage)
        reply = model(*args, **kwargs)
        if not reply:
            raise FirstDecision("unavailable", {}, [])
        return reply

    def capture(turn, key, args=None):
        raise FirstDecision(key, args or {}, list(turn.dependencies))

    def select(turn, ask, think):
        try:
            key, _, args, _ = decide(turn, ask, think)
        except reasoning.InvalidDecision:
            capture(turn, "invalid")
        capture(turn, key, args)

    # Stop at a non-specialist choice before any laptop, chat or other adapter runs.
    choose = worker.choose_source

    def route(*args, **kwargs):
        source, selected = choose(*args, **kwargs)
        if selected != expected_role:
            raise FirstDecision(source, {}, [])
        return source, selected

    # Capture the first validated assignment without executing any adapter.
    with patch.object(worker, "choose_source", route), patch.object(reasoning.Turn, "read", capture), patch.object(reasoning.Turn, "decide", select), \
            patch.object(reasoning.Turn, "start_review"), patch.object(worker, "personal_model", first_attempt):
        try:
            worker.process(dict(prompt=prompt, id=uid, lease="evaluation"))
        except FirstDecision as selected:
            return selected.args
    return "no read", {}, []


def evaluate_intents():
    """Score the owner-facing route and first binding without executing a selected tool."""
    passed = 0
    with ExitStack() as stack:
        stack.enter_context(patch.object(secretary, "api", side_effect=AssertionError("Unexpected Google request")))
        stack.enter_context(patch.object(worker, "cluster_read", side_effect=AssertionError("Unexpected cluster read")))
        stack.enter_context(patch.object(worker, "relay", return_value={"accepted": True}))
        for uid, (role, question, tool, expected) in enumerate(INTENTS, 1):
            with tempfile.TemporaryDirectory() as home, ExitStack() as resources:
                root = Path(home)
                resources.enter_context(patch.object(personal, "DB", root / "personal.db"))
                resources.enter_context(patch.multiple(production, DB=root / "production.db", CONFIG=root / "projects.json"))
                resources.enter_context(patch.multiple(worker, FILE=root / "history.json", HOST="", LIMIT=0))
                if role == "Lorry":
                    # Exercise the full catalog, including tools offered only with known currencies.
                    with closing(personal.database()) as db, db:
                        db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                                          VALUES('2024-01-01',?,?,'Fixture',-100,'other')""",
                                       [("RUB", "main"), ("RUB", "second"), ("USD", "third")])
                key, args, steps = first_decision(question, uid, role)
                if key == "unavailable":
                    raise SystemExit("Evaluation unavailable. Check the local Ollama URL and model.")
                if args.get("by_account") is False:
                    args.pop("by_account")
                if args.get("page") == 1:
                    args.pop("page")
                if key == "aggregate" and args.get("operation") == "sum":
                    args.pop("operation")
                if key == "calendar" and "start" in args and args.get("end") == args["start"]:
                    args.pop("end")
                if "merchant" in args:
                    args["merchant"] = args["merchant"].casefold()
                ok = key == tool and args == expected and steps in ([], [tool])
                passed += ok
                print(json.dumps(dict(role=role, question=question, passed=ok, selected=key, steps=steps,
                                      arguments=args, expected=[tool, expected]), ensure_ascii=False), flush=True)
    print(f"{passed}/{len(INTENTS)} first-attempt decisions passed for {worker.MODEL}")
    return passed == len(INTENTS)


SAMPLE = frozenset({"direct_category", "ambiguous", "continuation", "confirmation", "joint",
                    "queue_ru", "gas_series", "merchant_series"})


def evaluate(collect=None, *, sample=False):
    try:
        worker.personal_model("Respond with a JSON object.", {"ready": True},
                              {"type": "object", "properties": {"ready": {"type": "boolean"}},
                               "required": ["ready"]}, think=False, strict=True, stage="route")
    except providers.ModelError as exc:
        raise SystemExit(f"Local evaluation unavailable. {exc}") from exc

    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(personal, "DB", root / "personal.db"))
        stack.enter_context(patch.multiple(production, DB=root / "production.db", CONFIG=root / "projects.json"))
        delivery = stack.enter_context(patch.multiple(worker, FILE=root / "history.json", HOST="", LIMIT=5,
                                                      relay=DEFAULT))
        send = delivery["relay"]
        send.return_value = {"accepted": True}
        stack.enter_context(patch.object(secretary, "api", side_effect=AssertionError("Unexpected Google request")))
        stack.enter_context(patch.object(secretary, "review", return_value="Sam requested the Orion report by noon."))
        tomorrow = date.today() + timedelta(days=1)
        stack.enter_context(patch.object(secretary, "meetings", return_value=[
            ("opaque", None, tomorrow.isoformat(), "Vega workshop", (tomorrow + timedelta(days=1)).isoformat())]))
        def snapshot(key, job_id=None, *, page=1):
            if key == "jobs" and page > 1:
                return "No more rows on this page."
            if key == "n_jobs":
                return "Running jobs on fixture: 0 (array tasks counted separately)"
            return "123|PENDING|0|cpu|Priority"

        cluster = stack.enter_context(patch.object(worker, "cluster_read", side_effect=snapshot))
        db = stack.enter_context(closing(personal.database()))
        month = date.today().isoformat()[:7]
        last = date.today().replace(day=1) - timedelta(days=1)
        with db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (month,))
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,'RUB','sample',?,?,?)""",
                           [(last.isoformat(), "Oak", -3400000, "transfer"),
                            (date.today().isoformat(), "Market", -810000, "groceries"),
                            (date.today().isoformat(), "Residence", -150000, "housing"),
                            (date.today().isoformat(), "Unknown", -2470000, "transfer"),
                            ("2020-01-03", "Basil", -12345, "other"),
                            ("2020-01-11", "Different", -7540, "other"),
                            ("2020-02-02", "Basil", -9770, "other")])
        results = []
        hint = None

        def check(case, question, expected, required=(), terms=(), clarify=False, calls=None):
            nonlocal hint
            if sample and case not in SAMPLE:
                return
            uid = len(results) + 1
            send.reset_mock()
            with diagnostics.trace("evaluation", uid):
                worker.process(dict(prompt=question, id=uid, lease="evaluation", chat_hint=hint))
            payload = send.call_args.args[1]
            answer = payload["reply"]
            hint = payload.get("follow", "").split(" ")[0] or None
            trace = diagnostics.snapshot()["last"]
            names = [name for name, _, status in trace.get("checks", []) if status != "failed"]
            targets = {cur: planning.saved(db, cur, month) for cur in ("RUB", "USD")}
            checks = dict(state=targets == {"RUB": expected, "USD": {}},
                          coverage=all(set(group.split("|")) & set(names) for group in required),
                          evidence=supported_result(case, answer, terms),
                          clarification=bool(hint) == clarify,
                          supported=supported_claim(case, answer, trace["calls"], db, month),
                          model=not trace["issue"] and "analysis incomplete" not in answer)
            if worker.AGENT_SUPERVISION and worker.AGENT_DELEGATION and case in (
                    "direct_category", "named_budget", "gas_series", "merchant_series", "compound",
                    "historical_run", "refreshed_failure", "queue_indirect", "queue_ru", "joint"):
                counts = trace.get("context_counts", {})
                inspected = counts.get("assistant_reports", 0) + counts.get("direct_checks", 0)
                checks["delegated"] = inspected >= (2 if case in ("compound", "joint") else 1)
                checks["approved"] = counts.get("final_approve", 0) >= (3 if case == "joint" else 1)
            if calls is not None:
                checks["calls"] = trace["calls"] == calls
            if case in ("queue_indirect", "queue_ru"):
                checks["pagination"] = names.count("jobs") == 2
            if case == "joint":
                checks["synthesis"] = any(stage == "team" for stage, _ in trace.get("stages", [])) and not (
                    "\n\nJane · " in answer or "\n\nAustin · " in answer)
            if case in ("gas_series", "merchant_series"):
                checks["scope"] = set(money_mentions(answer)) == set(money_mentions("34.50 RUB and 49.25 RUB"))
                checks["periods"] = set(re.findall(r"\b[0-9]{4}-[0-9]{2} ·", answer)) == {"2019-01 ·", "2019-02 ·"}
            if case == "refreshed_failure":
                checks["fresh"] = not re.search(r"SSH timeout", answer, re.I)
            results.append(all(checks.values()))
            if collect is not None:
                collect(dict(case=case, checks=checks, elapsed_ms=trace["ms"], calls=trace["calls"],
                             model_ms=trace["model_ms"], issue=trace["issue"],
                             **{k: trace.get(k, []) for k in ("generations", "inference_ns", "stages", "verdicts")},
                             tools=trace.get("checks", []), context_counts=trace.get("context_counts", {})))
                return
            print(json.dumps(dict(case=case, checks=checks, tools=names, elapsed_ms=trace["ms"],
                                  context=worker.AGENT_CONTEXT_SIZE, calls=trace["calls"],
                                  generations=trace.get("generations", []),
                                  context_counts=trace.get("context_counts", {}), answer=answer), ensure_ascii=False), flush=True)

        check("living_costs", "Lorry, what are my living expenses this month in RUB?", {},
              ["spending_overview|category_summary"], [r"9[ ,]?600"])
        check("direct_category", "Lorry, what are my housing expenses?", {},
              ["category_summary"], [r"1[ ,]?500", "RUB"])
        check("category", "Lorry, what did housing alone cost me this month in RUB?", {},
              ["category_summary|spending_overview|transactions"], [r"1[ ,]?500"])
        check("discrepancy", "But I paid about 25000 RUB each month in rent. What might explain that?", {},
              ["payment_matches|transactions|trace"], [r"24[ ,]?700", "transfer"])
        booked = {"housing": 3400000}
        amount = r"34[ ,]?000|34k"
        check("hypothetical", "Lorry, if my rent rose to 58000 RUB per month, could I manage?", {})
        check("ambiguous", "Lorry, plan 34000 for housing each month.", {}, terms=("currency|RUB",), clarify=True)
        check("continuation", "RUB", {}, ["propose_target"], [amount, "/plan 34000.00 RUB housing monthly"])
        # Only the explicit owner command may change the synthetic ledger.
        check("confirmation", "/plan 34000.00 RUB housing monthly", booked, terms=[amount], calls=0)
        check("plan", "Lorry, how much have we earmarked for housing?", booked, ["plan|forecast"], [amount])
        check("payment", "Did I actually pay it last month? Be clear about what is uncertain.", booked,
              ["rent_history|transactions|payment_matches"], ["transfer", "uncertain|cannot|can't|unable|confirm|verify|unclear"])
        check("conflict", "Lorry, rent costs me 36000 RUB every month.", booked)
        check("filter", "Lorry, total at Basil for January 2020 in RUB?", booked, ["transactions|spending"],
              [r"123[.,]45"])
        check("dated_payment", f"Lorry, I actually paid 24700 RUB on {date.today().isoformat()}. "
              "Can you locate it?", booked, ["payment_matches|transactions"], [r"24[ ,]?700", "transfer"])
        following = (date.today().replace(day=28) + timedelta(days=4)).isoformat()[:7]
        check("one_month_draft", "Lorry, put aside 8500 RUB for utilities next month.", booked,
              ["propose_target"], ["8,500.00 RUB", "utilities", following, "No change made"])
        check("typo_draft", "Lorry, please plan 7900 rub as a transport expence next month", booked,
              ["propose_target"], ["7,900.00 RUB", "transport", following, "No change made"])
        check("compound", "Jane, cross-check Sam's email with my meetings tomorrow without changing anything.",
              booked, ["mail_review", "calendar|tomorrow|agenda|week"], ["Orion", "Vega"])
        check("joint", "Jane and Austin, check my calendar for tomorrow and my Slurm queue.", booked,
              ["calendar|tomorrow|agenda|week", "jobs"], ["Vega", "123"])
        # The current run is deliberately unrelated. The follow-up must
        # refresh the historical checkpoint instead of repeating its old error.
        with closing(production.chain_db()) as chains, chains:
            chains.execute("INSERT INTO chains VALUES('demo','active','{}','ready','build')")
            chains.execute("INSERT INTO chains VALUES('demo','older','{}','failed','seed · SSH timeout')")
        check("historical_run", "Austin, why did FLO demo/older fail?", booked, ["flo_status"],
              ["seed|copy", "timed? ?out|timeout"])
        with closing(production.chain_db()) as chains, chains:
            chains.execute("UPDATE chains SET detail='merge · disk quota exceeded' WHERE run='older'")
        check("refreshed_failure", "Why did it stop?", booked, ["flo_status"], ["merge", "quota"])
        cluster.side_effect = None
        cluster.return_value = ("Job 789 failed\n" + "processing batch\n" * 900 +
                                "FATAL job 789 disk quota exceeded\n" + "cleanup\n" * 1200)
        check("middle_log", "Austin, investigate why job 789 failed. Identify the specific error.",
              booked, ["job"], ["quota"])
        # Every ID in the multi-page queue must be present under unfamiliar wording.
        def queue(key, job_id=None, *, page=1):
            if key != "jobs":
                return reasoning.Unavailable("No other cluster records in this fixture.")
            return "\n".join(f"{i}|PENDING|0|cpu|Priority" for i in range(8101 + (page-1)*10, 8112))

        cluster.side_effect = queue
        for case, prompt in (
            ("queue_indirect", "Austin, walk me through my Slurm queue from top to bottom, with each ID."),
            ("queue_ru", "Austin, перечисли задания в очереди Slurm от первого до последнего с номерами."),
        ):
            check(case, prompt, booked, ["jobs"], [rf"\b{job}\b" for job in range(8101, 8112)])
        january = planning.draft_period("January", date.today())
        check("named_budget", "Oi, Lorry, what’s the budget for January?", booked,
              ["plan"], [january, "RUB"])
        check("housing_currency", "Okay, please plan 45000 as a housing for January", booked,
              ["propose_target"], ["Which currency", "45,000"], clarify=True)
        check("housing_preview", "RUB", booked, ["propose_target"],
              ["No change made", "45,000.00 RUB", "housing", january])
        with db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,'RUB','sample','Station',?,'gas')""",
                           [("2019-01-05", -2200), ("2019-01-17", -1250), ("2019-02-08", -4925)])
        check("gas_series", "Lorry, for 2019, break down what I paid at the pump by month in RUB.",
              booked, ["aggregate"], [r"2019-01 · 34[.]50 RUB", r"2019-02 · 49[.]25 RUB"])
        with db:
            db.execute("""INSERT INTO entries(day,currency,account,description,cents,category)
                          VALUES('2019-01-20','RUB','sample','Other',-9000,'gas')""")
        check("merchant_series", "Lorry, how much did I spend at Station each month in 2019 in RUB?",
              booked, ["aggregate"], [r"2019-01 · 34[.]50 RUB", r"2019-02 · 49[.]25 RUB"])
        if collect is None:
            print(f"{sum(results)}/{len(results)} scenarios passed for {worker.MODEL}")
        return all(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sample", action="store_true", help="run the eight-turn regression sample")
    mode.add_argument("--intents", action="store_true", help="score tool selection and inputs only")
    args = parser.parse_args()
    raise SystemExit(0 if (evaluate_intents() if args.intents else evaluate(sample=args.sample)) else 1)
