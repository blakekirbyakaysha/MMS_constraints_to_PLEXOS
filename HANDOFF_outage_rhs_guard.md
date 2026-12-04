# Handoff: apply the method 2 guard to line-rating constraints (written 2026-12-04)

For a fresh session. Branch `outage-constraints`. **Nothing from 2026-12-04 is committed** (see "State of the repo").

## The task (Blake chose "option 1")

Apply the existing method 2 guard to the "2 own_history + rating" constraints, so that where the built RHS is more than
10% tighter than the most recent episode, it is raised to the looser of the built profile and the last episode's profile.

Why: the guard and the stepping rule currently skip rating constraints (the backtest never replayed the rating
adjustment). Two ticked rating constraints are flagged `tight` and look wrong on `outputs/outage_sets/rhs_review/page_3.png`:

| Constraint | Built vs last episode | Cause (found 2026-12-04) |
|---|---|---|
| V>>DBT_DDTX3_DDTX | 52% tighter (Dec built RHS about 350 to 740 MW, last episode about 1,000 to 1,340 MW) | The rating (VRAT20_DD_TX_H3, factor 3.418) is 240 MW in the early history (Dec 2024 to mid-2025) and 400 MW from Aug 2025: a step change, not seasonal. The rating is also only published while the constraint is in dispatch, so the calendar-month averages rest on few days. December's average comes only from the 240 era (820 MW), January's from the 400 era (1,367 MW). January looks right; December and February do not. |
| V>>X5_WBBA_KGBE | 23% tighter (built about 610 to 690 MW, plain P40 about 740 to 820 MW, recent episodes 800 to 950 MW) | Formula change on 2026-10-12: rating factor 1.153 to 1.029, but the RHS level barely moved (the other terms shifted by about +125 MW). Past residuals are computed with each version's own factor, so they understate the new formula by about 90 to 100 MW. |

Only these two of about 190 rating constraints are flagged `tight`, so the effect is narrow.

## How to do it

1. `step5a_outage_sets.py`, block "# 4b. Method 2 guard" (search `GUARD`). The condition is
   `GUARD and r.get("rhs_method") == 2 and not r["rhs_rating"] and sense != "=" and g in last_prof and vs_last[g] > REVIEW_TIGHT`.
   Drop `not r["rhs_rating"]`. Rating profiles are 12 x 48 (one row per month), and the existing line
   `profiles[g] = loose(profiles[g], last_prof[g][None, :])` already broadcasts, so no other change is needed there.
   The trigger uses `vs_last[g]`, computed from the horizon's first month (`profiles[g][first_m]`). For DDTX3 the first month
   (December) is the bad one, so that works; decide whether to trigger on the worst horizon month instead.
2. Keep `rhs_guarded = looser` and the `rhs_note` text. Check that `rhs_method` still reads "2 own_history + rating".
3. Docs: [docs/outage_rhs.md](docs/outage_rhs.md), section "Review flags". Remove or rewrite the sentence saying the two
   flagged rating constraints (V>>X5_WBBA_KGBE, V>>DBT_DDTX3_DDTX) are not guarded, and say the guard now covers rating
   constraints **untested** (the backtest `analysis/outage_rhs_guard_test.py` only covers plain method 2). Update the guard
   count line and the README bullet if needed.
4. Run `python step5a_outage_sets.py` (7 to 11 minutes; run it in the background). Then
   `python step5c_plot_rhs_review.py --flagged` and read `page_3.png`.

## How to check it worked

- `rhs_guarded = looser` for both constraints in `outage_constraint_shortlist.csv`; `vs_last_pct` stays at its pre-guard value (23.2 and 52.1).
- On the charts the built RHS should sit at or above the last episode (black line) for both. DDTX3's December line should
  no longer be 600 MW below January's.
- Ticked count should stay at 232 (check `can_bind` is still `y` for both).
- Optional: extend the backtest to rating constraints (replay `orhs.rating_profile` on earlier episodes only). Not needed to ship.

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

- **Q_2+1_R2 / R3 / R4 families (about 45 constraints):** their limit depends on unit status (100/80/25/15/1% steps). The guard puts the RHS at the last episode's level, which for R4 is the loosest state (100% of capacity). That may understate real far-north Queensland limits during an outage that puts the units in a more restricted state. The backtest cannot say which state an outage will produce: needs Blake's decision per outage window (the "override file" idea: one persistent file read by step5a, like `issues_ignore.csv`).
- **Unticked by P75:** `S_PPT+SNPT+BLVR_220` and `V::N_HWSM_V1` are now switched off in every half-hour, so `can_bind` is blank and they are unticked. Blake can tick them to build them as "no limit".
- **Partly switched off, look odd on the charts:** `V::N_HWSM_V2` and `V::N_HWSM_Q2` (page 1 and 3 of the flagged charts).
- Review pages 2 to 4 of the flagged charts for anything else odd (only pages 1 and 3 have been looked at closely).
- **step5b not run yet** (builds the outage constraints from the shortlist). Then review step5b's `issues.csv`. The end-to-end run (`PLAN_end_to_end_run.md`) is otherwise paused at step 5.

## Environment notes

- `python step5a_outage_sets.py` takes 6 to 11 minutes; run it in the background and keep the log. It overwrites `outage_constraint_shortlist.csv` and saves a dated copy in `shortlist_history/`. Close the shortlist in Excel first.
- The MMS account allows 10 concurrent requests. When it is saturated (another session or user), queries return a message as the CSV header; the new retry code waits it out and prints "NEOpoint is at its concurrent-request limit".
- Use the Edit tool, not Python heredocs, for edits containing `\n` inside strings: a non-raw heredoc turns them into real newlines.
