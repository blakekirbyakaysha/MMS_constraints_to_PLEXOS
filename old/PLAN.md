# Plan: MMS constraints to PLEXOS, with automatic constraint selection

Written 2026-11-13 by Opus for staged implementation by Sonnet. Do the stages in order. Each stage ends with a **Done when** check. Stop at every **USER CHECKPOINT**, report the results to Blake, and ask any questions with the multiple-choice pop-up (AskUserQuestion), not in plain text.

## Goal

Today an analyst types one constraint ID into a notebook, which writes PLEXOS Memberships/Properties CSVs and appends an RHS profile. Replace that with three plain `.py` scripts:

1. **Find**: rank every system-normal MMS constraint by how often it bound over the last 12 months and write a shortlist CSV with an `include` column. The top 50 are pre-ticked.
2. **Test RHS methods**: compare ways of turning 5-minute RHS history into a 12-month x 48-half-hour PLEXOS profile. Blake picks the method from the results.
3. **Build**: for every ticked constraint, write one combined Memberships, Properties and RHS CSV ready to paste into PLEXOS, plus an issues list.
4. **New projects**: for projects in the forward-looking model that are not in MMS, suggest constraint factors copied from the nearest existing DUID, for Blake to approve before they are built.

## Blake's preferences (read before writing any code)

This is an **analyst tool**, not production software. Readability, editability and usability come first, ahead of best practice, cleverness or completeness.

- **Readable:** an analyst who knows pandas but not this code should follow each script top to bottom. Use plain functions, descriptive names, and a short comment wherever the *reason* for a step is not obvious (e.g. "loads are positive consumption in MMS, so..."). No classes, decorators, type-heavy abstractions, logging frameworks, config files or CLI frameworks (`argparse` for one or two options is fine).
- **Editable:** every value an analyst might want to change (dates, thresholds, patterns, file names, memo text, cut-offs) is a constant at the top of the script, in CAPS, with a one-line comment. Prefer a little repetition over a helper that is hard to follow.
- **Usable:** each script runs with `python <script>.py` and no arguments for the normal case. It prints what it did (counts at each step, files written, anything that needs attention). Human decisions go in CSV columns (`include`, `confirmed`) that Blake edits in Excel, and a rerun **keeps his edits**. Don't fail on bad data; report it in an issues file and carry on.
- **Small:** don't add features, options or files beyond this plan. If something looks worth adding, ask first.
- **Python only:** `.py` files, no notebooks.
- **Questions:** ask Blake using the multiple-choice pop-up (AskUserQuestion), not as plain text.

## Standalone rule (added 2026-11-13, applies to every stage)

