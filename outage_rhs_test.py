"""RHS method test for planned-outage constraints (analysis only; nothing is built).

An outage constraint is in dispatch only while an outage set containing it is switched on, so its history is a few
short episodes. This script finds out how to set its RHS in PLEXOS. Plan: PLAN_outage_constraints.md, "RHS" section.

Stages (run one or more by name, e.g. `python -u outage_rhs_test.py population`):
    population  Which constraints are in NOS outage sets, their RHS type, history and episodes.
                Writes population.csv and population_summary.csv.
    download    5-minute RHS / LHS / marginal value for the constraints the tests need (cache/outage_rhs/rhs/).
    holdout     Hold out one episode at a time; score hour-of-day profiles (pools x stats) built from the rest.
                Writes holdout_scores.csv.gz, holdout_tradeoff.csv / .png.
    sameset     Does the RHS depend on which outage set switched the constraint on? Writes sameset_*.csv.

Definitions
    Test set      Constraints in a NOS outage set over the HISTORY window, after step1's exclusions and FCAS rule,
                  that are outage-only: every set that switched them on in the window is an outage set
                  (step1's outage_only_ids). Constraints also switched on by a standing set are system normal
                  and belong to step2's test.
    Forward book  Constraints in sets of NOS outages due in [FORWARD_FROM, FORWARD_TO), keeping only the latest
                  record of each resubmission chain and the statuses in KEEP_STATUSES (decision 6).
    Episode       A run of consecutive days with the constraint in dispatch. A whole day without it starts a new
                  episode, so an outage switched on 07:00-16:00 each day for a week is one episode, not five.
    RHS type      From the latest GENCONDATA version's GENERICCONSTRAINTRHS rows with SCOPE = 'DS': none = fixed,
                  only SPD_TYPE 'C' terms = constants, anything else = dynamic.
"""
import hashlib
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

import mms_queries as q
import outage_checks as oc
import rhs_methods as rm
import step2_test_rhs_methods as s2
import step1_find_constraints as s1

# =============================================================================
# SETTINGS
# =============================================================================
HISTORY_START = pd.Timestamp("2024-12-01")   # 24 months of history
HISTORY_END = pd.Timestamp("2026-12-01")     # exclusive
FORWARD_FROM = pd.Timestamp("2026-12-01")    # forward book: sets due in this window
FORWARD_TO = pd.Timestamp("2027-02-01")      # (2-month horizon, decision 1)
KEEP_STATUSES = ["SUBMIT", "RESUBMIT", "MTLTP", "STLTP", "PDLTP", "PTP", "PTR"]   # decision 6
SENTINEL = 1e20                              # |RHS| at or above this is "no limit" (as rhs_methods.SENTINEL)
EPISODE_BUCKETS = [(0, 0, "0"), (1, 1, "1"), (2, 3, "2-3"), (4, 9, "4-9"), (10, 10**9, "10+")]

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "outputs" / "outage_rhs_test"
CACHE = HERE / "cache" / "outage_rhs"       # safe to delete; everything here is re-downloaded on demand
DAILY_DIR = CACHE / "daily"


def in_list(xs):
    return ",".join("'" + str(g).replace("'", "''") + "'" for g in xs)


def cached_csv(name, fetch):
    """Read cache/outage_rhs/<name>.csv, or build it with fetch() and save it."""
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / f"{name}.csv"
    if f.exists():
        return pd.read_csv(f)
    df = fetch()
    df.to_csv(f, index=False)
    return df


# =============================================================================
# SETS AND MEMBERSHIP
# =============================================================================
def history_sets(sets):
    """Set IDs on any NOS record (any status) whose set window overlaps the history window."""
    s = sets.dropna(subset=["STARTINTERVAL", "ENDINTERVAL"])
    s = s[(s["STARTINTERVAL"] < HISTORY_END) & (s["ENDINTERVAL"] > HISTORY_START)]
    return set(s["GENCONSETID"])


def forward_windows():
    """Outage x set windows in the forward book (latest record of each chain, decision 6 statuses)."""
    det, sets = oc.load_outages()
    det = oc.build_chains(det)
    final = det[(det["OUTAGEID"] == det["CHAIN"]) & det["OUTAGESTATUSCODE"].isin(KEEP_STATUSES)]
    w = oc.record_windows(final, sets)
    w = w[(w["START"] < FORWARD_TO) & (w["END"] > FORWARD_FROM)]
    nos_read = pd.Timestamp.fromtimestamp((oc.CACHE / "detail_v2.csv").stat().st_mtime)   # local time
    return w, nos_read, sets


def set_members(set_ids):
    """GENCONSET rows for these sets (all versions), highest VERSIONNO per (set, EFFECTIVEDATE)."""
    ids = sorted(set_ids)
    gs = cached_csv("genconset", lambda: pd.concat(
        [q.run_query(f"SELECT GENCONSETID, GENCONID, EFFECTIVEDATE, VERSIONNO FROM mms.genconset "
                     f"WHERE GENCONSETID IN ({in_list(ids[i:i + 100])})") for i in range(0, len(ids), 100)],
        ignore_index=True))
    missing = set(ids) - set(gs["GENCONSETID"])
    if missing:
        print(f"  {len(missing)} sets not in the cached genconset.csv (delete it to refresh)")
    gs["EFFECTIVEDATE"] = pd.to_datetime(gs["EFFECTIVEDATE"])
    return gs[gs["VERSIONNO"] == gs.groupby(["GENCONSETID", "EFFECTIVEDATE"])["VERSIONNO"].transform("max")]


