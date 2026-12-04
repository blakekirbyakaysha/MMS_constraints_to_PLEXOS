# MMS constraints to PLEXOS

Turns AEMO's real NEM generic constraints (from MMS, via NEOpoint) into files you can import into a PLEXOS model.

It builds two separate sets of constraints:

| | **System-normal constraints** | **Planned-outage constraints** |
|---|---|---|
| What | The constraints that bound most often in the last 12 months while the network was intact | The constraints that planned network outages in AEMO's Network Outage Schedule (NOS) will switch on in the next 2 months |
| Scripts | `step1` → `step3` (plus optional `step4a`/`step4b`) | `step5a` → `step5b` |
| Active in PLEXOS | All the time | Only during each outage's window (no limit outside it) |
| Name suffix | `_MMS` | `_MMSOUT` |
| PLEXOS scenario / category | `AE Constraints` / `MMS constraints` | `Outage Constraints` / `MMS outage constraints` |
| RHS data file | `AE Constraint RHS` (month x half-hour pattern) | `AE Outage Constraint RHS` (dated, half-hourly) |
| Rebuild | When you want a fresh 12-month window | **At every model build** (the NOS changes daily) |

For each constraint the scripts write the left-hand side (LHS: generators, batteries, loads and interconnectors, each
with its factor) and a right-hand side (RHS) profile estimated from history. The suffixes keep the new constraints
from clashing with constraints already in the model. New (future) projects with no DUID borrow the factors of a
nearby existing "proxy" DUID.

```
NEOpoint (MMS)  ──► step1 ──► constraint_shortlist.csv ──(you tick)──► step3 ──► outputs\build\<date_time>\
                                                                         ▲
DUID PLEXOS mapping with BESS.xlsx ──────────────────────────────────────┤  (step4a/4b fill in proxies for new projects)
                                                                         ▼
NOS + NEOpoint  ──► step5a ──► outage_constraint_shortlist.csv ─(you tick)─► step5b ──► outputs\build_outage\<date_time>\
```

## Repository layout

```
step1_find_constraints.py       ┐
step3_build_plexos.py           │ the pipeline: run these (see "How to run")
step4a_locate_projects.py       │
step4b_suggest_proxy_duids.py   │
step5a_outage_sets.py           │
step5b_build_outage.py          ┘

constraint_shortlist.csv            ┐
outage_constraint_shortlist.csv     │ inputs you edit by hand
DUID PLEXOS mapping with BESS.xlsx  │
new_projects_located.csv            │
issues_ignore.csv                   ┘

lib\          shared code the steps import (NEOpoint queries, RHS maths, PLEXOS row writers, NOS reader, outage RHS rule)
resources\    static data copied in from elsewhere (see "Refreshing static data")
outputs\      everything the scripts write. Build outputs: build\, build_ids\, build_outage\, build_outage_ids\
              (dated folders, never overwritten) and outage_sets\ (step5a working files).
              Test outputs from the analysis scripts are kept apart in outputs\analysis\
docs\         write-ups of the methods and decisions, plus the known issues and further-work list
.claude\skills\   Claude Code skills for running the process
analysis\     scripts used to choose the methods; not needed to build (see "Analysis scripts")
shortlist_history\   dated copies of the shortlists, saved before each rerun
cache\        NEOpoint downloads (gitignored, safe to delete; deleting forces a re-download)
old\          superseded files kept for reference; nothing reads them
```

## Setup

1. Python with the packages in `requirements.txt`: `python -m pip install -r requirements.txt`.
   `truststore` makes Python trust the Windows certificate store, which is what lets HTTPS to NEOpoint work on the
   company network (Netskope).
2. NEOpoint API key: set the `NEOPOINT_API_KEY` environment variable, or put the key on one line in
   `neopoint_key.txt` in the repo root. That file is gitignored; never commit it.
3. Run every script **from the repo root**, e.g. `python step3_build_plexos.py`.
4. Close the mapping workbook in Excel before running anything.

## End-to-end process (a full refresh)

