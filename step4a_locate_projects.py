"""Step 4a: suggest a location for every new project in the mapping workbook.

Run:  python step4a_locate_projects.py

A "new project" is a row of DUID PLEXOS mapping with BESS.xlsx that has a PLEXOS_Object but no DUID
(minus the categories in NO_PROXY_PATTERNS). This script only READS the workbook; it never edits it.

  - A row that already has latitude and longitude in the workbook is done (source "workbook").
  - Any other row is name-matched to Renewmap projects in the same state, and the best 3 matches are listed.
Output: new_projects_located.csv. Open it in Excel, check each row, type y in `confirmed` if the match is the same
project on the same site (or n to ignore it; if it is wrong, type the right Renewmap name in `renewmap_name`, or fix latitude/longitude), then COPY the confirmed latitude and longitude into the workbook. Rerunning keeps your edits.
"""
import difflib
import re
import shutil
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent

# =============================================================================
# SETTINGS
# =============================================================================
MAPPING_FILE = HERE / "DUID PLEXOS mapping with BESS.xlsx"
RENEWMAP_FILE = HERE / "resources" / "renewmap_projects.csv"       # Blake copies this in
OUTPUT_FILE = HERE / "new_projects_located.csv"
HISTORY_DIR = HERE / "new_projects_history"
# Rows whose Category or PLEXOS_Object matches any of these (regex, case-insensitive) are not new projects.
NO_PROXY_PATTERNS = [
    r"^Unused ", r"Dummy", r"^New Entrants", r"^Reliability", r"Rooftop", r"V2G", r"^DS ",   # not real projects
    r"^REZ ", r"^CIS ",                                                                       # generic REZ / CIS placeholders
    r"Battery - \d+h", r"Pumped Hydro - \d+h", r"^BOTN",                                     # generic unlocated or hypothetical builds
    r"^SNO2PH",                                                                               # Snowy 2.0, ignored for now
    r"^Black Coal", r"^Liquid Fuel", r"^Natural Gas",                                         # old plant with no DUID (decommissioned)
]
# The Renewmap technologies that fit each PLEXOS category word, so "Lakeland Solar" is never matched to a wind farm.
TECHNOLOGY_FOR_CATEGORY = {"Solar": ["Solar PV"], "Wind": ["Onshore Wind", "Offshore Wind"], "BESS": ["Battery"],
                           "Battery": ["Battery"], "PHES": ["Pumped Hydro", "Hydro"], "Hydro": ["Pumped Hydro", "Hydro"]}
STATE_GROUPS = {"NSW": ["NSW", "ACT"]}               # ACT projects are in the NSW region
STATES = ["NSW", "QLD", "VIC", "SA", "TAS"]          # NEM states; the last word of a Category is the state
GENERIC_WORDS = {"solar", "farm", "wind", "bess", "battery", "energy", "storage", "hub", "project", "park", "stage",
                 "sf", "wf", "power", "station", "pumped", "hydro", "new", "and"}   # dropped before names are compared
AUTO_CONFIRM_SCORE = 0.9      # a match this good is pre-ticked confirmed = y
N_MATCHES = 3                 # how many Renewmap matches to list per project


# =============================================================================
# INPUTS
# =============================================================================
def find_candidates():
    """Workbook rows with a PLEXOS object, no DUID, and not in an excluded category."""
    df = pd.read_excel(MAPPING_FILE)
    for col in ("latitude", "longitude"):
        if col not in df.columns:
            df[col] = pd.NA
    df = df[df["PLEXOS_Object"].notna() & df["DUID"].isna()].copy()
    excluded = pd.Series(False, index=df.index)
    for pattern in NO_PROXY_PATTERNS:
        excluded |= df["Category"].fillna("").str.contains(pattern, case=False, regex=True)
        excluded |= df["PLEXOS_Object"].astype(str).str.contains(pattern, case=False, regex=True)
    print(f"Workbook rows with a PLEXOS object and no DUID: {len(df)}; excluded by NO_PROXY_PATTERNS: {int(excluded.sum())}")
    print(df[excluded]["Category"].value_counts().to_string())
    return df[~excluded].reset_index(drop=True)


