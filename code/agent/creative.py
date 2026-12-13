"""Claude layer: (1) placement-requirement gate, (2) per-case narrative.

The gate runs before allocation and can only REMOVE options (non-compliant
creative). The narrative runs after allocation and writes creative
recommendations, proposed-test design text, comparison interpretation and the
rationale. Neither call can change a dollar amount or a metric: those stay in
engine.py / testplan.py, and every ID the model cites is checked against the
evidence the case actually retrieved.
"""
from __future__ import annotations

import json
import re

from . import language, llm, media
from .data import Store
from .engine import Analysis, Plan
from .asks import asks_test, max_tests
from .llm import B, S, arr, nullable, obj

BOILERPLATE = re.compile(
    r"^(Provisional (allocation|clearance)|Updated operations approval|Next release for|Current approved ceiling|"
    r"Placement approval for this variant and segment\.$|Current signed spend clearance for this placement\.$|"
    r"Earlier provisional|Next allocation window|Approved local backup capacity|Revised placement clearance|"
    r"Signed placement clearance for the current rollout\.|Signed Northeast rollout clearance|Signed indivisible booking|"
    r"Signed account finance terms|Next-cycle finance revision|Earlier provisional booking quote|"
    r"Boston operations cleared|The available stock supports only|The dealer (can support|on this route)|"
    r"Provisional accelerated quote|Next roster refresh|Both slots attach)")
CREATIVE_CUE = re.compile(
    r"requires|must|needs|Keep |show|visible|retain|render|footage|clip|caption|button|wording|crop|image|video|"
    r"still|artwork|excluded|does not satisfy|names the other|caption-only|text-only|motion|played|opening|frame|"
    r"cover|thumbnail|label|destination|overlay|sound", re.I)
QUESTION_REQ = re.compile(r"[^.]*(?:requires the shipped creative|approval requires|must (?:show|display|keep|use)|"
                          r"needs to retain|must be displayed|works without sound)[^.]*\.", re.I)


def _segments(store: Store, did: str, as_of: str) -> list[dict]:
    return store.get_segments(did, as_of)


def _window(segs: list[dict]):
    return (min(s["segment_start_ms"] for s in segs), max(s["segment_end_ms"] for s in segs)) if segs else None


def requirement_items(store: Store, an: Analysis) -> list[dict]:
    req = an.req
    items = []
    for o in an.options:
        if not o.scope.get("eligible") or o.ad_limit is None:
            continue
        r = (o.ad_limit.get("reason") or "").strip()
        if r and not BOILERPLATE.match(r) and CREATIVE_CUE.search(r):
            items.append({"source_id": o.ad_limit["limit_id"], "scope_id": o.scope_id, "ad_variant_id": o.ad_id,
                          "effective_on": o.ad_limit["effective_on"], "text": r})
        # A note that cross-references another sign-off or a later/earlier one is context too.
    for m in QUESTION_REQ.findall(req.question):
        items.append({"source_id": req.case_id, "scope_id": None, "ad_variant_id": None,
                      "effective_on": req.as_of, "text": m.strip()})
    return items


def _ad_card(store: Store, an: Analysis, o, describe=True) -> dict:
    ad = store.get_ad(o.ad_id)
    segs = [s for d in o.deliveries for s in _segments(store, d["delivery_id"], an.req.as_of)]
    win = _window(segs)
    desc = media.describe(ad["media_path"], offline=False) if (describe and ad["media_path"]) else None
    ab = [r for d in o.deliveries for r in store.get_ab(d["delivery_id"], an.req.as_of)]
    return {
        "ad_variant_id": o.ad_id, "scope_id": o.scope_id, "region": o.scope.get("region"),
        "channel": o.scope.get("channel"), "os": o.scope.get("os"), "language": o.scope.get("language"),
        "ad_copy": ad["ad_copy"], "cta": ad["cta"], "media_path": ad["media_path"] or None,
        "played_window_ms": list(win) if win else None,
        "language_check": language.check(ad["ad_copy"], o.scope),
        "segment_ids": [s["segment_report_id"] for s in segs],
        "creative": media.compact(desc, win),
        "ab_arm_notes": [{"comparison_id": r["comparison_id"], "arm_id": r["arm_id"],
                          "changed_element": r["changed_element"], "held_fixed": r["held_fixed"]} for r in ab],
    }