def members_between(gs, start, end):
    """(GENCONSETID, GENCONID) for every set version in force at some time in [start, end)."""
    pieces = []
    for sid, d in gs.groupby("GENCONSETID"):
        dates = np.sort(d["EFFECTIVEDATE"].unique())
        before = dates[dates <= start]
        first = before[-1] if len(before) else dates[0]     # version in force at start (or the first one)
        keep = dates[(dates >= first) & (dates < end)]
        pieces.append(d[d["EFFECTIVEDATE"].isin(keep)][["GENCONSETID", "GENCONID"]])
    return pd.concat(pieces, ignore_index=True).drop_duplicates()


# =============================================================================
# CONSTRAINT DETAIL
# =============================================================================
def rhs_types(gencon):
    """rhs_type per GENCONID (fixed / constants / dynamic) for its latest GENCONDATA version."""
    ids = sorted(gencon["GENCONID"])
    rhs = cached_csv("rhs_terms", lambda: pd.concat(
        [q.run_query(f"SELECT GENCONID, EFFECTIVEDATE, VERSIONNO, TERMID, SPD_ID, SPD_TYPE FROM mms.genericconstraintrhs "
                     f"WHERE SCOPE = 'DS' AND GENCONID IN ({in_list(ids[i:i + 100])})") for i in range(0, len(ids), 100)],
        ignore_index=True))
    rhs["EFFECTIVEDATE"] = pd.to_datetime(rhs["EFFECTIVEDATE"])
    latest = gencon[["GENCONID", "EFFECTIVEDATE", "VERSIONNO"]].copy()
    latest["EFFECTIVEDATE"] = pd.to_datetime(latest["EFFECTIVEDATE"])
    m = rhs.merge(latest, on=["GENCONID", "EFFECTIVEDATE", "VERSIONNO"])
    only_c = m.groupby("GENCONID")["SPD_TYPE"].agg(lambda s: set(s) == {"C"})
    out = pd.Series("fixed", index=ids, name="rhs_type")
    out[only_c.index] = np.where(only_c, "constants", "dynamic")
    older_only = set(rhs["GENCONID"]) - set(m["GENCONID"])
    out = out.to_frame()
    out["rhs_rows_older_version_only"] = out.index.isin(older_only)
    return out.rename_axis("GENCONID").reset_index()


def daily_history():
    """One row per constraint x day in dispatch over the history window (all constraints NEM-wide), cached by month."""
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    pieces = []
    for m_start, m_end in q.month_edges(HISTORY_START, HISTORY_END):
        f = DAILY_DIR / f"{m_start:%Y%m}.csv"
        if f.exists():
            pieces.append(pd.read_csv(f))
            continue
        t0 = time.time()
        # SETTLEMENTDATE is the interval END, so shift back 5 minutes to put 00:00 in the day it closes
        day = "CAST(SETTLEMENTDATE - INTERVAL '5' MINUTE AS DATE)"
        df = q.run_query(f"""
            SELECT CONSTRAINTID, {day} AS D, COUNT(*) AS N, SUM(CASE WHEN MARGINALVALUE <> 0 THEN 1 ELSE 0 END) AS NB,
                   MIN(CASE WHEN ABS(RHS) < {SENTINEL} THEN RHS END) AS RHS_MIN,
                   MAX(CASE WHEN ABS(RHS) < {SENTINEL} THEN RHS END) AS RHS_MAX
            FROM mms.dispatchconstraint
            WHERE INTERVENTION = 0 AND {q.sql_period(m_start, m_end)}
            GROUP BY CONSTRAINTID, {day}""")
        if "CONSTRAINTID" not in df.columns:
            raise RuntimeError(f"daily query for {m_start:%Y-%m} returned {list(df.columns)}")
        print(f"  daily history {m_start:%Y-%m}: {len(df)} rows, {time.time() - t0:.1f}s")
        if q.is_full_past_month(m_start, m_end):
            df.to_csv(f, index=False)
        pieces.append(df)
    d = pd.concat(pieces, ignore_index=True)
    d["D"] = pd.to_datetime(d["D"])
    # a month query ends at m_end 00:00, which falls in the last day of the month after the 5-minute shift,
    # so days never straddle two month files; sum anyway in case they do
    return d.groupby(["CONSTRAINTID", "D"], as_index=False).agg(
        N=("N", "sum"), NB=("NB", "sum"), RHS_MIN=("RHS_MIN", "min"), RHS_MAX=("RHS_MAX", "max"))


