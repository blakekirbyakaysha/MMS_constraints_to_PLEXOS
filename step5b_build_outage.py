"""Step 5b: build the PLEXOS import files for the ticked planned-outage constraints (run step5a first).

Run:  python step5b_build_outage.py                    (builds the ticked rows of outage_constraint_shortlist.csv)
      python step5b_build_outage.py --ids N>X_ABC_1    (builds just these, for checking)

Each constraint becomes one PLEXOS constraint named <GENCONID>_MMSOUT, so names never clash with the system-normal
build (_MMS). An equality ("=") constraint becomes two, <GENCONID>_MMSOUT_LE and _GE (see constraint_parts), because
an RHS can't switch an equality off outside its windows. Its LHS is built exactly as in step3 (build_lhs). Its RHS comes from a dated data file: one value per
half-hour of the horizon: the step5a profile value for that month and half-hour inside the constraint's outage
windows (rounded outward to whole half-hours) and "no limit" outside them. Only "2 own_history + rating" profiles
differ between months. Every row carries the OUTAGE_SCENARIO scenario and OUTAGE_CATEGORY category,
so the whole lot can be switched on or off in PLEXOS.

A constraint already ticked in the system-normal shortlist is skipped (it is always on in that build) and listed in
issues.csv.

Every run writes to its own dated folder under outputs\\build_outage\\ (outputs\\build_outage_ids\\ with --ids):
  PLEXOS_Memberships.csv, PLEXOS_Properties.csv, PLEXOS_RHS_outage.csv (data file OUTAGE_DATA_FILE: Name, Year,
  Month, Day, Period, Value; Period 1 = 00:00-00:30), issues.csv, issues_ignored.csv, build_summary.csv,
  run_info.txt, and inputs_used\\ (the shortlist, step5a outputs, mapping workbook and ignore list this run used).
outputs\\build_outage\\run_log.csv gets one line per run.
"""
import argparse
import datetime as dt
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from lib import mms_queries as mq
from lib import outage_rhs as orhs
import step3_build_plexos as s3
import step5a_outage_sets as s5a
from lib import writing_plexos_functions as wpf

# =============================================================================
# SETTINGS
# =============================================================================
OUTAGE_SUFFIX = "_MMSOUT"                     # PLEXOS name = GENCONID + this
OUTAGE_SCENARIO = "Outage Constraints"        # plan decision 3: its own scenario ...
OUTAGE_CATEGORY = "MMS outage constraints"    # ... and its own category
OUTAGE_DATA_FILE = "AE Outage Constraint RHS"  # PLEXOS data file holding the dated RHS
OUTAGE_MEMO = "AE outage con. MMS " + dt.date.today().strftime("%b%y")
STALE_DAYS = 2                                # warn if step5a's NOS read is older than this
HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "outputs" / "build_outage"
OUT_DIR_IDS = HERE / "outputs" / "build_outage_ids"
SETS_DIR = s5a.OUT_DIR
SHORTLIST_FILE = s5a.SHORTLIST_FILE
issue = s3.issue


def plexos_name(genconid):
    return genconid + OUTAGE_SUFFIX


# =============================================================================
# INPUTS
# =============================================================================
def read_inputs():
    """step5a's outputs: horizon (one row), windows per constraint, 12 x 48 (month x half-hour) profiles, shortlist.

    A profile file from before line ratings has no month column: its 48 values are used in every month. Months
    step5a didn't write (outside its horizon) are NaN, and rhs_rows refuses to use them."""
    horizon = pd.read_csv(SETS_DIR / "horizon.csv", parse_dates=["nos_read", "horizon_start", "horizon_end",
                                                                 "history_start", "history_end"]).iloc[0]
    wc = pd.read_csv(SETS_DIR / "outage_window_constraints.csv", parse_dates=["SET_START", "SET_END"])
    prof = pd.read_csv(SETS_DIR / "outage_rhs_profiles.csv")
    profiles = {}
    for g, d in prof.groupby("GENCONID"):
        p = np.full((12, 48), np.nan)
        if "month" in d.columns:
            p[d["month"].to_numpy() - 1, d["hh"].to_numpy() - 1] = d["value"].to_numpy()
        else:
            p[:, d["hh"].to_numpy() - 1] = d["value"].to_numpy()
        profiles[g] = p
    shortlist = pd.read_csv(SHORTLIST_FILE, dtype={"include": str}).fillna({"include": ""})
    return horizon, wc, profiles, shortlist