GATE_SYSTEM = (
    "You are the creative-compliance checker for a media-buying agent. For each candidate ad in a placement, decide "
    "whether its creative, as it would actually ship, satisfies the binding placement requirements. Judge only against "
    "the requirement texts given, the ad copy, the CTA label, and the creative description (for video, the portion "
    "marked [PLAYED] is what ran in that placement when a played window is given). A text-only ad has no image or "
    "video. Verdicts: compliant; compliant_after_required_edit (the requirement itself specifies a render/crop/edit "
    "that the existing asset can satisfy, e.g. a cleared crop, and nothing excluded remains); non_compliant; "
    "no_creative_requirement (the requirements do not constrain the creative of this ad). When the requirement text "
    "says a different/next placement or a not-yet-effective note, ignore it. Cite the exact copy line, timestamp or "
    "image detail that decides the verdict."
)
GATE_SCHEMA = obj({"verdicts": arr(obj({
    "ad_variant_id": S, "scope_id": S,
    "verdict": {"type": "string", "enum": ["compliant", "compliant_after_required_edit", "non_compliant",
                                           "no_creative_requirement"]},
    "requirement_source_id": nullable(S),
    "evidence": S,
    "explanation": S,
    "must_keep_visible": S,
}))})


def gate(store: Store, an: Analysis, offline=False) -> tuple[list[dict], list[dict]]:
    items = requirement_items(store, an)
    if not items:
        return [], []
    cands = [o for o in an.options if o.scope.get("eligible") and not any(
        r.startswith(("scope", "primary", "secondary metric")) for r in o.reasons)]
    if not cands:
        return [], items
    pack = {
        "question": an.req.question,
        "as_of": an.req.as_of,
        "requirements": items,
        "candidates": [_ad_card(store, an, o) for o in cands],
    }
    out = llm.call_json("creative_gate", GATE_SYSTEM,
                        [{"type": "text", "text": json.dumps(pack, ensure_ascii=False, indent=1)}],
                        GATE_SCHEMA, effort="medium", case_id=an.req.case_id, offline=offline)
    valid = {(o.scope_id, o.ad_id) for o in cands}
    verdicts = [v for v in out["verdicts"] if (v["scope_id"], v["ad_variant_id"]) in valid]
    return verdicts, items


