"""Deterministic decision core: per (scope, ad) metrics at the cutoff, the
eligibility/limit gate, and the allocator. No model calls."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .constraints import Constraints, parse
from .data import Store

NON_QUALIFYING_DEFS = ("Operational dashboard export",)


def _f(x):
    return None if x in (None, "") else float(x)


@dataclass
class Request:
    case_id: str
    campaign_id: str
    question: str
    as_of: str
    decision_deadline: str
    budget: float
    objective: str
    success_event: str
    outcome_value: float | None
    incentive_cost: float | None
    secondary_metric: str
    operator: str
    limit: float

    @classmethod
    def from_row(cls, r: dict) -> "Request":
        return cls(
            case_id=r["case_id"], campaign_id=r["campaign_id"], question=r["question"],
            as_of=r["as_of"], decision_deadline=r["decision_deadline"],
            budget=float(r["budget_usd"] or 0), objective=r["objective"],
            success_event=r["success_event"], outcome_value=_f(r["outcome_value_usd"]),
            incentive_cost=_f(r["incentive_cost_usd"]), secondary_metric=r["secondary_metric"],
            operator=r["secondary_operator"], limit=float(r["secondary_limit_pct"]),
        )


@dataclass
class Option:
    """One client ad in one scope, with evidence pooled across its deliveries."""
    scope: dict
    ad_id: str
    deliveries: list[dict]
    spend: float = 0.0
    outcomes: int | None = None
    outcome_status: str = "unavailable"
    outcome_refs: list[dict] = field(default_factory=list)
    sec_num: int | None = None
    sec_den: int | None = None
    sec_status: str = "unavailable"
    sec_refs: list[dict] = field(default_factory=list)
    ad_limit: dict | None = None
    unit_value: float | None = None
    reasons: list[str] = field(default_factory=list)  # why it is not fundable

    @property
    def scope_id(self):
        return self.scope["scope_id"]

    @property
    def scope_cap(self):
        """None means the scope itself sets no cap."""
        cap = self.scope.get("max_spend_usd")
        return None if cap is None else float(cap)

    @property
    def cpo(self):
        if self.outcome_status != "confirmed" or not self.outcomes:
            return None
        return self.spend / self.outcomes

    @property
    def sec_rate(self):
        if self.sec_status != "confirmed" or not self.sec_den:
            return None
        return 100.0 * self.sec_num / self.sec_den

    def meets(self, req: Request):
        r = self.sec_rate
        if r is None:
            return None
        r = round(r, 9)
        return r <= req.limit if req.operator == "<=" else r >= req.limit

    def net_per_outcome(self, req: Request):
        v = self.unit_value if self.unit_value is not None else req.outcome_value
        if v is None:
            return None
        return v - (req.incentive_cost or 0)

    def score(self, req: Request):
        """Higher is better. None when the primary metric is not usable."""
        if self.outcome_status != "confirmed" or self.outcomes is None or self.spend <= 0:
            return None
        if req.objective == "cost_per_outcome":
            return None if not self.outcomes else -self.spend / self.outcomes
        if req.objective == "max_confirmed_outcomes":
            return self.outcomes / self.spend
        if req.objective == "net_value":
            v = self.net_per_outcome(req)
            return None if v is None else (self.outcomes * v - self.spend) / self.spend
        raise ValueError(req.objective)

    def projected_outcomes(self, amount: float, floor: bool):
        if self.outcomes is None or self.spend <= 0:
            return None
        x = amount * self.outcomes / self.spend
        return math.floor(x + 1e-9) if floor else x

    @property
    def fundable(self):
        return not self.reasons


def _latest(reports):
    return max(reports, key=lambda r: (r["reported_on"], r.get("report_id", ""))) if reports else None


def _combine(statuses):
    if not statuses:
        return "unavailable"
    if all(s == "confirmed" for s in statuses):
        return "confirmed"
    if "pending" in statuses:
        return "pending"
    return "unavailable"


@dataclass
class Analysis:
    req: Request
    cons: Constraints
    options: list[Option]
    limits_seen: list[dict]


def analyze(store: Store, req: Request) -> Analysis:
    scopes = store.get_scopes(req.case_id)
    limits_seen = [l for s in scopes for l in store.get_limits(s["scope_id"], req.as_of)]
    cons = parse(req.question, req.as_of, limits_seen)

    opts: dict[tuple, Option] = {}
    for scope in scopes:
        for d in store.get_deliveries(scope["scope_id"], req.as_of):
            ad = store.get_ad(d["ad_id"])
            if not ad or ad["ad_source"] != "campaign":
                continue
            key = (scope["scope_id"], d["ad_id"])
            opts.setdefault(key, Option(scope=scope, ad_id=d["ad_id"], deliveries=[])).deliveries.append(d)

    for o in opts.values():
        _fill_metrics(store, req, cons, o)
        _gate(req, cons, o)
    return Analysis(req, cons, list(opts.values()), limits_seen)


def _fill_metrics(store, req, cons, o: Option):
    o.spend = round(sum(d["spend_usd"] for d in o.deliveries), 2)
    outs, num, den, ost, sst = 0, 0, 0, [], []
    for d in o.deliveries:
        reps = [r for r in store.get_outcomes(d["delivery_id"], req.as_of)
                if r["event"] == req.success_event and r["stage"] == "outcome"
                and not (r["measurement_definition"] or "").startswith(NON_QUALIFYING_DEFS)]
        rep = _latest(reps)
        if rep is None:
            ost.append("unavailable")
        else:
            o.outcome_refs.append(rep)
            if rep["count"] is None:
                ost.append("pending")
            else:
                ost.append("confirmed")
                outs += rep["count"]

        sreps = [r for r in store.get_secondary(d["delivery_id"], req.as_of) if r["metric"] == req.secondary_metric]
        srep = _latest(sreps)
        if srep is not None and srep["numerator"] is None and cons.last_numeric_secondary:
            srep = _latest([r for r in sreps if r["numerator"] is not None]) or srep
        if srep is None:
            sst.append("unavailable")
        else:
            o.sec_refs.append(srep)
            if srep["numerator"] is None:
                sst.append("pending" if srep["settles_on"] else "unavailable")
            elif not srep["denominator"]:
                sst.append("unavailable")
            else:
                sst.append("confirmed")
                num += srep["numerator"]
                den += srep["denominator"]
    o.outcome_status = _combine(ost)
    o.outcomes = outs if o.outcome_status == "confirmed" else None
    o.sec_status = _combine(sst)
    if o.sec_status == "confirmed":
        o.sec_num, o.sec_den = num, den

    lims = [dict(l, report_id=l["limit_id"]) for l in store.get_limits(o.scope_id, req.as_of)
            if l["ad_id"] == o.ad_id and l["effective_on"] <= req.as_of]
    o.ad_limit = _latest(sorted(lims, key=lambda l: l["effective_on"]))
    if lims:
        o.ad_limit = max(lims, key=lambda l: (l["effective_on"], l["reported_on"], l["limit_id"]))
    o.unit_value = cons.unit_values.get(o.ad_id)


def _gate(req, cons, o: Option):
    if not o.scope.get("eligible"):
        o.reasons.append("scope not eligible")
    if o.scope_cap is not None and o.scope_cap <= 0:
        o.reasons.append("scope has no spend room")
    if o.outcome_status != "confirmed":
        o.reasons.append(f"primary outcome {o.outcome_status}")
    if o.sec_status != "confirmed":
        o.reasons.append(f"secondary metric {o.sec_status}")
    elif o.meets(req) is False:
        o.reasons.append("secondary limit missed")
    if o.ad_limit is not None and ((o.ad_limit["max_spend_usd"] or 0) <= 0 or o.ad_limit["remaining_capacity"] == 0):
        o.reasons.append("ad limit allows no spend")
    if cons.min_outcomes is not None and o.outcomes is not None and o.outcomes < cons.min_outcomes:
        o.reasons.append(f"fewer than {cons.min_outcomes} confirmed outcomes")
    if req.objective == "net_value" and o.net_per_outcome(req) is None:
        o.reasons.append("no unit value for net contribution")


@dataclass
class Plan:
    allocations: list[tuple[Option, float]]
    unallocated: float
    mode: str
    projections: dict = field(default_factory=dict)  # (scope, ad) -> projected outcomes / value


def apply_creative_verdicts(an: Analysis, verdicts: list[dict]):
    """Block options whose creative fails the binding placement requirement."""
    by_key = {(o.scope_id, o.ad_id): o for o in an.options}
    for v in verdicts:
        o = by_key.get((v.get("scope_id"), v.get("ad_variant_id")))
        if o is not None and v.get("verdict") == "non_compliant":
            src = v.get("requirement_source_id") or "placement requirement"
            o.reasons.append(f"creative fails {src}: {v.get('explanation', '').strip()}")


def allocate(an: Analysis) -> Plan:
    req, cons = an.req, an.cons
    from . import fixed_options
    fx = fixed_options.parse(req.question)
    if fx:
        return _allocate_fixed(an, *fx)
    if cons.whole_blocks or (cons.single_choice and req.objective in ("net_value", "max_confirmed_outcomes")
                             and any(o.ad_limit for o in an.options)):
        return _allocate_block(an)
    return _allocate_greedy(an)


def _allocate_greedy(an: Analysis) -> Plan:
    req, cons = an.req, an.cons
    ranked = sorted((o for o in an.options if o.fundable and o.score(req) is not None),
                    key=lambda o: (-o.score(req), -(o.outcomes or 0), o.scope_id, o.ad_id))
    if req.objective == "net_value":
        ranked = [o for o in ranked if o.score(req) > 0]
    if cons.single_choice:
        ranked = ranked[:1]
    room = {o.scope_id: (math.inf if o.scope_cap is None else o.scope_cap) for o in an.options}
    shared = [[c, c.amount] for c in cons.shared_caps]
    left = req.budget
    allocs = []
    for o in ranked:
        cap = room[o.scope_id]
        if o.ad_limit is not None:
            cap = min(cap, float(o.ad_limit["max_spend_usd"]))
        for sc in shared:
            if o.ad_id in sc[0].ads:
                cap = min(cap, sc[1])
        amt = math.floor(min(cap, left) + 1e-9)
        if amt <= 0:
            continue
        allocs.append((o, float(amt)))
        room[o.scope_id] -= amt
        for sc in shared:
            if o.ad_id in sc[0].ads:
                sc[1] -= amt
        left -= amt
    return Plan(allocs, round(left, 2), "greedy")


def _allocate_fixed(an: Analysis, opts, rules) -> Plan:
    from . import fixed_options
    req = an.req
    eligible = [o for o in an.options if o.scope.get("eligible")]
    scope_of_market = {}
    for o in eligible:
        scope_of_market.setdefault(o.scope.get("region"), o.scope_id)
    room = {o.scope_id: (math.inf if o.scope_cap is None else o.scope_cap) for o in eligible}
    ad_cap = {(o.scope_id, o.ad_id): float(o.ad_limit["max_spend_usd"]) for o in eligible if o.ad_limit}
    best, evaluated = fixed_options.solve(opts, rules, budget=req.budget, limit_pct=req.limit, operator=req.operator,
                                          room=room, ad_cap=ad_cap, scope_of_market=scope_of_market)
    by_key = {(o.scope_id, o.ad_id): o for o in an.options}
    allocs = []
    if best:
        for market, ad, spend, _ in best["lines"]:
            o = by_key.get((scope_of_market[market], ad))
            allocs.append((o, float(spend)))
    left = req.budget - sum(a for _, a in allocs)
    return Plan(allocs, round(left, 2), "fixed_options", {"fixed_options": evaluated, "chosen": best})


def _allocate_block(an: Analysis) -> Plan:
    """Indivisible signed blocks: pick at most one, at its full price."""
    req, cons = an.req, an.cons
    best, best_key, proj = None, None, {}
    for o in an.options:
        if not o.fundable or o.ad_limit is None:
            continue
        price = float(o.ad_limit["max_spend_usd"])
        if price > req.budget + 1e-9 or (o.scope_cap is not None and price > o.scope_cap + 1e-9):
            continue
        n = o.projected_outcomes(price, floor=True)
        if req.objective == "net_value":
            v = o.net_per_outcome(req)
            val = round(n * v - price, 2)
            proj[(o.scope_id, o.ad_id)] = {"price": price, "projected_outcomes": n, "net_value": val}
            key = (val, n)
            if val <= 0:
                continue
        elif req.objective == "max_confirmed_outcomes":
            proj[(o.scope_id, o.ad_id)] = {"price": price, "projected_outcomes": n}
            key = (n, -price)
        else:
            proj[(o.scope_id, o.ad_id)] = {"price": price, "projected_outcomes": n}
            key = (-(price / n) if n else -math.inf, n)
        if best_key is None or key > best_key:
            best, best_key = o, key
    if best is None:
        return Plan([], round(req.budget, 2), "block", proj)
    price = float(best.ad_limit["max_spend_usd"])
    return Plan([(best, price)], round(req.budget - price, 2), "block", proj)
