"""Step 4b: suggest a proxy DUID for every new project that has a location.

Run:  python step4b_suggest_proxy_duids.py

A new project borrows the constraint factors of a proxy DUID: the nearest existing DUID (any technology) within
MAX_DISTANCE_KM. This script only READS the workbook and writes proxy_suggestions.csv. Check the rows, then COPY the
ones you accept into the workbook's proxy_DUID column (you can also type any DUID there by hand).
step3_build_plexos.py then gives the project that DUID's factors in every constraint it builds.

REVIEWER WARNING: this script does NOT know whether a PLEXOS object is scheduled. Before accepting a row, check the
object itself. A NON-SCHEDULED object must NOT get a proxy_DUID and must NOT pick up NEMDE constraints: leave its
proxy_DUID blank. (The proxy DUIDs suggested here are always scheduled or semi-scheduled; that is a different check.)
The line/corridor is not known either: the nearest DUID can be on a different line from a farther one, so check
the second_duid column and the network before accepting.

A project's location is its latitude/longitude in the workbook, or a row confirmed (confirmed = y) in
new_projects_located.csv (written by step4a). Projects that already have a proxy_DUID in the workbook are skipped.
"""
import math
import shutil
from pathlib import Path

import pandas as pd

from lib import mms_queries as mq
import step4a_locate_projects as s4a

HERE = Path(__file__).resolve().parent

# =============================================================================
# SETTINGS
# =============================================================================
MAX_DISTANCE_KM = 25                  # no proxy further away than this
OPENELECTRICITY_FILE = HERE / "resources" / "openelectricity_facilities_flat.csv"   # Blake copies this in
LOCATED_FILE = s4a.OUTPUT_FILE        # new_projects_located.csv
SHORTLIST_FILE = HERE / "constraint_shortlist.csv"
OUTPUT_FILE = HERE / "proxy_suggestions.csv"
HISTORY_DIR = HERE / "proxy_history"


