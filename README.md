# Are the Campaigns Working? — campaign allocation agent

## Run (reproduces output.csv)
```bash
export DATASET_DIR=/path/to/hackerrank-orchestrate-december26/dataset   # folder holding the .sqlite files and CSVs
python main.py --out output.csv                  # 500 plans, ~seconds, no network, no API keys
python evaluation/main.py --output output.csv    # audit every case, rewrites evaluation/evaluation.md
```
Python 3.10+, standard library only. Inside the repo the `dataset/` folder is found automatically.

## How it works
- `data_layer.py` — retrieval tools: brief/request, case scopes, deliveries, outcome and secondary reports, ad limits, A/B tests, video segments. Every query is cut at the request's `as_of`; a later report replaces an earlier snapshot of the same delivery and metric (reports are never summed).
- `engine.py` — pools deliveries per (ad, scope); marks outcome and secondary status as confirmed / pending / unavailable; computes the secondary rate from counts; ranks by the objective:
  `cost_per_outcome` → lowest dollars per outcome; `max_confirmed_outcomes` → most outcomes per dollar; `net_value` → net contribution per dollar (signed per-ad values from the request, or the full-budget reservation projection using the signed contribution in `ad_limits`). A placement is fundable only if its settled secondary result meets the limit, it is in an eligible scope, and any minimum-outcome requirement in the request is met. Spend is capped by scope cap and ad limit; indivisible blocks are all-or-nothing; anything unsupported stays unallocated.
- `main.py` — writes the eight contract columns. Completed A/B tests found in `ab_tests` are analysed per arm (spend, outcomes, cost, secondary vs limit). Proposed tests get a decision rule, and when the request prices a test, its cost (both arms plus fees) is checked against the unallocated budget. Creative suggestions come from video-segment engagement and cite real segment ids.
- `evaluation/main.py` — independent audit per case: JSON schema, budget arithmetic, eligibility, caps, secondary limit, recomputed metrics vs reported ones, objective ordering, evidence ids exist in the databases, comparison/test consistency.

## Known limits (read before relying on it)
- The submitted run makes **zero model calls**: it is deterministic. Request-text terms (per-ad values, minimum outcomes, test prices) are read with patterns, not an LLM, and creative/test proposals are templates rather than model-written briefs. No VLM inspects the images or videos, so creative recommendations cite timestamps but do not describe what is on screen.
- Deadline feasibility (`fits_deadline`) is not computed.
- Nothing is keyed to case or ad ids.
