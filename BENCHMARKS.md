# Specialist benchmarks

Run from a checkout with Python 3.12. The benchmark changes settings only
in its own process. Use the worker's configured model and environment for
live comparisons.

## Packing measurements

The offline benchmark uses five synthetic fixtures, the default byte estimate
and a 1,000-byte system prompt. It starts with the reviewed answer target
and lets the worker reduce it to preserve source material. With automatic
budgets, each configuration passed 100 checks across 20 repetitions of the
five fixtures. These checks measure fit, row accounting, source retention
and selected diagnostic signals. A pass allows explicitly marked omissions.
The production verifier withholds approval if required evidence is missing.

| Fixture | 16K output allowance | 16K rows omitted | 32K output allowance | 32K rows omitted |
| --- | ---: | ---: | ---: | ---: |
| Ten rows | 3,072 | 0 | 4,096 | 0 |
| 120 rows | 2,477 | 0 | 4,096 | 0 |
| Twelve ten-row pages | 2,368 | 0 | 4,096 | 0 |
| 240 rows | 1,031 | 107 | 4,096 | 0 |
| Multilingual log | 1,177 | — | 4,096 | — |

In this run, median CPU time for prompt preparation across fixtures was
0.574 ms at 16K and 0.122 ms at 32K. The 32K fixtures all fit on the first
attempt. Ollama was unavailable in the development environment, so these
measurements cannot establish model accuracy or end-to-end latency.

```bash
AGENT_MAX_TOKENS=auto python3 benchmark_agents.py --offline --contexts 16384 32768 --repeat 20 --output packing.json
```

