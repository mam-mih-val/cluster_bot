# Ornith agent review at b8f0692

Keep Qwen3.5 at 16K for a baseline. The first experiment should measure whether the answer can see the evidence used to approve it. This review covers code and synthetic inputs. Live model quality and latency remain unmeasured.

## Implementation since the review

The items below describe the baseline at b8f0692. The worker now packs a shared selection for verification and composition. When rows or text are removed from successful sources it returns partial status, including for totals. This conservative rule can flag a correct aggregate. Raw results remain available for the turn. Opaque verification references map back to tool labels in the answer.

Thinking fallback now applies to the affected stage. Ordinary selection stays fast and reviewed selection retains the configured thinking preference. Read-only reviews can earn extra reads through page or month progress, up to 12. Chat keeps contiguous history and excerpts oversized recent answers. Long replies keep both ends around a marker in one Telegram message. Multipart delivery remains future work.

Phase 2 adds a cooperative deadline per read-only specialist loop, reviewed hypotheses, citation coverage checks, financial reconciliation and relevance-based excerpts. See the README for configuration and limitations. The row counts below describe the first revision. Prompt size changes with each version.

Run `python3 -m unittest test_supervisor.SharedEvidence` to exercise the revised review path with a scripted model, including actual stage metadata and a final-row exception. Both stages saw 110 of 120 rows at 16K and 120 at 32K. The exception survived in both runs. Only the 16K case returned partial status. This measures prompt packing. Model accuracy requires a live evaluation.

## How a turn works

The relay queues a Telegram request. The worker routes it to general chat or a specialist. For specialist reasoning, Turn.run performs preselected reads, can answer a single resolved lookup directly, and otherwise asks the model to select a tool or finish. More complex read-only tasks can add goal planning and verification. The worker validates arguments and executes tools. Keep that boundary, the role separation in conversation.py, and explicit confirmations for changes.

## Changes in priority order

1. **Make verification and composition share evidence.** In reasoning.py, read() records page coverage before compact() removes trailing rows. Supervisor.verify() cites observations by ID. Turn.compose() sends observations again with different metadata, instructions and output allowance. The answer can lose rows after verification. Build one immutable evidence selection that fits both calls, including the larger output reserve. Give rows stable references and retain filter scope, totals and omission counts. For exhaustive requests, compute aggregates in the tool or deliver a paginated report. Require partial status if requested detail is missing. Test with the only exception in the final row. An aggregate covering all rows may still answer a totals-only question.
2. **Scope thinking fallback to the failing stage.** worker.run_specialist() sets fast for the rest of the turn after one ThinkingLimit. A slow selector can disable thinking for verification and composition. Experiment with fast selection for unambiguous reads and a separate thinking allowance for hard verification. Bound total elapsed time across retries. Retry only inference and preserve the existing protection against replaying actions. Test a selector timeout followed by verification and assert one tool execution.
3. **Preserve coherent follow-ups.** worker.messages() skips oversized exchanges and can include older ones in their place. Keep a contiguous recent suffix and a compact record of the latest confirmed subject, filters and unresolved question. Reuse role-scoped state with its existing expiry. Ask for clarification if the reference is ambiguous. Test an oversized recent reply about job B after a short exchange about job A, followed by “why did it fail?”
4. **Make output clipping visible.** Turn.compose() slices at 3,200 characters even when generation succeeds. Preserve conclusions and limitations first, then split long detail at paragraph boundaries within delivery limits. Test that a final caveat survives and delivery retries do not duplicate messages.

## Context experiment

worker.env.example sets general chat to 4,096 tokens with 384 generated and specialists to 16,384 with up to 3,072 generated. Check effective settings with /ollama. In thinking mode verification reserves 2,048 tokens. The specialist compactor estimates two UTF-8 bytes per token and reserves another 256 tokens. General chat accounts for a byte as a token. Neither measures Qwen's actual rendered prompt.

Reproduce the baseline packing difference from the repository root with Python. This isolates the compactor, omitting real stage metadata and model calls.

```python
from reasoning import compact
data = dict(context={}, observations={"ledger": {"rows": [
    {"id": i, "note": "x" * 200} for i in range(120)
]}})
for window in (16384, 32768):
    for reserve in (2048, 3072):
        page = compact("s" * 1000, data, window - reserve)["observations"]["ledger"]
        print(window, reserve, len(page["rows"]), page.get("omitted_rows", 0))
```

| Window | Rows with verification reserve | Rows with answer reserve |
| --- | ---: | ---: |
| 16K | 120 | 113 |
| 32K | 120 | 120 |

Extend monitor.RequestMetrics.generation metrics with counts of omitted rows, dropped exchanges, fallback stage and clipped answers. Keep prompt contents private. Run eval_ollama.py on the model host with identical model tag, quantization, thinking settings and synthetic fixtures. Compare current 16K, revised 16K and revised 32K if memory permits. Include multilingual logs, filtered pagination, contradictory sources and ambiguous follow-ups. Repeat each case and compare grounded correctness, false completions, tool calls, p95 latency and peak memory. Adopt 32K only if it fixes residual evidence loss with acceptable latency and memory. A larger window cannot restore clipped output or reverse a thinking fallback.
