# Campaign budget agent

My solution to **"Are the Campaigns Working?"**, a HackerRank Orchestrate challenge from December 2026.

The agent decides which ads to fund, where to run them and how much to spend on each, then explains its decision. Code works out every number. Claude describes the media, checks creative rules and writes the explanations.

**Results:** 500 of 500 requests passed my evaluator. The full run cost $32.48.

## Run it

1. Copy the `dataset/` folder from the [challenge repo](https://github.com/interviewstreet/hackerrank-orchestrate-december26) into this folder.
2. Install `ffmpeg`, then run:

```bash
python3 -m venv .venv && .venv/bin/pip install -r code/requirements.txt
cp .env.example .env              # add your ANTHROPIC_API_KEY
.venv/bin/python code/main.py     # writes output.csv
```

More details are in [`code/README.md`](code/README.md).
