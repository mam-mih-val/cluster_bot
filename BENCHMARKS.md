# Specialist benchmarks

Run from a checkout with Python 3.12. Keep the worker's usual 16K setting
until the larger window improves the cases you care about on the model host.
The benchmark changes settings only in its own process.

## Packing measurements

The offline benchmark uses five synthetic fixtures, the default byte estimate,
a 1,000-byte system prompt and a 3,072-token output reserve. On the development
machine, all five fixtures passed 20 repetitions at each size. The checks
measure input fit, row accounting, source retention and selected diagnostic
signals. A pass allows explicitly marked omissions.

| Fixture | 16K median ms | 16K p95 ms | 16K rows omitted | 32K median ms | 32K p95 ms | 32K rows omitted |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Ten rows | 0.023 | 0.050 | 0 | 0.012 | 0.029 | 0 |
| 120 rows | 1.911 | 2.381 | 6 | 0.072 | 0.133 | 0 |
| Twelve ten-row pages | 0.992 | 1.731 | 7 | 0.077 | 0.167 | 0 |
| 240 rows | 5.797 | 8.008 | 126 | 0.140 | 0.200 | 0 |
| Multilingual log | 2.787 | 3.830 | — | 0.058 | 0.083 | — |

In a separate paired test of the 240-row fixture at 16K, the median of
five timed runs after one warm-up fell from 191.1 ms at commit 7a1800c to
4.6 ms with cached row scores and byte counts. The selection matched the
earlier implementation on 500 randomized inputs. The 32K fixtures fit
without compaction. These are CPU measurements of prompt preparation only.
Ollama was unavailable on this machine, so no Qwen accuracy, GPU or
end-to-end latency results are claimed.

```bash
python3 benchmark_agents.py --offline --contexts 16384 32768 --repeat 20 --output packing.json
```

## Investigation regressions

Run the deterministic checks with scripted model decisions and synthetic
records. They include deliberately incorrect approvals, missing currency
pairs, conflicting mail evidence, failed refreshes and a request for the
counts of 45 tasks and 30 calendar events with long Cyrillic titles. At
16K with a 3,072-token output reserve the count request reaches final
approval with all six pages accounted for. A separate test keeps titles
for requests that require them.

```bash
python3 -m unittest test_review_contract test_records test_checked_facts test_jane_mail
```

These tests check worker behavior when the model makes specific choices.
Use the live comparison below to evaluate the model's own choices.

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
24 scenarios in order. Some are follow-ups and depend on earlier turns.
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
The final three cases read the January
budget, ask for a currency for a housing allocation, and show a preview
after the currency reply. Each must use zero model calls and preserve the
saved plan. Keyword checks can miss paraphrases or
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