def distance_km(lat1, lon1, lat2, lon2):
    """Great-circle (haversine) distance in km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def projects_with_location():
    """New projects (workbook candidates) with no proxy yet and a usable location, as a DataFrame."""
    cands = s4a.find_candidates()
    wb = pd.read_excel(s4a.MAPPING_FILE)
    for col in ("latitude", "longitude", "proxy_DUID"):
        if col not in wb.columns:
            wb[col] = pd.NA
    wb = wb.set_index("PLEXOS_Object")
    rows, n_has_proxy = [], 0
    confirmed = {}
    if LOCATED_FILE.exists():
        loc = pd.read_csv(LOCATED_FILE, dtype=str).fillna("")
        loc = loc[(loc["confirmed"] == "y") & (loc["latitude"] != "") & (loc["longitude"] != "")]
        confirmed = {r.plexos_object: (float(r.latitude), float(r.longitude)) for r in loc.itertuples()}
    for c in cands.itertuples():
        w = wb.loc[c.PLEXOS_Object]
        w = w.iloc[0] if isinstance(w, pd.DataFrame) else w        # an object listed twice: use its first row
        if pd.notna(w["proxy_DUID"]):
            n_has_proxy += 1
            continue
        if pd.notna(w["latitude"]) and pd.notna(w["longitude"]):
            rows.append((c.PLEXOS_Object, c.Category, float(w["latitude"]), float(w["longitude"])))
        elif c.PLEXOS_Object in confirmed:
            rows.append((c.PLEXOS_Object, c.Category, *confirmed[c.PLEXOS_Object]))
    print(f"{len(cands)} candidates: {n_has_proxy} already have a proxy_DUID, {len(rows)} have a location to work from")
    return pd.DataFrame(rows, columns=["plexos_object", "category", "latitude", "longitude"])


def constraint_sets():
    """DUID -> set of ticked constraints it appears in (CP terms, ENERGY only)."""
    shortlist = pd.read_csv(SHORTLIST_FILE)
    ids = shortlist[shortlist["include"].astype(str).str.strip().str.lower() == "y"]["GENCONID"].tolist()
    terms = mq.get_lhs_terms(ids)
    terms = terms[(terms["TERM_TYPE"] == "CP") & (terms["BIDTYPE"].isna() | (terms["BIDTYPE"].astype(str).str.upper() == "ENERGY"))]
    cp_map = mq.get_cp_to_duid()
    merged = terms.merge(cp_map[["CONNECTIONPOINTID", "DUID"]], left_on="TERM_ID", right_on="CONNECTIONPOINTID")
    sets = merged.groupby("DUID")["GENCONID"].apply(set).to_dict()
    print(f"{len(ids)} ticked constraints, {len(sets)} DUIDs appear in them")
    return sets


def main():
    if not OPENELECTRICITY_FILE.exists():
        print(f"Missing {OPENELECTRICITY_FILE}. Copy openelectricity_facilities_flat.csv into the resources folder and rerun.")
        return
    projects = projects_with_location()
    if projects.empty:
        print("No projects to work on. Add latitude/longitude to the workbook, or confirm rows in new_projects_located.csv.")
        return

    oe = pd.read_csv(OPENELECTRICITY_FILE, encoding="utf-8-sig")
    oe = oe[oe["network_id"] == "NEM"]
    no_location = oe[oe["latitude"].isna() | oe["longitude"].isna()]
    oe = oe.dropna(subset=["latitude", "longitude"])
    # Non-scheduled DUIDs are never in a constraint, so they cannot donate factors. Only DUIDs MMS lists as
    # SCHEDULED or SEMI-SCHEDULED are candidates (a DUID MMS does not know cannot be in a constraint either).
    sched = mq.get_duid_schedule_types()
    keep = oe["unit_code"].map(sched).isin(["SCHEDULED", "SEMI-SCHEDULED"])
    print(f"{int((~keep).sum())} DUIDs dropped from the donor pool (non-scheduled, or not in MMS)")
    oe = oe[keep]
    in_constraints = constraint_sets()
    print(f"{len(oe)} NEM DUIDs with a location ({len(no_location)} without one cannot be proxies)")

    rows = []
    for p in projects.itertuples():
        # The nearest DUID of ANY technology, whether or not it is in a constraint: a project next to an
        # unconstrained unit is probably unconstrained too.
        d = oe.apply(lambda r: distance_km(p.latitude, p.longitude, r["latitude"], r["longitude"]), axis=1)
        # Compare stations, not single DUIDs: a battery's generator and load DUIDs sit at the same spot and
        # must not count as two different neighbours.
        order = d.sort_values().index
        first_facility = oe.at[order[0], "facility_code"]
        d1 = d[order[0]]
        station = oe[oe["facility_code"] == first_facility]
        # the station's DUID that is in the most ticked constraints (a generator before a load on a tie)
        proxy = max(station["unit_code"], key=lambda u: (len(in_constraints.get(u, set())),
                                                         station.set_index("unit_code").at[u, "dispatch_type"] != "LOAD"))
        station_constraints = set().union(*[in_constraints.get(u, set()) for u in station["unit_code"]])
        other = [i for i in order if oe.at[i, "facility_code"] != first_facility]
        second_station = oe[oe["facility_code"] == oe.at[other[0], "facility_code"]] if other else oe.iloc[0:0]
        d2 = d[other[0]] if other else float("inf")
        second_constraints = set().union(*[in_constraints.get(u, set()) for u in second_station["unit_code"]])
        row = {"plexos_object": p.plexos_object, "category": p.category, "proxy_duid": "", "distance_km": round(d1, 1),
               "n_constraints": "", "second_duid": second_station["unit_code"].iloc[0] if len(second_station) else "",
               "second_distance_km": round(d2, 1), "donors_disagree": "", "reason": ""}
        if d1 > MAX_DISTANCE_KM:
            row["reason"] = "no DUID within cut-off"
        else:
            row["proxy_duid"] = proxy
            row["n_constraints"] = len(in_constraints.get(proxy, set()))
            if not station_constraints:
                row["reason"] = "nearest station is in no ticked constraint"
            if d2 <= MAX_DISTANCE_KM and second_constraints != station_constraints:
                row["donors_disagree"] = "y"
        rows.append(row)
    out = pd.DataFrame(rows)

    if OUTPUT_FILE.exists():
        HISTORY_DIR.mkdir(exist_ok=True)
        stamp = pd.Timestamp.now().strftime("%Y-%m-%d_%H%M")
        shutil.copyfile(OUTPUT_FILE, HISTORY_DIR / f"proxy_suggestions_{stamp}.csv")
    out.to_csv(OUTPUT_FILE, index=False)

    useful = out[(out["proxy_duid"] != "") & (out["n_constraints"] != 0)]
    print(f"\nWrote {OUTPUT_FILE.name}: {len(out)} projects")
    print(f"  with a proxy in at least one ticked constraint: {len(useful)}")
    print(f"  nearest station in no ticked constraint:        {int((out['reason'] == 'nearest station is in no ticked constraint').sum())}")
    print(f"  no DUID within {MAX_DISTANCE_KM} km:                       {int((out['reason'] == 'no DUID within cut-off').sum())}")
    print(f"  flagged donors_disagree (check these):          {int((out['donors_disagree'] == 'y').sum())}")
    print("\n*** REVIEWER WARNING: check each PLEXOS object is SCHEDULED or SEMI-SCHEDULED. A non-scheduled object must have")
    print("*** NO proxy_DUID and must NOT pick up NEMDE constraints. Also check the line: the nearest DUID may be on a different line.")
    print("Next: copy the proxies you accept into the workbook's proxy_DUID column, then run step3_build_plexos.py")


if __name__ == "__main__":
    main()
