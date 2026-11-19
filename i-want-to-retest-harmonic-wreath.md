# Plan: RHS percentile retest + constraint-ranking exploration

## Context
Two pieces of analysis on the MMS-constraints-to-PLEXOS tool (`c:\Dev\MMS constraints to PLEXOS`):

1. **RHS percentile retest.** The build uses `roll3_hh1` pooling with the **median** (`step3_build_plexos.py:31-32`). Blake wants to see how P10…P90 change the flow-cut score. A higher P raises the profile limit, so flow-cut hours will fall. That is only half the picture: the model will also allow more flow than reality did (under-constraining). Step2 only measures that when the profile says "off" (`bound_but_off_hours`). So this part adds an explicit under-constraint metric and a trade-off view, and does not just minimise flow-cut. **Every pooling approach is re-assessed at every P:** `roll3_hh1`, `month_hh`, `season_hh` and `month_4h`, each at P10/25/40/50/60/75/90, plus the `month_hh` mean baseline (29 runs). All runs are scored and appear in the tables and the trade-off plot. Only the per-constraint plots are limited to a few runs, to keep them readable.
2. **Constraint ranking.** Step1 ranks only by binding hours and pre-ticks the top 50 (`step1_find_constraints.py:82`). We want to compare several ranking rules with an honest test: rank on the previous 12 months, then score how well each top-N captures binding in the most recent 12 months (Blake approved downloading the extra year). Blake is also considering adding every constraint that has our own DUIDs on the LHS. That becomes a configurable "asset inclusion" rule, empty by default.

Both parts are **analysis only**. Do not change the defaults in step1 (`TOP_N`, ranking) or step3 (`RHS_METHOD`, `RHS_STAT`) until Blake has reviewed the results.

