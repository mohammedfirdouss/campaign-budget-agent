"""Turns an Analysis + Plan into the eight output columns. Fully deterministic:
the LLM layer (agent/llm.py) may later replace the narrative fields, but every
number here comes from the engine."""
from __future__ import annotations

import datetime as dt
import json
import re

from .data import Store
from .engine import Analysis, Option, Plan, Request

OUTPUT_COLUMNS = [
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
]


def _num(x, nd=2):
    if x is None:
        return None
    r = round(float(x), nd)
    return int(r) if r == int(r) else r


def _pct(num, den):
    return _num(100.0 * num / den) if den else None


def _d(s):
    return dt.date.fromisoformat(s).strftime("%b %-d")


def metric_row(req: Request, o: Option) -> dict:
    if req.objective == "cost_per_outcome":
        prim = {"name": "cost_per_outcome", "unit": "USD", "value": _num(o.cpo)}
    elif req.objective == "max_confirmed_outcomes":
        prim = {"name": "max_confirmed_outcomes", "unit": "count", "value": o.outcomes}
    else:
        v = o.net_per_outcome(req)
        val = None if (v is None or o.outcomes is None) else _num(o.outcomes * v - o.spend)
        prim = {"name": "net_value", "unit": "USD", "value": val}
    prim["status"] = o.outcome_status if prim["value"] is not None or o.outcome_status != "confirmed" else "unavailable"
    if o.outcome_status == "confirmed" and req.objective == "cost_per_outcome" and not o.outcomes:
        prim["status"] = "unavailable"  # zero outcomes: cost per outcome undefined
    sec = {
        "name": req.secondary_metric, "unit": "percent", "value": _num(o.sec_rate),
        "status": o.sec_status, "limit": _num(req.limit), "operator": req.operator,
        "meets_limit": o.meets(req),
        "numerator": o.sec_num if o.sec_status == "confirmed" else None,
        "denominator": o.sec_den if o.sec_status == "confirmed" else None,
    }
    return {
        "ad_variant_id": o.ad_id, "scope": {"scope_id": o.scope_id},
        "spend_usd": _num(o.spend), "qualifying_outcomes": o.outcomes,
        "primary": prim, "secondary": sec,
    }


def _pool(store: Store, req: Request, delivery_ids: list[str]) -> dict:
    spend, outs, num, den, pending = 0.0, 0, 0, 0, []
    for did in delivery_ids:
        d = store.deliveries.get(did)
        if not d:
            continue
        spend += d["spend_usd"]
        o = [r for r in store.get_outcomes(did, req.as_of) if r["event"] == req.success_event and r["stage"] == "outcome"]
        o = max(o, key=lambda r: r["reported_on"]) if o else None
        if o is None or o["count"] is None:
            pending.append(f"{did} outcome")
        else:
            outs += o["count"]
        s = [r for r in store.get_secondary(did, req.as_of) if r["metric"] == req.secondary_metric]
        s = max(s, key=lambda r: r["reported_on"]) if s else None
        if s is None or s["numerator"] is None or not s["denominator"]:
            pending.append(f"{did} {req.secondary_metric}")
        else:
            num += s["numerator"]
            den += s["denominator"]
    return {"spend": spend, "outcomes": outs, "sec_num": num, "sec_den": den, "pending": pending}


