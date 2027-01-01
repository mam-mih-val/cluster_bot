"""Compare local specialist configurations. Offline mode measures only the worker."""
import argparse
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from datetime import datetime, timezone
from itertools import product
import json
import math
import os
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
from unittest.mock import patch
import urllib.request

import budgets
import eval_ollama
import reasoning
import worker


def latency(times):
    ordered = sorted(times)
    return dict(samples=len(times), median_ms=round(median(times), 3),
                p95_ms=round(ordered[math.ceil(.95 * len(times)) - 1], 3))


def summarize(rows):
    stages = defaultdict(list)
    tools = defaultdict(list)
    issues, counts = Counter(), Counter()
    tokens = []
    timings = []
    for row in rows:
        for stage, ms in row.get("stages", []):
            stages[stage].append(ms)
        for name, ms, _ in row.get("tools", []):
            tools[name].append(ms)
        if row.get("issue"):
            issues[row["issue"]] += 1
        counts.update(row.get("context_counts", {}))
        timings.extend(row.get("inference_ns", []))
        tokens.extend(row.get("generations", []))

    def rate(count, ns):
        duration = sum(t[ns] for t in timings)
        if duration:
            return round(sum(t[count] for t in timings if t[ns]) * 1e9 / duration, 2)

    passed = sum(all(row["checks"].values()) for row in rows)
    result = dict(latency([r["elapsed_ms"] for r in rows]), passed=passed,
                  pass_percent=round(100 * passed / len(rows), 2),
                  failed_cases=sorted({r["case"] for r in rows if not all(r["checks"].values())}),
                  calls=sum(r.get("calls", 0) for r in rows), issues=dict(issues),
                  context_counts=dict(counts), stages={k: latency(v) for k, v in stages.items()},
                  tools={k: latency(v) for k, v in tools.items()})
    if tokens:
        result.update(prompt_tokens=sum(t[1] for t in tokens), generated_tokens=sum(t[2] for t in tokens),
                      peak_request_tokens=max(t[1] + t[2] for t in tokens))
    if timings:
        result.update(prompt_tokens_s=rate(1, 4), generated_tokens_s=rate(2, 5),
                      **{name: round(sum(t[i] for t in timings) / 1e6, 2)
                         for i, name in enumerate(("load_ms", "prompt_ms", "generation_ms"), 3)})
    return result


def offline(window):
    """Synthetic fixtures exercise the production packing code, with no inference."""
    def page(n):
        return dict(rows=[dict(id=i, note="x"*200 if i != 73 else "FATAL quota Kalinka")
                          for i in range(n)])
    log = "Start\n" + "running\n"*1600 + "Ошибка Kalinka 789\n" + "waiting\n"*1600 + "End"
    cases = {"small": {"0": page(10)}, "review": {"0": page(120)},
             "pages": {str(i): page(10) for i in range(12)}, "large": {"0": page(240)},
             "unicode_log": {"log": log}}
    target = worker.agent_budget(window).limit("answer")
    for case, observations in cases.items():
        data = dict(question="Find Kalinka", context={}, observations=observations)
        start = perf_counter()
        packed, limit = reasoning.pack_request("s"*1000, data, window, target, budgets.reserve(target),
                                               protected=False)
        ms = (perf_counter() - start) * 1000
        kept = packed["observations"] if packed else {}
        checks = dict(fits=bool(packed) and reasoning.fits("s"*1000, packed, window-limit),
                      sources=kept.keys() == observations.keys())
        omitted = 0
        if case == "unicode_log":
            checks["signal"] = "Ошибка Kalinka 789" in kept.get("log", "")
        else:
            omitted = sum(v.get("omitted_rows", 0) for v in kept.values())
            checks["counts"] = all(len(v["rows"]) + v.get("omitted_rows", 0) ==
                                   len(observations[k]["rows"]) for k, v in kept.items())
            if case in ("review", "large"):
                checks["signal"] = any(r["id"] == 73 for r in kept.get("0", {}).get("rows", []))
        yield dict(case=case, checks=checks, elapsed_ms=round(ms, 4), output_limit=limit,
                   context_counts=dict(omitted_rows=omitted, reduced_output_budgets=int(limit < target)))