def episodes(daily):
    """Per constraint: days, hours in dispatch and binding, episodes (runs of consecutive days), observed RHS range."""
    d = daily.sort_values(["CONSTRAINTID", "D"]).copy()
    new_run = d.groupby("CONSTRAINTID")["D"].diff().dt.days.fillna(99) > 1
    d["EP"] = new_run.groupby(d["CONSTRAINTID"]).cumsum()
    ep = d.groupby(["CONSTRAINTID", "EP"], as_index=False).agg(NB=("NB", "sum"))
    per = d.groupby("CONSTRAINTID").agg(
        days_in_dispatch=("D", "size"), invoked_hours=("N", "sum"), binding_hours=("NB", "sum"),
        n_episodes=("EP", "max"), first_day=("D", "min"), last_day=("D", "max"),
        rhs_min_seen=("RHS_MIN", "min"), rhs_max_seen=("RHS_MAX", "max"))
    per["invoked_hours"] = (per["invoked_hours"] * 5 / 60).round(1)
    per["binding_hours"] = (per["binding_hours"] * 5 / 60).round(1)
    per["n_bound_episodes"] = ep[ep["NB"] > 0].groupby("CONSTRAINTID").size()
    per["n_bound_episodes"] = per["n_bound_episodes"].fillna(0).astype(int)
    return per.rename_axis("GENCONID").reset_index()


def bucket(n):
    for lo, hi, label in EPISODE_BUCKETS:
        if lo <= n <= hi:
            return label
    return "?"


# =============================================================================
# STAGE: POPULATION
# =============================================================================
def population():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    fw, nos_read, sets = forward_windows()
    hist_ids = history_sets(sets)
    fwd_ids = set(fw["GENCONSETID"])
    print(f"NOS read {nos_read:%Y-%m-%d %H:%M}. Outage sets: {len(hist_ids)} in history window, {len(fwd_ids)} in forward book")

    gs = set_members(hist_ids | fwd_ids)
    hist_m = members_between(gs[gs["GENCONSETID"].isin(hist_ids)], HISTORY_START, HISTORY_END)
    fwd_m = members_between(gs[gs["GENCONSETID"].isin(fwd_ids)], FORWARD_FROM, FORWARD_TO)
    pop = pd.DataFrame({"GENCONID": sorted(set(hist_m["GENCONID"]) | set(fwd_m["GENCONID"]))})
    pop["in_history_sets"] = pop["GENCONID"].isin(hist_m["GENCONID"])
    pop["in_forward_book"] = pop["GENCONID"].isin(fwd_m["GENCONID"])
    pop["forward_sets"] = pop["GENCONID"].map(fwd_m.groupby("GENCONID")["GENCONSETID"].agg(lambda s: ";".join(sorted(s))))
    pop["forward_windows"] = pop["GENCONID"].map(fwd_m.merge(fw[["GENCONSETID", "OUTAGEID"]], on="GENCONSETID")
                                                  .groupby("GENCONID")["OUTAGEID"].nunique())
    print(f"Constraints in those sets: {len(pop)}")

    # Exclusions: step1's ID patterns, then FCAS (a non-energy term on the LHS)
    pop["excluded"] = pop["GENCONID"].apply(lambda s: s1.first_match(s, s1.EXCLUDE_ID_PATTERNS))
    keep_ids = pop.loc[pop["excluded"] == "", "GENCONID"].tolist()
    terms = cached_csv("lhs_terms", lambda: q.get_lhs_terms(keep_ids))
    fcas = s1.fcas_ids(terms)
    pop.loc[(pop["excluded"] == "") & pop["GENCONID"].isin(fcas), "excluded"] = "FCAS"
    print(f"After exclusions: {(pop['excluded'] == '').sum()} ({pop['excluded'].ne('').sum()} excluded)")

    # Outage-only (step1's rule) over the history window
    ok = pop.loc[pop["excluded"] == "", "GENCONID"].tolist()
    only = cached_csv("outage_only", lambda: pd.DataFrame({"GENCONID": sorted(s1.outage_only_ids(ok, HISTORY_START, HISTORY_END))}))
    hist = episodes(daily_history())
    pop = pop.merge(hist, on="GENCONID", how="left")
    for c in ["days_in_dispatch", "n_episodes", "n_bound_episodes"]:
        pop[c] = pop[c].fillna(0).astype(int)
    for c in ["invoked_hours", "binding_hours"]:
        pop[c] = pop[c].fillna(0.0)
    pop["kind"] = np.where(pop["GENCONID"].isin(only["GENCONID"]), "outage_only",
                           np.where(pop["days_in_dispatch"] == 0, "no_history", "also_standing"))

    gencon = q.get_gencondata()
    pop = pop.merge(gencon[["GENCONID", "CONSTRAINTTYPE", "CONSTRAINTVALUE", "DESCRIPTION"]], on="GENCONID", how="left")
    pop = pop.merge(rhs_types(gencon[gencon["GENCONID"].isin(ok)]), on="GENCONID", how="left")
    pop["rhs_constant_seen"] = (pop["rhs_max_seen"] - pop["rhs_min_seen"]).abs() < 0.01
    pop["episode_bucket"] = pop["n_episodes"].apply(bucket)

    sl = pd.read_csv(s1.OUTPUT_FILE) if (HERE / s1.OUTPUT_FILE).exists() else pd.DataFrame(columns=["GENCONID", "include"])
    pop["ticked_system_normal"] = pop["GENCONID"].isin(sl.loc[sl["include"].astype(str).str.lower() == "y", "GENCONID"])
    pop["in_test_set"] = (pop["excluded"] == "") & (pop["kind"] == "outage_only") & pop["in_history_sets"]

    cols = ["GENCONID", "in_test_set", "in_forward_book", "kind", "excluded", "ticked_system_normal", "CONSTRAINTTYPE",
            "rhs_type", "rhs_rows_older_version_only", "CONSTRAINTVALUE", "rhs_constant_seen", "rhs_min_seen", "rhs_max_seen",
            "days_in_dispatch", "invoked_hours", "binding_hours", "n_episodes", "n_bound_episodes", "episode_bucket",
            "first_day", "last_day", "in_history_sets", "forward_sets", "forward_windows", "DESCRIPTION"]
    pop = pop[cols].sort_values(["in_test_set", "binding_hours"], ascending=False)
    pop.to_csv(OUT_DIR / "population.csv", index=False)
    summarise(pop, nos_read)


