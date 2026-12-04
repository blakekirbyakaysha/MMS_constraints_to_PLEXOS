# System-normal constraints: how they are chosen and how the RHS is set

This page records the decisions behind the system-normal build (steps 1 and 3 in the [README](../README.md)) and the
two analysis scripts that informed them. You don't need any of it to run a build.

## Decisions

- **Window:** the last 12 months.
- **Which constraints:** rank by binding hours; the top 75 are pre-ticked (`TOP_N` in step1, raised from 50 after the
  step1b backtest, 2026-11-30). Excluded: sub-equations, and unit-specific, FCAS, test and rate-of-change constraints.
- **System normal** = the name contains `NIL`, or the description says Out = Nil, system normal or no outages; **and**
  the constraint is not switched on only by NOS outage sets (`outage_only_ids` in step1, added 2026-12-02: some
  outage constraints have NIL names, e.g. Q>NIL_CPWU_CLWU_RAD). See [outage_constraints.md](outage_constraints.md).
- **RHS:** P40 of `roll3_hh1` pooling (`RHS_METHOD`, `RHS_STAT` in step3; chosen 2026-11-27), 576 cells per
  constraint (12 months x 48 half-hours). "No limit" values are kept (about 10,000 MW), with no cap. `RHS_STAT` also
  accepts `"median"`, `"mean"` or `"pNN"` (e.g. `"p75"`).
- **Equality ("=") constraints:** a cell at or above 5,000 MW doesn't switch an equality off; it forces the LHS to
  that value. step3 lists such constraints as a WARNING in `issues.csv`.
- **Batteries** are one PLEXOS object: Load Coefficient = minus Generation Coefficient. Scheduled loads (pumps) get
  `Pump Load Coefficient`.
- **New projects:** proxy = the nearest scheduled station within 25 km, reviewed by hand; location from Renewmap or
  the workbook.

## Choosing the RHS statistic: `analysis/step2_test_rhs_methods.py` and `step2b_binding_ratio_charts.py`

Run these only when revisiting the RHS pooling method or percentile.

`step2_test_rhs_methods.py` scores every pooling method (`roll3_hh1`, `month_hh`, `season_hh`, `month_4h`) at P10,
P25, P40, P50, P60, P75 and P90, plus the `month_hh` mean as a baseline. The profile limit is a percentile of the
pooled RHS values, so a higher P gives a higher limit. Two scores pull in opposite directions:

- **Flow-cut hours:** hours per year the actual flow was above the limit the profile would set, so the model would
  cut a real flow (over-constraining). It respects the constraint sense (`<=`, `>=`, `=`). A higher P lowers it.
- **Loose-binding hours:** hours per year the constraint really bound but the profile limit is looser than the real
  RHS, so the model allows more flow than the real market did (under-constraining). A higher P raises it.

Also reported: `flow_cut_mwh` and `loose_binding_mwh` (sizes), `bound_but_off_hours` (hours the profile says "off"
while the constraint really bound) and `binding_ratio` (how often the profile binds compared with reality). The target
binding ratio is not 1 but what a perfect RHS scores under the same half-hour scoring: about 0.5 for system normal.
`step2b_binding_ratio_charts.py` reports that as "perfect RHS" and each P as `vs_perfect`; P40 is 0.88x perfect.

How to read the outputs (`outputs\analysis\rhs_method_test\`):
- `percentile_tradeoff.png` (x = total loose-binding hours, y = total flow-cut hours, one line per pooling method):
  pick P near the knee of the curve, not simply where flow-cut is lowest. `percentile_tradeoff.csv` has the numbers.
- `scores_summary.csv`: medians and totals across constraints.
- `best_percentile_by_constraint.csv`: informative only. Choosing P per constraint would overfit one year of data.
- `binding_ratio\`: step2b's charts.
- `previous\`: earlier runs.

Actual flow is downloaded once into `cache\constraint_data\`.

## Choosing how to rank: `analysis/step1b_compare_rankings.py`

Run this only when revisiting how step1 ranks constraints. It never writes the shortlist.

It uses step1's own eligibility rules on two years: Y1 = the year before step1's window, Y2 = step1's window. It ranks
with 12 methods (`RANKERS`: binding `hours` = the current method, capped and raw marginal value, distinct `days`,
`recency`, `no_peak_month`, `congestion_value` = capped |MV| x |LHS|, a `composite`, and more), then backtests: rank
on Y1, take the top N, and score on Y2 (`hours_captured`, `mv_captured`, `congestion_captured`, `interval_coverage`,
`dead_picks`, `pct_of_oracle`, `stability`). `hours_captured` naturally favours the `hours` method and `mv_captured`
favours `mv_capped`, so read the scores together. Result (2026-11-30): keep the `hours` ranker, N = 75; merging
near-duplicate LHS families was considered and declined.

Outputs (`outputs\analysis\ranking_test\`):
- `backtest_scores.csv`, `coverage_curve.png`.
- `selections_today.csv`: every method's rank for today.
- `changes_vs_current.csv`: what each method would add to or drop from the current ticks at N = step1's `TOP_N`.
- `lhs_families.csv`: constraints with near-identical LHS that take turns binding (candidates to merge).
- Set `ASSET_DUIDS` to list constraints on our own units in `asset_constraints.csv`.

Binding intervals and prices are cached in `cache\binding_intervals\` and `cache\prices\`. The first run takes about
20 minutes, a rerun about 7 (mostly step1's monthly summaries).
