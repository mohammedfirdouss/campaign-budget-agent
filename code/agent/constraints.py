"""Request-specific rules stated in the question text or the signed limit notes.

The deterministic parser covers the templated phrasings. The same dataclass
is the contract for the LLM extractor, so a model can fill fields the regexes
miss and the engine applies them identically."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

MONEY = r"\$([0-9]+(?:\.[0-9]+)?)"


@dataclass
class SharedCap:
    ads: set[str]
    amount: float
    effective_on: str
    source: str = "question"


@dataclass
class TestSpec:
    per_arm_usd: float | None = None
    fee_usd: float = 0.0
    arms: int = 2
    review_date: str | None = None
    source: str = "question"


@dataclass
class Constraints:
    min_outcomes: int | None = None
    shared_caps: list[SharedCap] = field(default_factory=list)
    unit_values: dict[str, float] = field(default_factory=dict)  # ad_id -> value per outcome
    unit_value_source: dict[str, str] = field(default_factory=dict)
    single_choice: bool = False  # book at most one option
    whole_blocks: bool = False  # book the full signed block price, no partials
    floor_projection: bool = False  # project whole outcomes, rounded down
    last_numeric_secondary: bool = False  # use latest numeric snapshot over a pending placeholder
    test: TestSpec | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self):
        from dataclasses import asdict
        d = asdict(self)
        d["shared_caps"] = [dict(c.__dict__, ads=sorted(c.ads)) for c in self.shared_caps]
        return d


def _latest_effective(items, as_of):
    ok = [i for i in items if i[0] <= as_of]
    return max(ok, key=lambda i: i[0]) if ok else None


def parse(question: str, as_of: str, limits: list[dict]) -> Constraints:
    q = question
    c = Constraints()

    m = re.search(r"Require at least (\d+) confirmed outcomes", q)
    if m:
        c.min_outcomes = int(m.group(1))
        c.notes.append(f"options need at least {c.min_outcomes} confirmed outcomes")

    # Shared cap across named ads, versioned by publication date.
    m = re.search(r"The shared cap covers ((?:ad_\d+)(?:,? (?:and )?ad_\d+)*) together", q)
    if m:
        ads = set(re.findall(r"ad_\d+", m.group(1)))
        versions = [(d, float(v)) for d, v in re.findall(
            r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) " + MONEY, q)]
        best = _latest_effective(versions, as_of)
        if best:
            c.shared_caps.append(SharedCap(ads=ads, amount=best[1], effective_on=best[0]))
            c.notes.append(f"shared cap ${best[1]:g} for {sorted(ads)} effective {best[0]}")

    # Per-ad contribution terms in the question, versioned by date.
    terms = []
    for d, body in re.findall(
            r"contribution terms published and effective on (\d{4}-\d{2}-\d{2}) are (.*?)(?:\.\s|\.$)", q):
        vals = {ad: float(v) for v, ad in re.findall(MONEY + r"(?: per qualifying \w+)? for (ad_\d+)", body)}
        terms.append((d, vals))
    best = _latest_effective(terms, as_of)
    if best:
        for ad, v in best[1].items():
            c.unit_values[ad] = v
            c.unit_value_source[ad] = f"question terms effective {best[0]}"

    if re.search(r"at most one|full-budget alternatives|just one activation block|one of the offered", q, re.I):
        c.single_choice = True
    if re.search(r"No partial blocks|full-budget alternatives|complete block at its signed amount", q, re.I):
        c.whole_blocks = True
    if re.search(r"round(?:ing)? (?:the projected count )?down", q, re.I):
        c.floor_projection = True

    # "Use the latest snapshot even if reconciliation is pending" means don't wait for
    # reconciliation; when the request also says a pending latest audit defers the ad,
    # a null latest snapshot is pending, not a reason to fall back to an older number.
    if re.search(r"latest published snapshot even if reconciliation is pending", q) and \
            not re.search(r"latest audit is pending, defer", q):
        c.last_numeric_secondary = True

    # Signed limit notes (only those visible and effective by the cutoff).
    for l in limits:
        if l["reported_on"] > as_of or l["effective_on"] > as_of:
            continue
        r = l["reason"] or ""
        if "indivisible" in r or re.search(r"full " + MONEY + " booking", r):
            c.whole_blocks = True
            c.single_choice = True
        m = re.search(r"Contribution is " + MONEY + r" per qualifying", r)
        if m and "Not approved" not in r:
            prev = c.unit_value_source.get(l["ad_id"], "")
            if not prev.startswith("question") and (not prev or l["effective_on"] >= prev.split()[-1]):
                c.unit_values[l["ad_id"]] = float(m.group(1))
                c.unit_value_source[l["ad_id"]] = f"{l['limit_id']} effective {l['effective_on']}"

    # Test pricing.
    m = re.search(r"at least " + MONEY + r" of media per arm(?: plus a one-time " + MONEY + r" (?:setup )?fee)?", q)
    if not m:
        m = re.search(MONEY + r" of media for each arm", q)
    if m:
        c.test = TestSpec(per_arm_usd=float(m.group(1)),
                          fee_usd=float(m.group(2)) if m.lastindex and m.lastindex >= 2 and m.group(2) else 0.0)
    m = re.search(r"\$(\d+(?:\.\d+)?)-per-arm minimum", q)
    if m and not c.test:
        c.test = TestSpec(per_arm_usd=float(m.group(1)))
    return c