def analyzed_comparisons(store: Store, an: Analysis) -> list[dict]:
    req = an.req
    case_dids = {d["delivery_id"] for o in an.options for d in o.deliveries}
    for s in store.get_scopes(req.case_id):
        case_dids |= {d["delivery_id"] for d in store.get_deliveries(s["scope_id"], req.as_of)}
    comp_ids = sorted({r["comparison_id"] for did in case_dids for r in store.get_ab(did, req.as_of)})
    out = []
    for cid in comp_ids:
        rows = store.get_comparison(cid, req.as_of)
        arms = {}
        for r in rows:
            arms.setdefault(r["arm_id"], []).append(r)
        parts, arm_res = [], {}
        for arm, rs in sorted(arms.items()):
            res = _pool(store, req, [r["delivery_id"] for r in rs])
            ad = store.deliveries.get(rs[0]["delivery_id"], {}).get("ad_id")
            cpo = res["spend"] / res["outcomes"] if res["outcomes"] else None
            rate = _pct(res["sec_num"], res["sec_den"])
            arm_res[arm] = (cpo, rate, res)
            ok = None if rate is None else (rate <= req.limit if req.operator == "<=" else rate >= req.limit)
            parts.append(
                f"{arm} ({ad}, {', '.join(r['delivery_id'] for r in rs)}): ${_num(res['spend'])} spend, "
                f"{res['outcomes']} qualifying outcomes"
                + (f" (${_num(cpo)} each)" if cpo else "")
                + (f", {req.secondary_metric} {rate}% ({res['sec_num']}/{res['sec_den']})" if rate is not None else ", secondary pending")
                + ("" if ok is None else (", meets limit" if ok else ", misses limit"))
                + (f"; pending: {', '.join(res['pending'])}" if res["pending"] else "")
            )
        first = rows[0]
        # language: compare each arm's ad-copy language with its audience's language setting
        from . import language
        lang = {}
        for arm, rs in sorted(arms.items()):
            d = store.deliveries.get(rs[0]["delivery_id"], {})
            ad = store.get_ad(d.get("ad_id")) or {}
            lang[arm] = language.check(ad.get("ad_copy"), store.scopes.get(d.get("scope_id"), {}))
        copy_langs = {v["copy_language"] for v in lang.values()}
        lang_note = None
        if len(copy_langs) > 1 or any(v["matches"] is False for v in lang.values()):
            lang_note = "; ".join(f"{a}: copy {v['copy_language']}, audience setting {v['audience_language']}"
                                  + ("" if v["matches"] is not False else " (mismatch)") for a, v in lang.items())
        out.append({
            "status": "analyzed",
            "comparison_id": cid,
            "arms": sorted(arms),
            "varied": [first["changed_element"]],
            "held_fixed": [first["held_fixed"]],
            "assignment": first["assignment_method"],
            "finding": "; ".join(parts) + "." + (f" Language check: {lang_note}." if lang_note else ""),
            **({"language_check": lang} if lang_note else {}),
            "arm_results": {
                arm: {"spend_usd": _num(r[2]["spend"]), "qualifying_outcomes": r[2]["outcomes"],
                      "cost_per_outcome": _num(r[0]), "secondary_rate_pct": r[1],
                      "secondary_counts": [r[2]["sec_num"], r[2]["sec_den"]], "pending": r[2]["pending"]}
                for arm, r in arm_res.items()
            },
        })
    return out


PRIMARY_PHRASE = {"cost_per_outcome": "cost per qualifying outcome falls",
                  "max_confirmed_outcomes": "confirmed qualifying outcomes per dollar rise",
                  "net_value": "net contribution per ad dollar rises"}


def default_test(an: Analysis) -> dict:
    req = an.req
    return {"status": "proposed", "comparison_id": None,
            "arms": ["current creative", "edited creative"],
            "varied": ["one creative element"],
            "held_fixed": ["audience", "placement", "offer", "CTA", "spend per arm", "dates"],
            "decision_rule": f"Switch if {PRIMARY_PHRASE[req.objective]} and {req.secondary_metric} stays "
                             f"{req.operator} {_num(req.limit)}% once both arms settle."}