def load_renewmap():
    """Renewmap projects with a clean name and latitude/longitude. `point` is "[longitude, latitude]"."""
    rm = pd.read_csv(RENEWMAP_FILE, encoding="utf-8-sig")
    coords = rm["point"].astype(str).str.extract(r"\[\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\]")
    rm["longitude"] = pd.to_numeric(coords[0])      # longitude comes first in Renewmap
    rm["latitude"] = pd.to_numeric(coords[1])
    rm = rm.dropna(subset=["longitude", "latitude"])
    rm["clean"] = rm["project_name"].map(clean_name)
    rm["gen_class"] = rm["gen_class_prj"].fillna("")       # Scheduled / Semi-Scheduled / Non-Scheduled (often blank)
    return rm


# =============================================================================
# MATCHING
# =============================================================================
def clean_name(name):
    """Lower case, no punctuation, no generic words or digits, so 'Foo Solar Farm Stage 2' -> 'foo'."""
    words = re.sub(r"[^a-z ]", " ", str(name).lower().replace("-", " ")).split()
    return " ".join(w for w in words if w not in GENERIC_WORDS)


def state_of(category):
    last = str(category).split()[-1] if str(category).split() else ""
    return last if last in STATES else None


def best_matches(clean, pool):
    """The N_MATCHES most similar Renewmap names in the pool, as (name, score, lat, lon)."""
    if not clean:
        return []
    scores = pool["clean"].map(lambda c: difflib.SequenceMatcher(None, clean, c).ratio())
    top = scores.sort_values(ascending=False).head(N_MATCHES)
    return [(pool.at[i, "project_name"], round(s, 2), pool.at[i, "latitude"], pool.at[i, "longitude"]) for i, s in top.items()]


def technologies_for(category):
    """Renewmap technologies that fit this PLEXOS category, or None if the category does not say."""
    for word in str(category).split():
        if word in TECHNOLOGY_FOR_CATEGORY:
            return TECHNOLOGY_FOR_CATEGORY[word]
    return None


def is_non_scheduled(gen_class):
    """True if Renewmap says the project is non-scheduled only (a mixed 'Non-Scheduled, Scheduled' is kept)."""
    g = str(gen_class).lower()
    return "non-scheduled" in g and g.replace("non-scheduled", "").find("scheduled") == -1


def old_score(was):
    try:
        return float(was["match_1_score"])
    except ValueError:
        return 0.0


def blake_said_yes(was):
    """True if the old row was a y that Blake gave himself (not an automatic good match, and not the workbook's own)."""
    return was["confirmed"] == "y" and was["location_source"] not in ("workbook", "renewmap_name") \
        and (was["location_source"] == "manual" or old_score(was) < AUTO_CONFIRM_SCORE)


