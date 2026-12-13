"""Stress tests for the agent (no API calls, no files written outside a temp dir).

    python3 code/evaluation/stress_test.py [--fuzz 20]

The problem statement ships no test suite; it says to develop checks from the
sample requests and worked plans. Those are covered by sample_check.py (exact
match) and evaluate.py (per-case rubric). This file adds what neither can:

  T1 determinism        same input twice -> byte-identical rows
  T2 order invariance   reversed record order from every getter -> same plan
  T3 cutoff leakage     every record any getter returns is dated <= as_of
  T4 budget fuzz        random budgets: reconciliation, caps, eligibility,
                        secondary limit, client-only ads, no negative amounts
  T5 monotonicity       more budget never funds less; zero budget funds nothing
  T6 limit flip         an impossible secondary limit funds nothing
  T7 block integrity    block / fixed-option modes fund whole blocks only
  T8 LLM robustness     gate/narrative returning junk IDs, errors, or
                        malformed output never changes money or breaks the row
  T9 CSV round trip     every serialized row survives csv parse + json.loads
"""
from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import random
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import creative, llm  # noqa: E402
from agent.data import Store  # noqa: E402
from agent.engine import Request, allocate, analyze, apply_creative_verdicts  # noqa: E402
from agent.plan import OUTPUT_COLUMNS, analyzed_comparisons, build_row, serialize  # noqa: E402
from agent.testplan import feasibility, parse_terms  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaluate as indep  # noqa: E402  independent recomputation straight from SQLite

W = indep.World()

FAIL: list[str] = []


def check(cond, msg):
    if not cond:
        FAIL.append(msg)


def det_row(store, raw, narr=None, verdicts=None):
    req = Request.from_row(raw)
    an = analyze(store, req)
    gate = None
    if verdicts is not None:
        apply_creative_verdicts(an, verdicts)
        gate = {"requirements": [], "verdicts": verdicts}
    plan = allocate(an)
    comps = analyzed_comparisons(store, an)
    notes = [l for l in an.limits_seen if l["effective_on"] <= req.as_of]
    terms = parse_terms(req.question, req.as_of, notes)
    feas = feasibility(terms, plan.unallocated) if terms and terms.slots else None
    pack = {"ids": [o.ad_id for o in an.options] + [o.scope_id for o in an.options]} if narr else None
    row, _ = build_row(store, an, plan, gate_info=gate, narr=narr, pack=pack, feas=feas, comps=comps)
    return an, plan, row


def invariants(store, an, plan, tag):
    req = an.req
    tot = sum(a for _, a in plan.allocations)
    check(abs(tot + plan.unallocated - req.budget) < 0.011, f"{tag}: {tot}+{plan.unallocated}!={req.budget}")
    check(plan.unallocated >= -1e-9, f"{tag}: negative unallocated")
    per_scope, per_opt = {}, {}
    for o, a in plan.allocations:
        check(a > 0, f"{tag}: non-positive allocation {o.ad_id}")
        check(abs(a - round(a)) < 1e-9 or plan.mode != "greedy", f"{tag}: fractional dollars {a}")
        check(bool(o.scope.get("eligible")), f"{tag}: ineligible scope {o.scope_id}")
        ad = store.get_ad(o.ad_id)
        check(ad["ad_source"] == "campaign" and ad["campaign_id"] == req.campaign_id, f"{tag}: non-client ad {o.ad_id}")
        per_scope[o.scope_id] = per_scope.get(o.scope_id, 0) + a
        per_opt[(o.scope_id, o.ad_id)] = per_opt.get((o.scope_id, o.ad_id), 0) + a
        check(W.scopes[o.scope_id]["eligible"] == 1 and W.scopes[o.scope_id]["case_id"] == req.case_id,
              f"{tag}: scope {o.scope_id} not an eligible scope of this case (independent)")
        lim = indep.current_limit(W, o.scope_id, o.ad_id, req.as_of)
        if lim and lim["max_spend_usd"] is not None:
            check(per_opt[(o.scope_id, o.ad_id)] <= lim["max_spend_usd"] + 1e-9, f"{tag}: ad limit {o.ad_id} (independent)")
        if plan.mode != "fixed_options":
            rq = {"as_of": req.as_of, "success_event": req.success_event, "secondary_metric": req.secondary_metric}
            m = indep.fresh_metrics(W, rq, o.scope_id, o.ad_id)
            ok = (not m["s_pending"]) and m["den"] > 0 and indep.meets(m["rate"], req.operator, req.limit)
            check(ok, f"{tag}: {o.ad_id}/{o.scope_id} funded without meeting secondary (independent: {m})")
            check(not o.reasons, f"{tag}: funded excluded option {o.ad_id}: {o.reasons}")
    for sid, used in per_scope.items():
        cap = W.scopes[sid]["max_spend_usd"]
        if cap is not None:
            check(used <= cap + 1e-9, f"{tag}: scope cap {sid} (independent)")
    for sc in an.cons.shared_caps:
        used = sum(a for o, a in plan.allocations if o.ad_id in sc.ads)
        check(used <= sc.amount + 1e-9, f"{tag}: shared cap {sc.ads}")
    if an.cons.single_choice and plan.mode != "fixed_options":
        check(len(plan.allocations) <= 1, f"{tag}: single-choice funded {len(plan.allocations)}")


