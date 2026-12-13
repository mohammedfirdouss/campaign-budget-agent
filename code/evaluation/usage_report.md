# Usage report (full scored run)

Requests: 500; wall time of the final run: 195.9 s; cases that fell back to the deterministic plan after an LLM error: 0.

Provider: Anthropic (Claude API). Token counts are the API's `usage` fields. Cost uses list prices for claude-opus-5-5 ($4 / MTok input, $20 / MTok output; cache writes 1.25x input, cache reads $0.20 / MTok; none were used). Each distinct request is counted once; requests answered from the on-disk cache (written by an earlier identical call, e.g. the media descriptions shared by many cases) are included with their original tokens so the totals are the full cost of this output.

The paid full run made the calls below (548.4 s, 0 LLM errors). The submitted output.csv was then regenerated with `main.py --offline`, which replays exactly those cached responses (no new model calls, no extra tokens) after a deterministic post-processing fix (repair of a garbled ID). Every response in it comes from that paid run.

| model | purpose | calls | of which made fresh in the paid run | input tokens | output tokens | total tokens | cost (USD) |
|---|---|---|---|---|---|---|---|
| claude-opus-5-5 | creative_gate | 64 | 64 | 308,297 | 82,583 | 390,880 | 2.88 |
| claude-opus-5-5 | media_describe | 69 | 0 | 319,824 | 107,037 | 426,861 | 3.42 |
| claude-opus-5-5 | narrative | 500 | 500 | 4,816,325 | 345,689 | 5,162,014 | 26.18 |
| claude-opus-5-5 | **total** | 633 | 564 | 5,444,446 | 535,309 | 5,979,755 | 32.48 |

## Totals

- Calls: 633
- Input tokens: 5,444,446
- Output tokens: 535,309
- Total tokens: 5,979,755
- Cost: $32.48
- Average per request: 1.27 calls, 11,960 tokens, $0.0650
