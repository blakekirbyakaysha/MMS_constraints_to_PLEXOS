"""Step 3: build the PLEXOS import files for every ticked constraint.

Run:  python step3_build_plexos.py                       (builds the ticked rows of constraint_shortlist.csv)
      python step3_build_plexos.py --ids V::N_NIL_V2 N^^V_NIL_1   (builds just these, for checking)

Every run writes to its OWN dated folder, e.g. outputs\\build\\2027-02-10_0930\\ (outputs\\build_ids\\... with --ids),
so earlier runs are never overwritten. Each folder holds:
  PLEXOS_Memberships.csv, PLEXOS_Properties.csv, PLEXOS_RHS.csv, issues.csv, issues_ignored.csv, build_summary.csv,
  run_info.txt, and inputs_used\\ (copies of the shortlist, mapping workbook and ignore list this run used).
outputs\\build\\run_log.csv gets one line per run.
Anything that could not be built is listed in issues.csv rather than stopping the run.
Issues you have reviewed and accepted can be hidden by listing them in issues_ignore.csv (see apply_ignore_list).
(Memo text, scenario, penalty price etc. are settings at the top of writing_plexos_functions.py.)
"""
import argparse
import datetime as dt
import shutil
from pathlib import Path

import pandas as pd

from lib import mms_queries as mq
from lib import rhs_methods as rm
from lib import writing_plexos_functions as wpf

HERE = Path(__file__).resolve().parent

# =============================================================================
# SETTINGS
# =============================================================================
RHS_METHOD = "roll3_hh1"      # how the RHS history is pooled (Blake's choice after Stage 2)
RHS_STAT = "p40"              # Blake 2026-11-27: P40 balances flow-cut vs under-binding (step2 / step2b). "median", "mean" or "pNN"
IC_NAME_MAP = {}              # MMS interconnector ID -> PLEXOS Line name, only where they differ
# PLEXOS Line names (from Blake, 2026-11-16) and their PLEXOS category. They match the MMS IDs.
PLEXOS_LINE_CATEGORY = {
    "N-Q-MNSP1": "IC", "NSW1-QLD1": "IC", "NSW1-SA1": "IC", "V-S-MNSP1": "IC",
    "V-SA": "IC", "VIC1-NSW1": "IC", "T-V-MNSP1": "MNSP", "Marinus": "Marinus",
}
# PLEXOS categories that are modelled as Battery objects (from Blake, 2026-11-16). A mapping row whose Category
# starts with one of these is built as a battery: Generation Coefficient g, Load Coefficient -g.
# Not listed yet: the "ESOO 2026..." battery category (full name needed; no mapped object uses it today).
BATTERY_CATEGORY_PREFIXES = ("BESS", "New BESS", "DS ", "V2G", "New PHES", "Unused Battery")
SHORTLIST_FILE = HERE / "constraint_shortlist.csv"
IGNORE_FILE = HERE / "issues_ignore.csv"      # issues Blake has reviewed and accepted (see apply_ignore_list)
MAPPING_FILE = HERE / "DUID PLEXOS mapping with BESS.xlsx"
OUT_DIR = HERE / "outputs" / "build"
OUT_DIR_IDS = HERE / "outputs" / "build_ids"
MEMO_NEW_PROJECTS = wpf.MEMO + " proxy"       # memo on rows for new projects that borrow a proxy DUID
LOW_COVERAGE = 0.9           # print constraints that built less than this share of their equation


# =============================================================================
# INPUTS
# =============================================================================
def choose_constraints(ids_from_command_line):
    """The IDs on the command line, otherwise the rows ticked in the shortlist."""
    if ids_from_command_line:
        return ids_from_command_line
    shortlist = pd.read_csv(SHORTLIST_FILE)
    ticked = shortlist[shortlist["include"].astype(str).str.strip().str.lower() == "y"]
    return ticked["GENCONID"].tolist()


EQUALITY_OFF_MW = 5000      # |RHS| at or above this is "switched off" (step2's SWAMP_MW); an equality can't be switched off
MIN_MONTHS_WITH_RHS = 6     # warn when a constraint has RHS data in fewer calendar months than this (of 12)
PLEXOS_SUFFIX = "_MMS"      # added to every constraint name so these never clash with constraints already in the model


