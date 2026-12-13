"""Deterministic feasibility for proposed A/B tests.

Prices, inventory and timing come from the request text and the signed limit
notes visible at the cutoff. Claude only words the test design; every number
in a proposed comparison (cost, available money, dates, fits_*) is computed
here."""
from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass, field

MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}
WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
         "nine": 9, "ten": 10}
MD = r"(January|February|March|April|May|June|July|August|September|October|November|December) (\d{1,2})"


def _date(month: str, day: str, as_of: str) -> dt.date:
    y = int(as_of[:4])
    d = dt.date(y, MONTHS[month.lower()], int(day))
    if d < dt.date.fromisoformat(as_of) - dt.timedelta(days=180):
        d = d.replace(year=y + 1)
    return d


def _n(s: str) -> int:
    return WORDS[s.lower()] if s.lower() in WORDS else int(s)


@dataclass
class Slot:
    name: str
    cost_usd: float
    per_arm_usd: float | None = None
    fee_usd: float = 0.0
    needed_per_arm: int | None = None
    available_per_arm: int | None = None
    per_day_per_arm: int | None = None
    start: dt.date | None = None
    review_days: int | None = None
    source: str = "question"

    def result_date(self):
        if self.start is None or self.review_days is None or not self.needed_per_arm or not self.per_day_per_arm:
            return None
        return self.start + dt.timedelta(days=math.ceil(self.needed_per_arm / self.per_day_per_arm) + self.review_days)


@dataclass
class TestTerms:
    slots: list[Slot] = field(default_factory=list)
    deadline: dt.date | None = None
    deadline_text: str | None = None
    mutually_exclusive: bool = False


def parse_terms(question: str, as_of: str, notes: list[dict]) -> TestTerms | None:
    """notes: visible, effective limit rows (dicts with reason/limit_id)."""
    t = TestTerms()
    q = question
    m = re.search(r"(?:report|settle|settled result|result) by " + MD, q)
    if m:
        t.deadline = _date(m.group(1), m.group(2), as_of)
        t.deadline_text = m.group(0)

    # Request-level pricing.
    m = re.search(r"at least \$(\d+(?:\.\d+)?) of media per arm(?: plus a one-time \$(\d+(?:\.\d+)?) (?:setup )?fee)?", q)
    if m:
        per, fee = float(m.group(1)), float(m.group(2) or 0)
        t.slots.append(Slot("requested test", per * 2 + fee, per, fee))
    m = re.search(r"\$(\d+(?:\.\d+)?) of media for each arm", q) or re.search(r"\$(\d+(?:\.\d+)?)-per-arm minimum", q)
    if m and not t.slots:
        per = float(m.group(1))
        t.slots.append(Slot("requested test", per * 2, per, 0.0))

    for n in notes:
        r = n.get("reason") or ""
        src = n.get("limit_id", "note")
        if "Provisional accelerated quote" in r or "too late to use" in r:
            continue
        # Single signed slot: "media floor is $22 for each arm ... setup is $6 once" / "Media is $23 per arm"
        m = re.search(r"(?:media floor is|Media is) \$(\d+(?:\.\d+)?) (?:for each arm|per arm)", r)
        if m:
            per = float(m.group(1))
            fm = re.search(r"setup is \$(\d+(?:\.\d+)?) once", r)
            fee = float(fm.group(1)) if fm else 0.0
            s = Slot("signed test slot", per * 2 + fee, per, fee, source=src)
            nm = re.search(r"(?:must book|slot takes) (\d+) (?:distinct |unique )?eligible (?:recipients|people)(?: per arm)?", r)
            am = re.search(r"with (\d+) available per arm", r)
            dm = re.search(r"(?:and (\d+) assigned per arm per day|room to assign (\d+) per arm each day)", r)
            s.needed_per_arm = int(nm.group(1)) if nm else None
            s.available_per_arm = int(am.group(1)) if am else None
            s.per_day_per_arm = int(dm.group(1) or dm.group(2)) if dm else None
            sm = re.search(r"test slot is " + MD, r)
            if sm:
                s.start = _date(sm.group(1), sm.group(2), as_of)
            sm = re.search(r"begins (\d{4}-\d{2}-\d{2})", r)
            if sm and not s.start:
                s.start = dt.date.fromisoformat(sm.group(1))
            rm = re.search(r"Allow (\w+) (?:more )?days? after delivery", r)
            s.review_days = _n(rm.group(1)) if rm else None
            t.slots.append(s)
        # Two mutually exclusive slots (standard / accelerated).
        if "Standard costs" in r and "Accelerated costs" in r:
            t.mutually_exclusive = True
            start = re.search(r"Start " + MD, r)
            rv = re.search(r"allow (\w+) more days after delivery", r)
            for name in ("Standard", "Accelerated"):
                seg = r[r.index(f"{name} costs"):]
                seg = seg.split(". ")[0] + ". " + (seg.split(". ")[1] if name == "Standard" else "")
                cm = re.search(r"costs \$(\d+(?:\.\d+)?) total", seg)
                nm = re.search(r"needs (\d+)", seg)
                am = re.search(r"has (\d+) (?:approved unique users |available )?per arm", seg) or re.search(r"has (\d+) approved unique users per arm", seg)
                dm = re.search(r"(?:delivers|deliver) (\d+) per arm per day", seg)
                s = Slot(name.lower(), float(cm.group(1)), None, 0.0, source=src)
                s.needed_per_arm = int(nm.group(1)) if nm else None
                s.available_per_arm = int(am.group(1)) if am else None
                s.per_day_per_arm = int(dm.group(1)) if dm else None
                s.start = _date(start.group(1), start.group(2), as_of) if start else None
                s.review_days = _n(rv.group(1)) if rv else None
                t.slots.append(s)
    return t if (t.slots or t.deadline) else None


