"""Evidence store: loads the kickoff SQLite files and CSVs once and exposes
cutoff-aware retrieval tools. Every tool that returns report records takes
`as_of` and hides anything published after it."""
from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from functools import cached_property
from pathlib import Path

from . import paths


def _rows(db: str, table: str) -> list[dict]:
    con = sqlite3.connect(f"file:{paths.dataset() / db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f"select * from {table}")]
    finally:
        con.close()


def _group(rows, key):
    out = defaultdict(list)
    for r in rows:
        out[r[key]].append(r)
    return out


class Store:
    def __init__(self, dataset: Path | None = None):
        self.dataset = dataset or paths.dataset()

    #  raw tables (loaded lazily, once)
    @cached_property
    def scopes(self) -> dict[str, dict]:
        return {r["scope_id"]: r for r in _rows("case_scopes.sqlite", "case_scopes")}

    @cached_property
    def scopes_by_case(self):
        return _group(self.scopes.values(), "case_id")

    @cached_property
    def ads(self) -> dict[str, dict]:
        return {r["ad_id"]: r for r in _rows("ads.sqlite", "ads")}

    @cached_property
    def deliveries(self) -> dict[str, dict]:
        return {r["delivery_id"]: r for r in _rows("delivery_report.sqlite", "delivery_report")}

    @cached_property
    def deliveries_by_scope(self):
        return _group(self.deliveries.values(), "scope_id")

    @cached_property
    def outcomes_by_delivery(self):
        return _group(_rows("outcome_reports.sqlite", "outcome_reports"), "delivery_id")

    @cached_property
    def secondary_by_delivery(self):
        return _group(_rows("secondary_reports.sqlite", "secondary_reports"), "delivery_id")

    @cached_property
    def limits_by_scope(self):
        return _group(_rows("ad_limits.sqlite", "ad_limits"), "scope_id")

    @cached_property
    def ab_rows(self):
        return _rows("ab_tests.sqlite", "ab_tests")

    @cached_property
    def ab_by_delivery(self):
        return _group(self.ab_rows, "delivery_id")

    @cached_property
    def ab_by_comparison(self):
        return _group(self.ab_rows, "comparison_id")

    @cached_property
    def segments_by_delivery(self):
        return _group(_rows("video_segment_metrics.sqlite", "video_segment_metrics"), "delivery_id")

    @cached_property
    def briefs(self) -> dict[str, dict]:
        out = {}
        for p in sorted((self.dataset / "campaign_briefs").glob("*.md")):
            text = p.read_text(encoding="utf-8")
            for line in text.splitlines():
                if "Campaign ID" in line and "`" in line:
                    cid = line.split("`")[1]
                    out[cid] = {"campaign_id": cid, "path": f"campaign_briefs/{p.name}", "text": text}
                    break
        return out

    def requests(self, filename: str) -> list[dict]:
        with open(self.dataset / filename, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    #  cutoff-aware tools 
    def get_brief(self, campaign_id: str) -> dict | None:
        return self.briefs.get(campaign_id)

    def get_scopes(self, case_id: str) -> list[dict]:
        return list(self.scopes_by_case.get(case_id, []))

    def get_deliveries(self, scope_id: str, as_of: str) -> list[dict]:
        return [d for d in self.deliveries_by_scope.get(scope_id, []) if d["delivery_date"] <= as_of]

    def get_outcomes(self, delivery_id: str, as_of: str) -> list[dict]:
        return [r for r in self.outcomes_by_delivery.get(delivery_id, []) if r["reported_on"] <= as_of]

    def get_secondary(self, delivery_id: str, as_of: str) -> list[dict]:
        return [r for r in self.secondary_by_delivery.get(delivery_id, []) if r["reported_on"] <= as_of]

    def get_limits(self, scope_id: str, as_of: str) -> list[dict]:
        return [r for r in self.limits_by_scope.get(scope_id, []) if r["reported_on"] <= as_of]

    def get_ab(self, delivery_id: str, as_of: str) -> list[dict]:
        return [r for r in self.ab_by_delivery.get(delivery_id, []) if r["reported_on"] <= as_of]

    def get_comparison(self, comparison_id: str, as_of: str) -> list[dict]:
        return [r for r in self.ab_by_comparison.get(comparison_id, []) if r["reported_on"] <= as_of]

    def get_segments(self, delivery_id: str, as_of: str) -> list[dict]:
        return sorted(
            (r for r in self.segments_by_delivery.get(delivery_id, []) if r["reported_on"] <= as_of),
            key=lambda r: r["segment_start_ms"],
        )

    def get_ad(self, ad_id: str) -> dict | None:
        return self.ads.get(ad_id)
