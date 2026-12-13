# Campaign budget agent

My solution to **"Are the Campaigns Working?"**, the HackerRank Orchestrate challenge (December 2026).

For each marketing request, the agent decides which ads to fund, in which markets and for how much. It explains each decision and cites the records behind it.

**Main idea: code does the maths, Claude does the words.** Python computes every dollar amount and metric. Claude (Opus 5.5) only describes images and videos, checks creative rules (it can remove an ad, never add one), and writes the short explanations.

## Results on the 500 scored requests

| | |
|---|---|
| Passed my independent evaluator | 500 / 500 |
| Worked sample cases matched | 37 / 37 |
| Claude errors in the final run | 0 |
| Cost of the full run | $32.48 (about $0.065 per request) |

Reports: [`code/evaluation/evaluation.md`](code/evaluation/evaluation.md) and [`code/evaluation/usage_report.md`](code/evaluation/usage_report.md).

## Running it

The challenge data is not included here. It belongs to HackerRank. Get it from the [challenge repository](https://github.com/interviewstreet/hackerrank-orchestrate-december26) and put its `dataset/` folder in the root of this repo.

```bash
git clone https://github.com/interviewstreet/hackerrank-orchestrate-december26.git /tmp/challenge
cp -r /tmp/challenge/dataset ./dataset

python3 -m venv .venv && .venv/bin/pip install -r code/requirements.txt
cp .env.example .env              # add your ANTHROPIC_API_KEY

.venv/bin/python code/main.py --no-llm   # code-only run, no API key needed
.venv/bin/python code/main.py            # full run -> ./output.csv
.venv/bin/python code/evaluation/evaluate.py
.venv/bin/python code/evaluation/stress_test.py
```

You also need `ffmpeg` and `ffprobe` on your `PATH`.

See [`code/README.md`](code/README.md) for the design and every entry point.

## How it is checked

- **Evaluator:** recalculates every case from the raw data without using the agent's code. It grades evidence, reasoning and decision.
- **Stress tests:** about 8,000 runs with random budgets, shuffled data and bad AI answers. They caught all 7 bugs planted to test them.
- **Sample check:** compares the 37 worked answers field by field.
