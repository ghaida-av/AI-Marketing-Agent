"""Evaluator: audits output.csv case by case against the source databases.

Checks (per case): evidence, reasoning, decision. Writes evaluation/evaluation.md.
Usage: python code/evaluation/main.py [--output PATH] [--requests PATH]
"""
import argparse, csv, json, sqlite3, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import data_layer as dl
import engine as en

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = [c for c in COLUMNS if c.endswith("_json")]


def known_ids():
    ids = set()
    for db, tbl, col in [("outcome_reports.sqlite", "outcome_reports", "report_id"),
                         ("secondary_reports.sqlite", "secondary_reports", "report_id"),
                         ("delivery_report.sqlite", "delivery_report", "delivery_id"),
                         ("case_scopes.sqlite", "case_scopes", "scope_id"),
                         ("ad_limits.sqlite", "ad_limits", "limit_id"),
                         ("ab_tests.sqlite", "ab_tests", "comparison_id"),
                         ("video_segment_metrics.sqlite", "video_segment_metrics", "segment_report_id")]:
        with dl.connect(db) as con:
            ids |= {r[0] for r in con.execute(f"SELECT DISTINCT {col} FROM {tbl}")}
    return ids


def check_case(req, row, ids):
    """Return (list of failures, list of notes)."""
    fails, notes = [], []
    # --- schema
    parsed = {}
    for c in JSON_COLS:
        try:
            parsed[c] = json.loads(row[c])
            if not isinstance(parsed[c], list) or any(not isinstance(x, dict) for x in parsed[c]):
                fails.append(f"{c}: not an array of objects")
        except Exception:
            fails.append(f"{c}: invalid JSON")
    if fails:
        return fails, notes
    allocs = parsed["allocations_json"]
    unalloc = float(row["unallocated_budget_usd"])
    budget = float(req["budget_usd"])

    # --- decision: budget accounting
    total = sum(a["allocation_usd"] for a in allocs)
    if abs(total + unalloc - budget) > 0.011:
        fails.append(f"budget: allocated {total} + unallocated {unalloc} != {budget}")
    if total > budget + 0.011:
        fails.append("budget: over-allocated")

    # --- evidence: independent recomputation from the databases at as_of
    ev = dl.build_case_evidence(req)
    metrics = {(m["ad_id"], m["scope_id"]): m for m in _metrics(ev)}
    scopes = {s["scope_id"]: s for s in ev["scopes"]}
    per_scope = {}
    single = en.is_single_reservation(req["question"])
    for a in allocs:
        key = (a["ad_variant_id"], a["scope"]["scope_id"])
        sc = scopes.get(key[1])
        if sc is None or not int(sc["eligible"] or 0):
            fails.append(f"eligibility: {key} is not an eligible scope for this case")
            continue
        m = metrics.get(key)
        if m is None:
            fails.append(f"evidence: {key} has no delivery at or before as_of")
            continue
        if m["meets_limit"] is not True:
            fails.append(f"secondary limit: {key} funded but meets_limit={m['meets_limit']} (status {m['sec_status']})")
        lim = ev["limits"].get((key[1], key[0]))
        if lim is not None and lim["max_spend_usd"] is not None and a["allocation_usd"] > lim["max_spend_usd"] + 0.011 and not single:
            fails.append(f"ad limit: {key} gets {a['allocation_usd']} > {lim['max_spend_usd']}")
        per_scope[key[1]] = per_scope.get(key[1], 0) + a["allocation_usd"]
    if not single:
        for sid, amt in per_scope.items():
            if sid not in scopes:
                continue
            cap = scopes[sid]["max_spend_usd"]
            if cap is not None and amt > cap + 0.011:
                fails.append(f"scope cap: {sid} gets {amt} > {cap}")

    # --- reasoning: reported metrics must equal recomputed ones
    for d in parsed["decision_metrics_json"]:
        m = metrics.get((d["ad_variant_id"], d["scope"]["scope_id"]))
        if m is None:
            fails.append(f"metrics: unknown placement {d['ad_variant_id']}/{d['scope']['scope_id']}")
            continue
        sec = d["secondary"]
        if sec["value"] is None and m["sec_rate"] is not None:
            fails.append(f"metrics: {d['ad_variant_id']} secondary reported null but data is settled")
        if sec["value"] is not None and (m["sec_rate"] is None or abs(sec["value"] - m["sec_rate"]) > 0.011):
            fails.append(f"metrics: {d['ad_variant_id']} secondary {sec['value']} != recomputed {m['sec_rate']}")
        if sec["meets_limit"] is not m["meets_limit"]:
            fails.append(f"metrics: {d['ad_variant_id']} meets_limit mismatch")
        if req["objective"] == "cost_per_outcome" and d["primary"]["value"] is not None:
            exp = m["cost_per_outcome"]
            if exp is None or abs(d["primary"]["value"] - exp) > 0.011:
                fails.append(f"metrics: {d['ad_variant_id']} cost/outcome {d['primary']['value']} != {exp}")
        if d["primary"]["status"] == "confirmed" and m["outcome_status"] != "confirmed":
            fails.append(f"metrics: {d['ad_variant_id']} primary marked confirmed but outcome is {m['outcome_status']}")

    # --- objective: no funded placement may be beaten by an unfunded, eligible, passing one in the same scope
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocs}
    en.score(ev, list(metrics.values()))
    for (ad, sid) in funded:
        if sid not in scopes or (ad, sid) not in metrics:
            continue
        for k, m in metrics.items():
            lim_k = ev["limits"].get((k[1], k[0]))
            approved = scopes[sid]["max_spend_usd"] is not None or (lim_k is not None and lim_k["max_spend_usd"] is not None)
            blocked = (scopes[sid]["max_spend_usd"] == 0) or (lim_k is not None and lim_k["max_spend_usd"] == 0)
            if k[1] == sid and k not in funded and m["fundable"] and approved and not blocked \
                    and metrics[(ad, sid)]["rank_key"] is not None \
                    and m["rank_key"] > metrics[(ad, sid)]["rank_key"] + 1e-9 and not single:
                fails.append(f"objective: {k} outranks funded {(ad, sid)} in the same scope")

    # --- evidence ids must exist (no invented evidence)
    for r in parsed["evidence_refs_json"]:
        if r["source_id"] != req["case_id"] and r["source_id"] not in ids:
            fails.append(f"evidence: unknown source_id {r['source_id']}")
    for rec in parsed["creative_recommendations_json"]:
        sid = rec.get("source_id")
        if sid and sid not in ids:
            fails.append(f"creative: unknown source_id {sid}")
    # --- comparisons: analyzed ones must use real comparison ids; proposed ones must null the id
    for c in parsed["comparisons_json"]:
        if c["status"] == "analyzed" and c["comparison_id"] not in ids:
            fails.append(f"comparison: unknown id {c['comparison_id']}")
        if c["status"] == "proposed" and c["comparison_id"] is not None:
            fails.append("comparison: proposed test must have comparison_id null")
        if c["status"] == "proposed" and "estimated_cost_usd" in c and c["fits_budget"] != (c["estimated_cost_usd"] <= unalloc + 1e-9):
            fails.append("comparison: fits_budget inconsistent with unallocated budget")
    if not allocs and unalloc != budget:
        fails.append("budget: empty plan must leave the full budget unallocated")
    return fails, notes