def feasibility(terms: TestTerms, available_usd: float) -> list[dict]:
    out = []
    for s in terms.slots:
        d = {"slot": s.name, "estimated_cost_usd": _num(s.cost_usd), "available_for_test_usd": _num(available_usd),
             "fits_budget": available_usd + 1e-9 >= s.cost_usd, "source_id": s.source}
        if s.per_arm_usd is not None:
            d["media_per_arm_usd"] = _num(s.per_arm_usd)
            d["one_time_fee_usd"] = _num(s.fee_usd)
            d["affordable_per_arm_usd"] = _num(max(0.0, (available_usd - s.fee_usd) / 2))
        d["shortfall_usd"] = _num(max(0.0, s.cost_usd - available_usd))
        if s.needed_per_arm is not None:
            d["sample_needed_per_arm"] = s.needed_per_arm
        if s.available_per_arm is not None:
            d["sample_available_per_arm"] = s.available_per_arm
            d["fits_inventory"] = s.needed_per_arm is None or s.available_per_arm >= s.needed_per_arm
        if s.per_day_per_arm:
            d["delivery_days"] = math.ceil((s.needed_per_arm or 0) / s.per_day_per_arm)
        if s.start:
            d["start_date"] = s.start.isoformat()
        if s.review_days is not None:
            d["review_days"] = s.review_days
        rd = s.result_date()
        if rd:
            d["result_date"] = rd.isoformat()
        if terms.deadline is not None:
            d["deadline"] = terms.deadline.isoformat()
            d["fits_deadline"] = None if rd is None else rd <= terms.deadline
        out.append(d)
    return out


def best_slot(feas: list[dict]) -> dict | None:
    ok = [f for f in feas if f["fits_budget"] and f.get("fits_inventory", True) and f.get("fits_deadline", True) is not False]
    pool = ok or feas
    if not pool:
        return None
    return max(pool, key=lambda f: (f in ok, f.get("sample_needed_per_arm", 0), -f["estimated_cost_usd"]))


def _num(x):
    r = round(float(x), 2)
    return int(r) if r == int(r) else r
