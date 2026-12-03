"""AEMO Network Outage Schedule (NOS): read the planned outages and the constraint sets they switch on.

The tidy rules here are shared with Kino's PLAN_outage_schedule.md (it reads the same NOS tables). If you change a
rule, change it in both repos:
  - statuses kept: KEEP_STATUSES (SUBMIT, RESUBMIT, MTLTP, STLTP, PDLTP, PTP, PTR). UTP, WD REQ, WDRAWN, COMPLETE
    and INFO are dropped;
  - only the latest record of each resubmission chain (a record that names a RESUBMITOUTAGEID has been replaced);
  - each set is timed by its own STARTINTERVAL / ENDINTERVAL, falling back to the outage's planned times;
  - dates in year PLACEHOLDER_YEAR or later are placeholders: listed as unconfirmed, not used;
  - no exclusion by length (long outages are flagged with long_outage, not dropped);
  - PTP means the outage is under way, not a placeholder.

Used by step5a_outage_sets.py. Times are NEM time (AEST, UTC+10, no daylight saving), as in MMS.
"""
import numpy as np
import pandas as pd

from lib import mms_queries as q

# =============================================================================
# SETTINGS
# =============================================================================
KEEP_STATUSES = ["SUBMIT", "RESUBMIT", "MTLTP", "STLTP", "PDLTP", "PTP", "PTR"]   # plan decision 6
PLACEHOLDER_YEAR = 2099               # dates from this year on are placeholders ("date not confirmed")
LONG_OUTAGE_DAYS = 30                 # flagged as long_outage (kept, not dropped)
MAX_CHAIN_STEPS = 50                  # how far back resubmission chains are followed for the first-submitted date
DETAIL_DATES = ["STARTTIME", "ENDTIME", "SUBMITTEDDATE", "LASTCHANGED", "ACTUAL_STARTTIME", "ACTUAL_ENDTIME"]


def in_list(xs):
    return ",".join("'" + str(x).replace("'", "''") + "'" for x in xs)


def nem_now():
    """The current time in NEM time (AEST), without a time zone, to compare with MMS times."""
    return pd.Timestamp.now(tz="Australia/Brisbane").tz_localize(None)


# =============================================================================
# READ
# =============================================================================
def read_outages(start, end):
    """Raw NOS rows for outages that could touch [start, end): one row per outage x equipment, and outage x set rows.

    An outage is read if its planned times overlap the window, if one of its sets' windows does, or if a date is a
    placeholder (so it can be listed as unconfirmed). Every status is read; tidy() filters.
    """
    s, e = f"{start:%Y-%m-%d %H:%M:%S}", f"{end:%Y-%m-%d %H:%M:%S}"
    ph = f"{PLACEHOLDER_YEAR}-01-01"
    det = q.run_query(f"""
        SELECT OUTAGEID, SUBSTATIONID, EQUIPMENTTYPE, EQUIPMENTID, STARTTIME, ENDTIME, SUBMITTEDDATE, OUTAGESTATUSCODE,
               RESUBMITOUTAGEID, REASON, LASTCHANGED, ACTUAL_STARTTIME, ACTUAL_ENDTIME
        FROM mms.network_outagedetail
        WHERE (STARTTIME < '{e}' AND ENDTIME > '{s}') OR STARTTIME >= '{ph}' OR ENDTIME >= '{ph}'
           OR OUTAGEID IN (SELECT OUTAGEID FROM mms.network_outageconstraintset
                           WHERE STARTINTERVAL < '{e}' AND ENDINTERVAL > '{s}')""")
    if "OUTAGEID" not in det.columns:
        raise RuntimeError(f"NOS detail query returned {list(det.columns)}")
    for c in DETAIL_DATES:
        det[c] = pd.to_datetime(det[c], errors="coerce")
    ids = sorted(det["OUTAGEID"].unique())
    sets = pd.concat([q.run_query(f"SELECT OUTAGEID, GENCONSETID, STARTINTERVAL, ENDINTERVAL "
                                  f"FROM mms.network_outageconstraintset WHERE OUTAGEID IN ({in_list(ids[i:i + 500])})")
                      for i in range(0, len(ids), 500)], ignore_index=True)
    for c in ["STARTINTERVAL", "ENDINTERVAL"]:
        sets[c] = pd.to_datetime(sets[c], errors="coerce")
    return det, sets


def first_submitted(outage_ids):
    """{OUTAGEID: earliest SUBMITTEDDATE in its resubmission chain}, following RESUBMITOUTAGEID back (an older record
    names the record that replaced it). Two records resubmitted into one both count; the earliest date wins."""
    target = {int(o): int(o) for o in outage_ids}       # every record seen -> the outage (in outage_ids) it leads to
    frontier = set(target)
    for _ in range(MAX_CHAIN_STEPS):
        if not frontier:
            break
        ids = sorted(frontier)
        prev = pd.concat([q.run_query(f"SELECT DISTINCT OUTAGEID, RESUBMITOUTAGEID FROM mms.network_outagedetail "
                                      f"WHERE RESUBMITOUTAGEID IN ({','.join(map(str, ids[i:i + 500]))})")
                          for i in range(0, len(ids), 500)], ignore_index=True)
        frontier = set()
        for o, r in zip(prev.get("OUTAGEID", []), prev.get("RESUBMITOUTAGEID", [])):
            if pd.isna(r) or int(o) in target:
                continue
            target[int(o)] = target[int(r)]
            frontier.add(int(o))
    all_ids = sorted(target)
    sub = pd.concat([q.run_query(f"SELECT OUTAGEID, MIN(SUBMITTEDDATE) AS S FROM mms.network_outagedetail "
                                 f"WHERE OUTAGEID IN ({','.join(map(str, all_ids[i:i + 500]))}) GROUP BY OUTAGEID")
                     for i in range(0, len(all_ids), 500)], ignore_index=True)
    sub["S"] = pd.to_datetime(sub["S"], errors="coerce")
    sub["TARGET"] = sub["OUTAGEID"].astype(int).map(target)
    return sub.groupby("TARGET")["S"].min().to_dict()