def _metrics(ev):
    ms = en.placement_metrics(ev)
    return ms


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default="output.csv")
    ap.add_argument("--requests", default=str(dl.DATA / "marketing_requests.csv"))
    ap.add_argument("--report", default=str(HERE / "evaluation.md"))
    a = ap.parse_args()
    with open(a.requests, newline="", encoding="utf-8") as f:
        reqs = {r["case_id"]: r for r in csv.DictReader(f)}
    with open(a.output, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        header_ok = rd.fieldnames == COLUMNS
        rows = list(rd)
    ids = known_ids()
    problems = []
    if not header_ok:
        problems.append("header does not match the contract")
    got = [r["case_id"] for r in rows]
    if set(got) != set(reqs) or len(got) != len(set(got)):
        problems.append(f"case coverage mismatch: {len(got)} rows, {len(set(got))} unique, {len(reqs)} expected")
    raw = Path(a.output).read_bytes()
    if b"\r\n" in raw:
        problems.append("CRLF line endings found")
    results = []
    for r in rows:
        if r["case_id"] not in reqs:
            continue
        fails, notes = check_case(reqs[r["case_id"]], r, ids)
        results.append((r["case_id"], fails))
    n_pass = sum(1 for _, f in results if not f)
    lines = ["# Evaluation report", "",
             f"Cases scored: {len(results)} of {len(reqs)}. PASS: {n_pass}. FAIL: {len(results) - n_pass}.", ""]
    if problems:
        lines += ["## File-level problems"] + [f"- {p}" for p in problems] + [""]
    lines += ["## What each verdict checks", "",
              "Evidence: ids exist in the source databases, deliveries are dated at or before `as_of`. "
              "Reasoning: reported secondary rates, cost per outcome, status and `meets_limit` equal values recomputed from the databases. "
              "Decision: allocations are in eligible scopes, within scope and ad caps, sum with the unallocated amount to the budget, "
              "only fund placements whose settled secondary result meets the limit, and do not skip a better-ranked passing option in the same scope.", "",
              "## Verdicts", ""]
    for cid, fails in sorted(results, key=lambda x: int(x[0].split("_")[1])):
        lines.append(f"- **{cid}**: " + ("PASS" if not fails else "FAIL — " + "; ".join(fails[:4])))
    Path(a.report).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{n_pass}/{len(results)} pass; file problems: {problems or 'none'}")
    for cid, f in results:
        if f:
            print(cid, f[:3])


if __name__ == "__main__":
    main()