Each run records the stage targets and history allowance in its configuration.
Each offline sample includes its actual output allowance. To isolate the
effect of context alone, pin each stage target and the history allowance
to the same values for both windows. See the [worker settings](README.md#specialist-token-budgets).
Create a new baseline after changing budget settings.

## Investigation regressions

Run the deterministic checks with scripted model decisions and synthetic
records. They include deliberately incorrect approvals, missing currency
pairs, conflicting mail evidence, failed refreshes and a request for the
counts of 45 tasks and 30 calendar events with long Cyrillic titles. At
16K with a 3,072-token output reserve the count request reaches final
approval with all six pages accounted for. A separate test keeps titles
for requests that require them.

```bash
python3 -m unittest test_read_contract test_budgets test_review_contract test_records test_checked_facts test_jane_mail
```

These tests check worker behavior when the model makes specific choices.
Use the live comparison below to evaluate the model's own choices.

Use the following tests to check the specialist handoffs and pagination
independently of model quality.

```bash
python3 -m unittest test_objectives test_agent_requests test_records test_read_contract test_luv
```

The fixtures include an unrequested currency, a localized currency name,
a merchant with purchases in several categories, a changed ledger during
a continuation, a repeated page request and a rejected queue answer.
The calendar and spending test checks each specialist's review question
and verifies that Luv reviews the full request.

## First-attempt tool selection

```bash
AGENT_CONTEXT_SIZE=32768 python3 eval_ollama.py --intents
```

Luv receives each question in a fresh synthetic context without a specialist name.
The check captures the first planned lookup before
execution, correction or review. It scores the source, any proposed read
plan and validated arguments. Equivalent defaults such as page one are
accepted. The expected specialist, tool and arguments stay outside the
model prompts. A wrong destination fails the case before any lookup.
Use the full evaluation to assess answer quality. An unavailable endpoint stops the evaluation. To measure
generalization after tuning, rotate in fresh phrasings in `INTENTS` and
keep the expected operations fixed.

The live queue scenarios require every fixture ID and two successful
page reads. The confirmation scenario checks the exact receipt, saved
state and absence of model calls. A receipt cannot authorize a claim
in a model-written answer.

## Run the model comparison

On the Ollama machine, load the same environment and dependencies used by
the worker. Pause competing workloads for comparable timings. Supply local
model tags already installed on the machine. The benchmark does not pull
models, contact Telegram, query Google or submit cluster work. Use
`python3 eval_ollama.py` to inspect the individual synthetic answers.

```bash
python3 benchmark_agents.py --contexts 16384 32768 --repeat 3 --output baseline.json
python3 benchmark_agents.py --contexts 16384 32768 --repeat 3 --baseline baseline.json --output current.json
```

Each repetition warms the model, creates temporary databases, then runs
25 scenarios in order. Some are follow-ups and depend on earlier turns.
The checks cover evidence, tool selection, clarification, expected ledger
state, unsupported actions, joint synthesis, a changed historical failure
and an error buried in a long log. Two prompts ask for the same
Slurm queue in indirect English and Russian. Both must read two pages and
report the first and last job IDs. With delegation enabled the queue,
mail and calendar, historical failure and joint cases also check assistant
and final approval counts. The joint case needs approval from each
specialist and the coordinator. The report records delegation, the model
call ceiling and inference serialization settings. Use the same model and
context with `AGENT_DELEGATION=false` for a separate comparison.
Three consecutive cases read the January
budget, ask for a currency for a housing allocation, and show a preview
after the currency reply. The lookup must pass review with delegation
enabled. A currency reply goes through Luv and the specialist planner again. The saved plan must remain unchanged. The last case checks a monthly fuel breakdown against two
known totals, verifies the period range and checks final approval when
delegation is enabled. Keyword checks can miss paraphrases or
accept misleading answers. Inspect the answers before drawing conclusions.
A recovered inference issue can still fail the model check.

To compare installed models or quantizations, substitute your local tags
for the examples below. Start with one repetition. This example runs eight
configurations, each with the full scenario set.

```bash
python3 benchmark_agents.py --models local-small local-large --contexts 16384 32768 --thinking both --output matrix.json
```

- Without `--thinking`, the two specialist thinking settings are preserved.
  `both` runs fast and thinking-enabled variants. Fixed fast stages stay fast.
- Reports include per-case checks and timings, tool and model calls, stage
  medians, nearest-rank p95, context reductions and issue counts. They omit
  prompts, model answers and tool output. Durations are in milliseconds
  except for the raw `inference_ns` arrays, which contain stage, prompt and
  generated counts, then load, prompt and generation durations in nanoseconds.
- The optional Ollama snapshot records the loaded context, model digest,
  quantization and resident VRAM bytes when available. This is a point-in-time
  reading. Check peak memory separately during the largest run.
- The command exits with status 1 if any check fails. A baseline comparison
  lists cases whose pass rates changed and the overall p95 difference.
  Compare the same configurations and scenario set. Use similar repetition
  counts and the same hardware. A single repetition cannot establish a trend.

## Interpret the results

1. Check failed cases, coverage and omitted rows first. If 32K restores
   evidence and raises the pass rate, compare latency and VRAM before switching.
2. High prompt processing time suggests reducing input. High generation time
   warrants comparing thinking modes. Rates use total tokens divided by the
   corresponding Ollama time where durations are available.
3. If tool or selection calls dominate, inspect the slow cases for repeated
   lookups. Parallel stage totals may exceed elapsed time. Compare with
   `TEAM_PARALLEL=false` on a host that struggles with concurrent requests.
4. Compare model tags at the same context and thinking settings to separate
   model changes from orchestration changes.

## Local token counting

The default worker remains dependency-free for packing. To count specialist
system and serialized user text with a tokenizer matching your installed
model, install the optional `tokenizers` package in the worker's Python
environment and set an absolute path to a trusted local Hugging Face
`tokenizer.json` in the worker environment. Restart the worker after
changing it. Use the same settings for the benchmark.

```dotenv
AGENT_TOKENIZER_FILE=/absolute/path/to/tokenizer.json
```

The worker disables tokenizer padding and truncation, checks the final
serialized selection, and reserves 256 tokens for template overhead.
Ollama's rendering can still differ. Check actual prompt counts in
`/health`. This setting applies to specialist packing. General chat and
routing retain their separate budgets. Use one matching tokenizer per
model and baseline. A missing or invalid configured tokenizer raises an
error. Remove the setting to use the original UTF-8 estimate again.

## One-step comparison

Use the same checkout, model and context size for both runs. Set the
worker's loopback Ollama URL in the evaluation environment. The following
commands use the fast specialist settings and run against temporary data.

```bash
export MODEL=qwen3.5:9b AGENT_CONTEXT_SIZE=16384
export PERSONAL_THINKING=false AUSTIN_THINKING=false
export AGENT_DELEGATION=true AGENT_SUPERVISION=true
for mode in "" all; do
    AGENT_STEPWISE="$mode" python3 eval_ollama.py --intents
    AGENT_STEPWISE="$mode" python3 eval_ollama.py --sample
done
```

The 15 intent checks stop at the first validated read or repeated decision
stage. The eight-turn sample runs the worker through delivery with a
synthetic ledger, calendar, queue and relay. It covers a category lookup,
an ambiguous budget request, a currency follow-up, an explicit confirmation,
a joint consultation, a two-page queue and two historical spending series.
Only the explicit confirmation should change the ledger. The sample preserves
the order of these turns and their follow-up context. Omitting `--sample`
runs the longer scenario suite with a different conversation history.

An individual run exits nonzero on any miss. Compare the first lookup
and the delivered answer separately. Record prompt sizes, model calls,
approvals and failed checks alongside elapsed time. Shared Ollama traffic
can affect both latency and the turn deadline.
