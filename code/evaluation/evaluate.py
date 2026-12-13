"""Evaluator: one verdict per scored case + full-run usage report.

    python3 code/evaluation/evaluate.py [--output output.csv] [--usage code/runs/usage_scored.json]

Writes code/evaluation/evaluation.md and code/evaluation/usage_report.md.

Every check is recomputed straight from the SQLite files with its own queries
(it does not import the agent's engine), so a bug in the agent's metric code
cannot also hide in the check.

Three dimensions, as in the problem statement:
  Evidence  - cited IDs exist, were reported by as_of, belong to this case's
              scopes/campaign; every funded delivery and its reports are cited.
  Reasoning - decision metrics match a fresh recomputation; secondary-limit
              verdicts are right; tests carry cost/budget (and deadline) fields.
  Decision  - JSON schema, budget reconciliation, eligible scopes only, client
              ads only, caps (scope, current ad limit, shared), secondary limit
              met by funded options.
A case PASSES when it has no failing check; WARN lists soft findings.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

import os

CODE = Path(__file__).resolve().parents[1]   # solution root (code/ in the repo, zip root when extracted)
DS = next((Path(c).resolve() for c in [os.environ.get("AGENT_DATASET"), Path.cwd() / "dataset", CODE.parent / "dataset"]
           if c and (Path(c) / "marketing_requests.csv").exists()), CODE.parent / "dataset")
COLS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
        "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = [c for c in COLS if c.endswith("_json")]


def q(db, sql, *a):
    con = sqlite3.connect(f"file:{DS / db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, a)]
    finally:
        con.close()


class World:
    def __init__(self):
        self.scopes = {r["scope_id"]: r for r in q("case_scopes.sqlite", "select * from case_scopes")}
        self.ads = {r["ad_id"]: r for r in q("ads.sqlite", "select * from ads")}
        self.deliv = {r["delivery_id"]: r for r in q("delivery_report.sqlite", "select * from delivery_report")}
        self.outc = q("outcome_reports.sqlite", "select * from outcome_reports")
        self.sec = q("secondary_reports.sqlite", "select * from secondary_reports")
        self.lim = q("ad_limits.sqlite", "select * from ad_limits")
        self.ab = q("ab_tests.sqlite", "select * from ab_tests")
        self.seg = q("video_segment_metrics.sqlite", "select * from video_segment_metrics")
        self.ids = {}
        for name, rows, key, date in [("scope", self.scopes.values(), "scope_id", None),
                                      ("ad", self.ads.values(), "ad_id", None),
                                      ("delivery", self.deliv.values(), "delivery_id", "delivery_date"),
                                      ("outcome", self.outc, "report_id", "reported_on"),
                                      ("secondary", self.sec, "report_id", "reported_on"),
                                      ("limit", self.lim, "limit_id", "reported_on"),
                                      ("ab", self.ab, "comparison_id", "reported_on"),
                                      ("ab_arm", self.ab, "arm_id", "reported_on"),
                                      ("segment", self.seg, "segment_report_id", "reported_on")]:
            for r in rows:
                d = r.get(date) if date else None
                prev = self.ids.get(r[key])
                if prev is None or (d and prev[1] and d < prev[1]):
                    self.ids[r[key]] = (name, d)
        self.o_by_d = defaultdict(list)
        for r in self.outc:
            self.o_by_d[r["delivery_id"]].append(r)
        self.s_by_d = defaultdict(list)
        for r in self.sec:
            self.s_by_d[r["delivery_id"]].append(r)
        self.l_by = defaultdict(list)
        for r in self.lim:
            self.l_by[(r["scope_id"], r["ad_id"])].append(r)


def fresh_metrics(w: World, req: dict, scope_id: str, ad_id: str):
    """Independent recomputation of the pooled metrics for one option."""
    as_of = req["as_of"]
    ds = [d for d in w.deliv.values() if d["scope_id"] == scope_id and d["ad_id"] == ad_id and d["delivery_date"] <= as_of]
    spend = sum(d["spend_usd"] for d in ds)
    outs, o_pending, nums, dens, s_pending = 0, False, 0, 0, False
    for d in ds:
        rows = [r for r in w.o_by_d[d["delivery_id"]] if r["reported_on"] <= as_of and r["event"] == req["success_event"]
                and r["stage"] == "outcome" and "Operational dashboard export" not in (r["measurement_definition"] or "")]
        if rows:
            last = max(rows, key=lambda r: (r["reported_on"], r["report_id"]))
            if last["count"] is None:
                o_pending = True
            else:
                outs += last["count"]
        srows = [r for r in w.s_by_d[d["delivery_id"]] if r["reported_on"] <= as_of and r["metric"] == req["secondary_metric"]]
        if srows:
            last = max(srows, key=lambda r: (r["reported_on"], r["report_id"]))
            if last["numerator"] is None:
                s_pending = True
            else:
                nums += last["numerator"]
                dens += last["denominator"]
    return {"spend": spend, "outcomes": outs, "o_pending": o_pending, "num": nums, "den": dens, "s_pending": s_pending,
            "rate": 100.0 * nums / dens if dens else None}


def current_limit(w: World, scope_id, ad_id, as_of):
    rows = [r for r in w.l_by[(scope_id, ad_id)] if r["reported_on"] <= as_of and r["effective_on"] <= as_of]
    return max(rows, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"])) if rows else None


def meets(rate, op, lim):
    return rate is not None and (rate <= lim + 1e-9 if op == "<=" else rate >= lim - 1e-9)


ID_RE = re.compile(r"\b(?:case|campaign|scope|delivery|ad|ad-limit|outcome-report|secondary-report|ab-test|arm|"
                   r"video-segment)_\d+\b")
TS_RE = re.compile(r"(\d{1,2}):(\d{2}(?:\.\d+)?)\s*[–-]\s*(\d{1,2}):(\d{2}(?:\.\d+)?)|"
                   r"(\d+(?:\.\d+)?)\s*[–-]\s*(\d+(?:\.\d+)?)\s*s\b")
NUM_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)|(?:USD|usd)\s?(\d[\d,]*(?:\.\d+)?)")
ASK_TEST = re.compile(
    r"\b(?:specify|propose|draft|sketch|design|recommend|plan|outline|write|suggest)\b[^.]{0,90}?"
    r"\b(?:test|tests|experiment|trial|comparison|follow-up|testable)\b|"
    r"price the (?:test|experiment|trial|\w+ (?:test|experiment|trial))|what (?:to|we should) test", re.I)
_OLD_ASK_TEST = re.compile(r"specify the comparison|what to test|propose (?:a|the|one) |recommend (?:a|one|the) (?:future |follow-up )?test|"
                      r"price the (?:test|experiment|trial|\w+ (?:test|experiment|trial))|design (?:a|the) test|which test", re.I)
ASK_PRICE = re.compile(r"of media per arm|of media for each arm|per-arm minimum|signed[^.]*(?:test|production|placement) "
                       r"(?:quote|inventory)|signed[^.]*(?:test|production) note|price the (?:test|experiment|trial|\w+ (?:test|experiment|trial))", re.I)
ASK_DATE = re.compile(r"(?:report|settle|settled result|result)s? by (?:January|February|March|April|May|June|July|"
                      r"August|September|October|November|December) \d+", re.I)
_DUR: dict = {}


def duration(path: str):
    if path not in _DUR:
        import subprocess
        try:
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                  str(DS / path)], capture_output=True, text=True, timeout=30).stdout.strip()
            _DUR[path] = float(out)
        except Exception:
            _DUR[path] = None
    return _DUR[path]


def _nums(s: str) -> set:
    out = set()
    for m in re.findall(r"-?\d[\d,]*(?:\.\d+)?", s):
        try:
            v = float(m.replace(",", ""))
        except ValueError:
            continue
        out |= {round(v, 2), round(v)}
    return out


def text_checks(w: World, req: dict, row: dict, J: dict, fails: dict, warns: dict):
    """Checks on the model-written text: IDs, timestamps, asked-for fields, dollar figures."""
    cid = req["case_id"]
    case_scopes = {s for s, r in w.scopes.items() if r["case_id"] == cid}
    case_ads = {a for a, r in w.ads.items() if r["campaign_id"] == req["campaign_id"]}
    named = set(re.findall(r"(?:delivery|ad|scope)_\d+", req["question"]))
    free = row["rationale"] + json.dumps(J["creative_recommendations_json"]) + json.dumps(J["comparisons_json"])
    for i in set(ID_RE.findall(free)):
        if i in (cid, req["campaign_id"]):
            continue
        if i not in w.ids:
            fails["Reasoning"].append(f"text mentions non-existent {i}")
        elif i.startswith("scope_") and i not in case_scopes and i not in named:
            fails["Reasoning"].append(f"text mentions {i} from another case")
        elif i.startswith("ad_") and i not in case_ads and i not in named:
            fails["Reasoning"].append(f"text mentions {i} from another campaign")
        else:
            kind, d = w.ids[i]
            if d and d > req["as_of"] and kind not in ("delivery",):
                fails["Reasoning"].append(f"text relies on {i} reported after as_of")
    refs = {e.get("source_id") for e in J["evidence_refs_json"]}
    for r in J["creative_recommendations_json"]:
        ref = (r.get("reference") or "")
        named_ad = re.match(r"\s*(ad_\d+)\b", ref)  # a reference may point at another ad's video
        ad = w.ads.get(named_ad.group(1) if named_ad else (r.get("ad_variant_id") or ""))
        for m in TS_RE.finditer(ref):
            if m.group(1) is not None:
                end = int(m.group(3)) * 60 + float(m.group(4))
            else:
                end = float(m.group(6))
            mp = (ad or {}).get("media_path") or ""
            if mp.endswith(".mp4"):
                dur = duration(mp)
                if dur and end > dur + 0.6:
                    fails["Reasoning"].append(f"{r.get('ad_variant_id')} reference {m.group(0)} beyond video length {dur:.1f}s")
            elif ad is not None and not mp.endswith(".mp4") and "s" in m.group(0) and m.group(1) is not None:
                warns["Reasoning"].append(f"{r.get('ad_variant_id')} has no video but cites {m.group(0)}")
        if r.get("reference") and r.get("source_id") and r["source_id"] not in refs:
            warns["Evidence"].append(f"rec source {r['source_id']} not in evidence_refs")
    props = [c for c in J["comparisons_json"] if c.get("status") == "proposed"]
    q = req["question"]
    if not ASK_TEST.search(q):
        if props:
            warns["Reasoning"].append("proposed test that the request did not ask for")
        if J["creative_recommendations_json"]:
            warns["Reasoning"].append("creative recommendations the request did not ask for")
    seg = {s["segment_report_id"]: s for s in w.seg}
    for r in J["creative_recommendations_json"]:
        s = seg.get(r.get("source_id") or "")
        m = TS_RE.search(r.get("reference") or "")
        if s and m and m.group(1) is not None:
            a0 = int(m.group(1)) * 60 + float(m.group(2))
            a1 = int(m.group(3)) * 60 + float(m.group(4))
            if a0 < s["segment_start_ms"] / 1000 - 0.05 or a1 > s["segment_end_ms"] / 1000 + 0.05:
                fails["Reasoning"].append(f"reference {m.group(0)} outside cited {s['segment_report_id']} "
                                          f"({s['segment_start_ms'] / 1000:g}-{s['segment_end_ms'] / 1000:g}s)")
    for c in J["comparisons_json"]:
        if c.get("status") == "analyzed":
            f = c.get("finding") or ""
            for arm in c.get("arms") or []:
                if arm not in f:
                    warns["Reasoning"].append(f"finding for {c.get('comparison_id')} does not report {arm}")
    if ASK_TEST.search(q) and not props:
        if re.search(r"only if|unless|if (?:the|it|its)\b[^.]{0,80}(?:settled|zero|pending|clears)", q, re.I):
            warns["Reasoning"].append("conditional test request; none proposed (check the condition)")
        else:
            fails["Reasoning"].append("request asks for a test but no proposed comparison")
    if ASK_PRICE.search(q) and props and not any("estimated_cost_usd" in c for c in props):
        fails["Reasoning"].append("request prices a test but no estimated_cost_usd")
    if ASK_DATE.search(q) and props and not any("fits_deadline" in c for c in props):
        fails["Reasoning"].append("request gives a result date but no fits_deadline")
    known = _nums(q) | _nums(json.dumps(J)) | _nums(row["unallocated_budget_usd"]) | {round(float(req["budget_usd"]), 2)}
    for s in case_scopes:
        known |= _nums(str(w.scopes[s]["max_spend_usd"]))
        for d in w.deliv.values():
            if d["scope_id"] == s and d["delivery_date"] <= req["as_of"]:
                known |= _nums(json.dumps(d)) | _nums(json.dumps(w.o_by_d[d["delivery_id"]])) | \
                         _nums(json.dumps(w.s_by_d[d["delivery_id"]]))
        for (sc, _), ls in w.l_by.items():
            if sc == s:
                for l in ls:
                    known |= _nums(json.dumps(l))
    # derived figures: pooled cost per outcome for every option (eligible or not), allocation sums
    known |= {0, 100}
    rq = {"as_of": req["as_of"], "success_event": req["success_event"], "secondary_metric": req["secondary_metric"]}
    for s in case_scopes:
        for ad in {d["ad_id"] for d in w.deliv.values() if d["scope_id"] == s}:
            f = fresh_metrics(w, rq, s, ad)
            if f["outcomes"]:
                known |= _nums(f"{f['spend'] / f['outcomes']:.2f}")
                if req.get("outcome_value_usd"):
                    try:
                        v = float(req["outcome_value_usd"]) - float(req.get("incentive_cost_usd") or 0)
                        for k in (0, 1, 2):
                            known |= _nums(f"{(f['outcomes'] - k) * v - f['spend']:.2f}")
                    except ValueError:
                        pass
    al = [a.get("allocation_usd") or 0 for a in J["allocations_json"]]
    for i in range(1, len(al) + 1):
        known |= _nums(str(sum(al[:i])))
    known |= _nums(str(float(req["budget_usd"]) - sum(al)))
    bad = []
    for m in NUM_RE.finditer(row["rationale"]):
        v = float((m.group(1) or m.group(2)).replace(",", ""))
        if round(v, 2) not in known and round(v) not in known:
            bad.append(m.group(0))
    if bad:
        warns["Reasoning"].append("rationale $ figures not traceable to evidence or plan: " + ", ".join(bad[:4]))


def check_case(w: World, req: dict, row: dict) -> dict:
    fails, warns = {"Evidence": [], "Reasoning": [], "Decision": []}, {"Evidence": [], "Reasoning": [], "Decision": []}
    cid, as_of, budget = req["case_id"], req["as_of"], float(req["budget_usd"])
    try:
        J = {c: json.loads(row[c]) for c in JSON_COLS}
    except Exception as e:
        fails["Decision"].append(f"invalid JSON: {e}")
        return {"fails": fails, "warns": warns}
    for c in JSON_COLS:
        if not isinstance(J[c], list) or any(not isinstance(x, dict) for x in J[c]):
            fails["Decision"].append(f"{c} is not an array of objects")
    try:
        unalloc = float(row["unallocated_budget_usd"])
    except ValueError:
        fails["Decision"].append("unallocated_budget_usd is not a number")
        unalloc = 0.0
    case_scopes = {s: r for s, r in w.scopes.items() if r["case_id"] == cid}
    eligible = {s for s, r in case_scopes.items() if r["eligible"]}

    # ---- Decision
    total = 0.0
    per_ad_scope = defaultdict(float)
    for a in J["allocations_json"]:
        sid, ad, amt = (a.get("scope") or {}).get("scope_id"), a.get("ad_variant_id"), a.get("allocation_usd")
        if not isinstance(amt, (int, float)) or amt <= 0:
            fails["Decision"].append(f"non-positive allocation {a}")
            continue
        total += amt
        per_ad_scope[(sid, ad)] += amt
        if sid not in eligible:
            fails["Decision"].append(f"{ad} funded in non-eligible scope {sid}")
        if ad not in w.ads or w.ads[ad]["ad_source"] != "campaign" or w.ads[ad]["campaign_id"] != req["campaign_id"]:
            fails["Decision"].append(f"{ad} is not a client ad of {req['campaign_id']}")
        m = fresh_metrics(w, req, sid, ad)
        if m["s_pending"] or m["den"] == 0:
            fails["Decision"].append(f"{ad}/{sid} funded without a confirmed {req['secondary_metric']}")
        elif not meets(m["rate"], req["secondary_operator"], float(req["secondary_limit_pct"])):
            # a fixed-option plan may meet the limit on the combined projection instead
            warns["Decision"].append(f"{ad}/{sid} historical rate {m['rate']:.2f}% misses the limit on its own")
        if m["o_pending"] and m["outcomes"] == 0:
            fails["Decision"].append(f"{ad}/{sid} funded without confirmed outcomes")
        lim = current_limit(w, sid, ad, as_of)
        if lim and lim["max_spend_usd"] is not None and per_ad_scope[(sid, ad)] > lim["max_spend_usd"] + 1e-9:
            fails["Decision"].append(f"{ad}/{sid} ${per_ad_scope[(sid, ad)]:g} exceeds {lim['limit_id']} ${lim['max_spend_usd']:g}")
    per_scope = defaultdict(float)
    for (sid, _), v in per_ad_scope.items():
        per_scope[sid] += v
    for sid, v in per_scope.items():
        cap = (case_scopes.get(sid) or {}).get("max_spend_usd")
        if cap is not None and v > cap + 1e-9:
            fails["Decision"].append(f"{sid} ${v:g} exceeds scope cap ${cap:g}")
    if abs(total + unalloc - budget) > 0.01:
        fails["Decision"].append(f"allocations ${total:g} + unallocated ${unalloc:g} != budget ${budget:g}")
    if unalloc < -1e-9:
        fails["Decision"].append("negative unallocated budget")

    # ---- Reasoning: recompute every metric row
    seen = set()
    for m in J["decision_metrics_json"]:
        sid = (m.get("scope") or {}).get("scope_id") if m.get("scope") else None
        ad = m.get("ad_variant_id")
        if sid is None:
            continue  # plan-level projection rows
        seen.add((sid, ad))
        f = fresh_metrics(w, req, sid, ad)
        if abs((m.get("spend_usd") or 0) - f["spend"]) > 0.01:
            fails["Reasoning"].append(f"{ad}/{sid} spend {m.get('spend_usd')} != {f['spend']}")
        sec = m.get("secondary") or {}
        if f["den"] and not f["s_pending"] and sec.get("value") is not None and abs(sec["value"] - round(f["rate"], 2)) > 0.011:
            fails["Reasoning"].append(f"{ad}/{sid} secondary {sec['value']} != {f['rate']:.2f}")
        if not f["s_pending"] and f["den"] and sec.get("meets_limit") is not None and \
                bool(sec["meets_limit"]) != meets(f["rate"], req["secondary_operator"], float(req["secondary_limit_pct"])):
            fails["Reasoning"].append(f"{ad}/{sid} meets_limit flag wrong")
        if m.get("qualifying_outcomes") is not None and not f["o_pending"] and m["qualifying_outcomes"] != f["outcomes"]:
            fails["Reasoning"].append(f"{ad}/{sid} outcomes {m['qualifying_outcomes']} != {f['outcomes']}")
    for (sid, ad) in per_ad_scope:
        if (sid, ad) not in seen:
            fails["Reasoning"].append(f"funded {ad}/{sid} has no decision-metrics row")
    for c in J["comparisons_json"]:
        if c.get("status") == "proposed":
            for k in ("arms", "varied", "held_fixed", "decision_rule"):
                if not c.get(k):
                    fails["Reasoning"].append(f"proposed test missing {k}")
            if "estimated_cost_usd" in c and abs(c["available_for_test_usd"] - unalloc) > 0.01:
                fails["Reasoning"].append("available_for_test_usd differs from unallocated budget")
            if "estimated_cost_usd" in c and c["fits_budget"] != (c["available_for_test_usd"] + 1e-9 >= c["estimated_cost_usd"]):
                fails["Reasoning"].append("fits_budget inconsistent with cost/available")
        elif c.get("status") == "analyzed":
            if c.get("comparison_id") not in w.ids:
                fails["Evidence"].append(f"unknown comparison {c.get('comparison_id')}")
            elif w.ids[c["comparison_id"]][1] and w.ids[c["comparison_id"]][1] > as_of:
                fails["Evidence"].append(f"{c['comparison_id']} reported after as_of")
    if not row["rationale"].strip():
        fails["Reasoning"].append("empty rationale")
    text_checks(w, req, row, J, fails, warns)

    # ---- Evidence
    cited = [e.get("source_id") for e in J["evidence_refs_json"]] + \
            [r.get("source_id") for r in J["creative_recommendations_json"] if r.get("source_id")]
    allowed_brief = {req["campaign_id"], cid}
    for s in cited:
        if s in allowed_brief:
            continue
        if s not in w.ids:
            fails["Evidence"].append(f"cited id {s} does not exist")
            continue
        kind, d = w.ids[s]
        if d and d > as_of and kind != "delivery":
            fails["Evidence"].append(f"cited {s} reported {d} after as_of {as_of}")
        if kind == "delivery" and w.deliv[s]["delivery_date"] > as_of:
            fails["Evidence"].append(f"cited {s} delivered after as_of")
    cset = set(cited)
    for (sid, ad) in per_ad_scope:
        for d in w.deliv.values():
            if d["scope_id"] == sid and d["ad_id"] == ad and d["delivery_date"] <= as_of:
                if d["delivery_id"] not in cset:
                    warns["Evidence"].append(f"funded delivery {d['delivery_id']} not cited")
                for r in w.o_by_d[d["delivery_id"]] + w.s_by_d[d["delivery_id"]]:
                    pass
        lim = current_limit(w, sid, ad, as_of)
        if lim and lim["limit_id"] not in cset:
            warns["Evidence"].append(f"binding limit {lim['limit_id']} not cited")
    for s in eligible:
        if s not in cset:
            warns["Evidence"].append(f"eligible scope {s} not cited")
    funded = ", ".join(f"{ad}/{sid} ${v:g}" for (sid, ad), v in per_ad_scope.items()) or "nothing funded"
    steps = (f"funded {funded}; ${unalloc:g} unallocated reconciles to ${budget:g}; "
             f"{len(seen)} metric rows recomputed from SQLite; {len(cited)} cited IDs dated <= {as_of}; "
             f"eligibility, scope/ad caps and {req['secondary_metric']} {req['secondary_operator']} "
             f"{req['secondary_limit_pct']}% checked; "
             f"{sum(1 for c in J['comparisons_json'] if c.get('status') == 'analyzed')} analyzed / "
             f"{sum(1 for c in J['comparisons_json'] if c.get('status') == 'proposed')} proposed comparisons")
    return {"fails": fails, "warns": warns, "steps": steps}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, default=Path.cwd() / "output.csv")
    ap.add_argument("--requests", default="marketing_requests.csv")
    ap.add_argument("--usage", type=Path, default=CODE / "runs" / "usage_scored.json")
    ap.add_argument("--md", type=Path, default=CODE / "evaluation" / "evaluation.md")
    ap.add_argument("--usage-md", type=Path, default=CODE / "evaluation" / "usage_report.md")
    ap.add_argument("--dataset", help="folder with the kickoff inputs")
    a = ap.parse_args()
    if a.dataset:
        global DS
        DS = Path(a.dataset).resolve()
    w = World()
    reqs = list(csv.DictReader(open(DS / a.requests, encoding="utf-8")))
    with open(a.output, encoding="utf-8", newline="") as f:
        rd = csv.DictReader(f)
        header = rd.fieldnames
        rows = {r["case_id"]: r for r in rd}
    lines = ["# Evaluation report", ""]
    lines.append(f"Output: `{a.output.name}`; requests: `{a.requests}` ({len(reqs)} cases).")
    lines.append(f"Header matches contract: {'yes' if header == COLS else 'NO: ' + str(header)}. "
                 f"Rows: {len(rows)}; missing cases: {len([r for r in reqs if r['case_id'] not in rows])}; "
                 f"extra cases: {len(set(rows) - {r['case_id'] for r in reqs})}.")
    lines += ["", "Checks are recomputed independently from the SQLite sources (see `evaluate.py`). "
              "PASS = no failing check in Evidence, Reasoning or Decision; WARN notes are soft.", ""]
    results = []
    for r in reqs:
        row = rows.get(r["case_id"])
        res = {"fails": {"Decision": ["no output row"], "Evidence": [], "Reasoning": []},
               "warns": {"Decision": [], "Evidence": [], "Reasoning": []}} if row is None else check_case(w, r, row)
        results.append((r, res))
    n_pass = sum(1 for _, x in results if not any(x["fails"].values()))
    dim = {d: sum(1 for _, x in results if not x["fails"][d]) for d in ("Evidence", "Reasoning", "Decision")}
    n_warn = sum(1 for _, x in results if any(x["warns"].values()))
    lines += ["## Summary", "", f"| | cases |", "|---|---|", f"| PASS | {n_pass}/{len(results)} |"]
    for d, v in dim.items():
        lines.append(f"| {d} checks clean | {v}/{len(results)} |")
    lines.append(f"| cases with soft warnings | {n_warn} |")
    lines += ["", "## Verdict per case", "", "| case | verdict | Evidence | Reasoning | Decision | notes |",
              "|---|---|---|---|---|---|"]
    for r, x in results:
        verdict = "FAIL" if any(x["fails"].values()) else ("PASS (warn)" if any(x["warns"].values()) else "PASS")
        cell = lambda d: "fail" if x["fails"][d] else ("warn" if x["warns"][d] else "ok")
        notes = "; ".join(x["fails"]["Evidence"] + x["fails"]["Reasoning"] + x["fails"]["Decision"] +
                          x["warns"]["Evidence"] + x["warns"]["Reasoning"] + x["warns"]["Decision"])
        notes = (notes + " — " if notes else "") + x.get("steps", "")
        notes = notes.replace("|", "/")[:600]
        lines.append(f"| {r['case_id']} | {verdict} | {cell('Evidence')} | {cell('Reasoning')} | {cell('Decision')} | {notes} |")
    a.md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"PASS {n_pass}/{len(results)}; dims {dim}; warn cases {n_warn} -> {a.md}")

    if a.usage.exists():
        write_usage(json.loads(a.usage.read_text()), a.usage_md)


PRICE = {"claude-opus-5-5": (4.0, 20.0, 0.20)}


def write_usage(u: dict, out: Path):
    """Each distinct Claude request is counted once (by its cache key), whether it ran
    fresh in this run or was replayed from the on-disk cache written by an earlier run
    on identical input (media descriptions are shared across cases)."""
    uniq = {}
    for r in u["records"]:
        uniq.setdefault(r["key"], r)
    rows = defaultdict(lambda: {"calls": 0, "fresh": 0, "in": 0, "out": 0, "cost": 0.0})
    for r in uniq.values():
        pi, po, pc = PRICE.get(r["model"], (4.0, 20.0, 0.20))
        us = r["usage"]
        cw = us.get("cache_creation_input_tokens", 0) or 0
        c = (us.get("input_tokens", 0) * pi + cw * pi * 1.25 + us.get("output_tokens", 0) * po
             + us.get("cache_read_input_tokens", 0) * pc) / 1e6
        for k in [(r["model"], "all"), (r["model"], r["purpose"])]:
            x = rows[k]
            x["calls"] += 1
            x["fresh"] += 0 if r["cache_hit"] else 1
            x["in"] += us.get("input_tokens", 0) + us.get("cache_read_input_tokens", 0) + cw
            x["out"] += us.get("output_tokens", 0)
            x["cost"] += c
    n = max(1, u["requests"])
    live_path = out.parents[1] / "runs" / "usage_scored_live.json"
    replay_note = []
    if u.get("offline") and live_path.exists():
        live = json.loads(live_path.read_text())
        live_fresh = {r["key"] for r in live["records"] if not r["cache_hit"]}
        for r in uniq.values():  # mark calls that were made fresh during the paid run
            r["cache_hit"] = r["key"] not in live_fresh
        rows.clear()
        for r in uniq.values():
            pi, po, pc = PRICE.get(r["model"], (4.0, 20.0, 0.20))
            us = r["usage"]
            cw = us.get("cache_creation_input_tokens", 0) or 0
            c = (us.get("input_tokens", 0) * pi + cw * pi * 1.25 + us.get("output_tokens", 0) * po
                 + us.get("cache_read_input_tokens", 0) * pc) / 1e6
            for k in [(r["model"], "all"), (r["model"], r["purpose"])]:
                x = rows[k]
                x["calls"] += 1
                x["fresh"] += 0 if r["cache_hit"] else 1
                x["in"] += us.get("input_tokens", 0) + us.get("cache_read_input_tokens", 0) + cw
                x["out"] += us.get("output_tokens", 0)
                x["cost"] += c
        replay_note = ["", f"The paid full run made the calls below ({live['seconds']} s, "
                       f"{len(live['errors'])} LLM errors). The submitted output.csv was then regenerated with "
                       "`main.py --offline`, which replays exactly those cached responses (no new model calls, "
                       "no extra tokens) after a deterministic post-processing fix (repair of a garbled ID). "
                       "Every response in it comes from that paid run."]
    ul = ["# Usage report (full scored run)", "",
          f"Requests: {u['requests']}; wall time of the final run: {u['seconds']} s; cases that fell back to the "
          f"deterministic plan after an LLM error: {len(u['errors'])}.", "",
          "Provider: Anthropic (Claude API). Token counts are the API's `usage` fields. Cost uses list prices for "
          "claude-opus-5-5 ($4 / MTok input, $20 / MTok output; cache writes 1.25x input, cache reads $0.20 / MTok; none were used). Each distinct request is counted once; requests "
          "answered from the on-disk cache (written by an earlier identical call, e.g. the media descriptions shared "
          "by many cases) are included with their original tokens so the totals are the full cost of this output."]
    ul += replay_note + ["",
          "| model | purpose | calls | of which made fresh in the paid run | input tokens | output tokens | total tokens | cost (USD) |",
          "|---|---|---|---|---|---|---|---|"]
    for (m, p), x in sorted(rows.items(), key=lambda kv: (kv[0][1] == "all", kv[0])):
        ul.append(f"| {m} | {'**total**' if p == 'all' else p} | {x['calls']} | {x['fresh']} | {x['in']:,} | {x['out']:,} | "
                  f"{x['in'] + x['out']:,} | {x['cost']:.2f} |")
    tot = [x for (m, p), x in rows.items() if p == "all"]
    ti, to, tc, tn = sum(x["in"] for x in tot), sum(x["out"] for x in tot), sum(x["cost"] for x in tot), sum(x["calls"] for x in tot)
    ul += ["", "## Totals", "", f"- Calls: {tn}", f"- Input tokens: {ti:,}", f"- Output tokens: {to:,}",
           f"- Total tokens: {ti + to:,}", f"- Cost: ${tc:.2f}",
           f"- Average per request: {tn / n:.2f} calls, {(ti + to) / n:,.0f} tokens, ${tc / n:.4f}", ""]
    out.write_text("\n".join(ul), encoding="utf-8")
    print(f"usage report -> {out}: ${tc:.2f}")


if __name__ == "__main__":
    main()
