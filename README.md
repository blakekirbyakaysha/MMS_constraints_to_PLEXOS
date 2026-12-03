# MMS constraints to PLEXOS

Picks the most-binding system-normal NEM constraints from MMS (via NEOpoint), and writes PLEXOS import files for them: constraint memberships, properties and a Month x half-hour RHS profile. Constraint names get `_MMS` on the end (e.g. `S>NIL_MHNW1_MHNW2_MMS`) so they never clash with constraints already in the model. New (future) projects with no DUID borrow the factors of a nearby "proxy" DUID.

## Setup
- Global `python` with pandas, requests and truststore (`python -m pip install -r requirements.txt`), run from this folder. `truststore` makes Python trust the Windows certificate store, which is what lets HTTPS to NEOpoint verify on the company network (Netskope).
- NEOpoint key: set the `NEOPOINT_API_KEY` environment variable, or put the key on one line in `neopoint_key.txt` in this folder. The file is in `.gitignore`; never commit it.
- `resources\` needs `renewmap_projects.csv` and `openelectricity_facilities_flat.csv` (only for the new-project steps).
- Close the mapping workbook in Excel before running scripts.

## Static data sources (need manual refreshing)
These files are copies, not live feeds. Nothing updates them automatically, so check them before a new run.

| File | Where it comes from | When and how to refresh |
|---|---|---|
| `DUID PLEXOS mapping with BESS.xlsx` | Hand-maintained mapping of DUID to PLEXOS object and category (plus `proxy_DUID`, `latitude`, `longitude` for new projects) | Append every new object added to the PLEXOS model (existing, new or battery). It is never regenerated, so a missing row shows up as `unmapped DUID` / `CP with no DUID`. |
| `resources\renewmap_projects.csv` | Renewmap project list, exported by the NEM mapping project (repo `Akaysha-Energy/NEM-mapping`) as `output\renewmap_projects.csv`. The mapping project pulls it from the Renewmap API (`api.renewmap.com.au`) on each build. | Rebuild or refresh the mapping project (`python build_map.py --refresh-only`), then copy the CSV into `resources\`. Needed when new projects appear or project locations change (step 4a). The Renewmap API key expires every 6 months (current key: May 2027). |
| `resources\openelectricity_facilities_flat.csv` | OpenElectricity facilities (operating and commissioning units, with DUIDs), pulled from the OpenElectricity API (`api.openelectricity.org.au/v4/facilities/`) by the same NEM mapping project into `data\openelectricity_facilities_flat.csv` | Same refresh as above, then copy the CSV into `resources\`. Needed for proxy DUID suggestions (step 4b). |

After refreshing either CSV, rerun steps 4a and 4b; your earlier edits in `new_projects_located.csv` and existing `proxy_DUID` entries are kept.

Everything else (MMS constraint data, RHS and LHS history) is pulled from NEOpoint, and some downloads are cached in `cache\` (e.g. `cache\constraint_data\`). Delete the relevant cache folder to force a re-download.

## Run order
1. `step1_find_constraints.py` ranks constraints and writes `constraint_shortlist.csv`. Edit the `include` column (y = build it). Reruns keep your edits and save a dated copy in `shortlist_history\`. The first run takes about 10 minutes.
2. New projects (only when the workbook's project list changes):
   `step4a_locate_projects.py` gives `new_projects_located.csv`. Check each row, set `confirmed` (y, or n to ignore), or type the right Renewmap name in `renewmap_name`.
   `step4b_suggest_proxy_duids.py` gives `proxy_suggestions.csv`. Copy the proxies you accept into the workbook's `proxy_DUID` column. Type `0` where there is no suitable proxy. Existing proxies are skipped on reruns.
3. `step3_build_plexos.py` builds everything into a new folder `outputs\build\<date_time>\` (nothing is ever overwritten). An equality ("=") constraint whose RHS profile has cells at or above 5,000 MW gets a WARNING in `issues.csv`: for an equality those values don't switch it off, they force the LHS to that value.
`step2_test_rhs_methods.py` is only for revisiting the RHS pooling method and statistic (currently `roll3_hh1`, P40, chosen 2026-11-27 from step2 and `step2b_binding_ratio_charts.py`; `RHS_STAT` in step3 also accepts `"pNN"`, e.g. `"p75"`). It scores every pooling method (`roll3_hh1`, `month_hh`, `season_hh`, `month_4h`) at P10, P25, P40, P50, P60, P75 and P90, plus the `month_hh` mean as a baseline. The profile limit is a percentile of the pooled RHS values, so a higher P gives a higher limit. Two scores pull in opposite directions:
   - **flow-cut hours** (hours per year the actual flow was above the limit the profile would set, so the model would cut a real flow: over-constraining). It respects the constraint sense (`<=`, `>=`, `=`). Higher P lowers it.
   - **loose-binding hours** (hours per year the constraint really bound but the profile limit is looser than the real RHS, so the model allows more flow than the real market did: under-constraining). Higher P raises it. `flow_cut_mwh` and `loose_binding_mwh` give the sizes, `bound_but_off_hours` counts hours the profile says "off" while the constraint really bound, and `binding_ratio` compares how often the profile and reality bind. The target is not 1 but what a perfect RHS scores under the same half-hour scoring (about 0.5 for system normal; `step2b_binding_ratio_charts.py` reports it as "perfect RHS" and each P as `vs_perfect`; P40 is 0.88x perfect).

   Read `outputs\rhs_method_test\percentile_tradeoff.png` (x = total loose-binding hours, y = total flow-cut hours, one line per pooling method): pick P near the knee of the curve, not simply where flow-cut is lowest. `percentile_tradeoff.csv` has the numbers, `scores_summary.csv` has medians and totals across constraints, and `best_percentile_by_constraint.csv` is informative only (choosing P per constraint would overfit one year of data). Actual flow is downloaded once into `cache\constraint_data\`. Previous outputs are kept in `outputs\rhs_method_test\previous\`.

`step1b_compare_rankings.py` is only for revisiting how step1 ranks constraints (analysis only: it never writes the shortlist). It uses step1's own eligibility rules on two years: Y1 = the year before step1's window, Y2 = step1's window. It ranks with 12 methods (`RANKERS`: binding `hours` = the current method, capped and raw marginal value, distinct `days`, `recency`, `no_peak_month`, `congestion_value` = capped |MV| x |LHS|, a `composite`, and more), then backtests: rank on Y1, take the top N, and score on Y2 (`hours_captured`, `mv_captured`, `congestion_captured`, `interval_coverage`, `dead_picks`, `pct_of_oracle`, `stability`). `hours_captured` naturally favours the `hours` method and `mv_captured` favours `mv_capped`, so read the scores together. Outputs go to `outputs\ranking_test\`: `backtest_scores.csv`, `coverage_curve.png`, `selections_today.csv` (every method's rank for today), `changes_vs_current.csv` (what each method would add to or drop from your current ticks at N = step1's `TOP_N`) and `lhs_families.csv` (constraints with near-identical LHS that take turns binding; candidates to merge). Set `ASSET_DUIDS` to list constraints on our own units in `asset_constraints.csv`. Binding intervals and prices are cached in `cache\binding_intervals\` and `cache\prices\`. The first run takes about 20 minutes, and a rerun about 7 (mostly step1's monthly summaries).

## Planned-outage constraints
Adds the constraints that planned network outages will switch on, read from AEMO's Network Outage Schedule (NOS), for the next 2 months only. Beyond that the model stays system-normal only. These constraints are built separately from the system-normal build and sit in their own PLEXOS scenario, `Outage Constraints`, so they can be switched on or off together. Re-run both steps at every model build: the NOS changes daily.

1. `step5a_outage_sets.py` reads the NOS and writes `outage_constraint_shortlist.csv`, one row per constraint. Edit its `include` column (y = build it). Reruns keep your edits and save a dated copy in `shortlist_history\`. The first run downloads 24 months of RHS history for several hundred constraints into `cache\constraint_data\` (about 25 minutes, including the family donors); later runs fetch only the new days and take a few minutes.
   - **Which outages:** statuses SUBMIT, RESUBMIT, MTLTP, STLTP, PDLTP, PTP and PTR, latest record of each resubmission chain, each set timed by its own start and end. Windows whose times can't be used (placeholder dates in year 2099, a missing time, or an end not after the start) are listed in `outage_dates_unconfirmed.csv` with a `problem` column, not built. Long outages are kept (`long_outage` flag). The rules are in `nos_schedule.py`; Kino reads the NOS with the same rules.
   - **Which constraints:** every constraint in those sets, minus step1's exclusions (unit-specific, FCAS, test and so on; see `outage_excluded.csv`).
   - **Ticked by default:** constraints that bound in the last 24 months, plus those with a constant RHS, as long as the RHS profile can bind (`can_bind`: below 5,000 MW in at least one half-hour; a profile that is switched off all day does nothing in PLEXOS). Not ticked: constraints already ticked in `constraint_shortlist.csv` (always on in the system-normal build, so step5b skips them) and equality constraints, which you tick case by case (see the next point).
   - **RHS** (`rhs_method` column; the rule and its tests are in [docs/outage_rhs.md](docs/outage_rhs.md), code in `outage_rhs.py`): 48 half-hour values, the same on every day of a window. The first method that applies: 1 constant RHS, used exactly; 2 own history (P40 of each half-hour with its neighbours, P60 for ">="); 3 median of similar constraints ("family donors"); 4 CONSTRAINTVALUE; 5 no limit. Methods 3 to 5 are weaker: `rhs_weak = y`, and step5b lists them in `issues.csv`. `rhs_note` explains anything unusual (for example a formula that says constant while dispatch shows a varying RHS).
   - Other outputs in `outputs\outage_sets\`: `outage_windows.csv` (one row per outage x set: times, status, substations, equipment, reason, first submitted), `outage_window_constraints.csv`, `outage_rhs_profiles.csv`, `horizon.csv`, `run_info.txt`.
2. `step5b_build_outage.py` builds the ticked rows into a new folder, `outputs\build_outage\<date_time>\`. `--ids` builds just the IDs given, into `outputs\build_outage_ids\`.
   - Constraint names end in `_MMSOUT`, so they never clash with the system-normal `_MMS` constraints. An equality ("=") constraint can't be switched off by its RHS (a no-limit value would force the LHS to 100,000), so it is built as two constraints with the same LHS, `_MMSOUT_LE` ("<=") and `_MMSOUT_GE` (">="). Inside its windows the pair holds the LHS at the RHS, like the equality; outside, both are no limit. Its RHS is the median (an equality has no tight side), and `issues.csv` lists each pair for checking. The LHS is built exactly as in step3. Category `MMS outage constraints`; same penalty price and MT/ST switches as step3.
   - The RHS comes from a separate dated data file, `AE Outage Constraint RHS` (`PLEXOS_RHS_outage.csv`: Name, Year, Month, Day, Period, Value; Period 1 = 00:00-00:30, NEM time). It holds one value per half-hour of the horizon: the profile inside the constraint's outage windows (rounded outward to whole half-hours), and no limit (100,000, or -100,000 for ">=") outside them. A no-limit row dated 2000-01-01 and another at the horizon end cover any model dates before or after the horizon.
   - It warns if step5a's NOS read is more than 2 days old.
   - Before relying on the first import, check in PLEXOS that a constraint is unconstrained outside its windows, and that nothing is left active with the `Outage Constraints` scenario off.

Background and analysis: Phase 0 (horizon, statuses, overlap with system normal) is in [docs/outage_constraints.md](docs/outage_constraints.md), with scripts `outage_checks.py` and `outage_check_overlap.py` (outputs in `outputs\outage_checks\`). The RHS analysis script is `outage_rhs_test.py` (outputs in `outputs\outage_rhs_test\`). None of these are needed to build.

## Folder map
| Path | What it is |
|---|---|
| `step1_*.py` … `step4b_*.py` | The pipeline (see Run order). `mms_queries.py` (NEOpoint queries), `rhs_methods.py` and `writing_plexos_functions.py` are shared helpers. |
| `step5a_*.py`, `step5b_*.py` | Planned-outage constraints (see above), with helpers `nos_schedule.py` and `outage_rhs.py`. |
| `outage_check*.py`, `outage_rhs_test.py` | Planned-outage analysis (see above). |
| `constraint_shortlist.csv`, `outage_constraint_shortlist.csv`, `issues_ignore.csv`, `new_projects_located.csv`, `DUID PLEXOS mapping with BESS.xlsx` | Hand-edited inputs. |
| `resources\` | Static source files (see Static data sources). |
| `outputs\build\`, `outputs\build_outage\` | PLEXOS builds, one folder per run. `outputs\outage_sets\`: step5a's outputs. `outputs\rhs_method_test\`, `outputs\ranking_test\`, `outputs\outage_checks\`, `outputs\outage_rhs_test\`: analysis outputs. |
| `docs\` | Write-ups of analysis and decisions. |
| `shortlist_history\` | Dated copies of the shortlists, saved by step1 and step5a before each rerun. |
| `cache\` | Downloads (gitignored, safe to delete). |
| `old\` | Superseded files kept for reference only; nothing reads them. |

## Outputs (in the build folder)
- `PLEXOS_Memberships.csv`, `PLEXOS_Properties.csv`: import into PLEXOS. Properties point at the data file `AE Constraint RHS`.
- `PLEXOS_RHS.csv`: the data file. Pattern format is `M1, P1` (with a space), as PLEXOS accepts.
- `build_summary.csv`: terms built and `built_factor_share` per constraint (below 0.9 means part of the equation is missing).
- `issues.csv`: things to look at. `issues_ignored.csv`: issues hidden by `issues_ignore.csv`. `run_info.txt`, `inputs_used\`: what produced this run.
Rows for new projects have memo ending `proxy`.

## Reviewing new-project proxies (important)
The scripts do not know whether a PLEXOS object is scheduled or which line it is on.
- A **non-scheduled** object must not get a `proxy_DUID` and must not pick up NEMDE constraints.
- The nearest DUID can be on a different line from a farther one. Check `second_duid` and the network before accepting.
- Proxies suggested are always scheduled or semi-scheduled in MMS. A proxy in no built constraint is fine; it is used if the constraint list changes.

## Fixing common issues
- `unmapped DUID` / `CP with no DUID`: add the DUID to the workbook (`DUID`, `PLEXOS_Object`, `Category`).
- Known and accepted issues: add a row to `issues_ignore.csv` (columns `issue, term_id, GENCONID, reason`; a blank cell matches anything). They then show only in `issues_ignored.csv`.
- Interconnector name differs in PLEXOS: add it to `IC_NAME_MAP` in `step3_build_plexos.py`. Line categories are in `PLEXOS_LINE_CATEGORY` (NSW1-SA1 is Project EnergyConnect).
- Wrong project location: fix `latitude`/`longitude` in the workbook, or `renewmap_name` in `new_projects_located.csv`.
- `proxy DUID not in MMS dudetailsummary`: typo in `proxy_DUID`.
- `RHS history covers few months` (also printed as a WARNING at the end of a build): the constraint has RHS data in fewer than 6 of 12 months (`MIN_MONTHS_WITH_RHS` in step3). Its other months are copied from the nearest month with data, so they are a guess. Check it is still in use (it may be temporary or replaced by another constraint); if not, set `include` to n in `constraint_shortlist.csv`.

## Decisions
- Window: last 12 months. Rank by binding hours; top 75 pre-ticked (`TOP_N` in step1; raised from 50 after the step1b backtest); Sub-equations and unit-specific, FCAS, test and rate-of-change constraints excluded.
- System normal = name contains `NIL`, or the description says Out = Nil, system normal or no outages; **and** not switched on only by NOS outage sets (`outage_only_ids` in step1, added 2026-12-02: some outage constraints have NIL names, e.g. Q>NIL_CPWU_CLWU_RAD).
- RHS: P40 of `roll3_hh1` pooling (`RHS_METHOD`, `RHS_STAT` in step3), 576 cells per constraint; "no limit" values kept (about 10,000 MW), no cap.
- Batteries are one PLEXOS object: Load coefficient = minus Generation coefficient. Scheduled loads (pumps) get `Pump Load Coefficient`.
- New projects: proxy = nearest scheduled station within 25 km, reviewed by hand; location from Renewmap or the workbook.
- Old notebook and the old RHS CSV are in `old\`.