This tool must run from the `MMS constraints to PLEXOS` folder alone, so it can be copied or shared as one folder. **No path may point outside this folder** (no `..\`, no `c:\Dev\...`).

- **Code from elsewhere:** rewrite the few lines needed in our own file, or copy the relevant `.py` file into this folder. Don't `import` from another project folder. Known cases:
  - `qt_post_request` and the NEOpoint URL/key settings, from `..\scripts\mapping_tools\quick_extract.py`. Copy just that function and its settings into `mms_queries.py` (no `sys.path` trick). Keep the API key as a constant at the top of `mms_queries.py`, with a comment saying it is a secret and the folder must not be shared publicly.
  - The old notebook's `helper_functions` and `analysis_functions` (from `..\1_Data`, `..\2_Analysis`) are not needed. Don't copy them.
- **Resources (data files, maps, workbooks):** Blake will copy a version in. Don't copy them yourself and don't guess their content. When a stage needs one, say so at that stage's checkpoint and name the file you expect. Known cases, all for Stage 4:
  - Renewmap projects (currently `c:\Dev\Mapping project\output\renewmap_projects.csv`)
  - OpenElectricity facilities (currently `c:\Dev\Mapping project\data\openelectricity_facilities_flat.csv`)
  - ~~`NEM_Plant_Master_Mapping.xlsx`~~ (dropped by Blake 2026-11-16; not used)

  Put them in a `resources\` sub-folder and point the settings at `resources\<file>`.
- **Check at the end of each stage:** search the scripts for `..`, `c:\` and `sys.path`. None should remain.

## Ground rules

- Settings go as constants at the top of each script, with short functions. Copy useful code from `writing plexos objects.ipynb` and `writing_plexos_functions.py`.
- Run everything with the **global** Python (`python`, 3.13; it has pandas, requests, matplotlib and openpyxl). The project `.venv` has no pandas, so don't use it here.
- All new files go in `MMS constraints to PLEXOS\` (this folder). Run scripts from this folder: `python step1_find_constraints.py`.
- Data comes from NEOpoint via `qt_post_request(sql)`, a copy of which lives in `mms_queries.py` (see the Standalone rule). Never print or log the API key.
- Don't delete the old notebook or old outputs until Stage 6.

## Decisions already made (do not reopen)

| Topic | Decision |
|---|---|
| Regions | All regions |
| Lookback | Last 12 months up to the latest MMS data, used for both ranking and RHS |
| Ranking | Sort by binding hours. Show total marginal value as a check column only. Exclude constraints that bound in fewer than 3 calendar months. |
| Default selection | Top 50 pre-ticked (`include = y`); Blake edits the CSV by hand |
| Previously hand-built constraints | No special treatment; the ranking alone decides |
| Output | One combined file per type (Memberships, Properties, RHS), for copy-paste |
| RHS statistic | Median by default; mean and P10 available as settings |
| RHS pooling | **`roll3_hh1` with the median** (Blake, 2026-11-13): each month x half-hour cell = median of the half-hour values from months m-1..m+1 at half-hours h-1..h+1 (wrapping). |
| "No limit" RHS (>= 1e20) | Not dropped. A half-hour with only "no limit" values is kept as 100,000 MW (`NO_LIMIT_VALUE` in `rhs_methods.py`); a finite value wins over a "no limit" one in the same half-hour. The mean statistic skips them. No per-constraint RHS cap (`RHS_CAP` removed). |
| Batteries in PLEXOS | Every battery is **one** PLEXOS Battery object, never split into generator and load objects. Each battery term gets a Generation Coefficient and a Load Coefficient, and **Load Coefficient = -Generation Coefficient** (see the Stage 3 rules). |
| New (forward-looking) projects | Candidates are the mapping-workbook rows with a PLEXOS object and no DUID (minus an exclude list). Each borrows the factors of a **proxy DUID**: the nearest existing DUID of any technology within a cut-off. Suggestions go to review CSVs; Blake copies approved `latitude`, `longitude`, `proxy_DUID` into the workbook; step 3 builds from those (Stage 4). |
| Source list of new projects | **Decided 2026-11-16:** the mapping workbook itself (no `new_projects.csv`). |
| Standalone | The folder runs on its own. Nothing is read from outside it. See "Standalone rule". |
| Project locations | Renewmap (new projects) and OpenElectricity (existing DUIDs). Their names may differ from the PLEXOS names, so name matches are suggestions that Blake confirms. |

## Problems in the existing code that must not carry over

1. **Sense** is hard-coded to `<=`. Use `GENCONDATA.CONSTRAINTTYPE` (`<=`, `>=` or `=`), written in the same text form as now.
2. **RHS Pattern text** has drifted (`M1, P1`, `M01, P1`, `M01,P1`), so `AE Constraints RHS.csv` holds three copies of N^^V_NIL_1. Use one format everywhere, `M{month},P{hh}` with no padding and no space (e.g. `M1,P1`). **USER CHECKPOINT in Stage 3:** confirm that PLEXOS accepts this format.
3. **Generators that can't be found are silently dropped** or written with a blank PLEXOS object. Never drop a term silently: write every unmapped or skipped term to `issues.csv`.
4. **Region demand terms** (`SPDREGIONCONSTRAINT`) are ignored. Read them, don't build them, and list them in `issues.csv`.
5. `drop_duplicates(subset=['DUID','FACTOR','Fuel'])` can collapse multi-unit stations (MURRAY -> MURRAY01..14) to one unit. Deduplicate on the PLEXOS object, not the DUID.
6. The RHS cap `RHS <= 4000` is typed in by hand per constraint. Replace it with the "no limit" rule in the decisions table (no cap setting; the `RHS_CAP` / `values capped` items in Stage 2/3 below are superseded).

---

## Stage 0: Query module and smoke test

Create `mms_queries.py`, which holds all NEOpoint access. Every function returns a pandas DataFrame with upper-case column names.

Define `qt_post_request(sql)` inside this file (copied and simplified from `quick_extract.py`; see the Standalone rule). Do not import it from another folder.

Functions:

| Function | Query / logic |
|---|---|
| `latest_dispatch_time()` | `SELECT MAX(SETTLEMENTDATE) FROM mms.dispatchconstraint` (if this is slow, query a recent day instead). Returns a Timestamp. |
| `lookback_window()` | `end = latest_dispatch_time()` floored to midnight; `start = end - 12 months`. Returns `(start, end)`. |
| `get_gencondata()` | Latest version of every GENCONID: `EFFECTIVEDATE <= today`, then max `EFFECTIVEDATE`, then max `VERSIONNO`. Keep `GENCONID, CONSTRAINTTYPE, CONSTRAINTVALUE, DESCRIPTION, EFFECTIVEDATE, VERSIONNO`. You can reuse the logic in `quick_extract.get_gencondata()`, but return the plain columns. |
| `get_binding_summary(start, end)` | See SQL below. One row per CONSTRAINTID. |
| `get_lhs_terms(ids)` | Query `spdconnectionpointconstraint`, `spdinterconnectorconstraint` and `spdregionconstraint` with `WHERE GENCONID IN (...)`, in chunks of 100 IDs. For each GENCONID, keep only rows at its latest version (same rule as GENCONDATA, applied per table). Return one long table: `GENCONID, TERM_TYPE ('CP'/'IC'/'REGION'), TERM_ID, FACTOR, BIDTYPE`. |
| `get_cp_to_duid()` | `SELECT DUID, CONNECTIONPOINTID, REGIONID, START_DATE, END_DATE FROM mms.dudetailsummary`; keep rows where `END_DATE` is after today. A connection point can have several DUIDs; keep all of them. |
| `get_rhs(genconid, start, end)` | `SELECT SETTLEMENTDATE, RHS, MARGINALVALUE FROM mms.dispatchconstraint WHERE CONSTRAINTID = '...' AND INTERVENTION = 0 AND SETTLEMENTDATE > start AND SETTLEMENTDATE <= end`. Query one month at a time and concatenate. **Cache** to `cache\rhs\<safe_name>.csv` and read the cache if it exists and covers the window. |
| `safe_name(genconid)` | `re.sub(r'[^A-Za-z0-9_]', '_', genconid)`, as the notebook does. |

Binding summary SQL (aggregation is done on the server):

```sql
SELECT CONSTRAINTID,
       COUNT(*) AS INTERVALS_INVOKED,
       SUM(CASE WHEN MARGINALVALUE <> 0 THEN 1 ELSE 0 END) AS INTERVALS_BINDING,
       SUM(ABS(MARGINALVALUE)) AS SUM_ABS_MV
FROM mms.dispatchconstraint
WHERE INTERVENTION = 0 AND SETTLEMENTDATE > '{start}' AND SETTLEMENTDATE <= '{end}'
GROUP BY CONSTRAINTID
```

Run it **one month at a time** and add the months together in pandas. While doing so, keep the per-month `INTERVALS_BINDING` so you can count `MONTHS_BINDING` (months with at least one binding interval).

**Fallback if NEOpoint rejects `GROUP BY` / `CASE`:** for each month, pull only the binding rows (`SELECT CONSTRAINTID, SETTLEMENTDATE, MARGINALVALUE ... AND MARGINALVALUE <> 0`) and aggregate in pandas. Drop `INTERVALS_INVOKED` in that case and note it in the Stage 0 report.

Add `if __name__ == "__main__":` to `mms_queries.py` as a smoke test that:
1. prints the lookback window;
2. runs `get_binding_summary` for **one week only** and prints the 10 constraints with the most binding intervals;
3. runs `get_lhs_terms(['N^^V_NIL_1', 'V::N_NIL_V2'])` and prints the row counts by `TERM_TYPE`;
4. maps the CP terms to DUIDs and prints any connection point with no DUID;
5. runs `get_rhs('V::N_NIL_V2', ...)` for one week and prints the shape and head.

**Done when:** `python mms_queries.py` runs cleanly. Compare the V::N_NIL_V2 DUIDs with `outputs\V__N_NIL_V2_PLEXOS_Memberships.csv`; they should be the same set apart from the generators that were missing there (GIRGSF, ARWF1, WUNUSF1, KIAMSF1, BULBES1). **USER CHECKPOINT:** report whether `GROUP BY` worked, how long one month of the binding summary took, and anything odd in the LHS terms.

---

## Stage 1: `step1_find_constraints.py`, the shortlist

Settings at the top:

```python
TOP_N = 50
MIN_MONTHS_BINDING = 3
SYSTEM_NORMAL_ID_PATTERNS = [r"NIL"]  # matched against GENCONID, case-insensitive
SYSTEM_NORMAL_DESC_PATTERNS = [       # matched against DESCRIPTION, case-insensitive
    r"\bout(age)?s?\s*[=:]\s*nil\b",
    r"\bsystem\s+normal\b",
    r"\bno\s+outages?\b",
]
EXCLUDE_ID_PATTERNS = [r"^#", r"^F_", r"DATASNAP"]  # unit-specific, FCAS, test constraints
```

Steps:
1. `start, end = lookback_window()`; get the binding summary and GENCONDATA, and join them on `CONSTRAINTID = GENCONID`.
2. `system_normal` = any ID pattern or any description pattern matches. Record **which** pattern matched in a `matched_on` column so Blake can see why each constraint qualified.
3. Drop constraints that are not system normal, match an exclude pattern, or have `MONTHS_BINDING < MIN_MONTHS_BINDING`.
4. Compute:
   - `binding_hours = INTERVALS_BINDING * 5 / 60`
   - `invoked_share = INTERVALS_INVOKED / intervals in the window`
   - `sum_abs_mv`
5. Sort by `binding_hours`, highest first, and add a `rank` column.
6. For the **top 150** only, call `get_lhs_terms` and add:
   - `n_terms_cp`, `n_terms_ic`, `n_terms_region`
   - `is_fcas`: true if any term has a `BIDTYPE` other than `ENERGY`. **Drop** these rows from the shortlist and list them in the console output, because they are FCAS constraints that slipped through.
   - `mapped_share`: the share of CP terms whose DUID is in `DUID PLEXOS mapping with BESS.xlsx`
7. `include = "y"` for the top `TOP_N` (after FCAS removal), blank otherwise.
8. Write `constraint_shortlist.csv` with these columns: `include, rank, GENCONID, CONSTRAINTTYPE, DESCRIPTION, matched_on, binding_hours, months_binding, invoked_share, sum_abs_mv, n_terms_cp, n_terms_ic, n_terms_region, mapped_share`.

**Keep Blake's edits:** if `constraint_shortlist.csv` already exists, read its `include` column first and carry those values over for matching GENCONIDs, then re-apply the top-N default only to IDs that are new. Print how many edits were kept. Before overwriting, save a dated copy of the previous file to `shortlist_history\constraint_shortlist_<YYYY-MM-DD_HHMM>.csv` (changed 2026-11-16 from a single `_prev` file, so no earlier version is lost).

Print a short summary at the end: the window, the number of constraints at each filter step, and the top 10 rows.

**Done when:** the shortlist exists with 50 rows ticked. Spot-check that N^^V_NIL_1 and V::N_NIL_V2 are present (ticked or not), and that no `F_` or `#` IDs appear. **USER CHECKPOINT:** show Blake the top 20 and the filter counts, and ask whether the system-normal patterns are letting through anything that is clearly not system normal, or missing anything he expects.

---

## Stage 2: `step2_test_rhs_methods.py`, choosing how to pool the RHS

Why: a plain month x half-hour cell rests on about 30 days of data, which is noisy. Wider pooling is smoother but can wash out real seasonal or daily shape. This stage measures both effects so Blake can choose.

Input: the ticked constraints in `constraint_shortlist.csv`, with RHS from `get_rhs` (the cache makes reruns fast).

**Data prep (shared with Stage 3, so put it in `rhs_methods.py`):**
- "No limit" values (`abs(RHS) >= 1e20`) and the cap: **as built, differs from this text.** See the decisions table: no cap; "no limit" half-hours are kept as 1e5 MW.
- Convert to half-hours, interval ending: `t = SETTLEMENTDATE - 5 min`; `date = t.date()`; `month = t.month`; `hh = t.hour * 2 + t.minute // 30 + 1` (1..48). Half-hour RHS = mean of its 5-minute values. `binding_hh` = any 5-minute interval in the half-hour with MARGINALVALUE != 0.

**Methods.** Each method is a function `profile(df_hh, stat) -> DataFrame[month, hh, value]` with exactly 576 rows, where `stat` is `"median"`, `"mean"` or `"p10"`:

| Name | Pool for cell (month m, half-hour h) |
|---|---|
| `month_hh` | month m, half-hour h (the current method) |
| `roll3_hh1` | months m-1, m, m+1 (wrapping Dec<->Jan) x half-hours h-1, h, h+1 (wrapping 48<->1) |
| `season_hh` | the season containing m (Dec-Feb, Mar-May, Jun-Aug, Sep-Nov) x half-hour h |
| `month_4h` | month m x the 4-hour block containing h (8 half-hours) |

If a cell has no data (for example, the constraint was not invoked that month), fill it from the nearest month that has data, as `fill_missing_months` does now, and count the filled cells.

**Test (2-fold, alternate weeks):** split the half-hours by ISO week number: even weeks form fold A, odd weeks fold B. Build each method's profile on fold A and score it on fold B, then the other way round, and average the two. Alternating weeks keeps both folds spread across all seasons. Score each constraint and method against the actual half-hourly RHS in the test fold:
- `mae`: mean absolute error, MW
- `bias`: mean of (profile - actual), MW
- `mae_binding`: MAE over binding half-hours only. This matters most, because the low end is where constraints bind.
- `p10_gap`: the profile's P10 compared with the actual P10 of the test fold, per month, averaged over months (shows whether the low end is kept)
- `roughness`: mean absolute change between neighbouring cells (h to h+1, and m to m+1) as a smoothness check

Run every method with `stat = "median"`, and also `month_hh` with `"mean"` as the baseline for the current approach.

**Outputs**, in `outputs\rhs_method_test\`:
- `scores_by_constraint.csv`: one row per constraint x method
- `scores_summary.csv`: one row per method, giving the median of each score across constraints, plus the number of constraints on which the method has the lowest `mae` and the lowest `mae_binding`
- `plots\<safe_name>.png` for the top 10 constraints: a 2x2 grid of January, April, July and October, with half-hour on the x-axis. Each panel shows the actual P10–P90 band (light shading), the actual median, and each method's profile as a line.

**Done when:** the outputs exist and the summary prints to the console. **USER CHECKPOINT:** show Blake `scores_summary.csv` with a short recommendation (lowest `mae_binding`, unless it is clearly rougher or more biased), and ask which method and statistic to use. Write his choice into the Stage 3 settings.

---

## Stage 3: `step3_build_plexos.py`, the PLEXOS files

Settings at the top:

```python
RHS_METHOD = "roll3_hh1"  # DECIDED by Blake 2026-11-13 after Stage 2 (see STATUS)
RHS_STAT = "median"
MEMO = "AE con. MMS " + today as "%b%y"  # e.g. "AE con. MMS Nov26"
SCENARIO = "AE Constraints"
CHILD_CATEGORY = "AE Network Constraints"
PENALTY_PRICE = 600000
DATA_FILE = "AE Constraint RHS"
INCLUDE_IN_MT = "No"
INCLUDE_IN_ST = "Yes"
IC_NAME_MAP = {}          # MMS interconnector ID -> PLEXOS Line name, only where they differ
```

Add a command-line option `--ids ID1 ID2 ...` that builds the listed constraints instead of the ticked shortlist, and writes them to a dated folder under `outputs\build_ids\` instead of `outputs\build\`. It is for checking and comparisons.

**Refactor `writing_plexos_functions.py`** (keep the file name; it is what Blake knows):
- Add one helper, `prop(collection, parent, child, name, value, units, category, data_file="")`. It returns a dict with all 16 Properties columns and the fixed values (`Band 1`, `Action =`, `SCENARIO`, `MEMO`). Rebuild every property builder on top of it, so each builder is a few lines.
- Add `membership(collection, parent, parent_cat, child)`, which returns a dict with the 5 Memberships columns.
- `add_general_property` takes the sense from `CONSTRAINTTYPE`.
- `add_RHS_property` is kept as is (RHS 0, RHS with Data File, RHS Constant 0, Penalty Price), but uses the settings above.
- Keep the Snowy pump special case (SNOWYP -> TUMUT3_01..03, `Pump Load Coefficient`).

**LHS rules per term:**

**Batteries.** In PLEXOS every battery is a single Battery object, never split into generator and load objects. A battery always gets exactly two rows per constraint, under `Battery.Constraints`: a Generation Coefficient `g` and a Load Coefficient `-g`. Work out `g` from the MMS DUID(s) that map to that battery:

| MMS DUIDs mapped to the battery and present in the constraint | `g` (Generation Coefficient) | Load Coefficient |
|---|---|---|
| One bidirectional DUID (the modern case), factor `f` | `f` | `-f` |
| A split G/L pair, generator DUID only (factor `fG`) | `fG` | `-fG` |
| A split G/L pair, both DUIDs (factors `fG`, `fL`) | `fG` | `-fG`. In MMS a load's target is positive consumption, so `fL` should equal `-fG`; if it doesn't (more than 1% different), list it in issues. |
| A split G/L pair, load DUID only (factor `fL`) | `-fL` | `fL` |

Never write more than one Generation row and one Load row for the same battery and constraint. A battery is recognised by its mapping `Category` containing "BESS" or its fuel being "Battery Storage", the same test as now.

| Term | PLEXOS rows |
|---|---|
| CP -> DUID that maps to a battery | Battery rule above |
| CP -> DUID with `GENSETTYPE = LOAD` that is not a battery (a scheduled load, e.g. pumped-hydro pumps) | `Pump Load Coefficient` = **+FACTOR** on the generator object, as the Snowy case does now (positive consumption, so not negated). Any other load type goes to issues as `load term not represented`. |
| CP -> DUID, anything else | `Generator.Constraints`: Generation Coefficient = FACTOR |
| DUID maps to several PLEXOS objects (MURRAY01..14) | One row per PLEXOS object, each with the full FACTOR (do **not** scale by `Ratio`) |
| IC | `Line.Constraints`: Flow Coefficient = FACTOR, Line = `IC_NAME_MAP.get(id, id)` |
| REGION | Not built. Goes to issues as `region term not represented`. |

DUID fuel and gensettype are read live from MMS every run (`mms_queries.get_duid_types()`: `dudetailsummary.DISPATCHTYPE`; fuel is no longer used, a battery is recognised by its mapping category, using `BATTERY_CATEGORY_PREFIXES` in `step3_build_plexos.py`; this replaced `df_infomation.xlsx` on 2026-11-16). If a DUID is in neither, **keep the term** with fuel left blank, treat it as a generator unless the mapping category says BESS, and list it in issues. A DUID with no row in `DUID PLEXOS mapping with BESS.xlsx` gets **no** PLEXOS row, but is listed in issues with its FACTOR, so Blake can add it to the mapping and rerun.

**RHS:** use `rhs_methods.py` with `RHS_METHOD` and `RHS_STAT`. Pattern `M{month},P{hh}`. Columns `Name, Pattern, Value`. Rebuild the whole file every run; never append to it.

**Outputs**, in a new dated folder `outputs\build\<YYYY-MM-DD_HHMM>\` for every run (`_2`, `_3` ... added if the name is taken). Nothing is overwritten (changed 2026-11-16; see "Versioning" at the end). Each folder also holds `run_info.txt` and `inputs_used\`:
- `PLEXOS_Memberships.csv`, sorted by Child Name and then Collection
- `PLEXOS_Properties.csv`, sorted as now: Collection, Parent Object, Child Object, Property Name
- `PLEXOS_RHS.csv`
- `issues.csv`: `GENCONID, issue, term_id, factor, detail`. Issue types: `unmapped DUID`, `DUID not in MMS dudetailsummary`, `CP with no DUID`, `region term not represented`, `load term not represented`, `IC name not in IC_NAME_MAP (check PLEXOS Line name)`, `battery G/L factors inconsistent`, `RHS months filled`, `RHS no-limit cells` (profile cells that came out at the 1e5 "no limit" value, so Blake can see swamped constraints). Ignore the old `RHS values capped` item; there is no cap.
- `build_summary.csv`: one row per constraint with the number of terms, the number of terms built, the sense, the number of RHS cells filled, and the share of the absolute LHS factor that was built (`built_factor_share`). A low share means the PLEXOS constraint is missing much of its equation.

Print the constraints with `built_factor_share < 0.9` at the end.

**Done when:** a full run completes for the 50 ticked constraints. Then run `python step3_build_plexos.py --ids V::N_NIL_V2 N^^V_NIL_1` and diff the result against the old per-constraint files in `outputs\`. The only differences should be explained ones: Memo text, Sense, the previously dropped DUIDs now reported, and the multi-unit duplicate fix. **USER CHECKPOINT:** report the diff and the low-coverage constraints, and ask Blake to confirm that the `M1,P1` pattern format imports into PLEXOS.

---

## Stage 4: New (forward-looking) projects, driven by the mapping workbook

*Rewritten 2026-11-16 at Blake's request: no separate `new_projects.csv`. The project list is the mapping workbook itself.*

Why: the PLEXOS model includes projects that are not in MMS yet, so they appear in no MMS constraint. A new solar farm next to an existing one in a constrained area should share its constraints. A project borrows the factors of a **proxy DUID**: the nearest existing DUID of any technology, within a cut-off distance. Factors depend on network location, not technology.

### The candidates

A **candidate** is a row in `DUID PLEXOS mapping with BESS.xlsx` with a `PLEXOS_Object` and a blank `DUID` (440 rows on 2026-11-16), **except** rows whose `Category` or name matches `NO_PROXY_PATTERNS`, a setting at the top of the scripts, e.g. `"Dummy Generators"`, `"^REZ "`, `"^CIS "`. Start with those three, show Blake the excluded categories with counts at the checkpoint, and let him edit the list. Category examples seen: Unused Generator Objects NEM (49), Unused Battery Objects NEM (41), REZ Wind/Solar (many), BESS/New BESS, New Entrants, Solar/Wind by state. Ask Blake whether the "Unused ..." categories are candidates; don't assume.

### New workbook columns (Blake adds them; no script edits the workbook)

- `latitude`, `longitude`: where the project is. Filled by hand wins over any suggestion.
- `proxy_DUID`: the existing DUID whose constraint factors this project borrows. May also be typed by hand, with no suggestion needed.

The scripts only **read** the workbook and write review CSVs. Blake copies approved values into the workbook (so the master mapping is never changed behind his back, and its dated copy in each build's `inputs_used\` shows which proxies a run used). Blank `DUID` rows must be ignored when `step3` builds its DUID lookup (check that `load_lookups` does not key on NaN).

### 4a. `step4a_locate_projects.py`: suggest a location for each candidate

Settings: paths to the resource files (Blake copies them into `resources\`, see the Standalone rule), `NO_PROXY_PATTERNS`, `GENERIC_WORDS`, `AUTO_CONFIRM_SCORE = 0.9`.

- Candidates with `latitude` and `longitude` already in the workbook are done (`location_source = workbook`).
- For the rest, suggest a location from `resources\renewmap_projects.csv` (`project_name`, `state`, `technology`, `point`; `point` is `"[longitude, latitude]"`, so note the order). Match names as follows:
  1. Normalise both names: lower case, strip punctuation, drop `GENERIC_WORDS` (`solar`, `farm`, `wind`, `bess`, `battery`, `energy`, `storage`, `hub`, `project`, `park`, `stage`, digits).
  2. Score with `difflib.SequenceMatcher`, comparing only with Renewmap projects in the same state. The state is the last word of the workbook `Category` (e.g. `Solar VIC`) where it is a state code.

**Output `new_projects_located.csv`:** `plexos_object, category, match_1_name, match_1_score, match_2_name, match_2_score, match_3_name, match_3_score, latitude, longitude, location_source, confirmed`. Pre-fill `confirmed = y` only for `workbook` locations or `match_1_score >= AUTO_CONFIRM_SCORE`. Blake types `y`, or overwrites the latitude/longitude and types `y`, then **copies the confirmed latitude/longitude into the workbook**. Keep his edits on rerun (key on `plexos_object`).

### 4b. `step4b_suggest_proxy_duids.py`: suggest a proxy DUID

Settings: `MAX_DISTANCE_KM = 25`.

1. Candidates that have a location (from the workbook, or `confirmed = y` in `new_projects_located.csv`) and a blank `proxy_DUID`.
2. Existing DUIDs get a location from `resources\openelectricity_facilities_flat.csv` (`unit_code` = DUID, `facility_name`, `latitude`, `longitude`). DUIDs with no location can't be proxies; list them in the summary.
3. Nearest **station** (`facility_code`) by haversine distance (small inline function), whether or not it is in a ticked constraint: a project beside an unconstrained station is probably unconstrained. The proxy is the DUID of that station in the most ticked constraints (a generator before a load on a tie). Also record the second-nearest station. (Built this way because a battery's generator and load DUIDs sit at the same spot and would otherwise count as two neighbours.)
4. If the nearest is further than `MAX_DISTANCE_KM`, no suggestion: one row, reason `no DUID within cut-off`.
5. `donors_disagree = y` if the second-nearest is also in range but appears in a different set of ticked constraints (near a network boundary; needs a look).

**Output `proxy_suggestions.csv`:** `plexos_object, category, proxy_duid, distance_km, n_constraints, second_duid, second_distance_km, donors_disagree, reason`. Blake copies the ones he accepts into the workbook's `proxy_DUID` column (or types his own). Print counts: candidates, located, with a suggestion, none in range, disagreeing.

### 4c. `step3_build_plexos.py` uses `proxy_DUID`

For every workbook row with a blank `DUID` and a filled `proxy_DUID`, add the proxy DUID's CP terms as terms of the new `PLEXOS_Object`, in every constraint being built that contains the proxy. Same factor, same rules: batteries (by `BATTERY_CATEGORY_PREFIXES` on the row's `Category`) get Generation = factor and Load = -factor; others get a Generation Coefficient. The proxy DUID's own PLEXOS rows are unchanged. Each new project needs a membership row. Use `MEMO_NEW_PROJECTS = MEMO + " proxy"`, so these rows can be found in PLEXOS. Add a `proxy_terms` count to `build_summary.csv`. Issue types: `proxy DUID not in MMS dudetailsummary`, `proxy DUID in no built constraint`.

**Done when:** with 3 to 5 candidate rows of Blake's choice, 4a gives sensible locations, 4b gives proxies within the cut-off, and a build includes the proxy rows. **USER CHECKPOINT:** show the results, the excluded-category list, ask whether 25 km is the right cut-off and whether the proxy rule needs any change.

---

## Stage 5: README

Write `README.md` in this folder, under one page:
- what the tool does, in three lines;
- setup (global python; the NEOpoint key is a constant at the top of `mms_queries.py`; the `resources\` files needed for Stage 4);
- the run order: `mms_queries.py` (smoke test, optional) -> `step1` -> edit `include` in `constraint_shortlist.csv` -> (`step4a` -> confirm locations -> `step4b` -> copy accepted proxies into the workbook `proxy_DUID` column) -> `step3`. `step2` is only for revisiting the RHS method.
- what each output file is and how to paste it into PLEXOS;
- how to fix common issues (add a DUID to the mapping workbook, add to `IC_NAME_MAP`, fix a project location by hand);
- the decisions table from this plan.

---

## Stage 6: Tidy-up (only after Blake approves Stage 3)

Move these into `old\`, rather than deleting them:
- `writing plexos objects.ipynb`
- `AE Constraints RHS.csv`
- the per-constraint files in `outputs\`
- `__pycache__`

Also update the `MMS constraints to PLEXOS` section of the memory file `mms-to-plexos-tool.md` with the new status.

## Files at the end

```
MMS constraints to PLEXOS\
  PLAN.md, README.md
  mms_queries.py              # all NEOpoint access + smoke test
  rhs_methods.py              # RHS half-hour prep + pooling methods
  writing_plexos_functions.py # PLEXOS row builders (refactored)
  step1_find_constraints.py   # -> constraint_shortlist.csv
  step2_test_rhs_methods.py   # -> outputs\rhs_method_test\
  step3_build_plexos.py       # -> outputs\build\<date_time>\ (new folder every run)
  shortlist_history\          # dated copies of constraint_shortlist.csv, saved by step 1
  step4a_locate_projects.py   # workbook candidates -> new_projects_located.csv
  step4b_suggest_proxy_duids.py # -> proxy_suggestions.csv (Blake copies into workbook proxy_DUID; step3 reads it)
  DUID PLEXOS mapping with BESS.xlsx   # input (df_infomation.xlsx no longer used)
  resources\                  # Renewmap / OpenElectricity files Blake copied in (Stage 4)
  cache\rhs\                  # RHS downloads, safe to delete
  old\                        # previous notebook and outputs
```


---

## STATUS (written 2026-11-13 at the end of Stage 0 and Stage 1; read this first)

**Done:** Stages 0, 1 and 2. **Next: Stage 3** (`step3_build_plexos.py` and the `writing_plexos_functions.py` refactor). Blake answered the Stage 1 questions as follows: the system-normal filter should get extra exclusions (done).

**Stage 2 result (2026-11-13):** Blake chose `roll3_hh1` with the median (`RHS_METHOD = "roll3_hh1"`, `RHS_STAT = "median"`). Evidence in `outputs\rhs_method_test\` (47 of 50 constraints scored; L_PEC_NIL, N^^N_6CGH_WGLT, Q>NIL_CPWU_CLWU_RAD had too little data; plots for all 47). Versus `month_hh` the accuracy is a tie (binding MAE median -0.03 MW), but roughness is halved and lightly-binding constraints improve ~23%. None of the 47 constraints had any "no limit" RHS values. Blake asked for plain-language explanations of the methods and the P10 gap; avoid jargon with him.
- `rhs_methods.py` has `prepare_half_hours(rhs_5min)` -> df_hh (date, month, hh, week, rhs, no_limit, binding_hh) and `profile(df_hh, method, stat)` -> (576-row DataFrame, n_filled). Stage 3 reuses both. There is no cap; see the decisions table for the "no limit" rule.
- Cache change: `get_rhs` now appends. `cache\rhs\_coverage.csv` records the period downloaded per constraint; a rerun downloads only the months after `COVERED_TO` and trims data older than the window start. A cache that starts after the window start (or has no coverage entry) is downloaded in full. Existing 50 cache files were seeded with the 2025-11-13 to 2026-11-13 coverage.
- `safe_name` maps `>`, `^`, `:` to `_`; no collisions among the 150 shortlisted IDs, but check if the list changes.
- The first background run segfaulted once (exit 139) at constraint 7, and did not repeat. Rerunning is fine.

**Files that exist now:** `mms_queries.py`, `step1_find_constraints.py`, `rhs_methods.py`, `step2_test_rhs_methods.py`, `constraint_shortlist.csv` (150 rows, 50 ticked, `include` column is for Blake to edit), `cache\rhs\` (50 constraints x 12 months of 5-minute RHS, plus `_coverage.csv`), `outputs\rhs_method_test\` (scores and 47 plots). Not yet started: `step3_build_plexos.py`, the `writing_plexos_functions.py` refactor, Stage 4+.

**How to start Stage 3 (written for a fresh session):**
1. Read this whole file, then `rhs_methods.py` and `mms_queries.py` (they hold what Stage 3 reuses: `get_gencondata`, `get_lhs_terms`, `get_cp_to_duid`, `get_rhs`, `prepare_half_hours`, `profile`).
2. Stage 3 RHS = `prepare_half_hours(get_rhs(id, start, end))` then `profile(df_hh, "roll3_hh1", "median")`, 576 rows, pattern `M{month},P{hh}`. Report cells filled and cells at 1e5 (no limit) to `issues.csv`.
3. `V::N_NIL_V2` is the planned diff check (old files in `outputs\`). WINNSF1 is in that constraint but not in `DUID PLEXOS mapping with BESS.xlsx`, so expect it in `issues.csv`. IC-only constraints exist (e.g. S>NIL_MHNW1_MHNW2), so handle zero CP terms.
4. Stage 3 USER CHECKPOINT items: the diff against the old files, low-coverage constraints (`built_factor_share < 0.9`), and whether PLEXOS accepts the `M1,P1` pattern format.
5. The first full RHS download for the 50 constraints took many minutes (roughly one minute per constraint); the cache is now complete, so reruns are fast. Run long jobs with `run_in_background`. If the data window has moved on by a week or more, `get_rhs` will download the new months for each constraint.

**Facts learned that the plan didn't know:**
- `GROUP BY` / `CASE` work in NEOpoint. One month of the binding summary takes about 12 s, so a full Stage 1 run takes about 9 min. Run it with `run_in_background`, since the foreground limit is 10 min.
- Window is 2025-11-13 to 2026-11-13. It touches 13 calendar months, so `months_binding` reads up to 13.
- Latest-version rule must be: latest EFFECTIVEDATE first, then the highest VERSIONNO on that date (`keep_latest_version` in `mms_queries.py`). Taking the two maxes separately silently drops constraints such as N^^V_NIL_1.
- `mms.spdinterconnectorconstraint` has no BIDTYPE column. Each LHS table has different columns, so `get_lhs_terms` selects per table and raises if a query returns unexpected columns (NEOpoint failures otherwise look like empty results).
- Some constraints have only interconnector terms and no connection-point terms (e.g. S>NIL_MHNW1_MHNW2, rank 1). Stage 3 must handle IC-only constraints.
- V::N_NIL_V2 now has 55 CP terms and 4 IC terms. The old per-constraint output had interconnectors T-V-MNSP1, V-S-MNSP1, V-SA and VIC1-NSW1; **not yet compared** with the 4 MMS returns now (Stage 3 diff will show it). The five DUIDs the plan said were missing (GIRGSF, ARWF1, WUNUSF1, KIAMSF1, BULBES1) are present in MMS. WINNSF1 is in the constraint but **not in `DUID PLEXOS mapping with BESS.xlsx`**. MURRAY/MCKAY/WKIEWA units and BOGONG2 are new compared with the old output (multi-unit dedupe fix).
- `step1_find_constraints.py` EXCLUDE_ID_PATTERNS now also has TEST, ROC, QLIM, BANSF, UFLS, OFGS (Blake agreed). `MIN_MONTHS_BINDING` was changed from 3 to **1** on disk by Blake (not by Claude); leave it. Only the top `LHS_CHECK_N = 150` by binding hours are written to the shortlist.
- Keeping Blake's edits: an edit is a value that differs from the previous run's top-N default, so new rows that merely move into the top 50 are not counted as edits.

**Standalone rule is in force** (section above). `mms_queries.py` has its own copy of `qt_post_request` and the NEOpoint key (a secret; never print it). Stage 4 needs Blake to copy resource files into `resources\` (Renewmap, OpenElectricity, optional plant master). Ask him then.

**Working tips:**
- Use global `python`. Run from this folder.
- Don't build file edits with a Python heredoc that contains Windows backslashes; the escapes get mangled. Use the Edit tool.
- Ask Blake questions with AskUserQuestion pop-ups. Do not write "the user said X" for answers he hasn't given.
- `get_rhs` appends to its cache (see Stage 2 result above). If you rerun after the data has moved on, only the new months are downloaded.
- Blake wants jargon explained in plain words (median, P10, "fidelity"), one example at a time, before he decides anything.

**Open items for Blake (not blocking Stage 3 start):** confirm that `M1,P1` imports into PLEXOS (Stage 3 checkpoint); decide the source list of new projects (Stage 4).

---

## STATUS UPDATE (2026-11-16, Stage 3 built)

`step3_build_plexos.py` and the `writing_plexos_functions.py` refactor are done; full run of the 50 ticked constraints works (`outputs\build\`). Blake's answers at the checkpoint:
- `M1,P1` pattern format: **unresolved**, Blake will test in PLEXOS.
- ~10,000 MW RHS values are kept (no cap): anything else would over-constrain.
- PLEXOS Line names equal the MMS interconnector IDs (`IC_NAME_MAP` stays empty). Categories: `T-V-MNSP1` = MNSP, `Marinus` = Marinus, the rest IC (`PLEXOS_LINE_CATEGORY` in step3). Blake's list described NSW1-SA1 as "Basslink", which looks like a typo; not checked.
Settings for memo/scenario/penalty live at the top of `writing_plexos_functions.py`. Extra issue types added: non-ENERGY term skipped, several factors on one PLEXOS object, mapped to an Unused category, RHS cells with no data.
Open: 6 constraints below 90% built_factor_share (mostly unmapped DUIDs); Stage 4 onward not started; Stage 6 tidy-up awaits Blake's approval of Stage 3.

## Versioning (added 2026-11-16; supersedes any "overwritten each run" wording above)
The code now prevents overwriting. Step 3 never overwrites: each run writes to `outputs\build\<YYYY-MM-DD_HHMM>\` (`outputs\build_ids\...` with `--ids`) with `run_info.txt`, `inputs_used\` (copies of the shortlist, mapping workbook and ignore list) and a line in `outputs\build\run_log.csv`. Step 1 saves a dated copy of the shortlist in `shortlist_history\` before each rerun. The RHS cache already appends. Files from before versioning are in `outputs\build\before_versioning\`.

## STATUS UPDATE (2026-11-16, Stage 4 built)

`step4a_locate_projects.py`, `step4b_suggest_proxy_duids.py` and the `proxy_DUID` support in `step3_build_plexos.py` are written and tested. Tests used the original Renewmap and OpenElectricity files read in place (not copied) and a scratch copy of the workbook with proxies filled in; nothing in the project outputs or the real workbook was changed.
- **Resources:** Blake copied `renewmap_projects.csv` and `openelectricity_facilities_flat.csv` into `resources\` (2026-11-16). The plant master workbook is not used and its name bridge was removed from 4a. 4a and 4b have now been run for real: `new_projects_located.csv` (275 rows, 78 auto-confirmed) and `proxy_suggestions.csv` (78 rows) are in the tool folder.
- **Workbook** already has `latitude`, `longitude`, `proxy_DUID` columns (all blank). Step 3 now ignores blank-DUID rows in its DUID lookup, and rows with a blank DUID plus a `proxy_DUID` get the proxy's factors in every constraint built (memo `... proxy`, `proxy_terms` column in `build_summary.csv`, issues `proxy DUID not in MMS dudetailsummary` and `proxy DUID in no built constraint`).
- **Exclude list** `NO_PROXY_PATTERNS` is `Dummy`, `Rooftop`, `^REZ `, `^CIS ` (widened from the plan's three). 275 of 440 rows remain candidates; the "Unused ..." categories are still candidates (Blake to decide). Generic names like `SQ CCGT` match Renewmap poorly and stay unconfirmed.
- **Test results:** with locations from Renewmap, 78 of 275 had a confident name match; 33 got a proxy in at least one ticked constraint, 28 sit next to a station in no ticked constraint, 17 have nothing within 25 km, 13 are flagged `donors_disagree`.
- **Not run for real yet:** 4a/4b writing to the project folder (`new_projects_located.csv`, `proxy_suggestions.csv`, with dated history in `new_projects_history\` and `proxy_history\`).
- **Checkpoint still open:** is 25 km right, do the proxy rules need changing, which categories to exclude.

## STATUS UPDATE (2026-11-16, Stage 4 review round 1)

Blake reviewed `new_projects_located.csv` (column M comments). Changes to `step4a_locate_projects.py`:
- **Exclude list** `NO_PROXY_PATTERNS` now also covers: `^Unused `, `^New Entrants`, `^Reliability`, `V2G`, `^DS `, generic builds (`Battery - Nh`, `Pumped Hydro - Nh`, `^BOTN`), Snowy 2.0 (`^SNO2PH`), and old plant with no DUID (`^Black Coal`, `^Liquid Fuel`, `^Natural Gas`; Blake said these are decommissioned). 72 candidates remain (was 275).
- **Non-scheduled resources are never given constraint terms** (Blake's rule). Renewmap's `gen_class_prj` (Scheduled / Semi-Scheduled / Non-Scheduled, blank for most projects) is copied to a `gen_class` column; a project that is non-scheduled only is set to `confirmed = n` automatically (a mixed "Non-Scheduled, Scheduled" is kept). Where Renewmap is blank, Blake sets `n` by hand. Proxy DUIDs come from MMS constraint terms, so they are scheduled by construction.
- **`confirmed` values:** `y` = the match is the same real project on the same site (names need not be identical; the name only finds the coordinates), `n` = ignore this project (4b skips it), blank = still to review.
- **New column `renewmap_name`:** type the exact Renewmap project name to use its location when the automatic match is wrong. Filled in from Blake's comments for 8 rows (Horsham x2, Williamsdale/Canberra Big Battery, Elaine BESS, HPRG1EXP, Kidston PHES, Silver City).
- **Matching** now only compares projects of the right technology (a Solar category only matches Solar PV, etc.), ACT counts as NSW, and "and" is a generic word. This fixed Lakeland Solar auto-matching Lakeland Wind Farm at 1.0.
- **Reruns keep** Blake's `n`, his own `y` (not automatic good matches), `renewmap_name` and `comment`.
- Rows Blake commented "Non-scheduled" or "Decommissioned" were set to `n` (CNUNDAWF1, Lakeland Solar, MLSP1, PORTWF). PORTWF was flagged as large; it is ignored under the non-scheduled rule, and Blake can overwrite the `n`.
- DPTNTB1 was deleted from the workbook by Blake, so it no longer appears.
- After the changes: 66 confirmed y, 4 ignored (n), 2 still to review; 4b gives 27 projects a proxy in a ticked constraint, 25 beside a station in no ticked constraint, 14 with nothing within 25 km, 10 flagged `donors_disagree`.

## STATUS UPDATE (2026-11-17, build approved; supersedes the earlier STATUS sections)

**All stages done. Blake approved the build on 2026-11-17.** Final build: `outputs\build\2026-11-17_1741` (50 constraints, 18 issues, 0 ignored).
- Stage 4 checkpoint closed. 25 km stays; same-line check is manual; non-scheduled check is a reviewer warning in `step4b` (not code). The proxy donor pool is limited to SCHEDULED / SEMI-SCHEDULED DUIDs (MMS `dudetailsummary`, `get_duid_schedule_types` in `mms_queries.py`).
- A proxy in no built constraint is fine (console info line, not an issue). `proxy_DUID` of `0`, `0.0`, `-` or blank means "no proxy".
- Constraint names get `_MMS` (`plexos_name` in `step3_build_plexos.py`; MMS names are kept in `build_summary.csv` and `issues.csv`).
- RHS pattern format is `M1, P1` (with a space), from the old AE Constraints RHS.csv, which is the format PLEXOS accepted.
- NSW1-SA1 is Project EnergyConnect (earlier "Basslink" notes were wrong).
- `README.md` written; `old\` holds the previous notebook and RHS CSV.
- Open (not blocking): 1 constraint below 90% factor share (N>>NIL_964_84_S, two CPs with no DUID); unmapped DUIDs HREPSF1, PIBESS1, ERB02, HEZ1; 5 constraints with gap-filled RHS. Add to `issues_ignore.csv` once reviewed.

## STATUS UPDATE (2026-11-17, end of day; supersedes the earlier one)
Final build `outputs\build\2026-11-17_1825` (49 constraints, 20 issues). Changes since approval: S>NIL_HUWT_STBG3 unticked (temporary stand-in for S>NIL_HUWT_STBG, unused since 25 Feb 2026); new warning `RHS history covers few months`; proxy_DUID of 0/-/blank = no proxy; BDL01 typo fixed. SSL now verified via `truststore` (Netskope CA in the Windows store), NEOpoint key moved to `neopoint_key.txt` / `NEOPOINT_API_KEY`. Step 2 now has a flow-cut score (actual flow above the profile limit, hours/yr): roll3_hh1 median stays the best overall (median 107 h/yr, 17 of 46 constraints best, bound-but-off total 189 h). An Opus review found the ~10,000 MW swamped state is an on/off switch term in each constraint's RHS (outage or operating condition), not seasonal, so a swamp-aware profile did worse out-of-sample; median kept.
OPEN: L_PEC_NIL (1 of 12 months), N^^N_6CGH_WGLT (2), Q>NIL_CPWU_CLWU_RAD (1) are still ticked and built, with most of the year copied from the nearest month. Blake has not yet decided to keep or untick them. Biggest flow-cut constraints (normal-period over-constraint, not swamping): N^^N_NIL_WGLT, N>>NIL_060_051, S>NIL_MHNW1_MHNW2, T::T_NIL_1, V^^N_NIL_1; not investigated.