def merge_tests(an: Analysis, narr: dict | None, feas: list[dict] | None) -> list[dict]:
    """Proposed tests: design text from Claude, every number from testplan."""
    from .testplan import best_slot
    designs = (narr or {}).get("proposed_tests") or []
    if not designs and feas:
        designs = [default_test(an)]
    out = []
    for d in designs:
        t = {"status": "proposed", "comparison_id": None, "arms": d["arms"], "varied": d["varied"],
             "held_fixed": d["held_fixed"], "decision_rule": d["decision_rule"]}
        if d.get("scope_id"):
            t["scope"] = {"scope_id": d["scope_id"]}
        if feas:
            pick = None
            if d.get("slot"):
                pick = next((f for f in feas if f["slot"] == d["slot"]), None)
            pick = pick or best_slot(feas)
            for k, v in pick.items():
                if k not in ("slot", "source_id"):
                    t[k] = v
            if len(feas) > 1:
                t["slot"] = pick["slot"]
                t["slot_options"] = feas
            t["cost_basis"] = pick.get("source_id")
        out.append(t)
    return out


def evidence_refs(store: Store, an: Analysis, plan: Plan, comps: list[dict], extra: list[dict] | None = None,
                  known: set | None = None) -> list[dict]:
    req = an.req
    refs = [{"source_id": req.case_id,
             "detail": f"Budget ${_num(req.budget)}, objective {req.objective}, {req.secondary_metric} "
                       f"{req.operator} {_num(req.limit)}%, evidence cutoff {req.as_of}."}]
    brief = store.get_brief(req.campaign_id)
    if brief:
        refs.append({"source_id": req.campaign_id, "detail": f"Campaign brief ({brief['path']})."})
    funded = {(o.scope_id, o.ad_id) for o, _ in plan.allocations}
    seen_scopes = set()
    for o in sorted(an.options, key=lambda o: (o.scope_id, o.ad_id)):
        if not o.scope.get("eligible"):
            continue
        if o.scope_id not in seen_scopes:
            seen_scopes.add(o.scope_id)
            cap = o.scope_cap
            refs.append({"source_id": o.scope_id,
                         "detail": f"Eligible {o.scope.get('region') or o.scope.get('country')} placement "
                                   f"({o.scope.get('channel')}, {o.scope.get('os')}); "
                                   + ("no scope cap." if cap is None else f"spend cap ${_num(cap)}.")})
        for r in o.outcome_refs:
            refs.append({"source_id": r["report_id"],
                         "detail": f"{o.ad_id} in {o.scope_id}: " + (
                             f"{r['count']} {req.success_event}, reported {r['reported_on']}."
                             if r["count"] is not None else
                             f"outcome pending at cutoff (settles {r['settles_on']}).")})
        for r in o.sec_refs:
            refs.append({"source_id": r["report_id"],
                         "detail": f"{o.ad_id} in {o.scope_id}: " + (
                             f"{r['numerator']} of {r['denominator']} over {r['window_days']} days."
                             if r["numerator"] is not None else
                             f"{req.secondary_metric} pending at cutoff (settles {r['settles_on']}).")})
        if o.ad_limit:
            refs.append({"source_id": o.ad_limit["limit_id"],
                         "detail": f"{o.ad_id} in {o.scope_id} limited to ${_num(o.ad_limit['max_spend_usd'])} "
                                   f"from {o.ad_limit['effective_on']}."})
        if (o.scope_id, o.ad_id) in funded:
            for d in o.deliveries:
                refs.append({"source_id": d["delivery_id"],
                             "detail": f"{o.ad_id} ran in {o.scope_id} on {d['delivery_date']}: ${_num(d['spend_usd'])} spend, "
                                       f"{d['impressions']} impressions, {d['clicks']} clicks."})
    for c in comps:
        if c.get("comparison_id"):
            refs.append({"source_id": c["comparison_id"], "detail": "Completed comparison: " + c["varied"][0][:160]})
    for e in extra or []:
        if known is None or e["source_id"] in known:
            refs.append({"source_id": e["source_id"], "detail": e["detail"]})
    out, seen = [], set()
    for r in refs:
        if r["source_id"] not in seen:
            seen.add(r["source_id"])
            out.append(r)
    return out