# =============================================================================
# TIDY
# =============================================================================
def one_row_per_outage(det):
    """One row per OUTAGEID (as outage_checks.one_row_per_outage), plus the equipment listed.

    Equipment rows win over rows with no equipment (those often carry a stale SUBMIT status), then the most recently
    changed row. RESUBMITOUTAGEID is taken from any row that has it. Planned times span all equipment rows.
    """
    d = det.assign(_eq=det["EQUIPMENTID"].notna()).sort_values(["OUTAGEID", "_eq", "LASTCHANGED"], ascending=[True, False, False])
    resub = d.dropna(subset=["RESUBMITOUTAGEID"]).groupby("OUTAGEID")["RESUBMITOUTAGEID"].first()
    eq = (d.dropna(subset=["EQUIPMENTID"]).assign(e=lambda x: (x["SUBSTATIONID"].fillna("").astype(str) + " " + x["EQUIPMENTTYPE"].fillna("").astype(str)
                                                  + " " + x["EQUIPMENTID"].fillna("").astype(str)).str.strip())
          .groupby("OUTAGEID")["e"].agg(lambda s: "; ".join(sorted(set(s)))))
    subs = d.groupby("OUTAGEID")["SUBSTATIONID"].agg(lambda s: "; ".join(sorted(set(s.dropna().astype(str)))))
    span = d.groupby("OUTAGEID").agg(PLANNED_START=("STARTTIME", "min"), PLANNED_END=("ENDTIME", "max"))
    out = d.drop_duplicates("OUTAGEID").drop(columns=["_eq", "RESUBMITOUTAGEID"]).set_index("OUTAGEID")
    out["RESUBMITOUTAGEID"] = resub
    out["EQUIPMENT"] = eq
    out["SUBSTATIONS"] = subs
    out = out.join(span)
    return out.reset_index()


def tidy(det, sets, start, end):
    """Apply the shared rules. Returns (windows, unconfirmed).

    windows: one row per outage x set in force (latest record of each chain, KEEP_STATUSES) whose set window overlaps
    [start, end): OUTAGEID, GENCONSETID, STATUS, SET_START, SET_END, set_times_from ("set" or "outage"),
    PLANNED_START, PLANNED_END, SUBSTATIONS, EQUIPMENT, REASON, SUBMITTEDDATE, LASTCHANGED, long_outage.
    unconfirmed: rows of the same outages (kept statuses, latest record) whose times can't be used: a placeholder
    date (year >= PLACEHOLDER_YEAR), a missing time or an end not after the start. Listed for review (problem
    column), not used in the build.
    """
    o = one_row_per_outage(det)
    replaced = o["RESUBMITOUTAGEID"].notna() & (o["RESUBMITOUTAGEID"] != o["OUTAGEID"])
    o = o[~replaced & o["OUTAGESTATUSCODE"].isin(KEEP_STATUSES)]
    w = o.merge(sets, on="OUTAGEID")
    has_set_times = w["STARTINTERVAL"].notna() & w["ENDINTERVAL"].notna()
    w["SET_START"] = w["STARTINTERVAL"].where(has_set_times, w["PLANNED_START"])
    w["SET_END"] = w["ENDINTERVAL"].where(has_set_times, w["PLANNED_END"])
    w["set_times_from"] = has_set_times.map({True: "set", False: "outage"})
    w = w.rename(columns={"OUTAGESTATUSCODE": "STATUS"})
    # judged on the times actually used (the set's own, or the outage's when the set has none)
    placeholder = (w["SET_START"].dt.year >= PLACEHOLDER_YEAR) | (w["SET_END"].dt.year >= PLACEHOLDER_YEAR)
    invalid = ~placeholder & (w["SET_START"].isna() | w["SET_END"].isna() | (w["SET_END"] <= w["SET_START"]))
    cols = ["OUTAGEID", "GENCONSETID", "STATUS", "SET_START", "SET_END", "set_times_from", "PLANNED_START", "PLANNED_END",
            "SUBSTATIONS", "EQUIPMENT", "REASON", "SUBMITTEDDATE", "LASTCHANGED"]
    bad = placeholder | invalid
    unconfirmed = w[bad][cols].reset_index(drop=True)
    unconfirmed.insert(0, "problem", np.where(placeholder[bad], "placeholder date", "missing time or end not after start"))
    w = w[~bad]
    w = w[(w["SET_START"] < end) & (w["SET_END"] > start)][cols].copy()
    w["long_outage"] = (w["SET_END"] - w["SET_START"]) > pd.Timedelta(days=LONG_OUTAGE_DAYS)
    return w.sort_values(["SET_START", "OUTAGEID", "GENCONSETID"]).reset_index(drop=True), unconfirmed