House style to follow: plain-English docstrings, a `SETTINGS` block at the top of each script, outputs never overwritten (archive old ones to `previous\<stamp>\` as step2 does at `step2_test_rhs_methods.py:170-176`), cached downloads under `cache\`, and the global `python`.

---

## Part A: RHS percentile retest

### A1. `rhs_methods.py`
- `stat_of()` (line 93): accept any `"pNN"` (e.g. `p25`, `p75`) through `np.percentile(values, NN)`. Keep `median`, `mean`, `p10` working, so `p50` and `median` give the same result.
- Add `profile_many(df_hh, method, stats)` that builds the cell pools once and returns `{stat: (prof, n_filled)}`. It computes all percentiles in one `np.percentile(values, [q...])` call per cell. Move the fill-empty-cells logic into a helper both functions share, so `profile()` behaves exactly as now (step3 still calls `profile`). This keeps the larger grid fast.
- "No limit" half-hours (`NO_LIMIT_VALUE`): with high P, more cells will land on the no-limit value and switch the constraint off. That is intended and gets picked up by `bound_but_off_hours`. Add a comment.

### A2. `step2_test_rhs_methods.py`
**Settings**
```python
PERCENTILES = [10, 25, 40, 50, 60, 75, 90]
POOL_METHODS = ["roll3_hh1", "month_hh", "season_hh", "month_4h"]
RUNS = [(m, f"p{p}") for m in POOL_METHODS for p in PERCENTILES] + [("month_hh", "mean")]
PRIMARY_METHOD = "roll3_hh1"           # used for the trade-off table/plot
PLOT_RUNS = [("roll3_hh1", "p25"), ("roll3_hh1", "p50"), ("roll3_hh1", "p75"), ("month_hh", "mean")]
```
`plot_constraint` should draw only `PLOT_RUNS`, because 29 lines would be unreadable. `test_constraint` should call `profile_many` once per (method, fold).

**Constraint sense.** Pass `CONSTRAINTTYPE` from the shortlist into `score_profile`. At present every constraint is scored as `<=`. `L_PEC_NIL` (`=`, ticked) and two `>=` constraints are scored wrongly.

**New and changed metrics in `score_profile`.** All are hours per year or MWh per year, scaled as now (`/ n * HOURS_PER_YEAR`). `tol = FLOW_TOLERANCE_MW`.

| metric | `<=` | `>=` | `=` | meaning |
|---|---|---|---|---|
| `flow_cut_hours` (existing, now sense-aware) | lhs > value+tol | lhs < value−tol | \|lhs−value\| > tol | model would cut a real flow (over-constraining) |
| `flow_cut_mwh` (new) | Σ excess MW × 0.5 h, scaled to a year | same, mirrored | Σ\|dev\| | how big the cuts are, not just how many |
| `loose_binding_hours` (new) | binding_hh & value > rhs+tol (finite rhs only) | binding_hh & value < rhs−tol | NaN | constraint really bound but the profile limit is looser, so the model allows more flow (under-constraining) |
| `loose_binding_mwh` (new) | Σ (value−rhs) on those, capped at `SWAMP_MW` | mirrored | NaN | size of the looseness |
| `implied_binding_hours` (new) | lhs ≥ value−tol | lhs ≤ value+tol | NaN | indicator only (actual flow is capped by the actual RHS) |
| `binding_ratio` (new) | implied ÷ actual binding hours in the test fold | | | about 1 = profile reproduces how often it binds |

Keep `flow_cut_swamped_hours`, `bound_but_off_hours`, `mae`, `bias`, `mae_binding`, `p10_gap`, `roughness`. Add the new columns to `first_cols` and the summary list. The `method` label stays `f"{method}_{stat}"` (e.g. `roll3_hh1_p50`).

**Summary outputs** (`outputs\rhs_method_test\`)
- `scores_by_constraint.csv` and `scores_summary.csv` as now, with the new columns. In the summary, add **sums across constraints** for the hour/MWh metrics next to the medians: the totals are what matter at system level, and the medians hide the big constraints.
- `percentile_tradeoff.csv`: one row per (pool method, P) with total `flow_cut_hours`, total `loose_binding_hours`, total MWh versions, median `mae`, median `binding_ratio`, and `bound_but_off_hours`.
- `percentile_tradeoff.png`: x = total loose-binding hours, y = total flow-cut hours, one line per pool method, points labelled P10…P90. This frontier is the main thing Blake looks at. Follow the `dataviz` skill for styling.
- `best_percentile_by_constraint.csv`: for `PRIMARY_METHOD`, the P that minimises `flow_cut_hours + loose_binding_hours` for each constraint, plus a count table. **Informative only.** Say in the docstring that choosing P per constraint would overfit.
- The module docstring explains the new metrics in plain words, in the same style as the existing flow-cut paragraph.

### A3. `step3_build_plexos.py` / README
- Update the `RHS_STAT` comment (line 32) to say `"pNN"` is accepted. **Do not change the value.**
- README: under the step2 line, explain the P grid, loose-binding hours and the trade-off plot. Fix the broken `outputs\rhs_method_test\previous\` path (line 30-31, an escaped `\r`).

### A4. Part A checks
1. Run `python step2_test_rhs_methods.py` (the cache already holds the 49 ticked constraints, so no download is needed).
2. Regression check: the `roll3_hh1_p50` rows must equal the previous `roll3_hh1_median` rows in `outputs\rhs_method_test\previous\<latest>\scores_by_constraint.csv` for `flow_cut_hours`, `mae` and `bias`, except for `L_PEC_NIL` and the `>=` constraints, whose flow-cut changes because of the sense fix. Print any differences.
3. Monotonicity check (add as a printed check in the script): for each constraint and pool method, `flow_cut_hours` should not increase as P rises, and `loose_binding_hours` should not decrease. Print any violations. There should be none, because a percentile is monotone in q.
4. Open `percentile_tradeoff.png` and a few constraint plots, and check that they make sense.

---

## Part B: ranking exploration

### B1. `mms_queries.py`
- `lookback_window(offset_months=0)`: shift both ends back by `offset_months`, so Y1 = `lookback_window(12)` and Y2 = `lookback_window()`. The default behaviour stays the same.
- `get_binding_intervals(ids, start, end)`: download one month at a time and `ID_CHUNK` IDs at a time:
  `SELECT SETTLEMENTDATE, CONSTRAINTID, MARGINALVALUE, LHS, RHS FROM mms.dispatchconstraint WHERE INTERVENTION = 0 AND MARGINALVALUE <> 0 AND CONSTRAINTID IN (...) AND SETTLEMENTDATE > ... AND <= ...`
  Cache it in `cache\binding_intervals\<YYYY-MM>.csv` with a sidecar `<YYYY-MM>_ids.txt` listing the IDs already queried for that month. On a rerun, fetch only the missing IDs. Only *complete* past months are cacheable; always re-fetch the partial edge months. Optionally also select `VIOLATIONDEGREE` if NEOpoint has it: test with a 1-row query first, and if it is there, add a `violation_hours` column for information.
- Reuse `run_query`, `month_edges` and `safe_name`.

### B2. `step1_find_constraints.py`: small refactor only
Move steps 1–3 (summary, gencondata merge, system-normal test, exclude patterns, min months) into `eligible_constraints(start, end) -> DataFrame`. Move the FCAS-term drop and `mapped_share` into `lhs_checks(df, terms, cp_map, mapped_duids)`. `main()` calls both, and its output must be **unchanged**. step1b imports them, so the two scripts can't drift apart.

### B3. New `step1b_compare_rankings.py` (analysis only; never writes the shortlist)

**Data**
- Y1 and Y2 windows. Eligible constraints in each year come from `eligible_constraints()`. Get LHS terms for the union of both years (`q.get_lhs_terms`, all eligible, not only the top 150), drop FCAS, and compute `mapped_share` with the same rules as step1.
- Binding intervals for the union, both years, via `get_binding_intervals`.
- Regional RRP for both years: new `mms_queries.get_region_prices(start, end)` (`SELECT SETTLEMENTDATE, REGIONID, RRP FROM mms.dispatchprice WHERE INTERVENTION = 0 ...`, one month at a time, cached in `cache\prices\<YYYY-MM>.csv`). Used for the price-separation column and the B5 negative-price filter.
- From the intervals, build a features table per (GENCONID, year): `hours`, `days` (distinct days binding), `monthly_hours` (12 values), `mv_raw = Σ|MV|`, `mv_capped = Σ min(|MV|, MV_CAP) × 5/60`, `hours_recency` (exponentially weighted, `HALF_LIFE_MONTHS`), `congestion_value = Σ min(|MV|, MV_CAP) × |LHS| × 5/60` ($, see "Price impact" below), `curtailed_mwh` (optional, B5), `hours_no_peak_month` (hours minus the biggest single month), `mapped_share`, `region` (from the GENCONID prefix / IC terms), and the set of binding interval timestamps (for overlap).
- Sanity check: Y2 `hours` must equal step1's `binding_hours` (current `constraint_shortlist.csv`) to within 0.1 h for the shared IDs. Print any mismatches.

**Settings**
```python
TOP_NS = [25, 50, 75, 100]
MV_CAP = 1000            # $/MW per interval; sensitivity run at 20000 (about the market price cap)
HALF_LIFE_MONTHS = 3     # recency weighting; sensitivity at 6
DUP_JACCARD = 0.5        # co-binding overlap for "near-duplicate"
DUP_COSINE = 0.8         # LHS factor-vector similarity for "near-duplicate"
ASSET_DUIDS = []         # our DUIDs; empty = asset rule skipped
ASSET_MIN_HOURS = 10     # asset constraints must bind at least this much in the ranking year
```

**Ranking methods.** A registry `RANKERS = {name: fn(features) -> score}`, like `METHODS` in `rhs_methods.py`. Each is a plain function:

| name | score | why test it |
|---|---|---|
| `hours` | binding hours | **current method / baseline** |
| `mv_raw` | Σ\|MV\| | shows how violation pricing distorts it (e.g. `Q_NIL_STRGTH_CKWF` has sum_abs_mv 7.7e9) |
| `mv_capped` (+ `mv_capped_hi` at 20000) | Σ min(\|MV\|, cap) × 5/60 | economic weight without violation outliers |
| `days` | distinct binding days | frequent vs a few long events |
| `recency` (+ `recency_6m`) | exponentially weighted hours | favours the current network; drops constraints that are fading or retired |
| `no_peak_month` | hours − largest month | robust to a one-month burst, while still keeping seasonal constraints |
| `congestion_value` | Σ capped\|MV\| × \|LHS\| × 5/60 ($) | **price-impact proxy**: shadow price × MW it holds back (see below) |
| `curtailed_mwh` | semi-scheduled MWh curtailed while the constraint binds (B5, optional) | **MW-curtailed proxy**, no bids needed |
| `composite` | mean percentile-rank of hours, mv_capped, congestion_value, recency, days | balanced, less sensitive to any single metric |
| `hours_dedup` | `hours`, then near-duplicate demotion (below) | stops the top-N filling up with near-copies (e.g. the `N>NIL_94T*` family) |
| `hours_modellable` | hours × mapped_share (IC/region-only constraints = 1.0) | favours constraints the PLEXOS model can actually represent |
| `+asset` overlay | applied on top of any ranker when `ASSET_DUIDS` is set | Blake's planned extension |

- **Price impact: what is and isn't measurable.** The full effect on regional prices (RRP) would need NEMDE re-runs with and without each constraint, so it is out of scope. The proxies are:
  1. *Congestion value* (ranker above; cheap, because LHS and MV come in the same query). A binding constraint's MV is the $/MWh discount it applies to each LHS term per unit of factor: local price at unit g = RRP − Σ_c MV_c × factor_{c,g}. So `|MV| × LHS` ≈ the $ that participants on the LHS lose per hour, i.e. the congestion cost or interconnector residue. Use capped MV. Caveats to put in the docstring: region (demand) terms and feedback constraints make LHS only roughly MW, and the sign is ignored.
  2. *Local price discount on our assets* (asset overlay): Σ_t MV × factor_{asset}, in $/MWh-intervals. This is directly the price our unit was paid below RRP. It replaces the plain factor-based exposure.
  3. *Regional price separation* (descriptive column only, not a ranker): download `mms.dispatchprice` RRP for both years (small: 5 regions). For constraints with IC terms, record the mean RRP spread between the regions at either end of their interconnectors during binding intervals. When several constraints bind at once, the spread can't be attributed to any one of them, so this is context only.
  4. A definitive later check, outside this plan: PLEXOS runs comparing two candidate shortlists.
- **Near-duplicates.** Two constraints are near-duplicates if the Jaccard of their binding-interval sets is ≥ `DUP_JACCARD` **and** the cosine similarity of their LHS factor vectors (keyed by TERM_TYPE+TERM_ID) is ≥ `DUP_COSINE`. Use union-find to build groups. `hours_dedup` keeps the best-scoring member of each group in rank order and moves the others to the end. Always write `near_duplicate_groups.csv` so Blake can review it, whichever ranker wins.
- **Asset overlay.** Map CP terms to DUIDs (`q.get_cp_to_duid()`). For future projects, also count terms whose DUID is the `proxy_DUID` of a workbook row whose PLEXOS object is in the list. Any eligible system-normal constraint with an `ASSET_DUIDS` term and ≥ `ASSET_MIN_HOURS` binding is added on top of the base top-N. Within the asset set, rank by `asset_price_discount = Σ over binding intervals of capped|MV| × Σ|factor on asset terms|` (proxy 2 above). Write `asset_constraints.csv` (GENCONID, asset DUIDs, factors, hours, in base top-N?). Leave the list empty by default and print "asset rule skipped".

**Evaluation** (for each ranker × N in `TOP_NS`)
- *Backtest (main result).* Rank on Y1 features, select the top N, then score on Y2:
  - `hours_captured`: share of total Y2 binding hours (over all Y2-eligible constraints) that came from the selected set.
  - `mv_captured`: the same, using Y2 `mv_capped`.
  - `congestion_captured` (and `curtailment_captured` if B5 has run): the same, using those features.
  - `interval_coverage`: of the Y2 5-minute intervals where any eligible constraint binds, the share where at least one selected constraint binds.
  - `dead_picks`: selected constraints with zero Y2 binding (retired, renamed or faded).
  - `pct_of_oracle`: captured ÷ the best possible for that N. The oracle is the top N of Y2 by the same target, restricted to IDs that exist in Y1, because new Y2 constraints can't be picked by any method. Also report `unreachable_share`: the Y2 hours from constraints that didn't exist in Y1.
  - `n_dup_pairs` inside the set, `mean_mapped_share`, `n_low_mapped` (< 0.8), and counts by region.
  - `stability`: Jaccard of the top N picked on Y1 vs the top N picked on Y2, for the same ranker.
- *Today's selection* (rank on Y2): `selections_today.csv` is a wide table with GENCONID, one rank column per ranker, the features, and `ticked_now` from the current shortlist. `changes_vs_current.csv` lists, for each ranker at N=50, which constraints enter or leave compared with the current ticks.
- Say clearly in the outputs and the docstring that `hours_captured` naturally favours the `hours` ranker and `mv_captured` favours `mv_capped`. Read the scores together, along with `interval_coverage` and `dead_picks`.

**Outputs** go to `outputs\ranking_test\` (archive old ones to `previous\<stamp>\`): `backtest_scores.csv`, `coverage_curve.png` (x = N, y = Y2 hours captured, one line per ranker, with the oracle as a dashed line; use the dataviz skill), `selections_today.csv`, `changes_vs_current.csv`, `near_duplicate_groups.csv`, `asset_constraints.csv` (if set), and `run_info.txt` (windows, settings, counts). At the end, print a short console summary: the backtest table at N=50 sorted by `hours_captured`.

### B5. Optional: MW-curtailed proxy (do this after B3 works)
Bids are not needed for **semi-scheduled** units (wind and solar). For those, MMS records the available MW and the cleared MW, so spilt MW = `AVAILABILITY − TOTALCLEARED` in intervals where `SEMIDISPATCHCAP = 1`. Scheduled units (gas, BESS, hydro) can't be done without bids, so leave them out and say so.
- First run a 1-row query to confirm the `mms.dispatchload` column names (`DUID, SETTLEMENTDATE, AVAILABILITY, TOTALCLEARED, SEMIDISPATCHCAP`, and `UIGF` if present, which is better than AVAILABILITY). If they aren't there, skip B5 and report.
- New `mms_queries.get_semidispatch_curtailment(duids, start, end)`: one month at a time, with `INTERVENTION = 0 AND SEMIDISPATCHCAP = 1` and DUIDs in chunks. That keeps it small (capped intervals only). Cache in `cache\curtailment\<YYYY-MM>.csv` using the same id-sidecar pattern as B1. DUIDs = semi-scheduled DUIDs (`get_duid_schedule_types`) behind CP terms with a **positive** factor in a `<=` candidate (the terms the constraint pushes down; mirror this for `>=`).
- Attribution: for each curtailed (DUID, interval), split the curtailed MW among the candidate constraints binding in that interval that contain the DUID, in proportion to `|MV × factor|`. Then `curtailed_mwh = Σ × 5/60`. Drop intervals where the region's RRP < 0 (needs the B3 `dispatchprice` download), because that curtailment is probably economic (driven by bids) rather than network.
- Caveat for the docstring: this is a lower bound (scheduled units are not counted) and some economic curtailment at RRP ≥ 0 is still mixed in.

### B4. Part B checks
1. After the B2 refactor, run `python step1_find_constraints.py` and diff `constraint_shortlist.csv` against the copy it saves in `shortlist_history\`. If the latest MMS date hasn't moved, they should be identical. Otherwise, differences should only come from the new data. Restore Blake's include edits if anything goes wrong (the history copy has them).
2. Run `python step1b_compare_rankings.py`. The first run downloads Y1 and Y2 binding intervals (expect tens of minutes; check the cache is reused on a second run, which should take under a minute plus the edge months).
3. Consistency checks printed by the script:
   - the `hours` ranker on Y2 reproduces step1's rank order;
   - Y2 hours match step1's `binding_hours`;
   - at N = all eligible, `hours_captured` = 1 − `unreachable_share`;
   - the oracle ≥ every ranker.
4. Spot-check `near_duplicate_groups.csv` (expect the `N>NIL_94T`, `N>NIL_94T_947`, `N>NIL_94T_75` family to be grouped) and a few rows of `changes_vs_current.csv`.
5. Set `ASSET_DUIDS` to one known DUID (e.g. one in `N>>NIL_060_051`) for a smoke test, then reset it to empty.

---

## Implementation order (for Sonnet)
1. A1 → A2 → run and do the A4 checks → A3 README.
2. B1 → B2 (verify the shortlist is unchanged) → B3 → run and do the B4 checks → B5 (optional curtailment, re-run step1b) → README section for step1b.
3. Report back to Blake with: the trade-off plot and table (which P sits at a sensible knee), the backtest table at N=50, and the list of constraints each leading ranker would add or drop. **Do not** change `RHS_STAT`, the step1 ranking or `TOP_N`. Leave that choice to Blake. Once a ranker is chosen, the follow-up is a `RANK_METHOD` setting in step1 that uses the same `RANKERS` registry.

## Files
- Modify: `rhs_methods.py`, `step2_test_rhs_methods.py`, `mms_queries.py`, `step1_find_constraints.py` (refactor only), `step3_build_plexos.py` (comment only), `README.md`
- New: `step1b_compare_rankings.py`
- New caches: `cache\binding_intervals\`, `cache\prices\` (dispatchprice RRP), `cache\curtailment\` (B5); new outputs: `outputs\ranking_test\`