def rationale(an: Analysis, plan: Plan) -> str:
    req = an.req
    bits = []
    if plan.allocations:
        parts = [f"${_num(a)} to {o.ad_id} in {o.scope.get('region') or o.scope_id} ({o.scope_id})" for o, a in plan.allocations]
        bits.append("Fund " + "; ".join(parts) + ".")
        o = plan.allocations[0][0]
        m = metric_row(req, o)
        bits.append(f"{o.ad_id} leads on {m['primary']['name']} ({m['primary']['value']}) with "
                    f"{req.secondary_metric} {m['secondary']['value']}% against the {req.operator} {_num(req.limit)}% limit.")
    else:
        bits.append("No eligible option clears the cutoff evidence, the caps and the secondary limit, so nothing is funded.")
    blocked = [o for o in an.options if o.scope.get("eligible") and o.reasons]
    if blocked:
        why = {}
        for o in blocked:
            why.setdefault(o.reasons[0].split(":")[0], []).append(o.ad_id)
        bits.append("Excluded: " + "; ".join(f"{', '.join(sorted(set(v)))} ({k})" for k, v in why.items()) + ".")
    if plan.unallocated > 0:
        bits.append(f"${_num(plan.unallocated)} stays unallocated because caps or evidence do not support more spend.")
    return " ".join(bits)