# ---------------------------------------------------------------- narrative
NARR_SYSTEM = (
    "You write the explanation layer of a campaign budget plan for a marketing agency. The allocation, metrics, "
    "completed-test arithmetic and test feasibility numbers are already computed and FINAL: quote them, never change "
    "or recompute them. Write like the agency's worked answers: short, concrete, no filler.\n"
    "1. rationale: 2-3 short sentences, at most 50 words (the worked answers average 30). Lead with the decision; "
    "answer each sub-question in a clause, not a paragraph. Say what to fund (or hold) and why it fits the goal, budget "
    "and secondary limit; answer each specific sub-question the request asks with the provided numbers (derived "
    "what-if values are precomputed); name what blocks excluded options and what would change the plan. If "
    "limits_not_yet_effective exist, say they start after the cutoff/deadline and do not fund this plan.\n"
    "2. comparison_interpretations, one per completed comparison: 'varied' and 'held_fixed' as short labels (2-6 "
    "words each, e.g. 'video versus text only', 'copy', 'CTA', 'audience', 'spend'), and a 1-2 sentence "
    "interpretation: what changed, how both metrics moved, whether it changes the recommendation.\n"
    "3. Only when deliverables.creative_and_test is true (otherwise return empty lists): exactly one proposed test "
    "(more only if deliverables.max_tests allows and the request asks) and exactly ONE creative recommendation: the "
    "change being tested, with reference = the timestamp, image detail or copy line that motivates it. Anchor the test on the funded or winning ad and change ONE element; when a completed comparison changed "
    "several things at once, the follow-up isolates the claimed element on the winner. When the request asks to "
    "draft or test a sentence, write the improved sentence itself (sharpen it with the specific instruction the "
    "evidence supports; do not just delete it). For video, the change usually moves or adopts the strongest element: use segment_ranking (each "
    "segment's 'shows' says what is on screen). source_id and reference point at the segment whose content you "
    "would move or keep (the evidence for the new element, e.g. the best CTA-per-100 shot), not the window being "
    "replaced; credit an element only when a "
    "comparison isolates it, otherwise call it a hypothesis. Arms: short names under 8 words (e.g. 'A: current "
    "verification sentence', 'B: expected-output check sentence'). decision_rule: one sentence naming the primary "
    "metric and the secondary limit with its operator, plus 'keep A if unclear'. Recommendation fields under 30 "
    "words; 'reference' is the exact timestamp, image detail or copy line.\n"
    "Peer ads are ideas, not funding candidates; use peer results as a benchmark only if goal, audience and "
    "measurement window are comparable, otherwise say why not. For a language comparison, check both the ad copy "
    "language and the audience language setting. Only cite source IDs that appear in the evidence pack."
)
NARR_SCHEMA = obj({
    "creative_recommendations": arr(obj({
        "ad_variant_id": nullable(S), "element": S,
        "action": {"type": "string", "enum": ["keep", "edit", "make", "test"]},
        "proposed_change": S, "reference": nullable(S), "reason": S, "source_id": nullable(S),
    })),
    "proposed_tests": arr(obj({
        "arms": arr(S), "varied": arr(S), "held_fixed": arr(S), "decision_rule": S,
        "scope_id": nullable(S), "base_ad_variant_id": nullable(S), "slot": nullable(S),
    })),
    "comparison_interpretations": arr(obj({"comparison_id": S, "varied": arr(S), "held_fixed": arr(S),
                                           "interpretation": S})),
    "rationale": S,
    "extra_evidence": arr(obj({"source_id": S, "detail": S})),
})


def _shows(desc, a_ms, b_ms) -> str | None:
    """What is on screen during a segment window, from the cached video description."""
    if not desc or desc.get("kind") != "video":
        return None
    a, b = a_ms / 1000, b_ms / 1000
    hits = [f"{sc['visual']} (text: {sc['on_screen_text']})" for sc in desc["scenes"] if sc["end_s"] > a and sc["start_s"] < b]
    return " / ".join(hits)[:400] or None


def what_ifs(req, o) -> dict:
    """Deterministic derived numbers questions often ask for."""
    d = {}
    if o.sec_den:
        n, den, lim = o.sec_num, o.sec_den, req.limit
        if req.operator == "<=":
            d["max_failures_within_limit"] = int((lim / 100.0) * den + 1e-9)
            d["rate_if_one_more_failure_pct"] = round(100.0 * (n + 1) / den, 2)
            d["meets_with_one_more"] = 100.0 * (n + 1) / den <= lim + 1e-9
            d["rate_if_two_more_failures_pct"] = round(100.0 * (n + 2) / den, 2)
            d["cushion_pp"] = round(lim - 100.0 * n / den, 2)
        else:
            d["rate_if_one_success_fails_pct"] = round(100.0 * (n - 1) / den, 2)
            d["meets_with_one_fewer_success"] = 100.0 * (n - 1) / den >= lim - 1e-9
            d["gap_pp"] = round(100.0 * n / den - lim, 2)
            d["complement_rate_pct"] = round(100.0 - 100.0 * n / den, 2)
    if o.outcomes is not None and o.spend:
        d["outcomes_per_100_usd"] = round(100.0 * o.outcomes / o.spend, 2)
        if o.outcomes:
            d["cost_per_outcome_usd"] = round(o.spend / o.outcomes, 2)
        v = o.net_per_outcome(req)
        if v is not None:
            d["net_contribution_usd"] = round(o.outcomes * v - o.spend, 2)
            d["net_per_ad_dollar"] = round((o.outcomes * v - o.spend) / o.spend, 4)
            d["net_if_one_outcome_reversed_usd"] = round((o.outcomes - 1) * v - o.spend, 2)
    return d