def plexos_name(genconid):
    """PLEXOS constraint name for an MMS GENCONID, e.g. S>NIL_MHNW1_MHNW2 -> S>NIL_MHNW1_MHNW2_MMS."""
    return genconid + PLEXOS_SUFFIX


def load_lookups():
    """DUID -> list of (PLEXOS object, category), and DUID -> dispatch type."""
    mapping = pd.read_excel(MAPPING_FILE)
    mapping = mapping.dropna(subset=["PLEXOS_Object"])        # rows with no PLEXOS object are "unmapped"
    if "proxy_DUID" not in mapping.columns:
        mapping["proxy_DUID"] = pd.NA
    mapped, proxies = {}, {}
    for duid, obj, category, proxy in zip(mapping["DUID"], mapping["PLEXOS_Object"], mapping["Category"], mapping["proxy_DUID"]):
        if pd.isna(duid):                  # a new project with no DUID: it may borrow a proxy DUID's factors (Stage 4)
            # blank, 0 or "-" mean "no suitable proxy found" (Blake's convention), not a DUID
            if pd.notna(proxy) and str(proxy).strip() not in ("", "0", "0.0", "-"):
                proxies.setdefault(str(proxy).strip(), []).append((obj, str(category)))
            continue
        mapped.setdefault(duid, []).append((obj, str(category)))
    info = mq.get_duid_types()                                 # DUID -> GENERATOR / LOAD / BIDIRECTIONAL, live from MMS
    return mapped, proxies, info


def apply_ignore_list(df_issues):
    """Split issues into (still to review, ignored) using issues_ignore.csv.

    issues_ignore.csv columns: issue, term_id, GENCONID, reason. A row hides every issue that matches
    all of its filled-in cells. A blank cell matches anything, so:
      issue=unmapped DUID, term_id=QPSFB1                 -> QPSFB1 is ignored in every constraint
      issue=unmapped DUID, term_id=QPSFB1, GENCONID=N>NIL_94K_1  -> only in that constraint
    `reason` is for you (why it is safe to ignore); it is copied to issues_ignored.csv.
    """
    if not IGNORE_FILE.exists() or df_issues.empty:
        return df_issues, df_issues.iloc[0:0].assign(ignore_reason=pd.Series(dtype=str))
    rules = pd.read_csv(IGNORE_FILE, dtype=str, keep_default_na=False)
    rules = rules[(rules[["issue", "term_id", "GENCONID"]] != "").any(axis=1)]   # skip empty rows
    reason = pd.Series(pd.NA, index=df_issues.index, dtype=object)
    for rule in rules.itertuples():
        hit = pd.Series(True, index=df_issues.index)
        for col in ("issue", "term_id", "GENCONID"):
            value = getattr(rule, col).strip()
            if value:
                hit &= df_issues[col].astype(str).str.strip() == value
        reason[hit & reason.isna()] = rule.reason
    ignored = df_issues[reason.notna()].assign(ignore_reason=reason[reason.notna()])
    return df_issues[reason.isna()], ignored


def new_run_dir(base):
    """A new dated folder under base, e.g. base\2027-02-10_0930 (adds _2, _3 ... if that name is taken)."""
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    run_dir, n = base / stamp, 1
    while run_dir.exists():
        n += 1
        run_dir = base / f"{stamp}_{n}"
    run_dir.mkdir(parents=True)
    return run_dir


