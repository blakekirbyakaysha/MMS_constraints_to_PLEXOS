# Handoff: apply the method 2 guard to line-rating constraints (written 2026-12-04)

For a fresh session. Branch `outage-constraints`. Guard work committed and pushed (9409a44).

## Status (updated 2026-12-04, later)

**Done and pushed (9409a44):** the method 2 guard now also covers "2 own_history + rating" constraints (untested in the
backtest). V>>X5_WBBA_KGBE and V>>DBT_DDTX3_DDTX are `rhs_guarded = looser`; DDTX3's December RHS no longer sits 600 MW below
January. step5a run: 59 guarded, 22 on P75, 232 ticked.

**step5b run 2026-12-04** -> `outputs/build_outage/2026-12-04_1313` (232 constraints, 60 issues: 31 "CP with no DUID", 29
"unmapped DUID"; only `Q_LCWF1_ZERO` has built_factor_share < 0.9). The issues are mapping gaps (WILLBES1, HEZ1, NCLB1C, PIBESS1,
VMWF1F/2F, AJRB1M/3M, SHPUMP, LCWF1 and others), not RHS problems. Not yet committed.

**Flagged charts reviewed (pages 1-4).** Nothing needing a fix. Notes: V::N_LTWG_S2 / V2 under P75 jump to about 3,000 MW
at half-hours 29-33 (history about 500), loose, accepted; V::N_HWSM_Q2 is mostly switched off.

## Decisions by Blake (2026-12-04, do not re-litigate)

- Q_2+1_R2/R3/R4 families: leave in the loose state (guard result); no override file. Better loose than over-constrained.
- S_PPT+SNPT+BLVR_220 and V::N_HWSM_V1 stay unticked.
- The end-to-end run is being done through this process; no separate resume.

## Follow-up (not done): fix the root causes (Blake's "option 2")

Needs its own test:
- Build the rating average from the current rating level (for example the last 12 months), not calendar months across a step change.
- Compute residuals with the latest factor for the whole history (or handle the factor change another way).
Code: `lib/outage_rhs.py`, `rating_by_month` and `rating_profile`. Existing rating test: `analysis/outage_rating_test.py`.

## State of the repo (2026-12-04, end of session)

Done this session, all **uncommitted**:
- `lib/outage_rhs.py`: `episode_numbers`, `episode_profile`, `last_episode_profile`, `tightness`, `history_spread`, `own_profile_at`, `donor_profiles` (split out of `donor_median`).
- `lib/mms_queries.py`: `qt_post_request` now waits and retries when NEOpoint answers with its "10 concurrent requests" message (it was failing step5a repeatedly). Affects every script that queries MMS.
- `step5a_outage_sets.py`: writes `outage_donor_profiles.csv`; new shortlist columns `rhs_review`, `rhs_guarded`, `vs_last_pct`, `hist_spread`; the method 2 guard (`GUARD`, looser of P40 and last episode when more than 10% tighter than the last episode; `rhs_guarded = looser`); the stepping rule (plain method 2 with `hist_spread` >= 1.0 uses P75, P25 for ">=", not P40, except the `Q_2+1_` family; `rhs_guarded = p75`). Settings: `REVIEW_TIGHT` 0.10, `REVIEW_STEPPING` 1.0, `STEPPING_PERCENTILE` 75, `STEPPING_EXEMPT`.
- `step5c_plot_rhs_review.py` (new): charts ticked constraints against own history; `--flagged` for the flagged ones only; `--all` includes method 1. Output `outputs/outage_sets/rhs_review/` is overwritten each run.
- `analysis/outage_rhs_guard_test.py` (new): the backtest (295 constraints, 1,803 held-out episodes). Output `outputs/outage_rhs_guard_test/`.
- `docs/outage_rhs.md` ("Review flags" section) and `README.md` updated.
- Latest step5a run: 897 constraints in the sets, 737 in the shortlist, 232 ticked; 38 guarded (30 ticked), 22 on P75 (12 ticked).

Run `git status` first. The mapping workbook, `constraint_shortlist.csv` and `outputs/build/` also show as modified from earlier in the day (Blake's step3 run and mapping edits).

## Decisions already made by Blake (do not re-litigate)

- Guard: adopted (backtest: where P40 is more than 10% tighter than the last episode it is too tight on 59% of the next episode's half-hours; the looser-of rule cuts that to 22%, at the cost of too-loose rising from 6% to 18%).
- Stepping threshold raised from 0.5 to 1.0.
- P75 for stepping constraints other than Q_2+1 (not P90: P90 is more than 10% too loose 70% of the time).
- Masked guard (loosen only where the last episode has real data) was tested and rejected: worse on flagged constraints.

## Still open

- Map the DUIDs in step5b's `issues.csv` (workbook `DUID PLEXOS mapping with BESS.xlsx`), then rerun step5b.
- Commit the step5b output and Blake's mapping / step3 changes (kept out of 9409a44).
- Optional: fix the rating root causes (below).

## Environment notes

- `python step5a_outage_sets.py` takes 6 to 11 minutes; run it in the background and keep the log. It overwrites `outage_constraint_shortlist.csv` and saves a dated copy in `shortlist_history/`. Close the shortlist in Excel first.
- The MMS account allows 10 concurrent requests. When it is saturated (another session or user), queries return a message as the CSV header; the new retry code waits it out and prints "NEOpoint is at its concurrent-request limit".
- Use the Edit tool, not Python heredocs, for edits containing `\n` inside strings: a non-raw heredoc turns them into real newlines.
