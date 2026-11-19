# Next steps (2026-11-17, end of day)
Build is done (see last STATUS UPDATE in PLAN.md and README.md). One open decision for Blake: keep or untick L_PEC_NIL, N^^N_6CGH_WGLT, Q>NIL_CPWU_CLWU_RAD (little RHS history). If any is unticked: set include = n in constraint_shortlist.csv and rerun step3_build_plexos.py.
Optional: look at the largest flow-cut constraints (step2 scores_by_constraint.csv). Before deploying: put cache\ in .gitignore (neopoint_key.txt and __pycache__ already are).
