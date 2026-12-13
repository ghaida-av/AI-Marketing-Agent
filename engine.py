"""Decision engine: placement metrics, eligibility, ranking and budget allocation.

All numbers are computed from the evidence retrieved by data_layer for the
request's own as_of cutoff. Nothing here is keyed on case ids or ad ids.
"""
import math
import re

# ---------------------------------------------------------------- request terms
def parse_unit_values(question):
    """Per-ad signed contribution stated in the request text (e.g. '$22 ... for ad_09')."""
    vals = {}
    for amt, ad in re.findall(r"\$(\d+(?:\.\d+)?)(?:\s+per qualifying unit)?\s+for\s+(ad_\d+)", question, flags=re.I):
        vals[ad] = float(amt)
    for ad, amt in re.findall(r"(ad_\d+)[^.$]{0,40}?\$(\d+(?:\.\d+)?)", question):
        vals.setdefault(ad, float(amt))
    return vals


def parse_min_outcomes(question):
    m = re.search(r"at least (\d+) confirmed (?:qualifying )?outcomes", question, flags=re.I)
    return int(m.group(1)) if m else 0


def parse_signed_contribution(reason):
    """Signed per-order contribution quoted in an ad_limits.reason (reservation terms)."""
    m = re.search(r"[Cc]ontribution is \$(\d+(?:\.\d+)?) per qualifying (?:order|unit)", reason or "")
    return float(m.group(1)) if m else None


def is_indivisible(reason):
    return bool(re.search(r"No partial placement|indivisible", reason or "", flags=re.I))


def is_single_reservation(question):
    return bool(re.search(r"full-budget alternatives|at most one", question, flags=re.I))


# ------------------------------------------------------------- placement metrics
def _status(reports, n_expected):
    """confirmed | pending | unavailable for a set of per-delivery reports."""
    if n_expected == 0:
        return "unavailable"
    if len(reports) < n_expected or any(r is None for r in reports):
        return "pending" if any(r is not None for r in reports) or n_expected else "unavailable"
    if any(r.get("count", r.get("numerator")) is None for r in reports):
        return "pending"
    return "confirmed"


def placement_metrics(evidence):
    req = evidence["request"]
    op = req["secondary_operator"]
    limit = float(req["secondary_limit_pct"])
    scopes = {s["scope_id"]: s for s in evidence["scopes"]}
    out = []
    for (ad_id, scope_id), rows in evidence["placements"].items():
        scope = scopes[scope_id]
        spend = sum(float(r["delivery"]["spend_usd"] or 0) for r in rows)
        o_reports = [r["outcome"] for r in rows]
        s_reports = [r["secondary"] for r in rows]
        o_status = "confirmed"
        if any(o is None for o in o_reports):
            o_status = "unavailable" if all(o is None for o in o_reports) else "pending"
        elif any(o["count"] is None for o in o_reports):
            o_status = "pending"
        outcomes = sum(o["count"] for o in o_reports) if o_status == "confirmed" else None

        num = den = 0
        s_status = "confirmed"
        if any(s is None for s in s_reports):
            s_status = "unavailable" if all(s is None for s in s_reports) else "pending"
        elif any(s["numerator"] is None for s in s_reports):
            s_status = "pending"
        else:
            num = sum(s["numerator"] for s in s_reports)
            den = sum(s["denominator"] for s in s_reports)
            if den == 0:
                s_status = "unavailable"
        rate = 100.0 * num / den if s_status == "confirmed" else None
        if rate is None:
            meets = None
        elif op == "<=":
            meets = rate <= limit
        else:
            meets = rate >= limit
        cpo = spend / outcomes if outcomes else None
        out.append({
            "ad_id": ad_id, "scope_id": scope_id, "scope": scope,
            "delivery_ids": [r["delivery"]["delivery_id"] for r in rows],
            "spend": round(spend, 2), "outcomes": outcomes, "outcome_status": o_status,
            "cost_per_outcome": cpo,
            "sec_num": num if s_status == "confirmed" else None,
            "sec_den": den if s_status == "confirmed" else None,
            "sec_rate": rate, "sec_status": s_status, "meets_limit": meets,
            "outcome_reports": [o["report_id"] for o in o_reports if o],
            "secondary_reports": [s["report_id"] for s in s_reports if s],
            "window_days": next((s["window_days"] for s in s_reports if s), None),
        })
    return out