def summarise(pop, nos_read):
    p = pop[pop["excluded"] == ""]
    print(f"\nNot excluded: {len(p)}. By kind:\n{p['kind'].value_counts().to_string()}")
    rows = []
    for group, g in [("test set", p[p["in_test_set"]]),
                     ("forward book (not excluded)", p[p["in_forward_book"]]),
                     ("forward book, outage-only or no history", p[p["in_forward_book"] & (p["kind"] != "also_standing")])]:
        for rt, gg in [("all", g)] + list(g.groupby("rhs_type")):
            for b in [x[2] for x in EPISODE_BUCKETS]:
                gb = gg[gg["episode_bucket"] == b]
                rows.append({"group": group, "rhs_type": rt, "episodes": b, "constraints": len(gb),
                             "bound": int((gb["binding_hours"] > 0).sum()),
                             "bound_2plus_bound_episodes": int((gb["n_bound_episodes"] >= 2).sum()),
                             "invoked_hours": round(gb["invoked_hours"].sum()), "binding_hours": round(gb["binding_hours"].sum())})
    s = pd.DataFrame(rows)
    s.to_csv(OUT_DIR / "population_summary.csv", index=False)
    with pd.option_context("display.width", 200, "display.max_rows", 200):
        print(s[s["rhs_type"] == "all"].to_string(index=False))
        print("\nBy RHS type (all episode counts):")
        print(s.groupby(["group", "rhs_type"])[["constraints", "bound", "bound_2plus_bound_episodes", "binding_hours"]].sum().to_string())
    # constant RHS types should be constant in dispatch
    c = p[p["rhs_type"].isin(["fixed", "constants"]) & (p["days_in_dispatch"] > 0)]
    print(f"\nFixed/constants with history: {len(c)}; RHS constant in dispatch for {c['rhs_constant_seen'].sum()}")
    (OUT_DIR / "run_info.txt").write_text(
        f"history {HISTORY_START:%Y-%m-%d} to {HISTORY_END:%Y-%m-%d}; forward book {FORWARD_FROM:%Y-%m-%d} to "
        f"{FORWARD_TO:%Y-%m-%d}; NOS read {nos_read:%Y-%m-%d %H:%M}; run {pd.Timestamp.now():%Y-%m-%d %H:%M}\n")


# =============================================================================
# STAGE: DOWNLOAD
# 5-minute RHS, LHS (actual flow) and marginal value for the constraints the tests need, pulled in bulk
# (one query per month per DOWNLOAD_CHUNK constraints, only for constraints in dispatch that month).
# Kept in our own cache, not cache/constraint_data/: q.safe_name maps e.g. N>N_X and N^N_X to the same file,
# so files here carry a hash of the full GENCONID.
# =============================================================================
DOWNLOAD_CHUNK = 100
DOWNLOAD_THREADS = 3
RAW_DIR = CACHE / "raw"          # one file per (month, chunk) as downloaded; resumable
RHS_DIR = CACHE / "rhs"          # one file per constraint, built from RAW_DIR


def rhs_file(genconid):
    return RHS_DIR / f"{q.safe_name(genconid)}_{hashlib.md5(genconid.encode()).hexdigest()[:6]}.csv"


def download_ids(pop):
    """Constraints to download: test set with 2+ bound episodes, plus forward-book constraints with any history."""
    ok = pop["excluded"].isna() | (pop["excluded"] == "")
    stat = pop["in_test_set"] & (pop["n_bound_episodes"] >= 2)
    fwd = ok & pop["in_forward_book"] & (pop["days_in_dispatch"] > 0)
    return sorted(pop.loc[stat | fwd, "GENCONID"])


def fetch_chunk(m_start, m_end, ids):
    key = hashlib.md5("|".join(ids).encode()).hexdigest()[:10]
    f = RAW_DIR / f"{m_start:%Y%m}_{key}.csv"
    if f.exists():
        return f, 0, 0.0
    t0 = time.time()
    df = q.run_query(f"""SELECT CONSTRAINTID, SETTLEMENTDATE, RHS, LHS, MARGINALVALUE FROM mms.dispatchconstraint
        WHERE INTERVENTION = 0 AND {q.sql_period(m_start, m_end)} AND CONSTRAINTID IN ({in_list(ids)})""")
    if "CONSTRAINTID" not in df.columns:
        if df.empty or len(df.columns) == 0:
            df = pd.DataFrame(columns=["CONSTRAINTID", "SETTLEMENTDATE", "RHS", "LHS", "MARGINALVALUE"])
        else:
            raise RuntimeError(f"{m_start:%Y-%m} chunk {key}: unexpected columns {list(df.columns)}")
    tmp = f.with_suffix(".tmp")
    df.to_csv(tmp, index=False)
    tmp.replace(f)                   # only complete files count as done
    return f, len(df), time.time() - t0