def ticked_system_normal():
    sn = s5a.SYSTEM_NORMAL_SHORTLIST
    if not sn.exists():
        return set()
    sl = pd.read_csv(sn, dtype=str).fillna("")
    return set(sl.loc[sl["include"].str.strip().str.lower() == "y", "GENCONID"])


# =============================================================================
# RHS: dated half-hours over the horizon
# =============================================================================
def active_half_hours(spans, h_start, n_hh):
    """Boolean array over the horizon's half-hours: True inside any (start, end) window, rounded outward."""
    on = np.zeros(n_hh, dtype=bool)
    for s, e in spans:
        i0 = int(np.floor((s - h_start).total_seconds() / 1800))
        i1 = int(np.ceil((e - h_start).total_seconds() / 1800))
        on[max(i0, 0):min(i1, n_hh)] = True
    return on


LEAD_DATE = pd.Timestamp("2000-01-01")        # a "no limit" row this early covers any model start before the horizon


def rhs_rows(name, profile, on, stamps, no_limit):
    """Dated data-file rows for one constraint: a leading "no limit" row at LEAD_DATE (so a model starting before the
    horizon never falls back to the property value 0), every half-hour of the horizon, and a closing "no limit" row
    at the horizon end so the last value never carries on past it."""
    hh = (stamps.hour * 2 + stamps.minute // 30).to_numpy()          # 0..47
    from_profile = profile[stamps.month.to_numpy() - 1, hh]          # profile is 12 x 48 (month x half-hour)
    if np.isnan(from_profile[on]).any():
        raise ValueError(f"{name}: the RHS profile has no value for some months of its windows (re-run step5a)")
    value = np.where(on, from_profile, no_limit)
    df = pd.DataFrame({"Name": name, "Year": stamps.year, "Month": stamps.month, "Day": stamps.day,
                       "Period": hh + 1, "Value": np.round(value, 4)})
    end = stamps[-1] + pd.Timedelta(minutes=30)
    tail = pd.DataFrame([{"Name": name, "Year": end.year, "Month": end.month, "Day": end.day,
                          "Period": end.hour * 2 + end.minute // 30 + 1, "Value": no_limit}])
    lead = pd.DataFrame([{"Name": name, "Year": LEAD_DATE.year, "Month": LEAD_DATE.month, "Day": LEAD_DATE.day,
                          "Period": 1, "Value": no_limit}])
    return pd.concat([lead, df, tail], ignore_index=True)


def constraint_parts(genconid, sense, profile):
    """[(PLEXOS name, sense, 12 x 48 profile)] for one constraint.

    An equality can't be switched off by its RHS (a "no limit" value would force LHS = 1e5), so it is built as two
    inequalities with the same LHS: <name>_LE ("<=") and <name>_GE (">="). Inside its windows they hold the LHS at the
    profile, as the equality does; outside, each has its own "no limit". A half-hour where the equality's profile is
    switched off (|RHS| >= SWAMP_MW, e.g. 9,999.999) is "no limit" in both halves: in the GE half it would otherwise
    force the LHS up to that value.
    """
    if sense != "=":
        return [(plexos_name(genconid), sense, profile)]
    off = np.abs(profile) >= orhs.SWAMP_MW
    return [(plexos_name(genconid) + "_LE", "<=", np.where(off, orhs.no_limit_value("<="), profile)),
            (plexos_name(genconid) + "_GE", ">=", np.where(off, orhs.no_limit_value(">="), profile))]


# =============================================================================
# PLEXOS ROWS: step3's rows, re-labelled for the outage build
# =============================================================================
def relabel(memberships, properties):
    """Give step3-style rows the outage scenario, category, memo and data file."""
    for r in memberships:
        r["Child Category"] = OUTAGE_CATEGORY
    for r in properties:
        r["Scenario"] = OUTAGE_SCENARIO
        r["Memo"] = r["Memo"].replace(wpf.MEMO, OUTAGE_MEMO, 1)
        if r["Collection"] == "Constraints":
            r["Category"] = OUTAGE_CATEGORY
        if r["Data File"] == wpf.DATA_FILE:
            r["Data File"] = OUTAGE_DATA_FILE
    return memberships, properties


# =============================================================================
# MAIN
# =============================================================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", nargs="+", help="build just these constraints (writes to outputs\\build_outage_ids)")
    args = parser.parse_args()
    base = OUT_DIR_IDS if args.ids else OUT_DIR
    base.mkdir(parents=True, exist_ok=True)

    horizon, wc, profiles, shortlist = read_inputs()
    h_start, h_end = horizon["horizon_start"], horizon["horizon_end"]
    age = (s5a.nos.nem_now() - horizon["nos_read"]).total_seconds() / 86400
    print(f"step5a NOS read {horizon['nos_read']:%Y-%m-%d %H:%M} NEM time; horizon {h_start:%Y-%m-%d} to {h_end:%Y-%m-%d}")
    if age > STALE_DAYS:
        print(f"*** WARNING: the NOS read is {age:.1f} days old. Re-run step5a_outage_sets.py first: the NOS changes daily.")
    if args.ids:
        ids = args.ids
    else:
        ids = shortlist.loc[shortlist["include"].str.strip().str.lower() == "y", "GENCONID"].tolist()
    print(f"Building {len(ids)} outage constraints into a new folder under {base}")

    stamps = pd.date_range(h_start, h_end, freq="30min", inclusive="left")
    windows = {g: list(zip(d["SET_START"], d["SET_END"])) for g, d in wc.groupby("GENCONID")}
    gencondata = mq.get_gencondata().set_index("GENCONID")
    all_terms = mq.get_lhs_terms(ids)
    cp_map = mq.get_cp_to_duid()
    cp_to_duids = cp_map.groupby("CONNECTIONPOINTID")["DUID"].apply(lambda s: sorted(set(s))).to_dict()
    mapped, proxies, info = s3.load_lookups()
    sn_ticked = ticked_system_normal()
    method = shortlist.set_index("GENCONID")["rhs_method"].to_dict()

    memberships, properties, rhs_tables, issues, summary = [], [], [], [], []
    for n, g in enumerate(ids, start=1):
        if g in sn_ticked:
            issues.append(issue(g, "ticked in the system-normal shortlist (skipped: always on there)"))
            continue
        if g not in gencondata.index:
            issues.append(issue(g, "constraint not in GENCONDATA (not built)"))
            continue
        if g not in profiles or g not in windows:
            issues.append(issue(g, "not in step5a's outputs (re-run step5a, not built)"))
            continue
        sense = gencondata.loc[g, "CONSTRAINTTYPE"]
        terms = all_terms[all_terms["GENCONID"] == g].reset_index(drop=True)
        if terms.empty:
            issues.append(issue(g, "no LHS terms (not built)"))
            continue
        on = active_half_hours(windows[g], h_start, len(stamps))
        if not on.any():
            issues.append(issue(g, "no outage window inside the horizon (not built)"))
            continue
        for k, (name, part_sense, profile) in enumerate(constraint_parts(g, sense, profiles[g])):
            m, p, lhs_issues, built, n_proxy = s3.build_lhs(g, terms, cp_to_duids, mapped, proxies, info, name=name)
            if k == 0:                     # the LE / GE halves of an equality share their LHS issues
                issues += lhs_issues
            p = wpf.add_general_property(p, name, part_sense)
            p = wpf.add_RHS_property(p, name)
            m, p = relabel(m, p)
            memberships += m
            properties += p
            rhs_tables.append(rhs_rows(name, profile, on, stamps, orhs.no_limit_value(part_sense)))
        if sense == "=":
            issues.append(issue(g, "equality built as an LE + GE pair (check)",
                                detail=f"{plexos_name(g)}_LE and {plexos_name(g)}_GE; RHS = median"))
        rm_name = method.get(g, "")
        if str(rm_name)[:1] in {str(k) for k in orhs.WEAK_METHODS}:
            issues.append(issue(g, "weaker RHS method (check)", detail=str(rm_name)))
        abs_factor = terms["FACTOR"].astype(float).abs()
        built_share = abs_factor[terms.index.isin(built)].sum() / abs_factor.sum() if abs_factor.sum() else 1.0
        summary.append({"GENCONID": g, "sense": sense + (" (LE + GE pair)" if sense == "=" else ""), "rhs_method": rm_name, "n_terms": len(terms), "n_terms_built": len(built),
                        "proxy_terms": n_proxy, "built_factor_share": round(built_share, 3),
                        "active_hours": on.sum() / 2, "n_windows": len(windows[g])})
        print(f"[{n}/{len(ids)}] {g}: {len(built)}/{len(terms)} terms ({built_share:.0%} of factor), "
              f"{on.sum() / 2:g} h active, RHS {rm_name}")

    df_mem = pd.DataFrame(memberships, columns=wpf.MEMBERSHIP_COLUMNS).drop_duplicates()
    df_mem = df_mem.sort_values(["Child Name", "Collection", "Parent Name"], kind="stable")
    df_prop = pd.DataFrame(properties, columns=wpf.PROPERTY_COLUMNS)
    df_prop = df_prop.sort_values(["Collection", "Parent Object", "Child Object", "Property Name"], kind="stable")
    df_rhs = (pd.concat(rhs_tables, ignore_index=True) if rhs_tables
              else pd.DataFrame(columns=["Name", "Year", "Month", "Day", "Period", "Value"]))
    df_issues = pd.DataFrame(issues, columns=["GENCONID", "issue", "term_id", "factor", "detail"])
    df_summary = pd.DataFrame(summary)
    df_issues, df_ignored = s3.apply_ignore_list(df_issues)

    out_dir = s3.new_run_dir(base)
    df_mem.to_csv(out_dir / "PLEXOS_Memberships.csv", index=False)
    df_prop.rename(columns={"Property Name": "Property"}).to_csv(out_dir / "PLEXOS_Properties.csv", index=False)
    df_rhs.to_csv(out_dir / "PLEXOS_RHS_outage.csv", index=False)
    df_issues.to_csv(out_dir / "issues.csv", index=False)
    df_ignored.to_csv(out_dir / "issues_ignored.csv", index=False)
    df_summary.to_csv(out_dir / "build_summary.csv", index=False)

    used = out_dir / "inputs_used"
    used.mkdir()
    for f in [SHORTLIST_FILE, s3.MAPPING_FILE, s3.IGNORE_FILE] + sorted(SETS_DIR.glob("*.csv")) + [SETS_DIR / "run_info.txt"]:
        if f.exists():
            shutil.copy2(f, used / f.name)
    lines = [f"Run folder:        {out_dir.name}",
             f"Run at:            {dt.datetime.now():%Y-%m-%d %H:%M}",
             f"NOS read (step5a): {horizon['nos_read']:%Y-%m-%d %H:%M} NEM time",
             f"Horizon:           {h_start:%Y-%m-%d} to {h_end:%Y-%m-%d}",
             f"RHS history:       {horizon['history_start']:%Y-%m-%d} to {horizon['history_end']:%Y-%m-%d}",
             f"Constraints:       {len(ids)} ({'from --ids' if args.ids else 'ticked in the shortlist'}), {len(rhs_tables)} built",
             f"Scenario:          {OUTAGE_SCENARIO}; category {OUTAGE_CATEGORY}; data file {OUTAGE_DATA_FILE}",
             f"Memo text:         {OUTAGE_MEMO}",
             f"Issues:            {len(df_issues)} to review, {len(df_ignored)} hidden by issues_ignore.csv",
             "Constraint IDs:    " + ", ".join(ids)]
    (out_dir / "run_info.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log = base / "run_log.csv"
    pd.DataFrame([{"folder": out_dir.name, "run_at": f"{dt.datetime.now():%Y-%m-%d %H:%M}",
                   "nos_read": f"{horizon['nos_read']:%Y-%m-%d %H:%M}", "constraints": len(ids), "built": len(rhs_tables),
                   "issues": len(df_issues), "ignored": len(df_ignored), "mode": "ids" if args.ids else "shortlist"}]
                 ).to_csv(log, mode="a", header=not log.exists(), index=False)

    print(f"\nWrote to {out_dir}:")
    print(f"  PLEXOS_Memberships.csv  {len(df_mem)} rows")
    print(f"  PLEXOS_Properties.csv   {len(df_prop)} rows")
    print(f"  PLEXOS_RHS_outage.csv   {len(df_rhs)} rows ({len(rhs_tables)} constraints)")
    print(f"  issues.csv              {len(df_issues)} rows ({len(df_ignored)} more hidden by issues_ignore.csv)")
    if len(df_issues):
        print("Issues by type:")
        print(df_issues["issue"].value_counts().to_string())
    if len(df_summary):
        low = df_summary[df_summary["built_factor_share"] < s3.LOW_COVERAGE]
        print(f"\nConstraints with built_factor_share < {s3.LOW_COVERAGE} (equation partly missing): {len(low)}")
        if len(low):
            print(low.sort_values("built_factor_share")[["GENCONID", "n_terms", "n_terms_built", "built_factor_share"]].to_string(index=False))


if __name__ == "__main__":
    main()
