---
name: review-outage-rhs
description: Review the outage shortlist after step5a (flags, guard and stepping rules, rating constraints, equality rows, unconfirmed dates) using step5c charts. Use before ticking and building the outage constraints.
---

Inputs: `outage_constraint_shortlist.csv`, `outputs\outage_sets\`. Method record: `docs\outage_rhs.md`
("The rule", "Review flags", "Line ratings", "The guard", "Stepping rule").

1. **Counts.** From the step5a log, report constraints in sets, in the shortlist, ticked, by `rhs_method`, guarded
   (`rhs_guarded` = looser / p75) and weak (`rhs_weak = y`).
2. **Dates.** Read `outage_dates_unconfirmed.csv`: windows excluded because of 2099 placeholders, missing or invalid
   times. Tell the user which outages are affected.
3. **Charts.** `python step5c_plot_rhs_review.py --flagged` (overwrites `outputs\outage_sets\rhs_review\`). Look at
   each flagged page: built RHS against own P10-P90, median and last episode. Look for built RHS far from history,
   profiles switched off (5,000 MW or more) in every half-hour (so `can_bind` is blank), and step changes between
   months for rating constraints.
4. **Decided, don't re-propose:** Q_2+1_R2/R3/R4 stay in the loose guard state; S_PPT+SNPT+BLVR_220 and V::N_HWSM_V1
   stay unticked; the guard and P75 stepping rules are adopted. See `docs\known_issues_and_future_work.md`.
5. **Equality rows** are never ticked by default; tick case by case with the user.
6. Present only exceptions and proposed tick changes; the user edits `include`. Then run step5b.

If a changed RHS rule or new analysis code is involved, ask for an independent review of the code (give the reviewer
the code and the questions, not our conclusions): both earlier reviews found real bugs.