def download():
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    RHS_DIR.mkdir(parents=True, exist_ok=True)
    pop = pd.read_csv(OUT_DIR / "population.csv")
    ids = set(download_ids(pop))
    daily = daily_history()
    daily = daily[daily["CONSTRAINTID"].isin(ids)]
    jobs = []
    for m_start, m_end in q.month_edges(HISTORY_START, HISTORY_END):
        # days are interval-start days, so the month's intervals (m_start, m_end] fall on days m_start .. m_end - 1 day
        on = sorted(daily.loc[(daily["D"] >= m_start) & (daily["D"] < m_end), "CONSTRAINTID"].unique())
        jobs += [(m_start, m_end, on[i:i + DOWNLOAD_CHUNK]) for i in range(0, len(on), DOWNLOAD_CHUNK)]
    print(f"Downloading {len(ids)} constraints: {len(jobs)} month x chunk queries")
    t0 = time.time()
    files = []
    with ThreadPoolExecutor(DOWNLOAD_THREADS) as ex:
        for k, (f, n, secs) in enumerate(ex.map(lambda j: fetch_chunk(*j), jobs), 1):
            files.append(f)
            if secs:
                print(f"  [{k}/{len(jobs)}] {f.name}: {n} rows, {secs:.0f}s (elapsed {(time.time() - t0) / 60:.0f} min)")
    print("Splitting into one file per constraint")
    raw = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    raw = raw.drop_duplicates(subset=["CONSTRAINTID", "SETTLEMENTDATE"]).sort_values(["CONSTRAINTID", "SETTLEMENTDATE"])
    for g, d in raw.groupby("CONSTRAINTID"):
        d.drop(columns="CONSTRAINTID").to_csv(rhs_file(g), index=False)
    # check: rows per constraint should match the daily history counts
    got = raw.groupby("CONSTRAINTID").size()
    want = daily.groupby("CONSTRAINTID")["N"].sum()
    diff = (got.reindex(want.index).fillna(0) - want)
    print(f"Done: {raw['CONSTRAINTID'].nunique()} constraints, {len(raw)} rows. "
          f"Rows vs daily counts: {int((diff != 0).sum())} constraints differ (max |diff| {int(diff.abs().max())})")


def load_rhs(genconid):
    """5-minute SETTLEMENTDATE, RHS, LHS, MARGINALVALUE for one downloaded constraint."""
    return pd.read_csv(rhs_file(genconid), parse_dates=["SETTLEMENTDATE"])


