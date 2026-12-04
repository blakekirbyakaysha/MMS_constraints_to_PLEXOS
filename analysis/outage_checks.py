"""Planned-outage constraints, Phase 0 checks 1 and 3 (see docs/outage_constraints.md). Analysis only.

  1. Backtest the horizon: for monthly dates T, how much outage-constraint binding in T+1..T+3 would the NOS as
     submitted by T have caught, and how much of it was later withdrawn.
  2. System-normal overlap: in outage_check_overlap.py (its own method and outputs).
  3. Long PTP rows: is the set really on for the whole outage window?
  (Check 4, PLEXOS mechanics, was settled without a model test: see docs/outage_constraints.md.)

Usage (from the repo root): python analysis/outage_checks.py [1] [3]   (no argument runs both). Outputs go to outputs\\analysis\\outage_checks\\.
Outage downloads are cached in cache\\outages\\ (delete to refresh).
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))   # repo root, so lib\ and the step scripts import
from lib import mms_queries as q
from step1_find_constraints import EXCLUDE_ID_PATTERNS, SYSTEM_NORMAL_ID_PATTERNS, first_match

# =============================================================================
# SETTINGS
# =============================================================================
HERE = Path(__file__).resolve().parents[1]    # repo root (this script is in analysis)
OUT_DIR = HERE / "outputs" / "analysis" / "outage_checks"
CACHE = HERE / "cache" / "outages"
HISTORY_START = "2025-01-01"          # outages starting from here are read (chains can start earlier)
BACKTEST_START = "2025-06-01"         # first T; binding data is read from here
HORIZON_MONTHS = 3
MV_CAP = 1000                         # cap on |marginal value| per interval, as in the sizing work
PLACEHOLDER_YEAR = 2099
WITHDRAWN = ["WDRAWN", "WD REQ", "UTP"]
SHORTLIST = HERE / "constraint_shortlist.csv"


# =============================================================================
# DATA
# =============================================================================
def cached(name, sql, dates=()):
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / f"{name}.csv"
    if f.exists():
        df = pd.read_csv(f)
    else:
        df = q.run_query(sql)
        df.to_csv(f, index=False)
    for c in dates:
        df[c] = pd.to_datetime(df[c], errors="coerce")
    return df


def load_outages():
    """Outage detail (one row per outage x equipment) and outage x set rows."""
    det = cached("detail_v2", f"""
        SELECT OUTAGEID, SUBSTATIONID, EQUIPMENTID, STARTTIME, ENDTIME, SUBMITTEDDATE, OUTAGESTATUSCODE,
               RESUBMITOUTAGEID, ACTUAL_STARTTIME, ACTUAL_ENDTIME, LASTCHANGED
        FROM mms.network_outagedetail WHERE STARTTIME >= '{HISTORY_START}'""",
        ["STARTTIME", "ENDTIME", "SUBMITTEDDATE", "ACTUAL_STARTTIME", "ACTUAL_ENDTIME", "LASTCHANGED"])
    sets = cached("sets", """
        SELECT OUTAGEID, GENCONSETID, STARTINTERVAL, ENDINTERVAL FROM mms.network_outageconstraintset""",
        ["STARTINTERVAL", "ENDINTERVAL"])
    return det, sets


def one_row_per_outage(det):
    """Collapse the one-row-per-equipment detail table to one row per OUTAGEID.

    Equipment rows win over rows with no equipment (those often carry a stale SUBMIT status), then the most recently
    changed row. RESUBMITOUTAGEID is taken from any row that has it.
    """
    d = det.assign(_eq=det["EQUIPMENTID"].notna()).sort_values(["OUTAGEID", "_eq", "LASTCHANGED"], ascending=[True, False, False])
    resub = d.dropna(subset=["RESUBMITOUTAGEID"]).groupby("OUTAGEID")["RESUBMITOUTAGEID"].first()
    out = d.drop_duplicates("OUTAGEID").drop(columns=["_eq", "RESUBMITOUTAGEID"]).set_index("OUTAGEID")
    out["RESUBMITOUTAGEID"] = resub
    return out.reset_index()


def build_chains(det):
    """Add CHAIN (OUTAGEID of the chain's final record), FINAL_STATUS and FINAL_LASTCHANGED (of that final record)."""
    det = one_row_per_outage(det).set_index("OUTAGEID")
    nxt = det["RESUBMITOUTAGEID"].dropna().astype(int)
    nxt = nxt[nxt.index != nxt.values]
    final = {}
    for oid in det.index:
        cur, seen = oid, {oid}
        while cur in nxt.index and nxt[cur] in det.index and nxt[cur] not in seen:
            cur = nxt[cur]
            seen.add(cur)
        final[oid] = cur
    det["CHAIN"] = pd.Series(final)
    det["FINAL_STATUS"] = det["CHAIN"].map(det["OUTAGESTATUSCODE"])
    det["FINAL_LASTCHANGED"] = det["CHAIN"].map(det["LASTCHANGED"])
    return det.reset_index()


def record_windows(det, sets):
    """One row per record x set (every record of every chain, not only the final one), with the set's own window.

    Completed records fall back to actual times, other records to planned times. Placeholder dates are dropped.
    """
    w = det.merge(sets, on="OUTAGEID")
    is_done = w["OUTAGESTATUSCODE"] == "COMPLETE"
    w["START"] = w["STARTINTERVAL"].fillna(w["ACTUAL_STARTTIME"].where(is_done)).fillna(w["STARTTIME"])
    w["END"] = w["ENDINTERVAL"].fillna(w["ACTUAL_ENDTIME"].where(is_done)).fillna(w["ENDTIME"])
    bad = (w["START"].dt.year >= PLACEHOLDER_YEAR) | (w["END"].dt.year >= PLACEHOLDER_YEAR)
    w = w[~bad & w["START"].notna() & w["END"].notna() & (w["END"] > w["START"])]
    return w.reset_index(drop=True)


def membership_at_start(w):
    """Expand windows to (W, GENCONID) using each set's version in force at the window START (not today's version).

    W is the window's row number in w. Drops step1's excluded and system-normal-named constraints.
    """
    ids = sorted(w["GENCONSETID"].unique())
    f = CACHE / "outage_genconset.csv"
    if f.exists():
        gs = pd.read_csv(f)
    else:
        parts = []
        for i in range(0, len(ids), 100):
            in_list = ",".join("'" + g.replace("'", "''") + "'" for g in ids[i:i + 100])
            parts.append(q.run_query(f"SELECT GENCONSETID, GENCONID, EFFECTIVEDATE, VERSIONNO FROM mms.genconset "
                                     f"WHERE GENCONSETID IN ({in_list})"))
        gs = pd.concat(parts, ignore_index=True)
        gs.to_csv(f, index=False)
    gs["EFFECTIVEDATE"] = pd.to_datetime(gs["EFFECTIVEDATE"])
    missing = set(ids) - set(gs["GENCONSETID"])
    if missing:
        print(f"  {len(missing)} outage sets have no GENCONSET rows (delete {f.name} to refresh)")
    # the highest VERSIONNO on each EFFECTIVEDATE is the version for that date
    gs = gs[gs["VERSIONNO"] == gs.groupby(["GENCONSETID", "EFFECTIVEDATE"])["VERSIONNO"].transform("max")]
    versions = gs[["GENCONSETID", "EFFECTIVEDATE"]].drop_duplicates().sort_values(["GENCONSETID", "EFFECTIVEDATE"])
    vers_by_set = {sid: d["EFFECTIVEDATE"].values for sid, d in versions.groupby("GENCONSETID")}
    bad = gs["GENCONID"].apply(lambda s: first_match(s, EXCLUDE_ID_PATTERNS + SYSTEM_NORMAL_ID_PATTERNS) != "")
    gs = gs[~bad]
    ww = w[["GENCONSETID", "START"]].reset_index().rename(columns={"index": "W"})
    pieces = []
    for sid, d in ww.groupby("GENCONSETID"):
        v = vers_by_set.get(sid)
        if v is None:
            continue
        k = np.searchsorted(v, d["START"].values, side="right") - 1
        k = np.where(k < 0, 0, k)                       # window before the first version: use the first version
        pieces.append(pd.DataFrame({"W": d["W"].values, "GENCONSETID": sid, "EFFECTIVEDATE": v[k]}))
    wv = pd.concat(pieces, ignore_index=True)
    return wv.merge(gs[["GENCONSETID", "EFFECTIVEDATE", "GENCONID"]], on=["GENCONSETID", "EFFECTIVEDATE"])[["W", "GENCONID"]].drop_duplicates()


def union_length(spans):
    """Total length in hours of the union of (start, end) datetime64 pairs."""
    total, cur_s, cur_e = 0.0, None, None
    for s, e in sorted(spans):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += (cur_e - cur_s) / np.timedelta64(1, "h")
            cur_s, cur_e = s, e
        elif e > cur_e:
            cur_e = e
    if cur_e is not None:
        total += (cur_e - cur_s) / np.timedelta64(1, "h")
    return total


# =============================================================================
# CHECK 1: backtest the horizon
# =============================================================================
def check1():
    """For each month start T, rebuild the outage schedule as it stood at T and score it against what happened.

    Visible at T: for every chain, the record in force at T (latest record submitted by T), with that record's own
    sets and windows. A chain withdrawn outright counts until its withdrawal, approximated by LASTCHANGED of its final
    record (on or after the withdrawal, so slightly generous to the schedule). Status at T can't be rebuilt.
    Actual: the windows of chains whose final record is COMPLETE.
    Set membership: the set version in force at each window's start.
    Caught: a binding interval (constraint, time) inside an actual window that also falls inside a window visible at T
    for the same constraint.
    In the model for nothing: constraint-hours scheduled by windows visible at T that no actual window covers.
    Month k = [T + k-1 months, T + k months), so month 1 starts at T.
    """
    det, sets = load_outages()
    det = build_chains(det)
    w = record_windows(det, sets)
    mem = membership_at_start(w)
    w = w.reset_index().rename(columns={"index": "W"})
    pairs = mem.merge(w[["W", "OUTAGEID", "CHAIN", "SUBMITTEDDATE", "FINAL_STATUS", "FINAL_LASTCHANGED", "START", "END"]], on="W")
    now = pd.Timestamp.today().normalize()
    actual = pairs[(pairs["OUTAGEID"] == pairs["CHAIN"]) & (pairs["FINAL_STATUS"] == "COMPLETE") & (pairs["START"] < now)]
    print(f"Record x set windows: {len(w)}; constraint x window pairs: {len(pairs)}; actual (completed) pairs: {len(actual)}")

    start = pd.Timestamp(BACKTEST_START)
    end = q.latest_dispatch_time().floor("D")
    ids = sorted(actual["GENCONID"].unique())
    print(f"{len(ids)} constraints in completed outage windows; binding intervals {start:%Y-%m-%d} to {end:%Y-%m-%d}", flush=True)
    b = q.get_binding_intervals(ids, start, end)
    b["MV"] = b["MARGINALVALUE"].abs().clip(upper=MV_CAP)
    j = b[["SETTLEMENTDATE", "CONSTRAINTID", "MV"]].merge(actual[["GENCONID", "START", "END"]], left_on="CONSTRAINTID", right_on="GENCONID")
    j = j[(j["SETTLEMENTDATE"] > j["START"]) & (j["SETTLEMENTDATE"] <= j["END"])]
    rows = j.drop_duplicates(["CONSTRAINTID", "SETTLEMENTDATE"])[["CONSTRAINTID", "SETTLEMENTDATE", "MV"]]
    print(f"{len(rows)} binding intervals inside completed outage windows ({rows.MV.sum():,.0f} capped MV); "
          f"all binding of these constraints {b.MV.sum():,.0f}")
    act_by_c = {c: list(zip(d["START"].values, d["END"].values)) for c, d in actual.groupby("GENCONID")}

    out = []
    for T in pd.date_range(start, end, freq="MS"):
        sub = pairs[pairs["SUBMITTEDDATE"] <= T]
        vis = sub[sub["SUBMITTEDDATE"] == sub.groupby("CHAIN")["SUBMITTEDDATE"].transform("max")]   # record in force at T
        gone = vis["FINAL_STATUS"].isin(WITHDRAWN) & (vis["OUTAGEID"] == vis["CHAIN"]) & (vis["FINAL_LASTCHANGED"] <= T)
        vis = vis[~gone & (vis["END"] > T)]
        for k in range(1, HORIZON_MONTHS + 1):
            lo, hi = T + pd.DateOffset(months=k - 1), T + pd.DateOffset(months=k)
            if hi > end:
                continue
            r = rows[(rows["SETTLEMENTDATE"] > lo) & (rows["SETTLEMENTDATE"] <= hi)]
            vm = vis[(vis["START"] < hi) & (vis["END"] > lo)]
            jj = r.merge(vm[["GENCONID", "START", "END"]], left_on="CONSTRAINTID", right_on="GENCONID")
            jj = jj[(jj["SETTLEMENTDATE"] > jj["START"]) & (jj["SETTLEMENTDATE"] <= jj["END"])]
            caught = jj.drop_duplicates(["CONSTRAINTID", "SETTLEMENTDATE"])
            # scheduled constraint-hours in this month, and how many no actual window covers
            lo64, hi64 = np.datetime64(lo), np.datetime64(hi)
            sched_h = wasted_h = 0.0
            for c, d in vm.groupby("GENCONID"):
                vs = [(max(s, lo64), min(e, hi64)) for s, e in zip(d["START"].values, d["END"].values)]
                acts = [(max(s, lo64), min(e, hi64)) for s, e in act_by_c.get(c, []) if e > lo64 and s < hi64]
                tot = union_length(vs)
                both = union_length([(max(a, x), min(z, y)) for a, z in vs for x, y in acts if min(z, y) > max(a, x)])
                sched_h += tot
                wasted_h += tot - both
            chains = vm.drop_duplicates("CHAIN")
            out.append({
                "T": T.date(), "month_ahead": k,
                "binding_hours_all": len(r) / 12, "binding_hours_caught": len(caught) / 12,
                "mv_all": r["MV"].sum(), "mv_caught": caught["MV"].sum(),
                "share_mv_caught": caught["MV"].sum() / r["MV"].sum() if r["MV"].sum() else np.nan,
                "share_hours_caught": len(caught) / len(r) if len(r) else np.nan,
                "mv_all_binding_these_constraints": b.loc[(b["SETTLEMENTDATE"] > lo) & (b["SETTLEMENTDATE"] <= hi), "MV"].sum(),
                "visible_outages": len(chains),
                "visible_outages_later_withdrawn": int(chains["FINAL_STATUS"].isin(WITHDRAWN).sum()),
                "scheduled_constraint_hours": sched_h, "scheduled_constraint_hours_no_actual_outage": wasted_h,
            })
    res = pd.DataFrame(out)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    res.to_csv(OUT_DIR / "check1_backtest.csv", index=False)
    common = res.groupby("T")["month_ahead"].transform("count") == HORIZON_MONTHS     # same T for every month
    s = res[common].groupby("month_ahead").agg(
        n_T=("T", "count"), median_share_mv_caught=("share_mv_caught", "median"), median_share_hours_caught=("share_hours_caught", "median"),
        mv_caught=("mv_caught", "sum"), mv_all=("mv_all", "sum"), mv_all_binding=("mv_all_binding_these_constraints", "sum"),
        outages=("visible_outages", "sum"), withdrawn=("visible_outages_later_withdrawn", "sum"),
        sched_h=("scheduled_constraint_hours", "sum"), wasted_h=("scheduled_constraint_hours_no_actual_outage", "sum"))
    s["pooled_share_mv_caught"] = s["mv_caught"] / s["mv_all"]
    s["lower_bound_share_of_all_binding"] = s["mv_caught"] / s["mv_all_binding"]
    s["share_visible_outages_later_withdrawn"] = s["withdrawn"] / s["outages"]
    s["share_scheduled_hours_no_actual_outage"] = s["wasted_h"] / s["sched_h"]
    s.to_csv(OUT_DIR / "check1_summary.csv")
    print(f"\nCheck 1 summary (T with all {HORIZON_MONTHS} months available):\n", s.round(3).T.to_string())


# =============================================================================
# CHECK 3: long PTP rows
# =============================================================================
def check3():
    # Read PTP/PTR rows directly, with no start-date limit, so outages under way that started long ago are included.
    now = pd.Timestamp.today().floor("5min")
    ptp = q.run_query(f"""SELECT OUTAGEID, SUBSTATIONID, EQUIPMENTID, STARTTIME, ENDTIME, OUTAGESTATUSCODE
        FROM mms.network_outagedetail WHERE OUTAGESTATUSCODE IN ('PTP', 'PTR')
              AND STARTTIME <= '{now:%Y-%m-%d %H:%M:%S}' AND ENDTIME > '{now:%Y-%m-%d %H:%M:%S}'""")
    for c in ("STARTTIME", "ENDTIME"):
        ptp[c] = pd.to_datetime(ptp[c], errors="coerce")
    _, sets = load_outages()
    w = ptp.merge(sets, on="OUTAGEID")
    w["START"] = w["STARTINTERVAL"].fillna(w["STARTTIME"])
    w["END"] = w["ENDINTERVAL"].fillna(w["ENDTIME"])
    w = w[(w["START"].dt.year < PLACEHOLDER_YEAR) & (w["END"].dt.year < PLACEHOLDER_YEAR)]
    w["window_days"] = (w["END"] - w["START"]).dt.total_seconds() / 86400
    earliest = w["START"].min() if len(w) else now
    inv = q.run_query(f"""SELECT GENCONSETID, STARTINTERVALDATETIME, ENDINTERVALDATETIME FROM mms.genconsetinvoke
        WHERE INTERVENTION = 'N' AND ENDINTERVALDATETIME >= '{earliest:%Y-%m-%d}'
              AND STARTINTERVALDATETIME <= '{now:%Y-%m-%d %H:%M:%S}'""")
    # Open-ended invocations are stored with year 9999, which pandas can't hold
    inv["S"] = pd.to_datetime(inv["STARTINTERVALDATETIME"], errors="coerce")
    inv["E"] = pd.to_datetime(inv["ENDINTERVALDATETIME"].astype(str).str.replace("^9999", "2200", regex=True), errors="coerce")
    rows = []
    def covered_share(iv, lo, hi):
        """Share of (lo, hi) covered by the union of the invocation windows (overlaps counted once)."""
        spans = sorted((max(s, lo), min(e, hi)) for s, e in zip(iv["S"], iv["E"]) if min(e, hi) > max(s, lo))
        total, cur_s, cur_e = 0.0, None, None
        for s, e in spans:
            if cur_e is None or s > cur_e:
                if cur_e is not None:
                    total += (cur_e - cur_s).total_seconds()
                cur_s, cur_e = s, e
            else:
                cur_e = max(cur_e, e)
        if cur_e is not None:
            total += (cur_e - cur_s).total_seconds()
        return total / (hi - lo).total_seconds()

    # One row per outage x set (the detail table has one row per piece of equipment)
    w = (w.groupby(["OUTAGEID", "GENCONSETID"], as_index=False)
          .agg(SUBSTATIONID=("SUBSTATIONID", lambda s: ",".join(sorted(set(s.dropna().astype(str))))),
               EQUIPMENTID=("EQUIPMENTID", lambda s: ",".join(sorted(set(s.dropna().astype(str))))),
               OUTAGESTATUSCODE=("OUTAGESTATUSCODE", "first"), START=("START", "min"), END=("END", "max"),
               window_days=("window_days", "max")))
    rows = []
    for r in w.itertuples():
        lo, hi = r.START, min(r.END, now)
        if hi <= lo:
            continue
        iv = inv[(inv["GENCONSETID"] == r.GENCONSETID) & (inv["E"] > lo) & (inv["S"] < hi)]
        closed = iv[iv["E"].dt.year < 2200]         # leave out open-ended rows (year 9999), which can be stale
        rows.append({"OUTAGEID": r.OUTAGEID, "SUBSTATIONID": r.SUBSTATIONID, "EQUIPMENTID": r.EQUIPMENTID,
                     "GENCONSETID": r.GENCONSETID, "status": r.OUTAGESTATUSCODE, "set_start": r.START, "set_end": r.END,
                     "window_days": round(r.window_days, 1), "invocations_overlapping": len(iv),
                     "open_ended_invocations": len(iv) - len(closed),
                     "share_of_elapsed_window_invoked": round(covered_share(iv, lo, hi), 3),
                     "share_invoked_excl_open_ended": round(covered_share(closed, lo, hi), 3)})
    res = pd.DataFrame(rows).sort_values("window_days", ascending=False)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    res.to_csv(OUT_DIR / "check3_ptp_rows.csv", index=False)
    long_ = res[res["window_days"] >= 14]
    print(f"{len(res)} PTP/PTR outage x set windows under way ({len(long_)} of 14+ days). Invoked share of elapsed window:")
    for name, d in [("all", res), ("14+ days", long_)]:
        if len(d):
            for col, lab in [("share_of_elapsed_window_invoked", "all invocations"), ("share_invoked_excl_open_ended", "excl. open-ended")]:
                print(f"  {name}, {lab}: median {d[col].median():.2f}; >=0.95: {(d[col] >= 0.95).mean():.0%}; "
                      f"<0.5: {(d[col] < 0.5).mean():.0%}; never: {(d[col] == 0).mean():.0%}")
    print(long_.head(25).to_string(index=False))


if __name__ == "__main__":
    wanted = sys.argv[1:] or ["1", "3"]
    for n, fn in [("1", check1), ("3", check3)]:
        if n in wanted:
            print(f"\n===== CHECK {n} =====")
            fn()
