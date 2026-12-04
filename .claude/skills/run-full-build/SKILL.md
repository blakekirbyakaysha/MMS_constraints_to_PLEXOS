---
name: run-full-build
description: Run the full MMS-to-PLEXOS refresh end to end (system-normal step1/3 and outage step5a/5b), checking each output before moving on. Use when asked to rebuild, refresh, or do a new model build.
---

Follow README "End-to-end process" exactly; this is the checklist form. Run from the repo root. Read the
`repo-conventions` skill first for environment gotchas.

1. **Preflight.** Python packages, `neopoint_key.txt` (or `NEOPOINT_API_KEY`), mapping workbook and shortlists closed in
   Excel, `git status` clean. Check the mapping workbook and `resources\` CSVs are current (README "Refreshing static data").
2. **step1** (`python -u step1_find_constraints.py > log 2>&1`, background, ~10 min). Ask the user first: it takes a
   while. It overwrites `constraint_shortlist.csv` but keeps `include` edits and saves a copy in `shortlist_history\`.
   Report which IDs changed tick state; do not change a tick without the user.
3. **step4a/4b** only if the workbook's new-project list changed (README section A.2).
4. **step3**, then read `issues.csv` and `build_summary.csv` (`built_factor_share` < 0.9 = part of the equation is
   missing). Use the `resolve-build-issues` skill for mapping gaps, then rerun step3.
5. **step5a** (6-11 min background, 25 min on first run). Review `outage_constraint_shortlist.csv` with the
   `review-outage-rhs` skill. Equality rows are never ticked by default.
6. **step5b**, read `issues.csv`; fix mapping gaps; rerun. It warns if the NOS read is more than 2 days old: rerun step5a.
7. **Import checks in PLEXOS** (README "Loading into PLEXOS"): fresh build of each type only.
8. **Housekeeping.** Delete superseded build folders (keep the latest of each type), ask before committing outputs,
   update `docs\known_issues_and_future_work.md` if anything new was found.

Never guess decisions that belong to the user (ticking, ignoring issues, accepting proxies); present the list and ask.