# =============================================================================
# STAGE: HOLDOUT
# For each constraint that bound in 2+ episodes: hold out one episode, build an hour-of-day profile from the
# other episodes, score it on the held-out episode with step2's score_profile. Month is ignored: an outage
# constraint's episodes are too sparse to fill months (see the "Start here" notes in the plan).
# =============================================================================
HOD_POOLS = {             # name -> half-hours (1..48) pooled into the value for half-hour h, across all months
    "hod_flat": lambda h: range(1, 49),                                   # one value for the whole day
    "hod_4h": lambda h: range((h - 1) // 8 * 8 + 1, (h - 1) // 8 * 8 + 9),  # 4-hour blocks
    "hod_hh3": lambda h: [rm.wrap(h + d, 48) for d in (-1, 0, 1)],        # half-hour +-1 (48 wraps to 1)
    "hod_hh": lambda h: [h],                                              # each half-hour on its own
}
HOLDOUT_STATS = ["p10", "p25", "p40", "p50", "p60", "p75", "p90", "mean"]
HOLDOUT_PRIMARY = "hod_hh3"       # labelled in the trade-off chart
MAX_HOLDOUTS = 20                 # held-out episodes per constraint at most (evenly spread), to bound run time
HOLDOUT_WORKERS = 6
HISTORY_YEARS = (HISTORY_END - HISTORY_START).days / 365.25
RAW_KEYS = ["flow_cut_hours", "flow_cut_swamped_hours", "bound_but_off_hours", "flow_cut_mwh",
            "loose_binding_hours", "loose_binding_mwh", "implied_binding_hours"]


def hod_profile(train_hh, pool, stat):
    """12 x 48 profile (month, hh, value) with the same value in every month, from the pooled half-hours of day.

    Same rules as rhs_methods.profile: "no limit" half-hours stay in as NO_LIMIT_VALUE for percentiles and are left
    out of the mean. Half-hours with nothing in their pool are filled from the next coarser pool.
    """
    d = train_hh[~train_hh["no_limit"]] if stat == "mean" else train_hh
    by_hh = {h: v.to_numpy() for h, v in d.groupby("hh")["rhs"]}
    vals = [np.nan] * 48
    # Half-hours with nothing in their pool are filled from the next coarser pool (as a build would have to),
    # so every pool is scored on the same hours.
    for p in list(HOD_POOLS)[list(HOD_POOLS).index(pool)::-1]:
        for h in range(1, 49):
            if np.isnan(vals[h - 1]):
                arrays = [by_hh[k] for k in HOD_POOLS[p](h) if k in by_hh]
                if arrays:
                    vals[h - 1] = rm.stat_of(np.concatenate(arrays), stat)
    return pd.DataFrame({"month": np.repeat(np.arange(1, 13), 48), "hh": np.tile(np.arange(1, 49), 12),
                         "value": np.tile(vals, 12)})


def with_episodes(df_hh):
    """Add EP: runs of consecutive dates (a whole day missing starts a new episode), as in episodes()."""
    dates = np.sort(df_hh["date"].unique())
    ep = np.cumsum(np.r_[True, np.diff(dates).astype("timedelta64[D]").astype(int) > 1])
    return df_hh.assign(EP=df_hh["date"].map(dict(zip(dates, ep))))


def raw_scores(prof, test_hh, sense):
    """score_profile, with its per-year rates turned back into hours / MWh over the held-out episode."""
    s = s2.score_profile(prof, test_hh, sense)
    n = len(test_hh.merge(prof, on=["month", "hh"]).dropna(subset=["value", "lhs"]))
    back = n / s2.HOURS_PER_YEAR          # score_profile multiplies counts by HOURS_PER_YEAR / n
    out = {k: (s[k] * back if pd.notna(s[k]) else np.nan) for k in RAW_KEYS}
    for k in ["flow_cut_hours", "flow_cut_swamped_hours", "bound_but_off_hours", "loose_binding_hours", "implied_binding_hours"]:
        out[k] = out[k] * 0.5 if pd.notna(out[k]) else np.nan     # counts of half-hours -> hours
    for k in ["flow_cut_mwh", "loose_binding_mwh"]:
        out[k] = out[k] * 0.5 if pd.notna(out[k]) else np.nan     # sum of MW over half-hours -> MWh
    out.update(test_hours=n * 0.5, binding_hours=test_hh.loc[test_hh["lhs"].notna(), "binding_hh"].sum() * 0.5,
               mae=s["mae"], bias=s["bias"], mae_binding=s["mae_binding"])
    return out


def holdout_one(args):
    genconid, sense = args
    df_hh = with_episodes(rm.prepare_half_hours(load_rhs(genconid)))
    eps = np.sort(df_hh["EP"].unique())
    if len(eps) < 2:
        return []
    held = eps[np.unique(np.linspace(0, len(eps) - 1, min(MAX_HOLDOUTS, len(eps))).round().astype(int))]
    rows = []
    for e in held:
        train, test = df_hh[df_hh["EP"] != e], df_hh[df_hh["EP"] == e]
        for pool in HOD_POOLS:
            for stat in HOLDOUT_STATS:
                r = raw_scores(hod_profile(train, pool, stat), test, sense)
                rows.append({"GENCONID": genconid, "sense": sense, "episode": int(e), "n_episodes": len(eps),
                             "test_start": test["date"].min(), "pool": pool, "stat": stat, **r})
    return rows


def holdout():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    t = pop[pop["in_test_set"] & (pop["n_bound_episodes"] >= 2)]
    jobs = list(zip(t["GENCONID"], t["CONSTRAINTTYPE"].fillna("<=")))
    print(f"Hold-out test: {len(jobs)} constraints, {len(HOD_POOLS)} pools x {len(HOLDOUT_STATS)} stats")
    t0, rows = time.time(), []
    with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
        for k, r in enumerate(ex.map(holdout_one, jobs, chunksize=4), 1):
            rows += r
            if k % 50 == 0:
                print(f"  {k}/{len(jobs)} ({(time.time() - t0) / 60:.1f} min)")
    sc = pd.DataFrame(rows)
    sc.to_csv(OUT_DIR / "holdout_scores.csv.gz", index=False)
    summarise_holdout(sc)


def summarise_holdout(sc):
    """Totals across held-out episodes (so constraints weigh by their switched-on hours), per year of history.

    Equality constraints are left out of the trade-off: they bind every interval, so any profile "cuts flow" almost
    all the time whatever the statistic. Their totals go to holdout_equality.csv.
    """
    eq = sc[sc["sense"] == "="]
    if len(eq):
        e = eq.groupby(["pool", "stat"], sort=False)
        (e[["flow_cut_hours", "flow_cut_mwh", "test_hours"]].sum() / HISTORY_YEARS).assign(
            median_mae=e["mae"].median(), n_constraints=e["GENCONID"].nunique()).reset_index().to_csv(
            OUT_DIR / "holdout_equality.csv", index=False)
    sc = sc[sc["sense"] != "="]
    print(f"Trade-off over {sc['GENCONID'].nunique()} constraints ({eq['GENCONID'].nunique()} equality constraints reported separately)")
    g = sc.groupby(["pool", "stat"], sort=False)
    tr = (g[RAW_KEYS + ["test_hours", "binding_hours"]].sum(min_count=1) / HISTORY_YEARS).add_prefix("total_")
    tr["flow_cut_share"] = tr["total_flow_cut_hours"] / tr["total_test_hours"]
    tr["loose_binding_share"] = tr["total_loose_binding_hours"] / tr["total_binding_hours"]
    tr["binding_ratio"] = tr["total_implied_binding_hours"] / tr["total_binding_hours"]
    tr["median_mae"] = g["mae"].median()
    tr["n_constraints"] = g["GENCONID"].nunique()
    tr["n_holdouts"] = g.size()
    tr = tr.reset_index()
    tr.to_csv(OUT_DIR / "holdout_tradeoff.csv", index=False)
    s2.PRIMARY_METHOD = HOLDOUT_PRIMARY       # plot_tradeoff labels the P values of this pool
    s2.plot_tradeoff(tr, OUT_DIR / "holdout_tradeoff.png")
    with pd.option_context("display.width", 220):
        print(tr[["pool", "stat", "total_flow_cut_hours", "total_loose_binding_hours", "flow_cut_share",
                  "loose_binding_share", "binding_ratio", "median_mae", "n_constraints"]].round(3).to_string(index=False))


# =============================================================================
# STAGE: SAMESET
# Does a constraint's RHS depend on which outage set switched it on? Each episode gets a signature: the sets that
# contain the constraint and were switched on during it. The held-out episodes are scored with profiles from
# (all) every other episode, (same) other episodes with the same signature, (shares) other episodes sharing at least
# one set, (other) episodes sharing no set. Only held-out episodes that have a same-signature episode are compared.
# =============================================================================
SAMESET_POOL = "hod_hh3"
SAMESET_STATS = ["p25", "p40", "p50", "p75"]
OPEN_END_YEAR = 2200          # GENCONSETINVOKE end year 9999 is stored as this (open-ended rows)


def invocations():
    """GENCONSETINVOKE rows (non-intervention) overlapping the history window, for every set in genconset.csv."""
    def fetch():
        df = q.run_query(f"""SELECT GENCONSETID, STARTINTERVALDATETIME S, ENDINTERVALDATETIME E FROM mms.genconsetinvoke
            WHERE INTERVENTION = 'N' AND ENDINTERVALDATETIME >= '{HISTORY_START:%Y-%m-%d}'
                  AND STARTINTERVALDATETIME < '{HISTORY_END:%Y-%m-%d}'""")
        for c in ("S", "E"):
            df[c] = df[c].astype(str).str.replace("^9999", str(OPEN_END_YEAR), regex=True)
        return df
    inv = cached_csv("invoke", fetch)
    for c in ("S", "E"):
        inv[c] = pd.to_datetime(inv[c], errors="coerce")
    inv = inv.dropna(subset=["S", "E"])
    inv["open_ended"] = inv["E"].dt.year >= OPEN_END_YEAR
    return inv


def episode_table(df_hh, inv_g):
    """One row per episode: span, finite-RHS median, signature (sets switched on during it; open-ended rows only if
    no closed row overlaps, since open-ended rows can outlive the real invocation)."""
    t = df_hh["date"] + pd.to_timedelta((df_hh["hh"] - 1) * 30, unit="min")
    d = df_hh.assign(t=t)
    rows = []
    for e, g in d.groupby("EP"):
        s, en = g["t"].min(), g["t"].max() + pd.Timedelta(minutes=30)
        ov = inv_g[(inv_g["S"] < en) & (inv_g["E"] > s)]
        closed = ov[~ov["open_ended"]]
        sig = tuple(sorted(set((closed if len(closed) else ov)["GENCONSETID"])))
        fin = g.loc[~g["no_limit"], "rhs"]
        rows.append({"EP": e, "start": s, "end": en, "signature": "|".join(sig) if sig else "(none)",
                     "sets": set(sig), "rhs_median": fin.median() if len(fin) else np.nan, "hours": len(g) * 0.5})
    return pd.DataFrame(rows)


def sameset_one(args):
    genconid, sense, inv_g = args
    df_hh = with_episodes(rm.prepare_half_hours(load_rhs(genconid)))
    ept = episode_table(df_hh, inv_g)
    eps = ept["EP"].to_numpy()
    out_eps = ept.drop(columns="sets").assign(GENCONID=genconid)
    if len(eps) < 2:
        return [], out_eps
    held = eps[np.unique(np.linspace(0, len(eps) - 1, min(MAX_HOLDOUTS, len(eps))).round().astype(int))]
    rows = []
    for e in held:
        me = ept[ept["EP"] == e].iloc[0]
        others = ept[ept["EP"] != e]
        same = others[others["signature"] == me["signature"]]["EP"]
        if me["signature"] == "(none)" or len(same) == 0:
            continue
        shares = others[others["sets"].apply(lambda s: bool(s & me["sets"]))]["EP"]
        other = others[others["sets"].apply(lambda s: not (s & me["sets"]))]["EP"]
        test = df_hh[df_hh["EP"] == e]
        for variant, train_eps in [("all", others["EP"]), ("same", same), ("shares", shares), ("other", other)]:
            if len(train_eps) == 0:
                continue
            train = df_hh[df_hh["EP"].isin(train_eps)]
            for stat in SAMESET_STATS:
                prof = hod_profile(train, SAMESET_POOL, stat)
                if variant != "all":       # half-hours the subset never covered fall back to the all-episode profile
                    prof["value"] = prof["value"].fillna(hod_profile(df_hh[df_hh["EP"] != e], SAMESET_POOL, stat)["value"])
                r = raw_scores(prof, test, sense)
                rows.append({"GENCONID": genconid, "sense": sense, "episode": int(e), "signature": me["signature"],
                             "variant": variant, "n_train_episodes": len(train_eps), "stat": stat, **r})
    return rows, out_eps


def sameset():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    t = pop[pop["in_test_set"] & (pop["n_bound_episodes"] >= 2) & (pop["CONSTRAINTTYPE"] != "=")]
    gs = pd.read_csv(CACHE / "genconset.csv")[["GENCONSETID", "GENCONID"]].drop_duplicates()
    inv = invocations()
    gs = gs[gs["GENCONID"].isin(t["GENCONID"])]
    inv_by = {g: inv[inv["GENCONSETID"].isin(d["GENCONSETID"])] for g, d in gs.groupby("GENCONID")}
    empty = inv.iloc[:0]
    jobs = [(g, s, inv_by.get(g, empty)) for g, s in zip(t["GENCONID"], t["CONSTRAINTTYPE"].fillna("<="))]
    print(f"Same-set check: {len(jobs)} constraints, {len(inv)} invocation rows ({inv['open_ended'].sum()} open-ended)")
    t0, rows, eps = time.time(), [], []
    with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
        for k, (r, e) in enumerate(ex.map(sameset_one, jobs, chunksize=4), 1):
            rows += r
            eps.append(e)
            if k % 100 == 0:
                print(f"  {k}/{len(jobs)} ({(time.time() - t0) / 60:.1f} min)")
    sc, ep = pd.DataFrame(rows), pd.concat(eps, ignore_index=True)
    sc.to_csv(OUT_DIR / "sameset_scores.csv.gz", index=False)
    ep.to_csv(OUT_DIR / "sameset_episodes.csv", index=False)
    summarise_sameset(sc, ep)


def summarise_sameset(sc, ep):
    # 1. Episodes: how many have a signature, how many constraints have one signature only
    sig = ep.groupby("GENCONID")["signature"].nunique()
    print(f"\nEpisodes: {len(ep)}; with no set found: {(ep['signature'] == '(none)').sum()}. "
          f"Constraints with 1 signature: {(sig == 1).sum()}, 2+: {(sig >= 2).sum()}")
    # 2. Share of the spread in episode RHS level explained by signature (constraints with 2+ signatures, one repeated)
    e = ep.dropna(subset=["rhs_median"])
    e = e[e["signature"] != "(none)"]
    ss_tot = ss_within = 0.0
    n_used = 0
    for g, d in e.groupby("GENCONID"):
        counts = d["signature"].value_counts()
        if len(counts) < 2 or counts.max() < 2:
            continue
        x = d["rhs_median"]
        tot = ((x - x.mean()) ** 2).sum()
        if tot <= 0:
            continue
        within = d.groupby("signature")["rhs_median"].transform(lambda v: v - v.mean()).pow(2).sum()
        ss_tot += tot / tot            # each constraint weighs the same (its spread scaled to 1)
        ss_within += within / tot
        n_used += 1
    if n_used:
        print(f"Spread of episode median RHS explained by signature: {1 - ss_within / ss_tot:.0%} "
              f"(mean over {n_used} constraints with 2+ signatures and a repeated one)")
    # 3. Scores on the same held-out episodes
    keys = ["GENCONID", "episode", "stat"]
    have = sc[sc["variant"] == "same"][keys]
    rows = []
    for variant in ["all", "same", "shares"]:
        v = sc[sc["variant"] == variant].merge(have, on=keys)
        for stat, d in v.groupby("stat"):
            rows.append({"variant": variant, "stat": stat, "n_holdouts": len(d), "n_constraints": d["GENCONID"].nunique(),
                         "test_hours": d["test_hours"].sum(), "flow_cut_share": d["flow_cut_hours"].sum() / d["test_hours"].sum(),
                         "loose_binding_share": d["loose_binding_hours"].sum() / d["binding_hours"].sum(),
                         "binding_ratio": d["implied_binding_hours"].sum() / d["binding_hours"].sum(),
                         "median_mae": d["mae"].median()})
    # 'other' on its own episodes, against 'all' on the same episodes
    o = sc[sc["variant"] == "other"][keys]
    for variant in ["all", "other"]:
        v = sc[sc["variant"] == variant].merge(o, on=keys)
        for stat, d in v.groupby("stat"):
            rows.append({"variant": f"{variant} (where other exists)", "stat": stat, "n_holdouts": len(d),
                         "n_constraints": d["GENCONID"].nunique(), "test_hours": d["test_hours"].sum(),
                         "flow_cut_share": d["flow_cut_hours"].sum() / d["test_hours"].sum(),
                         "loose_binding_share": d["loose_binding_hours"].sum() / d["binding_hours"].sum(),
                         "binding_ratio": d["implied_binding_hours"].sum() / d["binding_hours"].sum(),
                         "median_mae": d["mae"].median()})
    s = pd.DataFrame(rows)
    s.to_csv(OUT_DIR / "sameset_summary.csv", index=False)
    with pd.option_context("display.width", 220):
        print(s.round(3).to_string(index=False))


STAGES = {"population": population, "download": download, "holdout": holdout, "sameset": sameset}

if __name__ == "__main__":
    for name in sys.argv[1:] or ["population"]:
        print(f"\n===== {name} =====")
        STAGES[name]()
