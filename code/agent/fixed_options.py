"""Fixed booking menus ("The signed media plan offers three fixed booking options").

Each option is a set of (market, ad, spend, projected outcomes, installs,
uninstalls) lines that cannot be prorated. We enumerate every non-overlapping
combination, keep those inside budget, scope caps, current ad caps and the
secondary limit (combined, plus any per-market cap), and pick the one with the
most projected outcomes (ties: lower spend)."""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field


@dataclass
class Line:
    market: str
    ad_id: str
    spend: float
    outcomes: int
    installs: int | None = None
    uninstalls: int | None = None


@dataclass
class FixedOption:
    name: str
    lines: list[Line] = field(default_factory=list)


def parse(question: str) -> tuple[list[FixedOption], dict] | None:
    if "fixed booking options" not in question:
        return None
    opts = []
    for m in re.finditer(r"([A-Z][\w\- ]+?): spend \$(\d+(?:\.\d+)?) on (ad_\d+) in ([A-Z][\w ]+?) for (\d+) qualifying \w+ "
                         r"from (\d+) installs with (\d+) expected uninstall", question):
        name, spend, ad, market, outs, inst, unin = m.groups()
        opts.append(FixedOption(name.strip(), [Line(market.strip(), ad, float(spend), int(outs), int(inst), int(unin))]))
    m = re.search(r"([A-Z][\w\- ]+?): spend \$(\d+(?:\.\d+)?) on ([A-Z][\w ]+?) (ad_\d+) for (\d+) qualifying \w+ and "
                  r"\$(\d+(?:\.\d+)?) on ([A-Z][\w ]+?) (ad_\d+) for (\d+)", question)
    if m:
        name, s1, mk1, a1, o1, s2, mk2, a2, o2 = m.groups()
        b = FixedOption(name.strip(), [Line(mk1.strip(), a1, float(s1), int(o1)), Line(mk2.strip(), a2, float(s2), int(o2))])
        pm = re.search(r"bundle projects (\d+) uninstalls? from (\d+) ([A-Z][\w ]+?) installs and (\d+) from (\d+) ([A-Z][\w ]+?) installs", question)
        if pm:
            u1, i1, k1, u2, i2, k2 = pm.groups()
            for ln in b.lines:
                if ln.market == k1.strip():
                    ln.uninstalls, ln.installs = int(u1), int(i1)
                if ln.market == k2.strip():
                    ln.uninstalls, ln.installs = int(u2), int(i2)
        opts.append(b)
    rules = {
        "bundle_overlaps": bool(re.search(r"bundle overlaps both standalone", question)),
        "market_cap_pct": None,
    }
    cm = re.search(r"(\d+(?:\.\d+)?)% uninstall cap in every funded market", question)
    if cm:
        rules["market_cap_pct"] = float(cm.group(1))
    return (opts, rules) if opts else None


def solve(opts: list[FixedOption], rules: dict, *, budget: float, limit_pct: float, operator: str,
          room: dict[str, float], ad_cap: dict[tuple[str, str], float], scope_of_market: dict[str, str]):
    """room: scope_id -> remaining scope cap (inf if none); ad_cap: (scope, ad) -> cap."""
    evaluated = []
    for r in range(1, len(opts) + 1):
        for combo in itertools.combinations(opts, r):
            names = [o.name for o in combo]
            notes = []
            multi = [o for o in combo if len(o.lines) > 1]
            if rules.get("bundle_overlaps") and multi and len(combo) > 1:
                notes.append("bundle overlaps the standalone buys")
            lines = [ln for o in combo for ln in o.lines]
            spend = sum(ln.spend for ln in lines)
            if spend > budget + 1e-9:
                notes.append(f"spend ${spend:g} exceeds budget ${budget:g}")
            per_scope = {}
            for ln in lines:
                sid = scope_of_market.get(ln.market)
                if sid is None:
                    notes.append(f"no eligible scope for {ln.market}")
                    continue
                per_scope[(sid, ln.ad_id)] = per_scope.get((sid, ln.ad_id), 0) + ln.spend
            for (sid, ad), amt in per_scope.items():
                if amt > room.get(sid, float("inf")) + 1e-9:
                    notes.append(f"{sid} scope cap exceeded")
                cap = ad_cap.get((sid, ad))
                if cap is not None and amt > cap + 1e-9:
                    notes.append(f"{ad} cap ${cap:g} in {sid} exceeded")
            inst = sum(ln.installs or 0 for ln in lines)
            unin = sum(ln.uninstalls or 0 for ln in lines)
            rate = 100.0 * unin / inst if inst else None
            if rate is not None and not (rate <= limit_pct + 1e-9 if operator == "<=" else rate >= limit_pct - 1e-9):
                notes.append(f"combined rate {rate:.2f}% misses the {limit_pct:g}% limit")
            mc = rules.get("market_cap_pct")
            if mc is not None:
                by_mkt = {}
                for ln in lines:
                    a = by_mkt.setdefault(ln.market, [0, 0])
                    a[0] += ln.uninstalls or 0
                    a[1] += ln.installs or 0
                for mk, (u, i) in by_mkt.items():
                    if i and 100.0 * u / i > mc + 1e-9:
                        notes.append(f"{mk} rate {100.0 * u / i:.2f}% exceeds the {mc:g}% market cap")
            evaluated.append({
                "options": names, "spend": spend, "outcomes": sum(ln.outcomes for ln in lines),
                "installs": inst, "uninstalls": unin, "rate_pct": None if rate is None else round(rate, 2),
                "lines": [(ln.market, ln.ad_id, ln.spend, ln.outcomes) for ln in lines],
                "feasible": not notes, "why_not": notes,
            })
    feasible = [e for e in evaluated if e["feasible"]]
    best = max(feasible, key=lambda e: (e["outcomes"], -e["spend"])) if feasible else None
    return best, evaluated