Do this at every model build. Each step says what to check before moving on. Details of each script are in "How to
run" below. Times are for a warm cache.

| # | Step | Command | You check |
|---|---|---|---|
| 0 | **Preflight** | Setup (below) done; mapping workbook and both shortlists closed in Excel; `git status` clean | Static data is current ("Refreshing static data") |
| 1 | **Rank system-normal constraints** | `python step1_find_constraints.py` (about 10 min) | `constraint_shortlist.csv`: edit `include` (y = build) |
| 2 | **New projects** (only if the workbook's new-project list changed) | `python step4a_locate_projects.py`, edit `new_projects_located.csv`, then `python step4b_suggest_proxy_duids.py`, copy accepted proxies into the workbook | See "Reviewing new-project proxies" |
| 3 | **Build system normal** | `python step3_build_plexos.py` | `issues.csv`, `build_summary.csv` in `outputs\build\<date_time>\` |
| 4 | **Fix mapping gaps, rebuild** | Edit the workbook or `issues_ignore.csv` ("Fixing common issues"), rerun step 3 | `unmapped DUID` cleared; `built_factor_share` at least 0.9 |
| 5 | **Read the NOS, set outage RHS** | `python step5a_outage_sets.py` (6 to 11 min; first run about 25) | `outage_constraint_shortlist.csv`: edit `include`; read `outputs\outage_sets\outage_dates_unconfirmed.csv` |
| 6 | **Review the RHS** (optional but recommended) | `python step5c_plot_rhs_review.py --flagged` | Charts in `outputs\outage_sets\rhs_review\`; look at `tight` and `stepping` rows |
| 7 | **Build outage** | `python step5b_build_outage.py` | `issues.csv` in `outputs\build_outage\<date_time>\`; fix mapping gaps and rerun it. If it warns the NOS read is old, rerun step 5 first |
| 8 | **Import into PLEXOS** | "Loading into PLEXOS" | The three outage checks listed there |
| 9 | **Tidy** | Delete older build folders (keep the latest of each type); commit | `docs\known_issues_and_future_work.md` updated if you found anything new |

Steps 1 to 4 (system normal) only need repeating when you want a fresh 12-month window or the mapping changed. Steps 5
to 8 (outage) must be repeated at every model build because the NOS changes daily. If a step is interrupted, rerun it:
every step keeps your edits and writes to a new dated folder.

Known issues, limits and ideas for further work are in
[docs/known_issues_and_future_work.md](docs/known_issues_and_future_work.md). Claude Code can run much of this
process for you: see "Claude Code skills" below.

## Claude Code skills

The repo ships four [Claude Code](https://claude.com/claude-code) skills in `.claude\skills\`. They load automatically
when you open Claude Code in the repo root. Ask in plain words, or type the skill name as a slash command (for example
`/run-full-build`). They never make the user's decisions (ticking, ignoring issues, accepting proxies) and ask before
long runs and before committing.

| Skill | What it does | Use it when |
|---|---|---|
| `run-full-build` | Walks the end-to-end process above step by step (step1, step3, step5a, step5b), checking each output before moving on, and ends with housekeeping | You want a fresh model build ("rebuild everything", "refresh the constraints") |
| `resolve-build-issues` | Groups the `issues.csv` from a build by type, says whether each is worth fixing, and lists the decisions in one table (map a DUID, add an `issues_ignore.csv` row, untick a constraint) | A step3 or step5b run reports issues, especially `unmapped DUID` and `CP with no DUID` |
| `review-outage-rhs` | Reviews the outage shortlist after step5a: method counts, guarded and stepping constraints, unconfirmed outage dates, the step5c charts, equality rows. Lists the decisions already made so they aren't reopened | Before you tick `include` in `outage_constraint_shortlist.csv` and run step5b |
| `repo-conventions` | Run rules, editing rules and git rules for this repo (run from the repo root, never `python -I`, close Excel files, CRLF in the README, ask before long runs or commits) | Loaded first by the other skills; also useful before any manual change to the code or docs |

To change how a skill behaves, edit its `SKILL.md`. Keep decisions that were settled with the user in
[docs/known_issues_and_future_work.md](docs/known_issues_and_future_work.md) so the skills and the docs agree.

## How to run

### A. System-normal constraints

1. **`python step1_find_constraints.py`**: ranks the system-normal constraints by binding hours over the last
   12 months and writes `constraint_shortlist.csv`, with the top 75 ticked.
   - **You:** review the `include` column (y = build it).
   - Reruns keep your edits and save a dated copy of the old file in `shortlist_history\`.
   - The first run takes about 10 minutes.
2. **New projects (optional).** Run 2a and 2b only when the mapping workbook's list of new projects has changed.
   - a. **`python step4a_locate_projects.py`** writes `new_projects_located.csv`.
     - **You:** check each row. Set `confirmed` to y, or n to ignore the project, or type the right Renewmap name
       in `renewmap_name`.
   - b. **`python step4b_suggest_proxy_duids.py`** writes `proxy_suggestions.csv`.
     - **You:** copy the proxies you accept into the workbook's `proxy_DUID` column. Type `0` where there is no
       suitable proxy. Read "Reviewing new-project proxies" below first.
   - Existing proxies and your edits are kept on reruns.
3. **`python step3_build_plexos.py`**: builds the ticked constraints into a new folder, `outputs\build\<date_time>\`.
   - **You:** read `issues.csv` and `build_summary.csv` (see "What a build folder contains").
   - `python step3_build_plexos.py --ids <ID> [<ID> ...]` builds just those constraints, for checking. Output goes
     to `outputs\build_ids\`.

### B. Planned-outage constraints

Run both steps at every model build. These steps build only the constraints that are **not** already ticked in
`constraint_shortlist.csv`; a constraint ticked there is always on in the system-normal build.

1. **`python step5a_outage_sets.py`**: reads the NOS and writes `outage_constraint_shortlist.csv` (one row per
   constraint, with its RHS method) plus details in `outputs\outage_sets\`.
   - **You:** review the `include` column. Equality ("=") constraints are never ticked by default; tick them case
     by case.
   - Reruns keep your edits and save a dated copy in `shortlist_history\`.
   - The first run downloads 24 months of RHS history (about 25 minutes). Later runs take a few minutes.
2. **`python step5b_build_outage.py`**: builds the ticked rows into a new folder, `outputs\build_outage\<date_time>\`.
   - It warns if step5a's NOS read is more than 2 days old.
   - `--ids <ID> ...` builds just those constraints, into `outputs\build_outage_ids\`.
3. **`python step5c_plot_rhs_review.py`** (optional, after ticking): one chart per ticked constraint, built RHS against
   its own history (P10 to P90, median, last episode; donors for method 3), in `outputs\outage_sets\rhs_review\`.
   Method 1 (constant) is skipped unless you pass `--all`.

How the outage constraints are chosen:
- **Outages:** statuses SUBMIT, RESUBMIT, MTLTP, STLTP, PDLTP, PTP and PTR; the latest record of each resubmission
  chain; each constraint set timed by its own start and end. Windows with unusable times (year 2099 placeholders,
  missing times, end not after start) go to `outputs\outage_sets\outage_dates_unconfirmed.csv`, not into the build.
- **Constraints:** every constraint in those sets, minus step1's exclusions (listed in `outage_excluded.csv`).
- **Ticked by default:** constraints that bound in the last 24 months, plus those with a constant RHS, provided the
  profile can bind (`can_bind`: below 5,000 MW in at least one half-hour).
- **RHS** (`rhs_method` column): 48 half-hour values per month, the same every day of that month. The first method
  that applies: 1 constant RHS, used exactly; 2 own history (P40 of each half-hour and its neighbours, P60 for ">=");
  3 median of similar constraints ("family donors"); 4 CONSTRAINTVALUE; 5 no limit. Methods 3 to 5 are weaker:
  they have `rhs_weak = y` and are listed in `issues.csv`. The full rule is in [docs/outage_rhs.md](docs/outage_rhs.md).
- **Review flags** (`rhs_review`, `vs_last_pct`, `hist_spread`): `tight` = the built RHS is more than 10% tighter than the
  most recent episode; `stepping` = the limit has moved a lot over the history (state-dependent). Flagged constraints are
  the ones to look at in the step5c charts (`--flagged`). See "Review flags" in [docs/outage_rhs.md](docs/outage_rhs.md).
- **Line ratings** (`2 own_history + rating`): when a constraint's RHS formula contains the rating of the line it
  protects (most thermal constraints), its own history is used with the rating taken out, and the rating AEMO
  typically uses in that month and half-hour is added back. This corrects history from another season. The
  `rhs_rating` column names the rating and its factor; ratings come from `mms.network_realtimerating` and are cached
  in `cache\ratings\`. See "Line ratings" in [docs/outage_rhs.md](docs/outage_rhs.md).
- **Equality constraints** can't be switched off by their RHS, so each is built as a pair with the same LHS,
  `_MMSOUT_LE` ("<=") and `_MMSOUT_GE` (">="), using the median RHS. Inside the windows the pair holds the LHS at the
  RHS; outside, both have no limit. `issues.csv` lists each pair.

## What a build folder contains

| File | What it is |
|---|---|
| `PLEXOS_Memberships.csv` | Constraint memberships (which objects are in each constraint): import into PLEXOS. |
| `PLEXOS_Properties.csv` | Coefficients, sense, penalty price, RHS reference, etc.: import into PLEXOS. |
| `PLEXOS_RHS.csv` (system normal) | Data file `AE Constraint RHS`: Name, Pattern (`M1, P1` = month 1, half-hour 1), Value. 576 rows per constraint. |
| `PLEXOS_RHS_outage.csv` (outage) | Data file `AE Outage Constraint RHS`: Name, Year, Month, Day, Period (1 = 00:00-00:30 NEM time), Value. The profile inside the outage windows; no limit (±100,000) outside them, including a row dated 2000-01-01 and one at the horizon end. |
| `build_summary.csv` | Terms built per constraint. `built_factor_share` below 0.9 means part of the equation is missing. |
| `issues.csv` | Things to review. `issues_ignored.csv` has the issues hidden by `issues_ignore.csv`. |
| `run_info.txt`, `inputs_used\` | What produced this run (settings and copies of the inputs). |

Rows for new projects have a memo ending in `proxy`. Each build type also keeps a one-line-per-run `run_log.csv`.

## Loading into PLEXOS

1. Use a **fresh** build of each type (the latest folder in `outputs\build\` and `outputs\build_outage\`).
   The outage build goes stale as the NOS changes; rebuild it at every model build.
2. Make sure the data files `AE Constraint RHS` and `AE Outage Constraint RHS` exist in the model, then import the
   memberships, properties and RHS files from each build folder.
3. For the outage build, check before relying on it:
   - an outage constraint is unconstrained outside its windows;
   - the dated data file is read with Name/Year/Month/Day/Period as expected;
   - nothing is left active when the `Outage Constraints` scenario is off.

## Reviewing new-project proxies (important)

The scripts don't know whether a PLEXOS object is scheduled or which line it is on.
- A **non-scheduled** object must not get a `proxy_DUID` and must not pick up NEMDE constraints.
- The nearest DUID can be on a different line from one farther away. Check `second_duid` and the network before
  accepting.
- Suggested proxies are always scheduled or semi-scheduled in MMS. A proxy that is in no built constraint is fine;
  it is used if the constraint list changes.

## Fixing common issues

| Issue | Fix |
|---|---|
| `unmapped DUID` / `CP with no DUID` | Add the DUID to the workbook (`DUID`, `PLEXOS_Object`, `Category`). |
| A known issue you accept | Add a row to `issues_ignore.csv` (`issue, term_id, GENCONID, reason`; a blank cell matches anything). It then shows only in `issues_ignored.csv`. |
| Interconnector name differs in PLEXOS | Add it to `IC_NAME_MAP` in `step3_build_plexos.py`. Line categories are in `PLEXOS_LINE_CATEGORY` (NSW1-SA1 is Project EnergyConnect). |
| Wrong project location | Fix `latitude`/`longitude` in the workbook, or `renewmap_name` in `new_projects_located.csv`. |
| `proxy DUID not in MMS dudetailsummary` | Typo in `proxy_DUID`. |
| `RHS history covers few months` | The constraint has RHS data in fewer than 6 of 12 months (`MIN_MONTHS_WITH_RHS` in step3); the other months are copied from the nearest month with data. Check it is still in use; if not, untick it in `constraint_shortlist.csv`. |
| Equality WARNING (system normal) | An "=" constraint's RHS profile has cells at or above 5,000 MW, which force the LHS to that value instead of switching it off. Check it or untick it. |
| Stale data | Delete the relevant folder in `cache\` (e.g. `cache\constraint_data\`) to force a re-download. |

Settings (memo text, scenario, penalty price, MT/ST switches, data file name) are at the top of
`lib\writing_plexos_functions.py`; build choices (`RHS_METHOD`, `RHS_STAT`, `TOP_N` etc.) are at the top of each step.

## Refreshing static data

These files are copies, not live feeds. Nothing updates them automatically, so check them before a new build.
Everything else (constraint definitions, RHS and LHS history, the NOS) comes live from NEOpoint.

| File | Where it comes from | When and how to refresh |
|---|---|---|
| `DUID PLEXOS mapping with BESS.xlsx` | Hand-maintained mapping of DUID to PLEXOS object and category (plus `proxy_DUID`, `latitude`, `longitude` for new projects) | Add every new object added to the PLEXOS model (existing, new or battery). A missing row shows up as `unmapped DUID` / `CP with no DUID`. |
| `resources\renewmap_projects.csv` | Renewmap project list, exported by the NEM mapping project (repo `Akaysha-Energy/NEM-mapping`, `output\renewmap_projects.csv`), which pulls it from the Renewmap API | Run `python build_map.py --refresh-only` in that project, then copy the CSV here. Needed when projects are added or move (step4a). The Renewmap API key expires every 6 months (current key: May 2027). |
| `resources\openelectricity_facilities_flat.csv` | OpenElectricity facilities with DUIDs, pulled by the same NEM mapping project into `data\openelectricity_facilities_flat.csv` | Same refresh, then copy the CSV here. Needed for proxy suggestions (step4b). |

After refreshing either CSV, rerun step4a and step4b. Your edits in `new_projects_located.csv` and existing
`proxy_DUID` entries are kept.

## Analysis scripts and write-ups

The scripts in `analysis\` were used to choose the methods above. You don't need them to build. Run them from the
repo root, e.g. `python analysis\step2_test_rhs_methods.py`.

| Script | Question it answered | Write-up | Outputs |
|---|---|---|---|
| `step1b_compare_rankings.py` | How should step1 rank constraints, and how many to tick? | [docs/system_normal_method.md](docs/system_normal_method.md) | `outputs\analysis\ranking_test\` |
| `step2_test_rhs_methods.py`, `step2b_binding_ratio_charts.py` | Which pooling and percentile for the system-normal RHS? | [docs/system_normal_method.md](docs/system_normal_method.md) | `outputs\analysis\rhs_method_test\` |
| `outage_checks.py`, `outage_check_overlap.py` | Is the NOS a usable source? Horizon, statuses, overlap with system normal | [docs/outage_constraints.md](docs/outage_constraints.md) | `outputs\analysis\outage_checks\` |
| `outage_rhs_test.py` | How to set the RHS of an outage constraint | [docs/outage_rhs.md](docs/outage_rhs.md) | `outputs\analysis\outage_rhs_test\` |
| `outage_rating_test.py` | Do line ratings improve the outage RHS? | [docs/outage_rhs.md](docs/outage_rhs.md), "Line ratings" | `outputs\analysis\outage_rating_test\` |