def _funnel(store, o, as_of):
    rows = []
    for d in o.deliveries:
        for r in store.get_outcomes(d["delivery_id"], as_of):
            rows.append({"report_id": r["report_id"], "event": r["event"], "stage": r["stage"], "count": r["count"],
                         "reported_on": r["reported_on"], "settles_on": r["settles_on"],
                         "definition": r["measurement_definition"]})
    return rows


def evidence_pack(store: Store, an: Analysis, plan: Plan, verdicts, items, comps, tests_feas, extra_refs) -> dict:
    req = an.req
    brief = store.get_brief(req.campaign_id)
    opts = []
    for o in sorted(an.options, key=lambda o: (o.scope_id, o.ad_id)):
        card = _ad_card(store, an, o, describe=bool(o.scope.get("eligible")))
        segs = []
        ad = store.get_ad(o.ad_id)
        desc = media.describe(ad["media_path"]) if (o.scope.get("eligible") and ad["media_path"]
                                                    and ad["media_path"].endswith(".mp4")) else None
        for d in o.deliveries:
            for s in _segments(store, d["delivery_id"], req.as_of):
                segs.append({"id": s["segment_report_id"], "delivery_id": d["delivery_id"],
                             "window": f"{s['segment_start_ms'] / 1000:.1f}-{s['segment_end_ms'] / 1000:.1f}s",
                             "playbacks_start": s["playbacks_at_start"], "playbacks_end": s["playbacks_at_end"],
                             "retained_pct": round(100.0 * s["playbacks_at_end"] / s["playbacks_at_start"], 1) if s["playbacks_at_start"] else None,
                             "cta_clicks": s["cta_clicks"],
                             "cta_per_100_playbacks": round(100.0 * s["cta_clicks"] / s["playbacks_at_start"], 2)
                             if s["cta_clicks"] is not None and s["playbacks_at_start"] else None,
                             "shows": _shows(desc, s["segment_start_ms"], s["segment_end_ms"])})
        opts.append({
            **card,
            "eligible_scope": bool(o.scope.get("eligible")),
            "audience": o.scope.get("audience"), "age_band": o.scope.get("age_band"),
            "scope_cap_usd": o.scope.get("max_spend_usd"),
            "deliveries": [{"delivery_id": d["delivery_id"], "date": d["delivery_date"], "spend": d["spend_usd"],
                            "impressions": d["impressions"], "clicks": d["clicks"], "video_starts": d["video_starts"]}
                           for d in o.deliveries],
            "spend": o.spend, "qualifying_outcomes": o.outcomes, "outcome_status": o.outcome_status,
            "secondary": {"num": o.sec_num, "den": o.sec_den, "status": o.sec_status,
                          "rate_pct": None if o.sec_rate is None else round(o.sec_rate, 2), "meets": o.meets(req)},
            "ad_limit": o.ad_limit and {"id": o.ad_limit["limit_id"], "max_spend_usd": o.ad_limit["max_spend_usd"],
                                        "effective_on": o.ad_limit["effective_on"], "note": o.ad_limit["reason"]},
            "excluded_because": o.reasons,
            "derived": what_ifs(req, o),
            "reports": _funnel(store, o, req.as_of),
            "segments": segs,
        })
    future_limits = [{"id": l["limit_id"], "ad": l["ad_id"], "scope": l["scope_id"], "max_spend_usd": l["max_spend_usd"],
                      "effective_on": l["effective_on"], "note": l["reason"]}
                     for l in an.limits_seen if l["effective_on"] > req.as_of]
    return {
        "request": {k: v for k, v in req.__dict__.items()},
        "brief": brief["text"] if brief else None,
        "constraints": an.cons.to_dict(),
        "plan": {
            "mode": plan.mode,
            "allocations": [{"ad_variant_id": o.ad_id, "scope_id": o.scope_id, "usd": a} for o, a in plan.allocations],
            "unallocated_usd": plan.unallocated,
            "projections": {(k if isinstance(k, str) else f"{k[0]}|{k[1]}"): v for k, v in plan.projections.items()},
        },
        "options": opts,
        "placement_requirements": items,
        "creative_gate_verdicts": verdicts,
        "limits_not_yet_effective": future_limits,
        "completed_comparisons": comps,
        "test_feasibility": tests_feas,
        "deliverables": {"creative_and_test": asks_test(req.question), "max_tests": max_tests(req.question)},
        "segment_ranking": sorted(
            [dict(s, ad_variant_id=o["ad_variant_id"], scope_id=o["scope_id"]) for o in opts for s in o["segments"]
             if s["cta_per_100_playbacks"] is not None],
            key=lambda s: -s["cta_per_100_playbacks"])[:8],
        "peer_and_reference_records": extra_refs,
    }


