"""Regression check: diff a generated sample run against dataset/sample_output.csv.

    python3 code/main.py --sample && python3 code/evaluation/sample_check.py
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import os
CODE = Path(__file__).resolve().parents[1]
DS = next((Path(c) for c in [os.environ.get("AGENT_DATASET"), Path.cwd() / "dataset", CODE.parent / "dataset"]
           if c and (Path(c) / "sample_output.csv").exists()), CODE.parent / "dataset")


def load(p):
    with open(p, newline="", encoding="utf-8") as f:
        return {r["case_id"]: r for r in csv.DictReader(f)}


def main(got_path=CODE / "runs" / "sample_output.csv"):
    exp, got = load(DS / "sample_output.csv"), load(got_path)
    tot = {"alloc": 0, "unalloc": 0, "metric_rows": 0, "metric_vals": 0, "metric_total": 0,
           "ref_hits": 0, "ref_total": 0, "comp_ids": 0, "comp_total": 0}
    fails = []
    for cid, e in exp.items():
        g = got.get(cid)
        if g is None:
            fails.append(f"{cid}: missing")
            continue
        ea = sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in json.loads(e["allocations_json"]))
        ga = sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in json.loads(g["allocations_json"]))
        tot["alloc"] += ea == ga
        tot["unalloc"] += abs(float(e["unallocated_budget_usd"]) - float(g["unallocated_budget_usd"])) < 0.01
        if ea != ga:
            fails.append(f"{cid}: allocations {ga} != {ea}")
        em = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in json.loads(e["decision_metrics_json"])}
        gm = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in json.loads(g["decision_metrics_json"])}
        tot["metric_rows"] += set(em) == set(gm)
        for k, m in em.items():
            tot["metric_total"] += 1
            n = gm.get(k)
            if not n:
                continue
            same = all(
                (m[s]["status"] == n[s]["status"]) and (
                    m[s]["value"] is None and n[s]["value"] is None or
                    m[s]["value"] is not None and n[s]["value"] is not None and abs(float(m[s]["value"]) - float(n[s]["value"])) < 0.011)
                for s in ("primary", "secondary")) and m["secondary"]["meets_limit"] == n["secondary"]["meets_limit"]
            tot["metric_vals"] += same
            if not same:
                fails.append(f"{cid} {k}: metric {n['primary']}/{n['secondary']} != {m['primary']}/{m['secondary']}")
        er = {r["source_id"] for r in json.loads(e["evidence_refs_json"])}
        gr = {r["source_id"] for r in json.loads(g["evidence_refs_json"])}
        tot["ref_total"] += len(er)
        tot["ref_hits"] += len(er & gr)
        ec = {c.get("comparison_id") for c in json.loads(e["comparisons_json"]) if c.get("comparison_id")}
        gc = {c.get("comparison_id") for c in json.loads(g["comparisons_json"]) if c.get("comparison_id")}
        tot["comp_total"] += len(ec)
        tot["comp_ids"] += len(ec & gc)
    n = len(exp)
    print(f"allocations exact   {tot['alloc']}/{n}")
    print(f"unallocated exact   {tot['unalloc']}/{n}")
    print(f"metric row sets     {tot['metric_rows']}/{n}")
    print(f"metric values       {tot['metric_vals']}/{tot['metric_total']}")
    print(f"evidence id recall  {tot['ref_hits']}/{tot['ref_total']}")
    print(f"comparison ids      {tot['comp_ids']}/{tot['comp_total']}")
    for f in fails[:40]:
        print("  -", f)
    return 0 if tot["alloc"] == n else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