# ---------------------------------------------------------------------- scoring
def unit_value_for(req, ad_id, text_values):
    if ad_id in text_values:
        return text_values[ad_id]
    v = req.get("outcome_value_usd")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def score(evidence, metrics):
    """Attach the objective's primary value and a rank key (higher = better)."""
    req = evidence["request"]
    obj = req["objective"]
    text_values = parse_unit_values(req["question"])
    incentive = req.get("incentive_cost_usd")
    try:
        incentive = 0.0 if incentive is None or math.isnan(float(incentive)) else float(incentive)
    except (TypeError, ValueError):
        incentive = 0.0
    min_out = parse_min_outcomes(req["question"])
    for m in metrics:
        m["primary_value"] = None
        m["rank_key"] = None
        m["fundable"] = False
        o, sp = m["outcomes"], m["spend"]
        if o is None or sp <= 0:
            continue
        if obj == "cost_per_outcome":
            if o > 0:
                m["primary_value"] = sp / o
                m["rank_key"] = -sp / o           # LOWER dollars per outcome is better
        elif obj == "max_confirmed_outcomes":
            m["primary_value"] = float(o)
            m["rank_key"] = o / sp                # more outcomes per dollar of spend
        elif obj == "net_value":
            lim = evidence["limits"].get((m["scope_id"], m["ad_id"]))
            signed = parse_signed_contribution(lim["reason"]) if lim else None
            if is_single_reservation(req["question"]) and signed is not None:
                # full-budget reservation: project whole outcomes at historical outcomes per ad dollar
                price = float(req["budget_usd"])
                proj = math.floor(price * o / sp)
                net = proj * (signed - incentive) - price
                m.update(unit_value=signed, projected_outcomes=proj, primary_value=net, rank_key=net)
            else:
                v = unit_value_for(req, m["ad_id"], text_values)
                m["unit_value"] = v
                if v is not None:
                    net = o * (v - incentive) - sp
                    m["primary_value"] = net
                    m["net_per_dollar"] = net / sp
                    m["rank_key"] = net / sp
        m["fundable"] = (
            m["rank_key"] is not None and m["sec_status"] == "confirmed"
            and m["meets_limit"] is True and (o or 0) >= min_out
            and not (obj == "net_value" and (m["primary_value"] or 0) <= 0)
        )
    return min_out


# ------------------------------------------------------------------- allocation
def allocate(evidence, metrics):
    req = evidence["request"]
    budget = float(req["budget_usd"])
    limits = evidence["limits"]
    scope_left = {s["scope_id"]: (None if s["max_spend_usd"] is None else float(s["max_spend_usd"]))
                  for s in evidence["eligible_scopes"]}
    cands = sorted([m for m in metrics if m["fundable"] and m["scope_id"] in scope_left],
                   key=lambda m: m["rank_key"], reverse=True)
    single = is_single_reservation(req["question"])
    allocs, left = [], budget
    for m in cands:
        if left <= 0:
            break
        sc = scope_left[m["scope_id"]]
        lim = limits.get((m["scope_id"], m["ad_id"]))
        caps = []
        if sc is not None:
            caps.append(sc)
        if lim is not None and lim["max_spend_usd"] is not None:
            caps.append(float(lim["max_spend_usd"]))
        if single:
            caps = []                      # a reservation is a fixed full-budget block
        scope_has_limits = any(k[0] == m["scope_id"] for k in limits)
        if not caps and not single:
            if scope_has_limits:
                continue                   # scope is governed by per-ad approvals and this ad has none
            caps = [left]                  # scope has no limits on record: the budget is the only cap
        amt = min([left] + caps)
        if lim is not None and is_indivisible(lim["reason"]):
            price = float(lim["max_spend_usd"])
            if left + 1e-9 < price:
                continue                   # no partial placement
            amt = price
        if amt <= 0:
            continue
        allocs.append({"ad_variant_id": m["ad_id"], "scope": {"scope_id": m["scope_id"]},
                       "allocation_usd": (int(round(amt)) if abs(amt-round(amt))<1e-9 else round(amt, 2))})
        left -= amt
        if sc is not None:
            scope_left[m["scope_id"]] = sc - amt
        m["allocated"] = round(amt, 2)
        if single:
            break
    return allocs, round(max(left, 0.0), 2)