def loaded_model():
    # Called only after the worker's local-only preflight. No proxy or redirects.
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), worker.NoRedirect())
    try:
        with client.open(worker.URL + "/api/ps", timeout=5) as response:
            for model in json.load(response)["models"]:
                if worker.MODEL in (model.get("name"), model.get("model")):
                    return dict(digest=model.get("digest"), loaded_context=model.get("context_length"),
                                quantization=model.get("details", {}).get("quantization_level"),
                                vram_bytes=model.get("size_vram"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return {}


def run(config, repeats):
    rows = []
    with patch.multiple(worker, MODEL=config["model"], AGENT_CONTEXT_SIZE=config["context"],
                        PERSONAL_THINKING=config["personal_thinking"], AUSTIN_THINKING=config["austin_thinking"]):
        for trial in range(1, repeats + 1):
            batch = []
            if config["mode"] == "offline":
                batch.extend(offline(config["context"]))
            else:
                with redirect_stdout(sys.stderr):
                    eval_ollama.evaluate(batch.append)
            rows.extend(dict(r, trial=trial) for r in batch)
        metadata = loaded_model() if config["mode"] == "live" else {}
    cases = sorted({r["case"] for r in rows})
    return dict(config=config, loaded=metadata, summary=summarize(rows),
                cases={case: summarize([r for r in rows if r["case"] == case]) for case in cases},
                samples=rows)


def compare(current, baseline):
    old = next((r for r in baseline["runs"] if r["config"] == current["config"]), None)
    if old is None:
        raise ValueError("No matching configuration in baseline")
    if old["loaded"].get("digest") != current["loaded"].get("digest"):
        raise ValueError("Model digest changed. Use a new baseline.")
    before, after = old["cases"], current["cases"]
    if before.keys() != after.keys():
        raise ValueError("Scenario set changed. Use a new baseline.")
    return dict(regressions=[c for c in after if after[c]["pass_percent"] < before[c]["pass_percent"]],
                improvements=[c for c in after if after[c]["pass_percent"] > before[c]["pass_percent"]],
                p95_delta_ms=round(current["summary"]["p95_ms"] - old["summary"]["p95_ms"], 3))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="benchmark synthetic packing without Ollama")
    parser.add_argument("--models", nargs="+", help="installed local Ollama tags")
    parser.add_argument("--contexts", nargs="+", type=int, default=[worker.AGENT_CONTEXT_SIZE])
    parser.add_argument("--thinking", choices=["configured", "on", "off", "both"], default="configured")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args(argv)
    if args.repeat < 1 or any(c <= worker.agent_budget(c).limit("answer") + 256 for c in args.contexts):
        parser.error("Use positive repeats and contexts larger than the output reserve plus 256.")
    if args.offline and (args.models or args.thinking != "configured"):
        parser.error("Offline mode does not run a model.")
    tokenizer = os.getenv("AGENT_TOKENIZER_FILE")
    if tokenizer and args.models and len(args.models) > 1:
        parser.error("Run one model per local tokenizer file.")
    baseline = json.loads(args.baseline.read_text()) if args.baseline else None
    if args.baseline and args.output and args.baseline.resolve() == args.output.resolve():
        parser.error("Choose a separate output file to preserve the baseline.")
    report = dict(version=1, created=datetime.now(timezone.utc).isoformat(), runs=[])
    modes = ["off", "on"] if args.thinking == "both" else [args.thinking]
    models = [None] if args.offline else args.models or [worker.MODEL]
    failed = False
    for model, window, mode in product(models, args.contexts, modes):
        budget = worker.agent_budget(window)
        config = dict(mode="offline" if args.offline else "live", model=model, context=window,
                      output_limit=budget.limit("answer"), history_limit=budget.history(),
                      stage_limits={s: budget.limit(s) for s in budgets.TARGETS},
                      tokenizer="local" if tokenizer else "estimate",
                      personal_thinking=worker.PERSONAL_THINKING if mode == "configured" else mode == "on",
                      austin_thinking=worker.AUSTIN_THINKING if mode == "configured" else mode == "on",
                      parallel=worker.TEAM_PARALLEL, supervision=worker.AGENT_SUPERVISION,
                      delegation=worker.AGENT_SUPERVISION and worker.AGENT_DELEGATION,
                      max_calls=worker.AGENT_MAX_CALLS, serial_inference=worker.SERIAL_INFERENCE,
                      turn_seconds=worker.AGENT_TURN_SECONDS)
        result = run(config, args.repeat)
        if baseline is not None:
            try:
                result["comparison"] = compare(result, baseline)
            except (KeyError, ValueError, TypeError) as exc:
                parser.error(str(exc))
        report["runs"].append(result)
        summary = result["summary"]
        failed |= bool(summary["failed_cases"])
        print(f"{model or 'offline'} {window} thinking={mode} · {summary['passed']}/{summary['samples']} "
              f"· median {summary['median_ms']} ms · p95 {summary['p95_ms']} ms", file=sys.stderr)
    body = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(body)
    else:
        print(body, end="")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
