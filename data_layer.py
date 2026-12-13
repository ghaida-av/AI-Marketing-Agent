"""Evidence retrieval for the December 2026 campaign challenge."""

import csv
import os
import sqlite3
from pathlib import Path
from collections import defaultdict
from functools import lru_cache

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("DATASET_DIR", ROOT / "dataset"))


def connect(name):
    con = sqlite3.connect(DATA / name)
    con.row_factory = sqlite3.Row
    return con


def load_requests():
    with open(DATA / "marketing_requests.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@lru_cache(maxsize=1)
def load_ads():
    with connect("ads.sqlite") as con:
        return tuple(dict(r) for r in con.execute("SELECT * FROM ads"))


def get_case_scopes(case_id):
    with connect("case_scopes.sqlite") as con:
        rows = con.execute(
            "SELECT * FROM case_scopes WHERE case_id = ?",
            (case_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_deliveries(scope_ids, cutoff):
    if not scope_ids:
        return []

    marks = ",".join("?" for _ in scope_ids)
    with connect("delivery_report.sqlite") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM delivery_report
            WHERE scope_id IN ({marks})
              AND delivery_date <= ?
            ORDER BY delivery_date, delivery_id
            """,
            (*scope_ids, cutoff)
        ).fetchall()

    return [dict(r) for r in rows]


def latest_reports(db_name, table, key_columns, cutoff):
    """Return the latest report per key that was reported by cutoff.

    A later report replaces an earlier snapshot; rows are never added
    together merely because they share a delivery and metric.
    """
    with connect(db_name) as con:
        rows = con.execute(
            f"SELECT * FROM {table} WHERE reported_on <= ? "
            f"ORDER BY reported_on, rowid",
            (cutoff,)
        ).fetchall()

    latest = {}
    for row in rows:
        item = dict(row)
        key = tuple(item[c] for c in key_columns)
        latest[key] = item

    return latest


def get_outcomes(delivery_ids, event, cutoff):
    if not delivery_ids:
        return {}

    marks = ",".join("?" for _ in delivery_ids)
    with connect("outcome_reports.sqlite") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM outcome_reports
            WHERE delivery_id IN ({marks})
              AND event = ?
              AND reported_on <= ?
            ORDER BY reported_on, rowid
            """,
            (*delivery_ids, event, cutoff)
        ).fetchall()

    latest = {}
    for row in rows:
        item = dict(row)
        latest[item["delivery_id"]] = item
    return latest


def get_secondary(delivery_ids, metric, cutoff):
    if not delivery_ids:
        return {}

    marks = ",".join("?" for _ in delivery_ids)
    with connect("secondary_reports.sqlite") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM secondary_reports
            WHERE delivery_id IN ({marks})
              AND metric = ?
              AND reported_on <= ?
            ORDER BY reported_on, rowid
            """,
            (*delivery_ids, metric, cutoff)
        ).fetchall()

    latest = {}
    for row in rows:
        item = dict(row)
        latest[item["delivery_id"]] = item
    return latest


def get_ad_limits(scope_ids, cutoff):
    if not scope_ids:
        return {}

    marks = ",".join("?" for _ in scope_ids)
    with connect("ad_limits.sqlite") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM ad_limits
            WHERE scope_id IN ({marks})
              AND reported_on <= ?
              AND effective_on <= ?
            ORDER BY effective_on, reported_on, rowid
            """,
            (*scope_ids, cutoff, cutoff)
        ).fetchall()

    latest = {}
    for row in rows:
        item = dict(row)
        latest[(item["scope_id"], item["ad_id"])] = item
    return latest


def get_ab_tests(delivery_ids, cutoff):
    if not delivery_ids:
        return []

    marks = ",".join("?" for _ in delivery_ids)
    with connect("ab_tests.sqlite") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM ab_tests
            WHERE delivery_id IN ({marks})
              AND reported_on <= ?
            ORDER BY comparison_id, arm_id
            """,
            (*delivery_ids, cutoff)
        ).fetchall()

    return [dict(r) for r in rows]


def get_video_segments(delivery_ids, cutoff):
    if not delivery_ids:
        return []

    marks = ",".join("?" for _ in delivery_ids)
    with connect("video_segment_metrics.sqlite") as con:
        rows = con.execute(
            f"""
            SELECT *
            FROM video_segment_metrics
            WHERE delivery_id IN ({marks})
              AND reported_on <= ?
            ORDER BY delivery_id, segment_start_ms
            """,
            (*delivery_ids, cutoff)
        ).fetchall()

    return [dict(r) for r in rows]


def build_case_evidence(request):
    """Retrieve all evidence relevant to one scored request."""
    case_id = request["case_id"]
    cutoff = request["as_of"]

    scopes = get_case_scopes(case_id)
    scope_by_id = {s["scope_id"]: s for s in scopes}
    eligible_scopes = [
        s for s in scopes
        if int(s["eligible"] or 0) == 1
    ]

    deliveries = get_deliveries(
        [s["scope_id"] for s in scopes], cutoff
    )
    delivery_ids = [d["delivery_id"] for d in deliveries]

    outcomes = get_outcomes(
        delivery_ids, request["success_event"], cutoff
    )
    secondary = get_secondary(
        delivery_ids, request["secondary_metric"], cutoff
    )
    limits = get_ad_limits(
        [s["scope_id"] for s in scopes], cutoff
    )

    ads = {a["ad_id"]: a for a in load_ads()}

    by_placement = defaultdict(list)
    for delivery in deliveries:
        scope = scope_by_id[delivery["scope_id"]]
        outcome = outcomes.get(delivery["delivery_id"])
        secondary_report = secondary.get(delivery["delivery_id"])

        by_placement[
            (delivery["ad_id"], delivery["scope_id"])
        ].append({
            "delivery": delivery,
            "scope": scope,
            "outcome": outcome,
            "secondary": secondary_report,
            "ad": ads.get(delivery["ad_id"]),
        })

    tests = get_ab_tests(delivery_ids, cutoff)
    segments = get_video_segments(delivery_ids, cutoff)

    return {
        "request": request,
        "scopes": scopes,
        "eligible_scopes": eligible_scopes,
        "deliveries": deliveries,
        "placements": dict(by_placement),
        "outcomes": outcomes,
        "secondary": secondary,
        "limits": limits,
        "ads": ads,
        "ab_tests": tests,
        "video_segments": segments,
    }


if __name__ == "__main__":
    requests = load_requests()
    print("Requests loaded:", len(requests))

    request = next(r for r in requests if r["case_id"] == "case_01")
    evidence = build_case_evidence(request)

    print("Test case:", request["case_id"])
    print("Eligible scopes:", len(evidence["eligible_scopes"]))
    print("Historical deliveries:", len(evidence["deliveries"]))
    print("Ad/scope placements:", len(evidence["placements"]))
    print("Outcome reports available:", len(evidence["outcomes"]))
    print("Secondary reports available:", len(evidence["secondary"]))
    print("Applicable ad limits:", len(evidence["limits"]))
    print("A/B test records:", len(evidence["ab_tests"]))
    print("Video segment records:", len(evidence["video_segments"]))

    for (ad_id, scope_id), rows in evidence["placements"].items():
        spend = sum(float(x["delivery"]["spend_usd"] or 0) for x in rows)
        counts = [
            x["outcome"]["count"]
            for x in rows
            if x["outcome"] is not None
        ]
        print(
            ad_id,
            scope_id,
            "spend=", round(spend, 2),
            "outcome_reports=", counts
        )
