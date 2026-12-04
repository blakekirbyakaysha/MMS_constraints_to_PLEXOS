# Known issues and possible further work

Single list of everything open as of **2026-12-04**. Method evidence lives in the other docs; this file only says what
is unfinished, risky or deliberately left. Items marked **Decided** were settled by Blake; don't reopen them without a
new reason.

## 1. Before the first real use (not yet done)

| Item | Detail |
|---|---|
| **PLEXOS import checks** | Never done. Import a fresh build of each type and check: the data files `AE Constraint RHS` and `AE Outage Constraint RHS` exist and are read as expected (Name/Year/Month/Day/Period for the outage file); an outage constraint is unconstrained outside its windows; nothing is active when the `Outage Constraints` scenario is off; equality `_LE`/`_GE` pairs hold the LHS at the RHS inside the windows. |
| **Mapping gaps** | The mapping workbook still lacks some DUIDs. Latest outage build (`outputs\build_outage\2026-12-04_1335`): 51 issues (31 "CP with no DUID", 20 "unmapped DUID"). Latest system-normal build (`2026-12-04_0951`): 29 issues, 18 of them the same mapping gaps. DUIDs involved: HEZ1, PIBESS1, AJRB1M/3M, NCLB1C, VMWF1F/2F, VH021H, SHPUMP, PUMP1/2, MBPS2PV1, TB3B1, SMFBESS2, LCWF1. Fix in the workbook or add to `issues_ignore.csv` (see README, "Fixing common issues"). Adding a DUID does not clear a paired "CP with no DUID" row: MMS has not linked that connection point to a DUID. |
| **Four new system-normal constraints with thin RHS history** | L_PEC_NIL, N^^N_NIL_LTWG, N>>NIL_BUTX_BUTX_LV, N>NIL_94T_72 have RHS in fewer than 6 of 12 months (other months are copied from the nearest). They look like new constraints that bind a lot now, not retired ones. Kept; not formally confirmed. Revisit at the next step1 run. |
| **Stale-data check** | Static copies (`resources\` CSVs and the mapping workbook) are refreshed by hand. See README, "Refreshing static data". The Renewmap API key expires in May 2027. |

## 2. Known limits of the method

**System-normal build**
- Tick count is `TOP_N = 75` by binding hours. About 20% of the following year's binding hours come from constraints
  that don't exist yet, so a regular step1 refresh matters more than a larger N. (Decided: keep the `hours` ranker; no
  recency tie-break; no merging of same-LHS families. `lhs_families.csv` is review information only.)
- RHS is P40 of `roll3_hh1` (month x half-hour). A perfect RHS only scores about 0.5 on binding ratio, so the target
  is not 1. P50 under-binds; P25 cuts too much real flow. (Decided.)
- `S>NIL_HUWT_STBG3` is deliberately unticked. (Decided.)
- Curtailment-based ranking (Part B5) was not built; the data exists in `dispatchload` / `dispatchconstraint`.
  Skipped on the recommendation that ranking by hours is close to the best of those tried.
- No `>=` constraint is ticked, and `L_PEC_NIL` (the only `=`) has too little data for step2.

**Outage build**
- **State-dependent constraints** (`rhs_review = stepping`): their limit depends on the status of other units, so
  history can't predict which state an outage produces. Stepping constraints (spread >= 1.0) get P75 instead of P40.
  The `Q_2+1_R2/R3/R4` families sit in the loose guard state, which for R4 members is the loosest state, so a real
  far-north Queensland limit during an outage may be understated. (Decided: no per-outage override file.)
- **Guard** (looser of P40 and the last episode when P40 is more than 10% tighter than the last episode): backtest
  cut the "too tight" share from 59% to 22% on flagged constraints at the cost of "too loose" rising from 6% to 18%.
  It was extended to rating constraints without its own backtest.
- **Line-rating constraints:** the rating added back is a 2-year month x half-hour average, not the rating of the
  day (about 2 points of binding left on the table). Some ratings are published only intermittently. The factor for
  formulas with MIN/STEP/if-then-else terms is approximate. Formulas with several rating terms keep plain method 2.
- **Rating step changes** (root causes behind two guarded constraints, V>>X5_WBBA_KGBE and V>>DBT_DDTX3_DDTX): the
  rating average runs over calendar months across a step change in the rating level, and residuals use the factor
  at the time. See section 3, item 1.
- **RHS above 5,000 MW:** 14 NSW line-81/82 constraints have a real RHS above the 5,000 MW "switched off"
  threshold (large Scale factor, about 3.96), so they are treated as switched off. None bound in 24 months; none
  ticked. A known edge of the `SWAMP_MW` rule.
- **Weak RHS** (methods 3 to 5: donors, CONSTRAINTVALUE, no limit) were tested on constraints that do have history,
  not on the 25 that really lack it. In about 12% of test episodes the best donor was effectively the same constraint
  under another ID.
- **Untested:** `>=` constraints (P60 rule rests on logic, not evidence); `=` constraints (median RHS, never ticked by
  default, tests left them out).
- **Horizon:** 2 months. The NOS changes daily, so rebuild at every model build. Windows with unusable times (2099
  placeholders, missing, end not after start) are excluded and listed in `outage_dates_unconfirmed.csv`. Open-ended
  GENCONSETINVOKE rows (end 9999) for sets that have really ended can make a constraint look affected when it is not
  (N>NIL_998_18, N>NIL_9R5_9R6_N and its twin, T>T_NIL_*_HM): a data quirk.
- **Constraints with only one episode** use that single episode's profile; anything that last bound before the
  24-month RHS history falls to donors.
- **Decided:** S_PPT+SNPT+BLVR_220 and V::N_HWSM_V1 stay unticked. L_PEC_NIL stays in system normal;
  Q>NIL_CPWU_CLWU_RAD and N^^N_6CGH_WGLT are outage-only.

## 3. Possible further work (not started)

1. **Fix the rating root causes** ("option 2" in the 2026-12-04 handoff). Build the rating average from the current
   rating level (for example the last 12 months) rather than calendar months across a step; compute residuals with
   the latest factor over the whole history. Needs its own holdout test: extend `analysis\outage_rating_test.py`.
2. **Per-outage-window override** for state-dependent constraints (for example an `outage_rhs_override.csv` read by
   step5b). Declined for now; revisit if the Q_2+1 families matter in a real run.
3. **Use the real rating of the day** instead of the 2-year month x half-hour average, if a forward rating source
   (AEMO ratings forecast) becomes available.
4. **A real forward source for equality constraints**, then test them.
5. **Automate the static-data refresh** (Renewmap and OpenElectricity CSVs) and the mapping-gap check; a "missing
   DUIDs" report that lists only the new gaps since the last build would save reading `issues.csv`.
6. **Curtailment-aware ranking** (Part B5), if the hours ranker is later judged to over-select curtailed periods.
7. **Dependencies and tests:** no automated tests exist. A tiny regression check (same-data rebuild equals the stored
   build) would catch accidental changes. `requirements.txt` is unpinned.
8. **Solve time:** the outage build ticks 232 constraints and the system-normal build 74. The effect on PLEXOS solve
   time is unmeasured; `default tick` rules (bound in 24 months or constant RHS) could be tightened if it matters.

## 4. Environment gotchas

- **Concurrency:** the MMS account allows 10 concurrent requests. When it is saturated, NEOpoint returns a message as
  the CSV header. `lib\mms_queries.qt_post_request` waits and retries ("NEOpoint is at its concurrent-request limit").
- **Run times:** step1 about 10 minutes; step5a 6 to 11 minutes when cached (25 on the first run); step3 and 5b a few
  minutes. Run the long ones in the background with `python -u` and a log file.
- **Overwrites:** step1 and step5a overwrite their shortlist (your edits are kept; a dated copy goes to
  `shortlist_history\`). Close the shortlist and the mapping workbook in Excel before running anything.
- **Python on this machine:** `python -I` drops user site-packages (numpy not found): don't use it for project
  scripts. Two intermittent native crashes (exit 139 / illegal instruction inside a pandas copy, or a per-group
  loop) did not reproduce on rerun; if one hits, rerun, and prefer numpy grouping in large loops.
- **Edits:** `README.md` has CRLF line endings. Use the Edit tool, not Python heredocs, for edits containing `\n`
  inside strings (a non-raw heredoc turns them into real newlines). Write analysis scripts to a file rather than long
  bash heredocs.
- **Network:** HTTPS to NEOpoint needs `truststore` (Netskope). A 24-month aggregate query times out, so counts are
  fetched monthly and cached in `cache\constraint_data\real_counts\`.
- **Cache:** `cache\` is about 3 GB and gitignored. `cache\outage_rhs\rhs\` (1.2 GB) took hours to download and
  is only needed by the analysis scripts; everything else rebuilds on demand.
- **Step2 regression:** comparing step2 scores to archived ones is unreliable because the lookback window rolls with
  today's date; same-data checks are reliable.