def locate(candidates, renewmap, old):
    """One row per candidate. `old` holds the previous file's rows (keyed on plexos_object) so Blake's edits survive."""
    rows, kept = [], 0
    by_name = renewmap.drop_duplicates("project_name").set_index(renewmap["project_name"].drop_duplicates().str.lower())
    for c in candidates.itertuples():
        was = old.loc[c.PLEXOS_Object] if c.PLEXOS_Object in old.index else None
        row = {"plexos_object": c.PLEXOS_Object, "category": c.Category,
               "renewmap_name": was["renewmap_name"] if was is not None else ""}
        state = state_of(c.Category)
        pool = renewmap[renewmap["state"].isin(STATE_GROUPS.get(state, [state]))] if state else renewmap
        techs = technologies_for(c.Category)
        if techs:
            pool = pool[pool["technology"].isin(techs)]
        matches = best_matches(clean_name(c.PLEXOS_Object), pool)
        for k in range(N_MATCHES):
            m = matches[k] if k < len(matches) else ("", "", None, None)
            row[f"match_{k+1}_name"], row[f"match_{k+1}_score"] = m[0], m[1]
        gen_class = ""
        if pd.notna(c.latitude) and pd.notna(c.longitude):
            row.update(latitude=c.latitude, longitude=c.longitude, location_source="workbook", confirmed="y")
        elif row["renewmap_name"].strip().lower() in by_name.index:
            # Blake named the right Renewmap project: use its location, whatever the name match said
            m = by_name.loc[row["renewmap_name"].strip().lower()]
            row.update(latitude=m["latitude"], longitude=m["longitude"], location_source="renewmap_name", confirmed="y")
            gen_class = m["gen_class"]
        elif matches:
            first = pool.loc[pool["project_name"] == matches[0][0]].iloc[0]
            gen_class = first["gen_class"]
            row.update(latitude=matches[0][2], longitude=matches[0][3], location_source="renewmap",
                       confirmed="y" if matches[0][1] >= AUTO_CONFIRM_SCORE else "")
        else:
            row.update(latitude="", longitude="", location_source="none", confirmed="")
        row["gen_class"] = gen_class
        row["comment"] = ""
        decided_by_blake = False
        if was is not None:
            row["comment"] = was["comment"]
            # keep what Blake decided: n (ignore), or a y he gave by hand
            if row["location_source"] not in ("workbook", "renewmap_name") and (was["confirmed"] == "n" or blake_said_yes(was)):
                for col in ("latitude", "longitude", "confirmed", "location_source"):
                    row[col] = was[col]
                kept += 1
                decided_by_blake = True
        # non-scheduled resources never appear in constraints, so they are ignored (n) unless Blake decided otherwise
        if is_non_scheduled(gen_class) and not decided_by_blake and row["location_source"] != "workbook":
            row["confirmed"] = "n"
            row["comment"] = (row["comment"] + " | " if row["comment"] else "") + "auto: non-scheduled per Renewmap"
        rows.append(row)
    return pd.DataFrame(rows), kept


def load_previous():
    """The previous output (empty table if none). A dated copy is saved first, so nothing is lost."""
    columns = ["plexos_object", "renewmap_name", "match_1_score", "location_source", "confirmed", "latitude", "longitude", "comment"]
    if not OUTPUT_FILE.exists():
        return pd.DataFrame(columns=columns).set_index("plexos_object")
    HISTORY_DIR.mkdir(exist_ok=True)
    stamp = pd.Timestamp.now().strftime("%Y-%m-%d_%H%M")
    shutil.copyfile(OUTPUT_FILE, HISTORY_DIR / f"new_projects_located_{stamp}.csv")
    old = pd.read_csv(OUTPUT_FILE, dtype=str).fillna("")
    for col in columns:
        if col not in old.columns:
            old[col] = ""
    return old.drop_duplicates("plexos_object").set_index("plexos_object")


# =============================================================================
# MAIN
# =============================================================================
def main():
    if not RENEWMAP_FILE.exists():
        print(f"Missing {RENEWMAP_FILE}. Copy renewmap_projects.csv into the resources folder and rerun.")
        return
    candidates = find_candidates()
    renewmap = load_renewmap()
    print(f"{len(candidates)} new-project candidates, {len(renewmap)} Renewmap projects")

    located, kept = locate(candidates, renewmap, load_previous())
    print(f"Kept your earlier edits on {kept} projects")
    located.to_csv(OUTPUT_FILE, index=False)

    print(f"\nWrote {OUTPUT_FILE.name}: {len(located)} projects")
    print(located["location_source"].value_counts().to_string())
    print(f"confirmed = y: {int((located['confirmed'] == 'y').sum())}; ignored (n): {int((located['confirmed'] == 'n').sum())}; still to review: {int((located['confirmed'] == '').sum())}")
    print("Next: check the rows, set confirmed = y, copy latitude/longitude into the workbook, then run step4b_suggest_proxy_duids.py")


if __name__ == "__main__":
    main()