class Reversed(Store):
    """Every getter returns its rows in reverse order."""
    pass


for _name in ["get_scopes", "get_deliveries", "get_outcomes", "get_secondary", "get_limits", "get_ab",
              "get_comparison", "get_segments"]:
    def _mk(n):
        def f(self, *a):
            return list(reversed(getattr(Store, n)(self, *a)))
        return f
    setattr(Reversed, _name, _mk(_name))


class Watched(Store):
    """Records every dated row returned so we can prove nothing after as_of leaks."""
    leaks: list = []


_DATE = {"get_deliveries": "delivery_date", "get_outcomes": "reported_on", "get_secondary": "reported_on",
         "get_limits": "reported_on", "get_ab": "reported_on", "get_comparison": "reported_on",
         "get_segments": "reported_on"}
for _name, _col in _DATE.items():
    def _mk(n, col):
        def f(self, key, as_of):
            rows = getattr(Store, n)(self, key, as_of)
            for r in rows:
                if r.get(col) and r[col] > as_of:
                    Watched.leaks.append((n, key, r.get(col), as_of))
            return rows
        return f
    setattr(Watched, _name, _mk(_name, _col))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fuzz", type=int, default=12, help="random budgets per case")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    rnd = random.Random(a.seed)
    store = Store()
    raws = store.requests("marketing_requests.csv") + store.requests("sample_marketing_requests.csv")
    counts = {}

    def T(name):
        counts[name] = counts.get(name, 0) + 1

    rev, watched = Reversed(), Watched()
    base_rows = {}
    for raw in raws:
        cid = raw["case_id"]
        try:
            an, plan, row = det_row(store, raw)
            invariants(store, an, plan, f"base {cid}")
            base_rows[cid] = row
            # T1
            _, _, row2 = det_row(store, raw)
            check(json.dumps(serialize(row)) == json.dumps(serialize(row2)), f"T1 {cid}: nondeterministic"); T("T1")
            # T2
            _, plan_r, _ = det_row(rev, raw)
            key = lambda p: sorted((o.scope_id, o.ad_id, x) for o, x in p.allocations)
            check(key(plan_r) == key(plan), f"T2 {cid}: order-dependent {key(plan)} vs {key(plan_r)}"); T("T2")
            # T3
            det_row(watched, raw); T("T3")
            # T4 + T5
            prev_total = None
            budgets = sorted({0.0, 1.0, 7.0} | {float(rnd.randint(1, 3 * int(float(raw["budget_usd"]) + 10)))
                                                 for _ in range(a.fuzz)})
            for b in budgets:
                r2 = dict(raw, budget_usd=str(b))
                an2, plan2, row_b = det_row(store, r2)
                invariants(store, an2, plan2, f"T4 {cid} budget={b}")
                tot = sum(x for _, x in plan2.allocations)
                if b == 0:
                    check(tot == 0, f"T5 {cid}: zero budget funded {tot}")
                if prev_total is not None and plan2.mode == "greedy" and not an2.cons.single_choice:
                    check(tot + 1e-9 >= prev_total, f"T5 {cid}: budget {b} funds {tot} < {prev_total}")
                prev_total = tot
                T("T4")
            # T6
            r3 = dict(raw, secondary_limit_pct="-1" if raw["secondary_operator"] == "<=" else "101")
            an3, plan3, _ = det_row(store, r3)
            check(not plan3.allocations or plan3.mode == "fixed_options", f"T6 {cid}: funded under impossible limit"); T("T6")
            # T7
            if plan.mode == "block":
                for o, x in plan.allocations:
                    p = plan.projections.get((o.scope_id, o.ad_id)) or {}
                    check(len(plan.allocations) == 1, f"T7 {cid}: block mode funded several")
                T("T7")
            # T8: hostile LLM output
            junk_narr = {
                "creative_recommendations": [{"ad_variant_id": "ad_99999", "element": "x", "action": "edit",
                                              "proposed_change": "y", "reference": None, "reason": "z",
                                              "source_id": "delivery_99999"}],
                "proposed_tests": [{"arms": ["A", "B"], "varied": ["v"], "held_fixed": ["h"], "decision_rule": "r",
                                    "scope_id": None, "base_ad_variant_id": None, "slot": "nonexistent"}],
                "comparison_interpretations": [{"comparison_id": "ab-test_99999", "varied": [], "held_fixed": [],
                                                "interpretation": "i"}],
                "rationale": "ok", "extra_evidence": [{"source_id": "outcome-report_99999", "detail": "fake"}],
            }
            bad_verdicts = [{"ad_variant_id": "ad_99999", "scope_id": "scope_99999", "verdict": "non_compliant",
                             "requirement_source_id": None, "evidence": "", "explanation": "", "must_keep_visible": ""}]
            an4, plan4, row4 = det_row(store, raw, narr=junk_narr, verdicts=bad_verdicts)
            check(key(plan4) == key(plan), f"T8 {cid}: junk gate verdict changed money")
            refs = {e["source_id"] for e in row4["evidence_refs_json"]}
            check("outcome-report_99999" not in refs, f"T8 {cid}: fabricated evidence id kept")
            check(all(r.get("source_id") != "delivery_99999" for r in row4["creative_recommendations_json"]),
                  f"T8 {cid}: fabricated rec source kept")
            check(all(r.get("ad_variant_id") != "ad_99999" for r in row4["creative_recommendations_json"]),
                  f"T8 {cid}: unknown ad id kept in recommendation")
            check(row4["allocations_json"] == row["allocations_json"], f"T8 {cid}: narrative changed allocations")
            T("T8")
            # T9
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
            w.writeheader()
            w.writerow(serialize(row4))
            back = list(csv.DictReader(io.StringIO(buf.getvalue())))[0]
            for c in OUTPUT_COLUMNS:
                if c.endswith("_json"):
                    v = json.loads(back[c])
                    check(isinstance(v, list) and all(isinstance(x, dict) for x in v), f"T9 {cid}: {c} shape")
            T("T9")
        except Exception as e:
            FAIL.append(f"{cid}: crashed {e!r}")
            traceback.print_exc()

    check(not Watched.leaks, f"T3: {len(Watched.leaks)} post-cutoff rows leaked, e.g. {Watched.leaks[:3]}")

    # T8b: LLM call failure falls back to deterministic plan (main.run's path)
    import importlib.util
    spec = importlib.util.spec_from_file_location("agent_entry", Path(__file__).resolve().parents[1] / "main.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    orig = llm.call_json
    try:
        def boom(*a, **k):
            raise llm.LLMError("simulated refusal")
        llm.call_json = boom
        raw = next(r for r in raws if r["case_id"] == "case_236")
        try:
            entry.plan_case(store, raw, True, False)
            FAIL.append("T8b: LLM error did not propagate to the fallback handler")
        except llm.LLMError:
            row, _ = entry.plan_case(store, raw, False, False)
            check(row["allocations_json"], "T8b: fallback produced no plan")
        T("T8b")
    finally:
        llm.call_json = orig

    print("tests run:", json.dumps(counts))
    if FAIL:
        print(f"\n{len(FAIL)} FAILURES")
        for f in FAIL[:80]:
            print(" -", f)
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
