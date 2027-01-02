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

### Qwen 3.5 9B measurements

The comparison used `qwen3.5:9b` (Q4_K_M), a 16,384-token context and
temperature zero. The synthetic evaluation process alone contacted the
owner's Tailscale Ollama endpoint. The worker's loopback-only model policy
is unchanged. Other requests shared the model during testing, so the
elapsed times do not establish a speed difference.

| First validated lookup and arguments | Reference | One step at a time |
| --- | ---: | ---: |
| Lorry | 6/11 | 4/11 |
| Austin | 2/2 | 2/2 |
| Jane | 2/2 | 1/2 |
| **All roles** | **10/15** | **7/15** |

The reference is the previous full live lookup run. The new first-lookup
run used the same 15 inputs and stops before any repair. Qwen now selected
a monthly fuel series without adding a date limit and correctly identified
the peak dining month. It still confused pooled and separate accounts,
added a category to a merchant-only request and extended a single calendar
day into the next day. An inflected currency quote failed the literal
grounding check. One strict miss supplied the six-month budget default
explicitly and would have returned the same report. The score includes it.

The eight-turn comparison used `aee0de9` for the default and `8072697`
for the one-step path. Both used the same ordered cases and fast settings.

| Scenario | Default | One step at a time |
| --- | --- | --- |
| `direct_category` | Miss | Pass |
| `ambiguous` | Miss | Miss |
| `continuation` | Miss | Miss |
| `confirmation` | Pass | Pass |
| `joint` | Miss | Miss |
| `queue_ru` | Pass | Pass |
| `gas_series` | Miss | Miss |
| `merchant_series` | Miss | Miss |
| **All turns** | **2/8** | **3/8** |

The default used 47 calls with 36,880 prompt tokens and 3,318 generated
tokens. The one-step run used 46 calls with 15,928 prompt tokens and 1,096
generated tokens. These are Ollama token counts across the eight scored
turns, excluding warmup. Some checks stopped earlier on the new path.
A smaller prompt total alone does not establish better answers.

The new path delivered 1,500.00 RUB for housing and the complete list of
11 job IDs across two pages. Both paths saved the target only after the
literal confirmation command. The model asked for the wrong missing
detail on the budget draft. In the joint request it copied a tool
description as the assignment. The worker rejected that text before
dispatch. A separate experiment sending the full request to each role
also failed to obtain both approvals.

The fuel series stopped on empty optional filters. The merchant series
retrieved both expected amounts but failed independent approval after
a revision about missing months. Keep the old planner as the default.
These are development cases, and a single run does not estimate accuracy
on new requests.

#### Follow-up checks

After the scored comparison, `d41a393` allowed empty strings for optional
unconstrained text filters. Required fields, unknown arguments and date
fields still go through validation. Replaying the first six turns to
restore context and running the last two live again produced the correct
ledger reads for both questions. Neither answer passed review. The fuel
review wanted the missing months identified. The merchant review requested
an extra total. A revised answer introduced a number without a supporting
calculation and the evidence check blocked it.

A separate open-ended request about previous months returned both
currencies from the synthetic ledger. The reviewer withheld the reply
because the only imported months were years before the current date.
These follow-ups are excluded from the eight-turn scores.

A second recheck identified gaps in the monthly series in Python. The
worker limits this to one currency, complete calendar months and a single
unpaginated result without account splits. Missing months remain unknown.
The fuel reply passed independent review after one revision. It showed
34.50 RUB for January, 49.25 RUB for February and unknown spending for
March through December. The reply used Markdown bullets and included a
drafting instruction. It missed the benchmark's exact table checks. The
next merchant turn inherited the changed conversation and failed date
validation before dispatch. Neither case counts as a benchmark pass.

### Direct operations and checked tables

The follow-up experiment used the same Ollama model, synthetic fixtures,
context size, temperature and fast settings. The reference scores above
are from the earlier runs. The updated worker keeps one plain English
goal, lets the specialist choose common actions directly and binds one
period to a spending operation. The model assesses whether a result
answers the request. Python can approve an exact table from one complete
operation. The separate model review still applies to generated prose and
combined answers.

The evaluation inputs and pass criteria are unchanged. The
`final_approve` counter includes both approval methods. The new
`table_approve` counter records the subset checked by Python. It does
not imply that the model chose the right query. For example, the housing
lookup returned 1,500.00 RUB over all history. The fixture expects a
current-month category lookup, so the coverage check failed even though
the amount matched.

| Eight-turn sample | Default | Initial one-step | Updated one-step |
| --- | ---: | ---: | ---: |
| Turns passing every check | 2/8 | 3/8 | 5/8 |
| Model calls | 47 | 46 | 45 |
| Prompt tokens | 36,880 | 15,928 | 14,604 |
| Generated tokens | 3,318 | 1,096 | 997 |
| Independent final model reviews | 6 | 4 | 2 |
| Exact tables approved by Python | 0 | 0 | 4 |

The updated run passed the currency clarification, budget draft,
explicit confirmation, Russian queue and monthly merchant breakdown.
Only the confirmation command changed the synthetic ledger. The complete
queue needed four calls, down from six. Station returned 34.50 RUB in
January and 49.25 RUB in February, with the rest of the year marked
unknown. The budget clarification and draft had failed in another
development run. The sample is small and the model's decisions varied.

In addition to the housing scope miss, two checks failed. Luv tried
to assign Austin a role description instead of quoting the request.
The worker stopped after Jane's calendar lookup. The fuel query selected
individual charges and treated the specialist's name as a merchant.
The reviewer withheld the answer after a revision. Both model reviews
in the updated sample were on that one turn. A table approval can also
belong to an intermediate specialist result such as Jane's calendar.

The eight-turn run started before the last change in `ecaa9a2` that
rejects a single mention of the specialist's name as a merchant or account.
The published scores retain the original eight live turns.
A separate check replayed the first six responses from the recorded
conversation and ran both spending requests live with the new safeguard.
It rejected the ambiguous merchant before dispatch. The fuel question
remained unanswered. The Station breakdown passed again. These rechecks
are excluded from the comparison.

| Correct first lookup and arguments | Default | Initial one-step | Updated one-step |
| --- | ---: | ---: | ---: |
| Lorry | 6/11 | 4/11 | 5/11 |
| Austin | 2/2 | 2/2 | 2/2 |
| Jane | 2/2 | 1/2 | 2/2 |
| **Total** | **10/15** | **7/15** | **9/15** |

Replaying the recorded first decisions against the committed code
reproduced all 15 operations, arguments and scores. All six misses
involved Lorry. Three questions about earlier months produced a
single month or invalid bindings. A merchant-only question lost the
merchant and gained a category. A monthly breakdown failed validation,
and a peak request produced ordinary monthly sums. Keep the feature
opt-in while these scope errors remain.
