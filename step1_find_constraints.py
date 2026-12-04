"""Step 1: rank system-normal MMS constraints by binding hours and write a shortlist.

Run:  python step1_find_constraints.py
Edit the `include` column of constraint_shortlist.csv in Excel; reruns keep your edits.
"""
import re
import shutil
from pathlib import Path

import pandas as pd

from lib import mms_queries as q

# =============================================================================
# SETTINGS
# =============================================================================
TOP_N = 75                    # how many constraints are pre-ticked (include = y); raised from 50 on 2026-11-30
LEGACY_TOP_N = 50             # TOP_N for old shortlists written before the default_include column existed
LHS_CHECK_N = 150             # how many top-ranked constraints get their LHS terms checked
MIN_MONTHS_BINDING = 1        # must bind in at least this many calendar months
SYSTEM_NORMAL_ID_PATTERNS = [r"NIL"]  # matched against GENCONID, case-insensitive
SYSTEM_NORMAL_DESC_PATTERNS = [       # matched against DESCRIPTION, case-insensitive
    r"\bout(age)?s?\s*[=:]\s*nil\b",
    r"\bsystem\s+normal\b",
    r"\bno\s+outages?\b",
]
EXCLUDE_ID_PATTERNS = [               # matched against GENCONID, case-insensitive
    r"^#", r"^F_", r"DATASNAP",       # unit-specific, FCAS, test constraints
    r"^DSNAP",                        # data-snapshot test constraints ("NEVER TO BIND")
    r"TEST",                          # upgrade-testing constraints (e.g. VS_600_TEST)
    r"ROC",                           # rate-of-change and ROCOF frequency constraints
    r"QLIM", r"BANSF",                # Musselroe / Bannerton unit limits
    r"UFLS", r"OFGS",                 # SA frequency-scheme constraints
]
MAPPING_FILE = "DUID PLEXOS mapping with BESS.xlsx"  # used for mapped_share
OUTPUT_FILE = "constraint_shortlist.csv"
HISTORY_DIR = "shortlist_history"          # a dated copy of the shortlist is saved here before each rerun

HERE = Path(__file__).resolve().parent
COLUMNS = ["include", "default_include", "rank", "GENCONID", "CONSTRAINTTYPE", "DESCRIPTION", "matched_on",
           "binding_hours", "months_binding", "invoked_share", "sum_abs_mv",
           "n_terms_cp", "n_terms_ic", "n_terms_region", "mapped_share"]


def first_match(text, patterns):
    """Return the first pattern that matches the text (case-insensitive), or ''."""
    for p in patterns:
        if re.search(p, str(text), flags=re.IGNORECASE):
            return p
    return ""


def outage_only_ids(ids, start, end):
    """GENCONIDs whose every set invoked in (start, end] is an outage set (carried by a NOS outage in the window).

    Such a constraint only applies during an outage, even if its name or description says NIL / "Out= Nil"
    (e.g. Q>NIL_CPWU_CLWU_RAD in Q-NIL_BI_RADIAL, N^^N_6CGH_WGLT in N-X_6C_6G_6H). A constraint with at least one
    invoked set that is not an outage set (e.g. N-NIL, or a new standing set such as L-PEC_NIL) is kept.
    """
    ids = sorted(set(ids))
    in_list = lambda xs: ",".join("'" + str(g).replace("'", "''") + "'" for g in xs)
    members = pd.concat([q.run_query(f"SELECT DISTINCT GENCONSETID, GENCONID FROM mms.genconset WHERE GENCONID IN ({in_list(ids[i:i + 200])})")
                         for i in range(0, len(ids), 200)], ignore_index=True)
    invoked = set(q.run_query(f"""SELECT DISTINCT GENCONSETID FROM mms.genconsetinvoke
        WHERE INTERVENTION = 'N' AND STARTINTERVALDATETIME < '{end:%Y-%m-%d %H:%M:%S}'
              AND ENDINTERVALDATETIME > '{start:%Y-%m-%d %H:%M:%S}'""")["GENCONSETID"])
    outage_sets = set(q.run_query(f"""SELECT DISTINCT GENCONSETID FROM mms.network_outageconstraintset
        WHERE STARTINTERVAL < '{end:%Y-%m-%d %H:%M:%S}' AND ENDINTERVAL > '{start:%Y-%m-%d %H:%M:%S}'""")["GENCONSETID"])
    members = members[members["GENCONSETID"].isin(invoked)]
    members["is_outage_set"] = members["GENCONSETID"].isin(outage_sets)
    only = members.groupby("GENCONID")["is_outage_set"].all()
    return set(only[only].index)


