"""Entry point: generate one campaign plan per request.

    python3 code/main.py                    # scored run  -> ./output.csv, code/traces/scored/, code/runs/usage_scored.json
    python3 code/main.py --sample           # sample run  -> code/runs/sample_output.csv
    python3 code/main.py --offline          # replay cached Claude answers only (no API calls, no spend)
    python3 code/main.py --no-llm           # deterministic core only
    python3 code/main.py --cases case_01,case_36
    python3 code/main.py --describe-media   # pre-describe every creative asset (cached)

Per case: retrieve evidence at the cutoff -> deterministic metrics + constraint
parsing -> Claude placement-requirement gate (can only remove options) ->
allocation -> completed-test arithmetic + test feasibility -> Claude narrative
(creative recs, test design, rationale) -> validated merge -> CSV row + trace.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CODE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import llm  # noqa: E402
from agent.data import Store  # noqa: E402
from agent.engine import Request, allocate, analyze, apply_creative_verdicts  # noqa: E402
from agent.plan import OUTPUT_COLUMNS, analyzed_comparisons, build_row, serialize  # noqa: E402
from agent.testplan import feasibility, parse_terms  # noqa: E402


def plan_case(store: Store, raw: dict, use_llm: bool, offline: bool) -> tuple[dict, dict]:
    from agent import creative
    req = Request.from_row(raw)
    an = analyze(store, req)
    gate_info, narr, pack = None, None, None
    if use_llm:
        verdicts, items = creative.gate(store, an, offline=offline)
        apply_creative_verdicts(an, verdicts)
        gate_info = {"requirements": items, "verdicts": verdicts}
    plan = allocate(an)
    comps = analyzed_comparisons(store, an)
    notes = [l for l in an.limits_seen if l["effective_on"] <= req.as_of]
    terms = parse_terms(req.question, req.as_of, notes)
    feas = feasibility(terms, plan.unallocated) if terms and terms.slots else None
    if use_llm:
        narr, pack = creative.narrate(store, an, plan, gate_info["verdicts"], gate_info["requirements"], comps, feas,
                                      offline=offline)
    return build_row(store, an, plan, gate_info=gate_info, narr=narr, pack=pack, feas=feas, comps=comps)


def run(requests_file: str, out_path: Path, trace_dir: Path, *, use_llm=True, offline=False, workers=8,
        only: set[str] | None = None, tag="scored") -> list[dict]:
    store = Store()
    _ = store.scopes, store.ads, store.deliveries, store.briefs  # warm caches before threading
    trace_dir.mkdir(parents=True, exist_ok=True)
    raws = [r for r in store.requests(requests_file) if not only or r["case_id"] in only]
    t0 = time.time()
    errors = {}

    def one(raw):
        try:
            row, trace = plan_case(store, raw, use_llm, offline)
        except Exception as e:  # fall back to the deterministic plan so every case gets a row
            errors[raw["case_id"]] = repr(e)
            traceback.print_exc()
            row, trace = plan_case(store, raw, False, offline)
            trace["llm_error"] = repr(e)
        (trace_dir / f"{raw['case_id']}.json").write_text(json.dumps(trace, indent=1, default=str), encoding="utf-8")
        return row

    with ThreadPoolExecutor(workers) as ex:
        rows = list(ex.map(one, raws))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(serialize(r))
    usage = {"requests": len(raws), "seconds": round(time.time() - t0, 1), "use_llm": use_llm, "offline": offline,
             "errors": errors, "by_model": llm.USAGE.summary(),
             "by_purpose": _by_purpose(), "records": llm.USAGE.records}
    runs = CODE / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / f"usage_{tag}.json").write_text(json.dumps(usage, indent=1), encoding="utf-8")
    print(f"wrote {len(rows)} plans to {out_path} in {usage['seconds']}s; llm errors: {len(errors)}")
    print(json.dumps(usage["by_model"], indent=1))
    return rows


def _by_purpose():
    out = {}
    for r in llm.USAGE.records:
        p = out.setdefault(r["purpose"], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
        p["calls"] += 1
        p["input_tokens"] += r["usage"].get("input_tokens", 0)
        p["output_tokens"] += r["usage"].get("output_tokens", 0)
        p["cost_usd"] += llm.cost(r["model"], r["usage"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true", help="run the 37 sample requests instead")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--no-llm", action="store_true", help="deterministic core only")
    ap.add_argument("--offline", action="store_true", help="use cached Claude answers only")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--cases", help="comma-separated case_ids")
    ap.add_argument("--describe-media", action="store_true")
    ap.add_argument("--dataset", help="folder with the kickoff inputs (default: ./dataset or ../dataset)")
    a = ap.parse_args()
    if a.dataset:
        from agent import paths
        paths.set_dataset(a.dataset)
    if a.describe_media:
        from agent import media
        paths = media.all_media_paths(Store())
        with ThreadPoolExecutor(a.workers) as ex:
            list(ex.map(media.describe, paths))
        print(json.dumps(llm.USAGE.summary(), indent=1))
        return
    only = set(a.cases.split(",")) if a.cases else None
    kw = dict(use_llm=not a.no_llm, offline=a.offline, workers=a.workers, only=only)
    if a.sample:
        out = a.out or CODE / "runs" / "sample_output.csv"
        run("sample_marketing_requests.csv", out, CODE / "traces" / "sample", tag="sample", **kw)
    else:
        out = a.out or Path.cwd() / "output.csv"
        run("marketing_requests.csv", out, CODE / "traces" / "scored", tag="scored", **kw)


if __name__ == "__main__":
    main()