def reference_records(store: Store, an: Analysis) -> list[dict]:
    """Deliveries named in the question (peer/archive extracts) and peer ads for the campaign."""
    req = an.req
    out = []
    for did in sorted(set(re.findall(r"delivery_\d+", req.question))):
        d = store.deliveries.get(did)
        if not d:
            continue
        ad = store.get_ad(d["ad_id"])
        sc = store.scopes.get(d["scope_id"], {})
        desc = media.describe(ad["media_path"]) if ad and ad["media_path"] else None
        out.append({
            "delivery": d, "ad": {k: ad[k] for k in ("ad_id", "ad_source", "brand", "ad_copy", "cta", "media_path")},
            "scope": {k: sc.get(k) for k in ("scope_id", "case_id", "country", "region", "audience", "channel", "os",
                                             "language", "age_band", "eligible")},
            "reports": [dict(r) for r in store.get_outcomes(did, req.as_of)],
            "secondary": [dict(r) for r in store.get_secondary(did, req.as_of)],
            "creative": media.compact(desc),
        })
    peers = [a for a in store.ads.values() if a["ad_source"] == "peer" and a["campaign_id"] == req.campaign_id]
    for a in peers:
        if any(r["ad"]["ad_id"] == a["ad_id"] for r in out):
            continue
        if re.search(r"peer|competitor|" + re.escape(a["brand"]), req.question, re.I):
            pdel = [d for d in store.deliveries.values() if d["ad_id"] == a["ad_id"] and d["delivery_date"] <= req.as_of]
            out.append({"ad": {k: a[k] for k in ("ad_id", "ad_source", "brand", "ad_copy", "cta", "media_path")},
                        "creative": media.compact(media.describe(a["media_path"]) if a["media_path"] else None),
                        "deliveries": [{"delivery": d, "scope": {k: store.scopes.get(d["scope_id"], {}).get(k) for k in
                                                                 ("region", "audience", "channel", "language")},
                                        "reports": [dict(r) for r in store.get_outcomes(d["delivery_id"], req.as_of)]}
                                       for d in pdel]})
    return out


def narrate(store: Store, an: Analysis, plan: Plan, verdicts, items, comps, tests_feas, offline=False) -> tuple[dict, dict]:
    refs = reference_records(store, an)
    pack = evidence_pack(store, an, plan, verdicts, items, comps, tests_feas, refs)
    out = llm.call_json("narrative", NARR_SYSTEM,
                        [{"type": "text", "text": json.dumps(pack, ensure_ascii=False, default=str)}],
                        NARR_SCHEMA, effort="medium", case_id=an.req.case_id, offline=offline)
    return out, pack


def known_ids(pack: dict) -> set[str]:
    """Every ID the case retrieved; citations outside this set are dropped."""
    s = json.dumps(pack, default=str)
    return set(re.findall(r"\b(?:case|campaign|scope|delivery|ad|ad-limit|outcome-report|secondary-report|ab-test|"
                          r"arm|video-segment)_\d+\b", s))