def eligible_constraints(start, end):
    """Steps 1-4: system-normal, non-excluded constraints that bound in (start, end], ranked by binding hours.

    Shared with step1b_compare_rankings.py so the two scripts use the same rules.
    """
    # 1. Data
    summary = q.get_binding_summary(start, end)
    gencon = q.get_gencondata()
    df = summary.merge(gencon, left_on="CONSTRAINTID", right_on="GENCONID", how="left")
    df["GENCONID"] = df["GENCONID"].fillna(df["CONSTRAINTID"])
    print(f"Constraints invoked in window: {len(df)} ({df['CONSTRAINTTYPE'].isna().sum()} with no GENCONDATA row)")

    # 2. System-normal test, recording which pattern matched
    id_hit = df["GENCONID"].apply(lambda s: first_match(s, SYSTEM_NORMAL_ID_PATTERNS))
    desc_hit = df["DESCRIPTION"].apply(lambda s: first_match(s, SYSTEM_NORMAL_DESC_PATTERNS))
    df["matched_on"] = (id_hit.apply(lambda p: f"id:{p}" if p else "")
                        + desc_hit.apply(lambda p: f" desc:{p}" if p else "")).str.strip()

    # 3. Filters (counts printed at each step)
    df = df[df["matched_on"] != ""]
    print(f"After system-normal test:      {len(df)}")
    # A name or description saying NIL is not enough: drop constraints switched on only by outage sets
    outage_only = outage_only_ids(df["GENCONID"], start, end)
    df = df[~df["GENCONID"].isin(outage_only)]
    print(f"After outage-set test:         {len(df)} ({len(outage_only)} dropped: switched on only by NOS outage sets)")
    excluded = df["GENCONID"].apply(lambda s: first_match(s, EXCLUDE_ID_PATTERNS) != "")
    df = df[~excluded]
    print(f"After exclude patterns:        {len(df)}")
    df = df[df["MONTHS_BINDING"] >= MIN_MONTHS_BINDING]
    print(f"After min {MIN_MONTHS_BINDING} months binding:    {len(df)}")

    # 4. Measures and ranking
    intervals_in_window = (end - start).total_seconds() / 300
    df["binding_hours"] = (df["INTERVALS_BINDING"] * 5 / 60).round(1)
    df["invoked_share"] = (df["INTERVALS_INVOKED"] / intervals_in_window).round(3)
    df["sum_abs_mv"] = df["SUM_ABS_MV"].round(0)
    df["months_binding"] = df["MONTHS_BINDING"]
    df = df.sort_values("binding_hours", ascending=False).reset_index(drop=True)
    df["rank"] = df.index + 1
    return df


def fcas_ids(terms):
    """GENCONIDs with a BIDTYPE other than ENERGY on some term (FCAS constraints)."""
    return set(terms.loc[terms["BIDTYPE"].notna() & (terms["BIDTYPE"] != "ENERGY"), "GENCONID"])


def mapped_share(terms, cp_map, mapped_duids):
    """Series GENCONID -> share of CP terms whose DUID is in the mapping workbook (NaN if no CP terms).

    A CP counts as mapped if any of its DUIDs is mapped.
    """
    cp_terms = terms[terms["TERM_TYPE"] == "CP"].merge(
        cp_map[["CONNECTIONPOINTID", "DUID"]], left_on="TERM_ID", right_on="CONNECTIONPOINTID", how="left")
    cp_terms["mapped"] = cp_terms["DUID"].isin(mapped_duids)
    return cp_terms.groupby(["GENCONID", "TERM_ID"])["mapped"].any().groupby("GENCONID").mean().round(2)