def _mmss(ms: int) -> str:
    s = ms / 1000.0
    m, sec = int(s // 60), s - 60 * int(s // 60)
    return f"{m:02d}:{int(sec):02d}" if abs(sec - round(sec)) < 1e-9 else f"{m:02d}:{sec:04.1f}"


def _segment_reference(store, sid):
    for rows in store.segments_by_delivery.values():
        for s in rows:
            if s["segment_report_id"] == sid:
                return f"{_mmss(s['segment_start_ms'])}–{_mmss(s['segment_end_ms'])}"
    return None


_ID = re.compile(r"\b(case|campaign|scope|delivery|ad|ad-limit|outcome-report|secondary-report|ab-test|arm|"
                 r"video-segment)_(\d+)\b")


def _repair_ids(text: str, known: set) -> str:
    """Fix a model-garbled ID (e.g. 'ad_471' for 'ad-limit_471') when exactly one retrieved ID
    shares its number; anything else unknown is left for the evaluator to flag."""
    if not known:
        return text

    def fix(m):
        if m.group(0) in known:
            return m.group(0)
        cands = [k for k in known if k.endswith("_" + m.group(2))]
        return cands[0] if len(cands) == 1 else m.group(0)
    return _ID.sub(fix, text)


def _clean_recs(recs, known, store):
    out = []
    for r in recs or []:
        if (r.get("source_id") or "").startswith("video-segment_") and r["source_id"] in known:
            exact = _segment_reference(store, r["source_id"])
            if exact:  # the cited segment's own bounds, measured from the start of the linked video
                r = dict(r, reference=exact)
        ad = r.get("ad_variant_id")
        if ad is not None and ad not in store.ads:
            ad = None
        rec = {"ad_variant_id": ad, "element": r["element"], "action": r["action"],
               "proposed_change": r["proposed_change"]}
        if r.get("reference"):
            rec["reference"] = r["reference"]
        rec["reason"] = r["reason"]
        if r.get("source_id") and r["source_id"] in known:
            rec["source_id"] = r["source_id"]
        out.append(rec)
    return out


def build_row(store: Store, an: Analysis, plan: Plan, *, gate_info: dict | None = None, narr: dict | None = None,
              pack: dict | None = None, feas: list[dict] | None = None, comps: list[dict] | None = None) -> tuple[dict, dict]:
    from .creative import known_ids
    req = an.req
    allocs = [{"ad_variant_id": o.ad_id, "scope": {"scope_id": o.scope_id}, "allocation_usd": _num(a)}
              for o, a in plan.allocations]
    metrics = [metric_row(req, o) for o in sorted(an.options, key=lambda o: (o.scope_id, o.ad_id))
               if o.scope.get("eligible")]
    for m in metrics:
        p = plan.projections.get((m["scope"]["scope_id"], m["ad_variant_id"]))
        if p:
            m["projection"] = {**p, "status": "projected", "method": "price x historical outcomes per dollar, rounded down"}
    if plan.mode == "fixed_options" and plan.projections.get("chosen"):
        ch = plan.projections["chosen"]
        funded = {(o.scope_id, o.ad_id) for o, _ in plan.allocations}
        for m in metrics:
            if (m["scope"]["scope_id"], m["ad_variant_id"]) in funded:
                m["projection"] = {"booking": "+".join(ch["options"]), "status": "projected",
                                   "plan_qualifying_outcomes": ch["outcomes"],
                                   "plan_secondary_value": ch["rate_pct"], "plan_secondary_counts": [ch["uninstalls"], ch["installs"]],
                                   "plan_meets_limit": True,
                                   "method": "signed fixed booking option, combined across funded markets"}
    comps = comps if comps is not None else analyzed_comparisons(store, an)
    known = known_ids(pack) if pack else set()
    interp = {c["comparison_id"]: c for c in (narr or {}).get("comparison_interpretations", [])}
    for c in comps:
        ci = interp.get(c.get("comparison_id"))
        if ci:
            c["design_note"] = {"varied": c["varied"][0], "held_fixed": c["held_fixed"][0]}
            if ci.get("varied"):
                c["varied"] = ci["varied"]
            if ci.get("held_fixed"):
                c["held_fixed"] = ci["held_fixed"]
            c["finding"] = c["finding"] + " " + ci["interpretation"]
    from .asks import asks_test, max_tests
    if asks_test(req.question):
        comps = comps + merge_tests(an, narr, feas)[:max_tests(req.question)]

    recs = _clean_recs((narr or {}).get("creative_recommendations"), known, store)[:max_tests(req.question)] \
        if asks_test(req.question) else []
    extra = list((narr or {}).get("extra_evidence") or [])
    for r in recs:
        if r.get("source_id") and r.get("reference"):
            extra.append({"source_id": r["source_id"], "detail": f"{r['element']}: {r['reference']}"})
    # ads the recommendations or comparisons talk about, and records the question names (e.g. peer extracts)
    talked = set(re.findall(r"\bad_\d+\b", json.dumps(recs) + json.dumps(comps)))
    if re.search(r"\b(copy|message|messages|wording|caption|headline|creative|still|image|video|sentence)\b", req.question, re.I):
        talked |= {o.ad_id for o, _ in plan.allocations}  # the request asks about the funded creative itself
    for ad_id in sorted(talked):
        ad = store.get_ad(ad_id)
        if ad and (ad["campaign_id"] == req.campaign_id):
            extra.append({"source_id": ad_id, "detail": f"{ad['ad_source']} creative: \"{(ad['ad_copy'] or '')[:100]}\", "
                                                        f"CTA {ad['cta']}, media {ad['media_path'] or 'none (text only)'}."})
    # every record our own text relies on must be cited (only IDs the case actually retrieved)
    text = (narr or {}).get("rationale", "") + json.dumps(recs) + json.dumps(comps)
    for i in sorted(set(re.findall(r"\b(?:ad|delivery|video-segment|ad-limit|outcome-report|secondary-report)_\d+\b", text))):
        if known and i not in known:
            continue
        if i.startswith("delivery_"):
            d = store.deliveries.get(i)
            if d and d["delivery_date"] <= req.as_of:
                extra.append({"source_id": i, "detail": f"{d['ad_id']} in {d['scope_id']} on {d['delivery_date']}: "
                                                        f"${_num(d['spend_usd'])} spend, {d['clicks']} clicks."})
        elif i.startswith("video-segment_"):
            for rows in store.segments_by_delivery.values():
                for s in rows:
                    if s["segment_report_id"] == i and s["reported_on"] <= req.as_of:
                        extra.append({"source_id": i, "detail": f"{_mmss(s['segment_start_ms'])}–{_mmss(s['segment_end_ms'])}: "
                                                                f"{s['playbacks_at_start']}→{s['playbacks_at_end']} playbacks, "
                                                                f"{s['cta_clicks']} CTA clicks."})
    # every played segment of a video ad we recommend changing or keeping (eligible scopes, by the cutoff)
    rec_ads = {r["ad_variant_id"] for r in recs if r.get("ad_variant_id")}
    for o in an.options:
        if o.ad_id in rec_ads and o.scope.get("eligible"):
            for d in o.deliveries:
                for s in store.get_segments(d["delivery_id"], req.as_of):
                    per100 = (f", {100.0 * s['cta_clicks'] / s['playbacks_at_start']:.2f} per 100 playbacks"
                              if s["cta_clicks"] is not None and s["playbacks_at_start"] else "")
                    extra.append({"source_id": s["segment_report_id"],
                                  "detail": f"{_mmss(s['segment_start_ms'])}–{_mmss(s['segment_end_ms'])} in "
                                            f"{d['delivery_id']}: {s['playbacks_at_start']} playbacks at start, "
                                            f"{s['playbacks_at_end']} at end, {s['cta_clicks']} CTA clicks{per100}."})
    # a peer the request brings up: cite its ad and deliveries as a benchmark-only reference
    for ad in store.ads.values():
        if ad["ad_source"] == "peer" and ad["campaign_id"] == req.campaign_id and \
                re.search(r"peer|competitor|" + re.escape(ad["brand"] or "@@"), req.question, re.I):
            extra.append({"source_id": ad["ad_id"], "detail": f"Peer {ad['brand']} creative: \"{(ad['ad_copy'] or '')[:100]}\"."})
            for d in store.deliveries.values():
                if d["ad_id"] == ad["ad_id"] and d["delivery_date"] <= req.as_of:
                    sc = store.scopes.get(d["scope_id"], {})
                    extra.append({"source_id": d["delivery_id"],
                                  "detail": f"Peer {ad['brand']} delivery on {d['delivery_date']} "
                                            f"({sc.get('region') or sc.get('country') or d['scope_id']}); benchmark only if "
                                            f"goal, audience and measurement window match."})
    # deliveries behind options our text discusses but cannot fund (ineligible scopes, peer ads)
    named_ids = set(re.findall(r"\b(?:ad|scope)_\d+\b", text))
    funded_keys = {(o.scope_id, o.ad_id) for o, _ in plan.allocations}
    for o in an.options:
        only_option = sum(1 for x in an.options if x.ad_id == o.ad_id and x.scope.get("eligible")) == 1
        place_named = o.scope_id in named_ids or bool(o.scope.get("region") and o.scope["region"] in text) or \
            (only_option and o.scope.get("eligible"))
        if o.scope.get("eligible") and (o.scope_id, o.ad_id) not in funded_keys and o.ad_id in named_ids and place_named:
            for d in o.deliveries:
                extra.append({"source_id": d["delivery_id"],
                              "detail": f"{o.ad_id} ran in {o.scope_id} on {d['delivery_date']}: ${_num(d['spend_usd'])} "
                                        f"spend (not funded: {o.reasons[0] if o.reasons else 'ranked below funded options'})."})
        if not o.scope.get("eligible") and o.ad_id in named_ids and place_named:
            for d in o.deliveries:
                extra.append({"source_id": d["delivery_id"],
                              "detail": f"{o.ad_id} ran in {o.scope.get('region') or o.scope_id} ({o.scope_id}, not eligible) "
                                        f"on {d['delivery_date']}: ${_num(d['spend_usd'])} spend, {d['clicks']} clicks."})
    for ad_id in sorted(i for i in named_ids if i.startswith("ad_")):
        ad = store.get_ad(ad_id)
        if ad and ad["ad_source"] == "peer":
            for d in store.deliveries.values():
                if d["ad_id"] == ad_id and d["delivery_date"] <= req.as_of and (not known or d["delivery_id"] in known):
                    extra.append({"source_id": d["delivery_id"], "detail": f"Peer {ad['brand']} delivery of {ad_id} on "
                                                                           f"{d['delivery_date']}; benchmark only, not fundable."})
    for did in sorted(set(re.findall(r"\bdelivery_\d+\b", req.question))):
        d = store.deliveries.get(did)
        if d and d["delivery_date"] <= req.as_of:
            ad = store.get_ad(d["ad_id"]) or {}
            extra.append({"source_id": did, "detail": f"Named in the request: {ad.get('ad_source', '')} ad {d['ad_id']} "
                                                      f"in {d['scope_id']} on {d['delivery_date']}."})
    for v in (gate_info or {}).get("verdicts", []):
        if v.get("requirement_source_id"):
            extra.append({"source_id": v["requirement_source_id"],
                          "detail": f"Placement requirement check for {v['ad_variant_id']} in {v['scope_id']}: "
                                    f"{v['verdict']} ({v['evidence'][:160]})"})
    for f in feas or []:
        if f.get("source_id", "question") != "question":
            extra.append({"source_id": f["source_id"], "detail": f"Test terms for the {f['slot']}."})
    refs = evidence_refs(store, an, plan, comps, extra, known or None)

    rat = _repair_ids((narr or {}).get("rationale") or rationale(an, plan), known)

    row = {
        "case_id": req.case_id,
        "allocations_json": allocs,
        "unallocated_budget_usd": _num(plan.unallocated),
        "decision_metrics_json": metrics,
        "creative_recommendations_json": recs,
        "comparisons_json": comps,
        "evidence_refs_json": refs,
        "rationale": rat,
    }
    trace = {
        "case_id": req.case_id,
        "request": req.__dict__,
        "constraints": an.cons.to_dict(),
        "retrieved": {
            "brief": (store.get_brief(req.campaign_id) or {}).get("path"),
            "scopes": [s["scope_id"] for s in store.get_scopes(req.case_id)],
            "limits_visible": [l["limit_id"] for l in an.limits_seen],
            "options": [{
                "scope_id": o.scope_id, "ad_id": o.ad_id, "eligible_scope": bool(o.scope.get("eligible")),
                "deliveries": [d["delivery_id"] for d in o.deliveries],
                "outcome_reports": [r["report_id"] for r in o.outcome_refs],
                "secondary_reports": [r["report_id"] for r in o.sec_refs],
                "spend": o.spend, "outcomes": o.outcomes, "outcome_status": o.outcome_status,
                "sec": [o.sec_num, o.sec_den], "sec_status": o.sec_status,
                "ad_limit": o.ad_limit and o.ad_limit["limit_id"], "reasons": o.reasons,
            } for o in an.options],
            "comparisons": [c.get("comparison_id") for c in comps if c.get("comparison_id")],
            "known_ids": sorted(known),
        },
        "creative_gate": gate_info,
        "test_feasibility": feas,
        "plan": {"mode": plan.mode, "allocations": allocs, "unallocated": plan.unallocated,
                 "projections": {(k if isinstance(k, str) else f"{k[0]}|{k[1]}"): v for k, v in plan.projections.items()}},
        "narrative": narr,
    }
    return row, trace


def serialize(row: dict) -> dict:
    out = {}
    for k in OUTPUT_COLUMNS:
        v = row[k]
        out[k] = json.dumps(v, ensure_ascii=False, separators=(",", ":")) if k.endswith("_json") else v
    return out
