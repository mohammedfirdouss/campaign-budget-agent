# Campaign budget agent

For each marketing request, the agent decides which client ads to fund, where, and how much. It reports the metrics behind that decision, analyzes any completed A/B tests and, when asked, proposes a creative edit and a test. It writes one row per request to `output.csv` in the published contract.

## Setup

- Python 3.11+ (developed on 3.14)
- `ffmpeg`/`ffprobe` on `PATH` (samples video frames for the media describer; ffprobe is also used by the evaluator)
- An Anthropic API key in the environment or in a `.env` file in the working directory: `ANTHROPIC_API_KEY=...`. The key is never logged or shipped.

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## Reproduce `output.csv`

The command below assumes you are in the repo checkout, so the inputs are found at `../dataset` or `./dataset`. From a clean extract of `code.zip`, add `--dataset /path/to/dataset`.

```bash
python3 main.py            # in the checkout: python3 code/main.py  -> ./output.csv
```

Other entry points:

```bash
python3 main.py --sample                    # 37 worked examples -> runs/sample_output.csv
python3 main.py --no-llm                    # deterministic core only (no API key needed)
python3 main.py --offline                   # replay cached Claude answers only
python3 evaluation/sample_check.py          # field-by-field diff vs dataset/sample_output.csv
python3 evaluation/evaluate.py              # -> evaluation/evaluation.md, evaluation/usage_report.md
python3 evaluation/stress_test.py           # metamorphic / fuzz / robustness suite (no API calls)
```

## Design

Code owns every number. Claude handles only what needs reading or judgment: what the images and videos show, whether a creative meets a placement requirement, and the written recommendations.

| step | module | what it does |
| --- | --- | --- |
| retrieve | `agent/data.py` | Opens the SQLite files read-only. Every getter applies the `as_of` cutoff (`reported_on <= as_of`; limits also need `effective_on <= as_of`). |
| constraints | `agent/constraints.py` | Parses the request and the visible signed limit notes: minimum outcomes, shared caps, contribution terms, single-choice and whole-block rules, rounding, and snapshot rules. |
| metrics | `agent/engine.py` | Pools each client ad × scope option across its deliveries. Uses the latest settled report and drops dashboard-export definitions; a null value means pending. Checks the secondary limit with the request's operator, and records a reason for each excluded option. |
| creative gate | `agent/creative.py` | Applies to placement-requirement notes that are not boilerplate, and to requirement sentences in the question. Claude checks each candidate's copy, CTA and media (only the video window that actually played) against them. It can only remove options. |
| media | `agent/media.py` | One cached Claude vision call per asset. Returns timestamped scenes, verbatim on-screen text, and region positions measured from the top. |
| allocate | `agent/engine.py`, `agent/fixed_options.py` | Greedy allocation by objective score, capped by the ad limit, scope room, shared cap and budget. Indivisible blocks are allocated whole. Fixed booking menus are searched exhaustively. |
| language | `agent/language.py` | Detects the ad copy's language (script + distinctive words) and compares it with the audience's language setting; reported in every completed comparison whose arms differ in, or mismatch, language. |
| test plan | `agent/testplan.py` | Computes test cost (arms + fees), the money left after the rollout, inventory, result date (start + delivery days + review days) and deadline fit. |
| narrative | `agent/creative.py` | One Claude call per case with JSON-schema output: rationale, labels and interpretation for completed tests and, only when the request asks (`agent/asks.py`), one proposed test and one creative recommendation. |
| row + trace | `agent/plan.py` | Builds the contract row. Drops any cited ID the case did not retrieve, and rebuilds timestamps from the cited segment's own bounds. Writes a per-case trace to `traces/`. |

**How completed comparisons are used.** `plan.analyzed_comparisons` finds every A/B test touching the case's deliveries that was reported by `as_of`. It pools each arm's deliveries and computes cost per outcome and the secondary rate per arm, then states which arms meet the limit and which results are pending. Claude only labels what varied and what was held fixed, and says whether the result changes the plan. A comparison that changed several things at once gets no credit for any single element; the follow-up test isolates it.

**How the evaluator reviews decisions.** `evaluation/evaluate.py` recomputes everything straight from SQLite with its own queries; it imports nothing from the agent. It checks three things per case:

- **Evidence:** cited IDs exist, are dated by the cutoff and belong to the case.
- **Reasoning:** metrics, rates and limit flags are recomputed. Text IDs and timestamps must be real. A test must be proposed when the request asks for one, with cost and deadline fields when a price or date is given.
- **Decision:** the budget reconciles, and eligibility, scope, ad and shared caps, the secondary limit and client-only ads are respected.

It writes one verdict per case with the steps it checked. `stress_test.py` adds determinism, record-order invariance, cutoff-leak detection, budget fuzzing, monotonicity, impossible-limit checks and hostile-LLM-output tests. It was mutation-tested: 7 planted bugs were all caught.

## Cost and nondeterminism

- **Model:** `claude-opus-5-5`, with adaptive thinking, effort `medium` (`high` for media), structured outputs, and server-side refusal fallback.
- **Calls:** about 1.3 per request on average, plus one media description per asset. The full scored run costs about $60–75; `evaluation/usage_report.md` has the exact figures for the submitted run.
- **Sampling:** Claude calls are not deterministic. Every call is cached by a SHA-256 of its full request (`cache/llm/`), so reruns on the same machine replay the same answers at no cost.
- **Without the cache:** the cache is excluded from `code.zip` as the submission guide requires. A fresh run will word the text differently. Amounts, metrics, test costs and dates come only from code. The one place Claude affects money is the creative check, which can remove an ad that fails a placement requirement: in the submitted run it did so in 40 of 500 cases, and every verdict and its evidence is in `traces/scored/<case>.json`. `--no-llm` reproduces the other 460 allocations exactly.
- **On failure:** if a Claude call fails (refusal, max tokens, network), that case falls back to the deterministic plan and the error is recorded in `runs/usage_scored.json`.