def lhs_checks(df, terms, cp_map, mapped_duids):
    """Add n_terms_cp / n_terms_ic / n_terms_region and mapped_share, and drop FCAS constraints."""
    counts = terms.pivot_table(index="GENCONID", columns="TERM_TYPE", values="TERM_ID", aggfunc="count").reindex(
        columns=["CP", "IC", "REGION"]).fillna(0).astype(int)
    df = df.merge(counts, left_on="GENCONID", right_index=True, how="left")
    df = df.rename(columns={"CP": "n_terms_cp", "IC": "n_terms_ic", "REGION": "n_terms_region"})
    for c in ["n_terms_cp", "n_terms_ic", "n_terms_region"]:
        df[c] = df[c].fillna(0).astype(int)

    # FCAS constraints have a BIDTYPE other than ENERGY on some term: drop them
    fcas = fcas_ids(terms)
    if fcas:
        print(f"Dropped {len(fcas)} FCAS constraints that slipped through: {sorted(fcas)}")
    df = df[~df["GENCONID"].isin(fcas)].copy()
    df["mapped_share"] = df["GENCONID"].map(mapped_share(terms, cp_map, mapped_duids))
    return df


def main():
    start, end = q.lookback_window()
    print(f"Window: {start:%Y-%m-%d} to {end:%Y-%m-%d}")
    df = eligible_constraints(start, end)

    # 6. LHS check for the top LHS_CHECK_N only
    top = df.head(LHS_CHECK_N).copy()
    terms = q.get_lhs_terms(top["GENCONID"])
    cp_map = q.get_cp_to_duid()
    mapped_duids = set(pd.read_excel(HERE / MAPPING_FILE)["DUID"])
    top = lhs_checks(top, terms, cp_map, mapped_duids)

    # 7. Default tick for the top N, then keep Blake's earlier edits
    top = top.reset_index(drop=True)
    top["include"] = ""
    top.loc[top.index < TOP_N, "include"] = "y"
    top["default_include"] = top["include"]    # recorded so a later TOP_N change isn't mistaken for an edit
    top["rank"] = top.index + 1

    out_path = HERE / OUTPUT_FILE
    kept = 0
    if out_path.exists():
        old = pd.read_csv(out_path, dtype=str).fillna("")
        (HERE / HISTORY_DIR).mkdir(exist_ok=True)
        stamp = pd.Timestamp.now().strftime("%Y-%m-%d_%H%M")
        shutil.copyfile(out_path, HERE / HISTORY_DIR / f"constraint_shortlist_{stamp}.csv")
        # An edit = the old include differs from the old run's own default (its default_include column; older
        # files without it used LEGACY_TOP_N).
        if "default_include" in old.columns:
            old_default = old["default_include"]
        else:
            old_rank = pd.to_numeric(old["rank"], errors="coerce")
            old_default = old_rank.le(LEGACY_TOP_N).map({True: "y", False: ""})
        edited = old[old["include"] != old_default]
        old_include = dict(zip(edited["GENCONID"], edited["include"]))
        for i, g in top["GENCONID"].items():
            if g in old_include and old_include[g] != top.at[i, "include"]:
                top.at[i, "include"] = old_include[g]
                kept += 1
    print(f"Kept {kept} of your earlier include edits")

    # 8. Write
    top[COLUMNS].to_csv(out_path, index=False)
    print(f"\nWrote {out_path.name}: {len(top)} rows, {(top['include'] == 'y').sum()} ticked")
    for g in ["N^^V_NIL_1", "V::N_NIL_V2"]:
        hit = top[top["GENCONID"] == g]
        print(f"  {g}: " + (f"rank {hit['rank'].iloc[0]}, include={hit['include'].iloc[0]!r}" if len(hit) else "not in shortlist"))
    print("\nTop 10:")
    print(top[["rank", "GENCONID", "binding_hours", "months_binding", "n_terms_cp", "n_terms_ic", "mapped_share"]].head(10).to_string(index=False))


if __name__ == "__main__":
    main()
