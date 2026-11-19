"""Step 1: rank system-normal MMS constraints by binding hours and write a shortlist.

Run:  python step1_find_constraints.py
Edit the `include` column of constraint_shortlist.csv in Excel; reruns keep your edits.
"""
import re
import shutil
from pathlib import Path

import pandas as pd

import mms_queries as q

# =============================================================================
# SETTINGS
# =============================================================================
TOP_N = 50                    # how many constraints are pre-ticked (include = y)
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
    r"TEST",                          # upgrade-testing constraints (e.g. VS_600_TEST)
    r"ROC",                           # rate-of-change and ROCOF frequency constraints
    r"QLIM", r"BANSF",                # Musselroe / Bannerton unit limits
    r"UFLS", r"OFGS",                 # SA frequency-scheme constraints
]
MAPPING_FILE = "DUID PLEXOS mapping with BESS.xlsx"  # used for mapped_share
OUTPUT_FILE = "constraint_shortlist.csv"
HISTORY_DIR = "shortlist_history"          # a dated copy of the shortlist is saved here before each rerun

HERE = Path(__file__).resolve().parent
COLUMNS = ["include", "rank", "GENCONID", "CONSTRAINTTYPE", "DESCRIPTION", "matched_on",
           "binding_hours", "months_binding", "invoked_share", "sum_abs_mv",
           "n_terms_cp", "n_terms_ic", "n_terms_region", "mapped_share"]


def first_match(text, patterns):
    """Return the first pattern that matches the text (case-insensitive), or ''."""
    for p in patterns:
        if re.search(p, str(text), flags=re.IGNORECASE):
            return p
    return ""


def main():
    # 1. Data
    start, end = q.lookback_window()
    print(f"Window: {start:%Y-%m-%d} to {end:%Y-%m-%d}")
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

    # 6. LHS check for the top LHS_CHECK_N only
    top = df.head(LHS_CHECK_N).copy()
    terms = q.get_lhs_terms(top["GENCONID"])
    cp_map = q.get_cp_to_duid()
    mapped_duids = set(pd.read_excel(HERE / MAPPING_FILE)["DUID"])
    counts = terms.pivot_table(index="GENCONID", columns="TERM_TYPE", values="TERM_ID", aggfunc="count").reindex(
        columns=["CP", "IC", "REGION"]).fillna(0).astype(int)
    top = top.merge(counts, left_on="GENCONID", right_index=True, how="left")
    top = top.rename(columns={"CP": "n_terms_cp", "IC": "n_terms_ic", "REGION": "n_terms_region"})
    for c in ["n_terms_cp", "n_terms_ic", "n_terms_region"]:
        top[c] = top[c].fillna(0).astype(int)

    # FCAS constraints have a BIDTYPE other than ENERGY on some term: drop them
    fcas_ids = set(terms.loc[terms["BIDTYPE"].notna() & (terms["BIDTYPE"] != "ENERGY"), "GENCONID"])
    if fcas_ids:
        print(f"Dropped {len(fcas_ids)} FCAS constraints that slipped through: {sorted(fcas_ids)}")
    top = top[~top["GENCONID"].isin(fcas_ids)].copy()

    # mapped_share: share of CP terms whose DUID is in the mapping workbook
    cp_terms = terms[terms["TERM_TYPE"] == "CP"].merge(
        cp_map[["CONNECTIONPOINTID", "DUID"]], left_on="TERM_ID", right_on="CONNECTIONPOINTID", how="left")
    cp_terms["mapped"] = cp_terms["DUID"].isin(mapped_duids)
    # a CP counts as mapped if any of its DUIDs is mapped
    share = cp_terms.groupby(["GENCONID", "TERM_ID"])["mapped"].any().groupby("GENCONID").mean().round(2)
    top["mapped_share"] = top["GENCONID"].map(share)

    # 7. Default tick for the top N, then keep Blake's earlier edits
    top = top.reset_index(drop=True)
    top["include"] = ""
    top.loc[top.index < TOP_N, "include"] = "y"
    top["rank"] = top.index + 1

    out_path = HERE / OUTPUT_FILE
    kept = 0
    if out_path.exists():
        old = pd.read_csv(out_path, dtype=str).fillna("")
        (HERE / HISTORY_DIR).mkdir(exist_ok=True)
        stamp = pd.Timestamp.now().strftime("%Y-%m-%d_%H%M")
        shutil.copyfile(out_path, HERE / HISTORY_DIR / f"constraint_shortlist_{stamp}.csv")
        # An edit = the old include differs from what the old run's top-N default would have been.
        old_rank = pd.to_numeric(old["rank"], errors="coerce")
        old_default = old_rank.le(TOP_N).map({True: "y", False: ""})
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