def save_run_record(run_dir, base, ids, from_ids, window, n_issues, n_ignored, n_built):
    """Copy the inputs used into the run folder and log the run, so any run can be understood later."""
    used = run_dir / "inputs_used"
    used.mkdir()
    for f in (SHORTLIST_FILE, MAPPING_FILE, IGNORE_FILE):
        if f.exists():
            shutil.copy2(f, used / f.name)
    lines = [f"Run folder:        {run_dir.name}",
             f"Run at:            {dt.datetime.now():%Y-%m-%d %H:%M}",
             f"Constraints:       {len(ids)} ({'from --ids' if from_ids else 'ticked in the shortlist'}), {n_built} built",
             f"RHS window:        {window[0]:%Y-%m-%d} to {window[1]:%Y-%m-%d}",
             f"RHS method:        {RHS_METHOD} {RHS_STAT}",
             f"Memo text:         {wpf.MEMO}",
             f"Mapping workbook:  last saved {dt.datetime.fromtimestamp(MAPPING_FILE.stat().st_mtime):%Y-%m-%d %H:%M}",
             f"Issues:            {n_issues} to review, {n_ignored} hidden by issues_ignore.csv",
             "Constraint IDs:    " + ", ".join(ids)]
    (run_dir / "run_info.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log = base / "run_log.csv"
    row = pd.DataFrame([{"folder": run_dir.name, "run_at": f"{dt.datetime.now():%Y-%m-%d %H:%M}", "constraints": len(ids),
                         "built": n_built, "issues": n_issues, "ignored": n_ignored,
                         "rhs_window": f"{window[0]:%Y-%m-%d} to {window[1]:%Y-%m-%d}", "mode": "ids" if from_ids else "shortlist"}])
    row.to_csv(log, mode="a", header=not log.exists(), index=False)


def issue(genconid, kind, term_id="", factor="", detail=""):
    return {"GENCONID": genconid, "issue": kind, "term_id": term_id, "factor": factor, "detail": detail}


# =============================================================================
# LEFT-HAND SIDE of one constraint
# =============================================================================
def build_lhs(genconid, terms, cp_to_duids, mapped, proxies, info, name=None):
    """PLEXOS membership + property rows for the terms of one constraint.

    name is the PLEXOS constraint name (default plexos_name(genconid); step5b passes its own suffix).
    Returns memberships, properties, issues, the set of term numbers that were built, and the number of
    proxy terms (new projects that borrowed a proxy DUID's factor, see README.md).
    """
    name = name or plexos_name(genconid)
    memberships, properties, issues = [], [], []
    built = set()
    proxy_objects = set()
    # PLEXOS objects collect factors first, so two DUIDs on one object give one row, not two
    generators, pumps, batteries = {}, {}, {}

    for t, term in enumerate(terms.itertuples()):
        factor = float(term.FACTOR)

        if term.TERM_TYPE == "REGION":
            issues.append(issue(genconid, "region term not represented", term.TERM_ID, factor))
            continue

        if term.TERM_TYPE == "IC":
            line_name = IC_NAME_MAP.get(term.TERM_ID, term.TERM_ID)
            if line_name not in PLEXOS_LINE_CATEGORY:
                issues.append(issue(genconid, "IC not in PLEXOS_LINE_CATEGORY (check PLEXOS Line name)", term.TERM_ID, factor))
            m, p = wpf.line_rows(name, line_name, factor, PLEXOS_LINE_CATEGORY.get(line_name, "IC"))
            memberships += m
            properties += p
            built.add(t)
            continue

        # Connection point term. Only energy terms belong in an energy constraint.
        if pd.notna(term.BIDTYPE) and str(term.BIDTYPE).upper() != "ENERGY":
            issues.append(issue(genconid, "non-ENERGY term skipped", term.TERM_ID, factor, str(term.BIDTYPE)))
            continue
        duids = cp_to_duids.get(term.TERM_ID, [])
        if not duids:
            issues.append(issue(genconid, "CP with no DUID", term.TERM_ID, factor))
            continue

        for duid in duids:
            if duid == wpf.SNOWY_PUMP_DUID:
                m, p = wpf.snowy_pump_rows(name, factor)
                memberships += m
                properties += p
                built.add(t)
                continue
            if duid not in mapped:
                issues.append(issue(genconid, "unmapped DUID", duid, factor, f"connection point {term.TERM_ID}"))
            if duid not in mapped and duid not in proxies:
                continue
            if duid in info.index:
                gensettype = info.loc[duid]
            else:
                # keep the term, treat it as a generator (unless the mapping says BESS)
                gensettype = ""
                issues.append(issue(genconid, "DUID not in MMS dudetailsummary", duid, factor))

            # the DUID's own PLEXOS objects, plus any new project that uses this DUID as its proxy
            targets = mapped.get(duid, []) + proxies.get(duid, [])
            proxy_objects |= {obj for obj, _ in proxies.get(duid, [])}
            for plexos_object, category in targets:
                if category.startswith("Unused"):
                    issues.append(issue(genconid, "mapped to an Unused category", duid, factor, f"{plexos_object} ({category})"))
                is_battery = category.startswith(BATTERY_CATEGORY_PREFIXES)
                is_load = gensettype == "LOAD"
                if is_battery:
                    entry = batteries.setdefault(plexos_object, {"category": category, "gen": [], "load": []})
                    entry["load" if is_load else "gen"].append(factor)
                elif is_load and "hydro" in category.lower():      # pumped-hydro pump
                    pumps.setdefault(plexos_object, {"category": category, "factors": []})["factors"].append(factor)
                elif is_load:
                    issues.append(issue(genconid, "load term not represented", duid, factor, plexos_object))
                    continue
                else:
                    generators.setdefault(plexos_object, {"category": category, "factors": []})["factors"].append(factor)
                built.add(t)

    # Turn the collected objects into rows. Several factors on one object are checked, not silently merged.
    for plexos_object, entry in generators.items():
        f, problem = wpf.pick_factor(entry["factors"])
        if problem:
            issues.append(issue(genconid, "several factors on one PLEXOS object", plexos_object, f, problem))
        m, p = wpf.generator_rows(name, plexos_object, entry["category"], f)
        memberships += m
        properties += p
    for plexos_object, entry in pumps.items():
        f, problem = wpf.pick_factor(entry["factors"])
        if problem:
            issues.append(issue(genconid, "several factors on one PLEXOS object", plexos_object, f, problem))
        m, p = wpf.pump_load_rows(name, plexos_object, entry["category"], f)
        memberships += m
        properties += p
    for plexos_object, entry in batteries.items():
        g, problem = wpf.battery_generation_coefficient(entry["gen"], entry["load"])
        if problem:
            issues.append(issue(genconid, "battery G/L factors inconsistent", plexos_object, g, problem))
        m, p = wpf.battery_rows(name, plexos_object, entry["category"], g)
        memberships += m
        properties += p
    # Tag the proxy rows with a different memo so they can be found in PLEXOS
    for row in properties:
        if row["Parent Object"] in proxy_objects:
            row["Memo"] = MEMO_NEW_PROJECTS
    return memberships, properties, issues, built, len(proxy_objects)


# =============================================================================
# RHS of one constraint
# =============================================================================
def build_rhs(genconid, start, end, sense="<="):
    """RHS profile rows (Name, Pattern, Value) plus issues. Returns None for rows if there is no data."""
    rhs_5min = mq.get_rhs(genconid, start, end)
    if rhs_5min.empty:
        return None, 0, [issue(genconid, "RHS no data (constraint not built)")]
    df_hh = rm.prepare_half_hours(rhs_5min)
    prof, n_filled = rm.profile(df_hh, RHS_METHOD, RHS_STAT)
    issues = []
    n_months = int(df_hh["month"].nunique())
    if n_months < MIN_MONTHS_WITH_RHS:
        # A constraint that was only in use for a few months has no history for the rest of the year.
        issues.append(issue(genconid, "RHS history covers few months",
                            detail=f"WARNING: this constraint has RHS data in only {n_months} of 12 months (months "
                                   f"{sorted(df_hh['month'].unique().tolist())}). The other months are copies of the nearest month "
                                   f"with data, so they are a guess, not history. Check the constraint is still in use "
                                   f"(it may have been a temporary or replaced constraint) and is wanted for the whole year."))
    if n_filled:
        issues.append(issue(genconid, "RHS months filled", detail=f"{n_filled} of 576 cells copied from the nearest month"))
    n_empty = int(prof["value"].isna().sum())
    if n_empty:      # no data for that half-hour in any month: use "no limit" so it can't bind wrongly
        prof["value"] = prof["value"].fillna(rm.NO_LIMIT_VALUE)
        issues.append(issue(genconid, "RHS cells with no data", detail=f"{n_empty} cells set to {rm.NO_LIMIT_VALUE:g}"))
    n_no_limit = int((prof["value"] >= rm.NO_LIMIT_VALUE).sum())
    if n_no_limit:
        issues.append(issue(genconid, "RHS no-limit cells", detail=f"{n_no_limit} of 576 cells at {rm.NO_LIMIT_VALUE:g} MW"))
    if sense == "=":
        # An equality is never switched off by its RHS: a "no limit" or switched-off value forces the LHS to that value
        n_off = int((prof["value"].abs() >= EQUALITY_OFF_MW).sum())
        if n_off:
            issues.append(issue(genconid, "equality with no-limit or switched-off RHS cells",
                                detail=f"WARNING: {n_off} of 576 cells have |RHS| >= {EQUALITY_OFF_MW:g} MW. For an equality "
                                       f"constraint these don't switch it off: they force the LHS to that value. Check the "
                                       f"RHS profile, or untick the constraint."))
    rows = pd.DataFrame({"Name": plexos_name(genconid),
                         "Pattern": "M" + prof["month"].astype(str) + ", P" + prof["hh"].astype(str),
                         "Value": prof["value"]})
    return rows, n_filled, issues


# =============================================================================
# MAIN
# =============================================================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", nargs="+", help="build just these constraints (writes to outputs\\build_ids)")
    args = parser.parse_args()
    base = OUT_DIR_IDS if args.ids else OUT_DIR
    base.mkdir(parents=True, exist_ok=True)
    out_dir = None            # created only after the data has been fetched, so a failed run leaves no empty folder

    ids = choose_constraints(args.ids)
    print(f"Building {len(ids)} constraints ({'from --ids' if args.ids else 'ticked in the shortlist'}) into a new folder under {base}")
    print(f"Memo: {wpf.MEMO} | RHS: {RHS_METHOD} {RHS_STAT}")

    start, end = mq.lookback_window()
    print(f"RHS window: {start:%Y-%m-%d} to {end:%Y-%m-%d}")
    gencondata = mq.get_gencondata().set_index("GENCONID")
    all_terms = mq.get_lhs_terms(ids)
    cp_map = mq.get_cp_to_duid()
    cp_to_duids = cp_map.groupby("CONNECTIONPOINTID")["DUID"].apply(lambda s: sorted(set(s))).to_dict()
    mapped, proxies, info = load_lookups()
    print(f"Lookups: {len(all_terms)} LHS terms, {len(mapped)} mapped DUIDs, {len(info)} DUIDs with an MMS dispatch type")
    n_proxy_objects = sum(len(v) for v in proxies.values())
    print(f"New projects with a proxy_DUID in the workbook: {n_proxy_objects} (memo '{MEMO_NEW_PROJECTS}')")

    memberships, properties, rhs_tables, issues, summary = [], [], [], [], []
    for proxy, objects in proxies.items():
        if proxy not in info.index:
            issues.append(issue("", "proxy DUID not in MMS dudetailsummary", proxy, "", ", ".join(o for o, _ in objects)))
    proxies_used = set()
    for n, genconid in enumerate(ids, start=1):
        if genconid not in gencondata.index:
            issues.append(issue(genconid, "constraint not in GENCONDATA (not built)"))
            print(f"[{n}/{len(ids)}] {genconid}: not in GENCONDATA, skipped")
            continue
        sense = gencondata.loc[genconid, "CONSTRAINTTYPE"]
        if sense not in ("<=", ">=", "="):
            issues.append(issue(genconid, "unexpected sense", detail=str(sense)))
        terms = all_terms[all_terms["GENCONID"] == genconid].reset_index(drop=True)
        if terms.empty:
            issues.append(issue(genconid, "no LHS terms (not built)"))
            print(f"[{n}/{len(ids)}] {genconid}: no LHS terms, skipped")
            continue

        rhs_rows, n_filled, rhs_issues = build_rhs(genconid, start, end, sense)
        issues += rhs_issues
        if rhs_rows is None:
            print(f"[{n}/{len(ids)}] {genconid}: no RHS data, skipped")
            continue

        m, p, lhs_issues, built, n_proxy = build_lhs(genconid, terms, cp_to_duids, mapped, proxies, info)
        issues += lhs_issues
        proxies_used |= {r["Parent Object"] for r in p if r["Memo"] == MEMO_NEW_PROJECTS}
        p = wpf.add_general_property(p, plexos_name(genconid), sense)
        p = wpf.add_RHS_property(p, plexos_name(genconid))
        memberships += m
        properties += p
        rhs_tables.append(rhs_rows)

        abs_factor = terms["FACTOR"].astype(float).abs()
        built_share = abs_factor[terms.index.isin(built)].sum() / abs_factor.sum() if abs_factor.sum() else 1.0
        summary.append({"GENCONID": genconid, "sense": sense, "n_terms": len(terms), "n_terms_built": len(built),
                        "proxy_terms": n_proxy, "rhs_cells_filled": n_filled, "built_factor_share": round(built_share, 3)})
        print(f"[{n}/{len(ids)}] {genconid}: {len(built)}/{len(terms)} terms built ({built_share:.0%} of factor), {n_filled} RHS cells filled")

    # A new project whose proxy appears in none of the built constraints is fine (not every object needs a
    # constraint); it is picked up automatically if the ticked list changes. Information only, not an issue.
    n_idle = sum(1 for objects in proxies.values() for obj, _ in objects if obj not in proxies_used)
    print(f"Info: {n_idle} new projects have a proxy DUID that is in none of the built constraints (fine).")

    # Write the files
    df_mem = pd.DataFrame(memberships, columns=wpf.MEMBERSHIP_COLUMNS).drop_duplicates()
    df_mem = df_mem.sort_values(["Child Name", "Collection", "Parent Name"], kind="stable")
    df_prop = pd.DataFrame(properties, columns=wpf.PROPERTY_COLUMNS)
    df_prop = df_prop.sort_values(["Collection", "Parent Object", "Child Object", "Property Name"], kind="stable")
    df_rhs = pd.concat(rhs_tables, ignore_index=True) if rhs_tables else pd.DataFrame(columns=["Name", "Pattern", "Value"])
    df_issues = pd.DataFrame(issues, columns=["GENCONID", "issue", "term_id", "factor", "detail"])
    df_summary = pd.DataFrame(summary)
    df_issues, df_ignored = apply_ignore_list(df_issues)

    out_dir = new_run_dir(base)
    df_mem.to_csv(out_dir / "PLEXOS_Memberships.csv", index=False)
    df_prop.rename(columns={"Property Name": "Property"}).to_csv(out_dir / "PLEXOS_Properties.csv", index=False)
    df_rhs.to_csv(out_dir / "PLEXOS_RHS.csv", index=False)
    df_issues.to_csv(out_dir / "issues.csv", index=False)
    df_ignored.to_csv(out_dir / "issues_ignored.csv", index=False)
    df_summary.to_csv(out_dir / "build_summary.csv", index=False)

    save_run_record(out_dir, base, ids, bool(args.ids), (start, end), len(df_issues), len(df_ignored), len(rhs_tables))

    print(f"\nWrote to {out_dir}:")
    print(f"  PLEXOS_Memberships.csv  {len(df_mem)} rows")
    print(f"  PLEXOS_Properties.csv   {len(df_prop)} rows")
    print(f"  PLEXOS_RHS.csv          {len(df_rhs)} rows ({len(rhs_tables)} constraints)")
    print(f"  build_summary.csv       {len(df_summary)} constraints")
    print(f"  issues.csv              {len(df_issues)} rows ({len(df_ignored)} more hidden by issues_ignore.csv, listed in issues_ignored.csv)")
    if len(df_issues):
        print("Issues by type:")
        print(df_issues["issue"].value_counts().to_string())
        few = df_issues[df_issues["issue"] == "RHS history covers few months"]
        if len(few):
            print(f"\n*** WARNING: {len(few)} constraints have RHS history in fewer than {MIN_MONTHS_WITH_RHS} of 12 months.")
            print("*** Their other months are copied from the nearest month with data (a guess, not history). Check each is still in use:")
            for r in few.itertuples():
                print(f"***   {r.GENCONID}: {r.detail.split('only ')[1].split('. The other')[0]}")
    if len(df_summary):
        low = df_summary[df_summary["built_factor_share"] < LOW_COVERAGE]
        print(f"\nConstraints with built_factor_share < {LOW_COVERAGE} (equation partly missing): {len(low)}")
        if len(low):
            print(low.sort_values("built_factor_share").to_string(index=False))


if __name__ == "__main__":
    main()
