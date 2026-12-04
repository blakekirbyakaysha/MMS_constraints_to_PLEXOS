"""RHS method test for planned-outage constraints (analysis only; nothing is built).

An outage constraint is in dispatch only while an outage set containing it is switched on, so its history is a few
short episodes. This script finds out how to set its RHS in PLEXOS. Plan: PLAN_outage_constraints.md, "RHS" section.

Stages (run one or more by name, e.g. `python -u analysis/outage_rhs_test.py population`, from the repo root):
    population  Which constraints are in NOS outage sets, their RHS type, history and episodes.
                Writes population.csv and population_summary.csv.
    download    5-minute RHS / LHS / marginal value for the constraints the tests need (cache/outage_rhs/rhs/).
    holdout     Hold out one episode at a time; score hour-of-day profiles (pools x stats) built from the rest.
                Writes holdout_scores.csv.gz, holdout_tradeoff.csv / .png.
    sameset     Does the RHS depend on which outage set switched the constraint on? Writes sameset_*.csv.
    variants    Swamp handling (mix / on-off split), training selections (formula version, season, k most recent
                earlier episodes = learning curve). Writes variants_scores.csv.gz, variants_summary.csv.
    fallback_prep  Family donors, CONSTRAINTVALUE, forward-book coverage. Writes fallback_donors.csv, fallback_coverage.csv.
    fallback    Scores the fallbacks (family donors, CONSTRAINTVALUE, no limit) against thin own history.
                Writes fallback_scores.csv.gz, fallback_summary.csv.
    benchmark   What a perfect RHS (the actual one) scores under the same rules. Writes benchmark_*.csv.

Definitions
    Test set      Constraints in a NOS outage set over the HISTORY window, after step1's exclusions and FCAS rule,
                  that are outage-only: every set that switched them on in the window is an outage set
                  (step1's outage_only_ids). Constraints also switched on by a standing set are system normal
                  and belong to step2's test.
    Forward book  Constraints in sets of NOS outages due in [FORWARD_FROM, FORWARD_TO), keeping only the latest
                  record of each resubmission chain and the statuses in KEEP_STATUSES (decision 6).
    Episode       A run of days with the constraint in dispatch, where gaps of up to EPISODE_GAP_DAYS whole days
                  don't split it. So an outage switched on 07:00-16:00 each day for a week is one episode, and so is
                  an outage paused over a weekend (otherwise hold-one-out trains on the other half of the same outage).
    RHS type      From the latest GENCONDATA version's GENERICCONSTRAINTRHS rows with SCOPE = 'DS': none = fixed,
                  only SPD_TYPE 'C' terms = constants, anything else = dynamic.
    RHS class     "constant" if the RHS type is fixed / constants and the RHS never varied in dispatch over the
                  history window, else "dynamic". Constant ones use their RHS exactly (method 1), so the profile tests
                  score only dynamic ones; scoring constants with them flatters every result.
    Test set      (in addition to the above) must have been in dispatch in the history window.
"""
import hashlib
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))   # repo root, so lib\ and the step scripts import
from lib import mms_queries as q
import outage_checks as oc
from lib import rhs_methods as rm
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
EPISODE_GAP_DAYS = 3                         # whole days without the constraint that still don't split an episode
EPISODE_BUCKETS = [(0, 0, "0"), (1, 1, "1"), (2, 3, "2-3"), (4, 9, "4-9"), (10, 10**9, "10+")]

HERE = Path(__file__).resolve().parents[1]    # repo root (this script is in analysis)
OUT_DIR = HERE / "outputs" / "analysis" / "outage_rhs_test"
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
    rhs = cached_csv("rhs_terms_v2", lambda: pd.concat(
        [q.run_query(f"SELECT GENCONID, EFFECTIVEDATE, VERSIONNO, TERMID, GROUPID, SPD_ID, SPD_TYPE, FACTOR, OPERATION, "
                     f"DEFAULTVALUE, PARAMETERTERM1, PARAMETERTERM2, PARAMETERTERM3 FROM mms.genericconstraintrhs "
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


FORMULA_COLS = ["TERMID", "GROUPID", "SPD_ID", "SPD_TYPE", "FACTOR", "OPERATION", "DEFAULTVALUE",
                "PARAMETERTERM1", "PARAMETERTERM2", "PARAMETERTERM3"]


def formula_change_dates():
    """{GENCONID: sorted EFFECTIVEDATEs where the RHS formula really changed}. A new version whose terms (including
    factors and operations) are identical to the previous version's is a version bump, not a change. The first
    version's date counts as a change, so episodes before it fall in their own group."""
    rhs = pd.read_csv(CACHE / "rhs_terms_v2.csv", parse_dates=["EFFECTIVEDATE"])
    rhs = rhs[rhs["VERSIONNO"] == rhs.groupby(["GENCONID", "EFFECTIVEDATE"])["VERSIONNO"].transform("max")]
    out = {}
    for g, d in rhs.groupby("GENCONID"):
        prev, dates = None, []
        for date, v in d.groupby("EFFECTIVEDATE"):
            sig = tuple(sorted(tuple(str(x) for x in r) for r in v[FORMULA_COLS].itertuples(index=False)))
            if sig != prev:
                dates.append(date)
            prev = sig
        out[g] = np.array(sorted(dates), dtype="datetime64[ns]")
    return out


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
    """Per constraint: days, hours in dispatch and binding, episodes (see EPISODE_GAP_DAYS), observed RHS range."""
    d = daily.sort_values(["CONSTRAINTID", "D"]).copy()
    new_run = d.groupby("CONSTRAINTID")["D"].diff().dt.days.fillna(99) > EPISODE_GAP_DAYS + 1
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
    varied = (pop["days_in_dispatch"] > 0) & ~pop["rhs_constant_seen"]
    pop["rhs_class"] = np.where(pop["rhs_type"].isin(["fixed", "constants"]) & ~varied, "constant", "dynamic")
    pop["episode_bucket"] = pop["n_episodes"].apply(bucket)

    sl = pd.read_csv(HERE / s1.OUTPUT_FILE) if (HERE / s1.OUTPUT_FILE).exists() else pd.DataFrame(columns=["GENCONID", "include"])
    pop["ticked_system_normal"] = pop["GENCONID"].isin(sl.loc[sl["include"].astype(str).str.lower() == "y", "GENCONID"])
    # outage_only_ids counts membership of any set version ever, so a constraint never in dispatch can be "outage_only"
    pop["in_test_set"] = ((pop["excluded"] == "") & (pop["kind"] == "outage_only") & pop["in_history_sets"]
                          & (pop["days_in_dispatch"] > 0))

    cols = ["GENCONID", "in_test_set", "in_forward_book", "kind", "excluded", "ticked_system_normal", "CONSTRAINTTYPE",
            "rhs_type", "rhs_class", "rhs_rows_older_version_only", "CONSTRAINTVALUE", "rhs_constant_seen", "rhs_min_seen", "rhs_max_seen",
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
        for rt, gg in [("all", g)] + list(g.groupby("rhs_class")):
            for b in [x[2] for x in EPISODE_BUCKETS]:
                gb = gg[gg["episode_bucket"] == b]
                rows.append({"group": group, "rhs_class": rt, "episodes": b, "constraints": len(gb),
                             "bound": int((gb["binding_hours"] > 0).sum()),
                             "bound_2plus_bound_episodes": int((gb["n_bound_episodes"] >= 2).sum()),
                             "invoked_hours": round(gb["invoked_hours"].sum()), "binding_hours": round(gb["binding_hours"].sum())})
    s = pd.DataFrame(rows)
    s.to_csv(OUT_DIR / "population_summary.csv", index=False)
    with pd.option_context("display.width", 200, "display.max_rows", 200):
        print(s[s["rhs_class"] == "all"].to_string(index=False))
        print("\nBy RHS class (all episode counts):")
        print(s.groupby(["group", "rhs_class"])[["constraints", "bound", "bound_2plus_bound_episodes", "binding_hours"]].sum().to_string())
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
    """Add EP (episode number, chronological), with the same EPISODE_GAP_DAYS rule as episodes()."""
    dates = np.sort(df_hh["date"].unique())
    ep = np.cumsum(np.r_[True, np.diff(dates).astype("timedelta64[D]").astype(int) > EPISODE_GAP_DAYS + 1])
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


HOLDOUT_TRAINING = {   # which other episodes a profile is built from
    "all": "every other episode, before or after (more data, but a build never has later episodes)",
    "prior": "only episodes before the held-out one (what a forward build has); the first episode can't be held out",
}


def holdout_one(args):
    genconid, sense, rhs_class = args
    df_hh = with_episodes(rm.prepare_half_hours(load_rhs(genconid)))
    eps = np.sort(df_hh["EP"].unique())
    if len(eps) < 2:
        return []
    ep_hours = df_hh[df_hh["lhs"].notna()].groupby("EP").size() * 0.5
    rows = []
    for training in HOLDOUT_TRAINING:
        eligible = eps if training == "all" else eps[1:]
        held = eligible[np.unique(np.linspace(0, len(eligible) - 1, min(MAX_HOLDOUTS, len(eligible))).round().astype(int))]
        # weight: scale the held-out hours back up to all eligible hours, so capping held-out episodes at
        # MAX_HOLDOUTS doesn't under-weight constraints with many episodes
        w = ep_hours.reindex(eligible).sum() / max(ep_hours.reindex(held).sum(), 1e-9)
        for e in held:
            train = df_hh[df_hh["EP"] != e] if training == "all" else df_hh[df_hh["EP"] < e]
            test = df_hh[df_hh["EP"] == e]
            for pool in HOD_POOLS:
                for stat in HOLDOUT_STATS:
                    r = raw_scores(hod_profile(train, pool, stat), test, sense)
                    rows.append({"GENCONID": genconid, "sense": sense, "rhs_class": rhs_class, "training": training,
                                 "episode": int(e), "n_episodes": len(eps), "weight": w, "test_start": test["date"].min(),
                                 "pool": pool, "stat": stat, **r})
    return rows


def holdout():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    t = pop[pop["in_test_set"] & (pop["n_bound_episodes"] >= 2)]
    jobs = list(zip(t["GENCONID"], t["CONSTRAINTTYPE"].fillna("<="), t["rhs_class"]))
    print(f"Hold-out test: {len(jobs)} constraints ({(t['rhs_class'] == 'dynamic').sum()} dynamic), "
          f"{len(HOD_POOLS)} pools x {len(HOLDOUT_STATS)} stats x {len(HOLDOUT_TRAINING)} trainings")
    t0, rows = time.time(), []
    with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
        for k, r in enumerate(ex.map(holdout_one, jobs, chunksize=4), 1):
            rows += r
            if k % 50 == 0:
                print(f"  {k}/{len(jobs)} ({(time.time() - t0) / 60:.1f} min)")
    sc = pd.DataFrame(rows)
    sc.to_csv(OUT_DIR / "holdout_scores.csv.gz", index=False)
    summarise_holdout(sc)


def weighted_totals(d, by):
    """Sums of the hour / MWh columns x weight, grouped, divided by HISTORY_YEARS (approximate hours per year), plus
    the shares that the conclusions rest on."""
    cols = RAW_KEYS + ["test_hours", "binding_hours"]
    x = d[cols].mul(d["weight"], axis=0)
    x[by] = d[by]
    g = x.groupby(by, sort=False)
    tr = (g[cols].sum(min_count=1) / HISTORY_YEARS).add_prefix("total_")
    tr["flow_cut_share"] = tr["total_flow_cut_hours"] / tr["total_test_hours"]
    tr["loose_binding_share"] = tr["total_loose_binding_hours"] / tr["total_binding_hours"]
    tr["bound_but_off_share"] = tr["total_bound_but_off_hours"] / tr["total_binding_hours"]
    tr["binding_ratio"] = tr["total_implied_binding_hours"] / tr["total_binding_hours"]
    gg = d.groupby(by, sort=False)
    tr["median_mae"] = gg["mae"].median()
    tr["n_constraints"] = gg["GENCONID"].nunique()
    tr["n_holdouts"] = gg.size()
    return tr.reset_index()


def summarise_holdout(sc):
    """Weighted totals across held-out episodes (constraints weigh by their switched-on hours).

    Only dynamic-RHS constraints go into the trade-off; constant ones (method 1, used exactly) are reported as a
    check that they score about zero. Equality constraints are left out: they bind every interval, so any profile
    "cuts flow" almost all the time whatever the statistic (holdout_equality.csv).
    """
    eq = sc[sc["sense"] == "="]
    if len(eq):
        weighted_totals(eq, ["training", "pool", "stat"]).to_csv(OUT_DIR / "holdout_equality.csv", index=False)
    sc = sc[sc["sense"] != "="]
    tr = weighted_totals(sc, ["rhs_class", "training", "pool", "stat"])
    tr.to_csv(OUT_DIR / "holdout_tradeoff.csv", index=False)
    print(f"Equality constraints reported separately: {eq['GENCONID'].nunique()}")
    s2.PRIMARY_METHOD = HOLDOUT_PRIMARY       # plot_tradeoff labels the P values of this pool
    for training in HOLDOUT_TRAINING:
        d = tr[(tr["rhs_class"] == "dynamic") & (tr["training"] == training)]
        s2.plot_tradeoff(d, OUT_DIR / f"holdout_tradeoff_dynamic_{training}.png")
    cols = ["rhs_class", "training", "pool", "stat", "flow_cut_share", "loose_binding_share", "bound_but_off_share",
            "binding_ratio", "median_mae", "n_constraints", "n_holdouts"]
    with pd.option_context("display.width", 220, "display.max_rows", 300):
        print(tr[tr["rhs_class"] == "dynamic"][cols].round(3).to_string(index=False))
        print("\nConstant-RHS check (hod_hh3):")
        print(tr[(tr["rhs_class"] == "constant") & (tr["pool"] == HOLDOUT_PRIMARY)][cols].round(3).to_string(index=False))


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
    t = pop[pop["in_test_set"] & (pop["n_bound_episodes"] >= 2) & (pop["CONSTRAINTTYPE"] != "=")
            & (pop["rhs_class"] == "dynamic")]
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
    # 2. Share of the spread in episode RHS level explained by signature. A plain R2 flatters: a signature seen in one
    #    episode only explains that episode perfectly. So two versions: adjusted R2, and R2 over repeated signatures only.
    e = ep.dropna(subset=["rhs_median"])
    e = e[e["signature"] != "(none)"]
    for label, data in [("adjusted R2, all episodes", e),
                        ("R2, repeated signatures only", e[e.groupby(["GENCONID", "signature"])["EP"].transform("size") >= 2])]:
        vals = []
        for g, d in data.groupby("GENCONID"):
            n, k = len(d), d["signature"].nunique()
            x = d["rhs_median"]
            tot = ((x - x.mean()) ** 2).sum()
            if k < 2 or tot <= 0 or (label.startswith("adjusted") and n - k < 1):
                continue
            within = d.groupby("signature")["rhs_median"].transform(lambda v: v - v.mean()).pow(2).sum()
            r2 = 1 - within / tot
            vals.append(1 - (1 - r2) * (n - 1) / (n - k) if label.startswith("adjusted") else r2)
        if vals:
            print(f"Spread of episode median RHS explained by signature, {label}: mean {np.mean(vals):.0%}, "
                  f"median {np.median(vals):.0%} over {len(vals)} constraints")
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


# =============================================================================
# STAGE: VARIANTS
# Dynamic-RHS constraints only; pool hod_hh3. Held-out episodes need at least one earlier episode. Two things vary:
#   swamp handling  "mix": percentile of all values (the hold-out stage's method; switched-off values vote).
#                   "split_<theta>": on/off and level decided apart. On if the (weighted) share of real values in the
#                   pool is >= theta, with level = percentile of the real values only; otherwise the off value
#                   (median of the switched-off values).
#   training        Built from earlier episodes only (what a forward build has), except "all" (every other episode,
#                   for reference). "prior_all": every earlier episode. "version": earlier episodes under the same
#                   RHS formula (a version whose terms, factors and operations didn't change is the same formula).
#                   "season": earlier episodes in the same season. "season_w": every earlier episode, weighted 4 / 2 / 1
#                   for same / adjacent / opposite season. "prior_<k>": the k most recent earlier episodes (learning
#                   curve).
# Switched off = |RHS| >= step2's SWAMP_MW (in this population such intervals bound in 38 of 1.7M intervals).
# =============================================================================
VARIANT_STATS = ["p25", "p40", "p50", "p75"]
SWAMP_OPTIONS = ["mix", "split_0", "split_0.25", "split_0.5", "split_0.75"]
PRIOR_KS = [1, 2, 4, 8]
SEASON_OF_MONTH = {12: 0, 1: 0, 2: 0, 3: 1, 4: 1, 5: 1, 6: 2, 7: 2, 8: 2, 9: 3, 10: 3, 11: 3}
SEASON_WEIGHTS = {0: 4, 1: 2, 2: 1}            # by season distance (0 = same, 2 = opposite); integers, used as repeats
VARIANT_POOLS = ["hod_hh3", "hod_4h", "hod_flat"]   # empty half-hours fall back along this chain


def split_profile(rhs, hh, rep, stat, swamp):
    """48 values for one (training set, stat, swamp option). rhs / hh / rep are arrays for the training half-hours;
    rep is an integer repeat count (weights), so weighted percentiles match np.percentile exactly when all are equal."""
    q = rm.percentile_of(stat)
    theta = None if swamp == "mix" else float(swamp.split("_")[1])
    off = np.abs(rhs) >= s2.SWAMP_MW
    by_hh = {}
    for h in range(1, 49):
        m = hh == h
        by_hh[h] = (rhs[m], off[m], rep[m])
    vals = [np.nan] * 48
    for pool in VARIANT_POOLS:
        for h in range(1, 49):
            if not np.isnan(vals[h - 1]):
                continue
            parts = [by_hh[k] for k in HOD_POOLS[pool](h) if len(by_hh[k][0])]
            if not parts:
                continue
            v = np.concatenate([p[0] for p in parts])
            o = np.concatenate([p[1] for p in parts])
            r = np.concatenate([p[2] for p in parts])
            if theta is None:
                vals[h - 1] = float(np.percentile(np.repeat(v, r), q))
                continue
            share_real = r[~o].sum() / r.sum()
            if (~o).any() and share_real >= theta:
                vals[h - 1] = float(np.percentile(np.repeat(v[~o], r[~o]), q))
            else:
                vals[h - 1] = float(np.median(v[o]))
    return vals


def profile_frame(vals):
    return pd.DataFrame({"month": np.repeat(np.arange(1, 13), 48), "hh": np.tile(np.arange(1, 49), 12),
                         "value": np.tile(vals, 12)})


def variants_one(args):
    genconid, sense, vdates = args
    df_hh = with_episodes(rm.prepare_half_hours(load_rhs(genconid)))
    ep = df_hh.groupby("EP")["date"].min().rename("start").reset_index()
    ep["season"] = ep["start"].dt.month.map(SEASON_OF_MONTH)
    ep["version"] = (np.searchsorted(vdates, ep["start"].values, side="right") if len(vdates) else 0)
    eps = ep["EP"].to_numpy()
    switching = bool((np.abs(df_hh["rhs"]) >= s2.SWAMP_MW).any() and (np.abs(df_hh["rhs"]) < s2.SWAMP_MW).any())
    if len(eps) < 2:
        return []
    eligible = eps[1:]                      # every selection except "all" needs at least one earlier episode
    held = eligible[np.unique(np.linspace(0, len(eligible) - 1, min(MAX_HOLDOUTS, len(eligible))).round().astype(int))]
    ep_hours = df_hh[df_hh["lhs"].notna()].groupby("EP").size() * 0.5
    weight = ep_hours.reindex(eligible).sum() / max(ep_hours.reindex(held).sum(), 1e-9)
    rhs_all, hh_all, ep_all = df_hh["rhs"].to_numpy(), df_hh["hh"].to_numpy(), df_hh["EP"].to_numpy()
    rows = []
    for e in held:
        me = ep[ep["EP"] == e].iloc[0]
        others = ep[ep["EP"] != e]
        prior = ep[ep["EP"] < e]            # EP is chronological
        dist = (prior["season"] - me["season"]).abs()
        dist = np.minimum(dist, 4 - dist)
        selections = {"all": (others["EP"], None),
                      "prior_all": (prior["EP"], None),
                      "version": (prior.loc[prior["version"] == me["version"], "EP"], None),
                      "season": (prior.loc[dist == 0, "EP"], None),
                      "season_w": (prior["EP"], dict(zip(prior["EP"], dist.map(SEASON_WEIGHTS))))}
        for k in PRIOR_KS:
            if len(prior) >= k:
                selections[f"prior_{k}"] = (prior["EP"].tail(k), None)
        test = df_hh[df_hh["EP"] == e]
        for sel, (train_eps, wmap) in selections.items():
            if len(train_eps) == 0:
                continue
            m = np.isin(ep_all, train_eps.to_numpy())
            rep = (pd.Series(ep_all[m]).map(wmap).to_numpy().astype(int) if wmap else np.ones(m.sum(), dtype=int))
            for swamp in SWAMP_OPTIONS:
                for stat in VARIANT_STATS:
                    prof = profile_frame(split_profile(rhs_all[m], hh_all[m], rep, stat, swamp))
                    r = raw_scores(prof, test, sense)
                    rows.append({"GENCONID": genconid, "sense": sense, "switching": switching, "episode": int(e),
                                 "n_prior": len(prior), "weight": weight, "selection": sel,
                                 "n_train_episodes": len(train_eps), "swamp": swamp, "stat": stat, **r})
    return rows


def variants():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    t = pop[pop["in_test_set"] & (pop["n_bound_episodes"] >= 2) & (pop["CONSTRAINTTYPE"] != "=")
            & (pop["rhs_class"] == "dynamic")]
    vd = formula_change_dates()
    jobs = [(g, s, vd.get(g, np.array([], dtype="datetime64[ns]"))) for g, s in zip(t["GENCONID"], t["CONSTRAINTTYPE"].fillna("<="))]
    print(f"Variants: {len(jobs)} dynamic-RHS constraints")
    t0, rows = time.time(), []
    with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
        for k, r in enumerate(ex.map(variants_one, jobs, chunksize=2), 1):
            rows += r
            if k % 50 == 0:
                print(f"  {k}/{len(jobs)} ({(time.time() - t0) / 60:.1f} min)")
    sc = pd.DataFrame(rows)
    sc.to_csv(OUT_DIR / "variants_scores.csv.gz", index=False)
    summarise_variants(sc)


SHARE_COLS = ["test_hours", "binding_hours", "flow_cut_hours", "flow_cut_swamped_hours", "bound_but_off_hours",
              "loose_binding_hours", "implied_binding_hours"]


def shares(d):
    """Weighted shares (weight scales held-out hours back up to each constraint's eligible hours)."""
    s = d[SHARE_COLS].mul(d["weight"], axis=0).sum()
    return {"n_holdouts": len(d), "n_constraints": d["GENCONID"].nunique(), "test_hours": round(s["test_hours"]),
            "flow_cut": s["flow_cut_hours"] / s["test_hours"], "loose_binding": s["loose_binding_hours"] / s["binding_hours"],
            "bound_but_off": s["bound_but_off_hours"] / s["binding_hours"],
            "flow_cut_while_off": s["flow_cut_swamped_hours"] / s["test_hours"],
            "binding_ratio": s["implied_binding_hours"] / s["binding_hours"]}


def summarise_variants(sc):
    keys = ["GENCONID", "episode"]
    out = []
    # A. swamp options, for the realistic training (prior_all) and for "all": every constraint, and the switching ones
    for group, d in [("all dynamic", sc), ("switching only", sc[sc["switching"]])]:
        for sel in ["prior_all", "all"]:
            for (swamp, stat), g in d[d["selection"] == sel].groupby(["swamp", "stat"]):
                out.append({"table": "A swamp", "group": group, "selection": sel, "swamp": swamp, "stat": stat, **shares(g)})
    # B. training selections against prior_all, only on held-out episodes where the selection exists and uses fewer
    #    episodes than prior_all (otherwise it is prior_all and dilutes the difference). season_w always differs.
    base_n = sc[sc["selection"] == "prior_all"].drop_duplicates(keys).set_index(keys)["n_train_episodes"]
    for sel in ["version", "season", "season_w"]:
        d_sel = sc[sc["selection"] == sel]
        n = d_sel.drop_duplicates(keys).set_index(keys)["n_train_episodes"]
        have = n[(n < base_n.reindex(n.index)) | (sel == "season_w")].reset_index()[keys]
        for name in [sel, "prior_all"]:
            d = sc[sc["selection"] == name].merge(have, on=keys)
            for (swamp, stat), g in d.groupby(["swamp", "stat"]):
                out.append({"table": "B training", "group": f"where {sel} differs from prior_all", "selection": name,
                            "swamp": swamp, "stat": stat, **shares(g)})
    # C. learning curve: for each depth T, held-out episodes with at least T earlier episodes, every k <= T compared
    #    on the same episodes (T = 8 alone would keep only late episodes of long-history constraints)
    for T in PRIOR_KS[1:]:
        lc = sc[sc["n_prior"] >= T]
        sels = [f"prior_{k}" for k in PRIOR_KS if k <= T] + ["prior_all"]
        for (sel, swamp, stat), g in lc[lc["selection"].isin(sels)].groupby(["selection", "swamp", "stat"]):
            out.append({"table": "C learning curve", "group": f"n_prior >= {T}", "selection": sel, "swamp": swamp,
                        "stat": stat, **shares(g)})
    s = pd.DataFrame(out)
    s.to_csv(OUT_DIR / "variants_summary.csv", index=False)
    cols = ["group", "selection", "swamp", "stat", "n_holdouts", "n_constraints", "flow_cut", "loose_binding",
            "bound_but_off", "flow_cut_while_off", "binding_ratio"]
    with pd.option_context("display.width", 240, "display.max_rows", 500):
        a = s[s["table"] == "A swamp"]
        print("\n=== A swamp handling (all stats) ===")
        print(a[cols].round(3).to_string(index=False))
        for tname in ["B training", "C learning curve"]:
            d = s[(s["table"] == tname) & s["swamp"].isin(["mix", "split_0.25"]) & s["stat"].isin(["p25", "p40"])]
            print(f"\n=== {tname} (mix and split_0.25; P25, P40) ===")
            print(d[cols].round(3).to_string(index=False))


# =============================================================================
# STAGE: FALLBACK_PREP
# Inputs for the fallbacks used when a constraint has too little history of its own:
#   (a) family: the constraint with downloaded history whose LHS is most similar (cosine >= step1b's DUP_COSINE,
#       same sense). Cosine ignores scale, so a scale factor is also kept: the least-squares multiple of the donor's
#       LHS vector that best matches this one (donor RHS x scale is the candidate RHS).
#   (b) CONSTRAINTVALUE, unless it is a placeholder (0, or |value| >= SWAMP_MW).
#   (c) "no limit", flagged for review.
# Writes fallback_donors.csv (every non-excluded constraint) and fallback_coverage.csv (forward book).
# =============================================================================
def lhs_vectors(terms, ids, cols=None):
    t = terms[terms["GENCONID"].isin(ids)].copy()
    t["key"] = t["TERM_TYPE"] + ":" + t["TERM_ID"].astype(str)
    v = t.pivot_table(index="GENCONID", columns="key", values="FACTOR", aggfunc="sum")
    return v.reindex(index=ids, columns=cols if cols is not None else v.columns).fillna(0.0)


def is_real(rhs, no_limit):
    """A real limit: not "no limit", not switched off (|RHS| >= SWAMP_MW) and not about 0 (|RHS| < FLOW_TOLERANCE_MW:
    the "unit held at zero" placeholder of inverter / status-switched constraints, stored as 0 or e.g. 0.001)."""
    return ~no_limit & (np.abs(rhs) < s2.SWAMP_MW) & (np.abs(rhs) >= s2.FLOW_TOLERANCE_MW)


def _real_half_hours(path):
    df_hh = rm.prepare_half_hours(pd.read_csv(path, parse_dates=["SETTLEMENTDATE"]))
    return int(is_real(df_hh["rhs"].to_numpy(), df_hh["no_limit"].to_numpy()).sum())


def donor_real_hours():
    """Per constraint with downloaded data: half-hours with a real RHS (is_real) over the whole history. Constraints
    with none (e.g. an inverter limit that is only ever 0 or 9,999.999) are never used as donors."""
    def fetch():
        paths = sorted(RHS_DIR.glob("*.csv"))
        with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
            n = list(ex.map(_real_half_hours, paths, chunksize=8))
        return pd.DataFrame({"file": [p.stem for p in paths], "real_half_hours": n})
    d = cached_csv("donor_real_hours", fetch)
    return dict(zip(d["file"], d["real_half_hours"]))


def lhs_region(genconid):
    """Region letter from the constraint ID (AEMO naming guidelines: first character N / Q / S / T / V, or another
    letter for non-regional constraints)."""
    return str(genconid)[:1]


def family_candidates(ok, terms, ids):
    """Every family donor for each constraint in ids: (GENCONID, donor, cosine, scale, donor_hours, n_terms),
    cosine >= step1b's DUP_COSINE, same sense, never itself.
    Donors = every non-excluded constraint with downloaded 5-minute data that has at least one real RHS half-hour
    (donor_real_hours; not download_ids(pop), which depends on the current episode counts).
    A target with a single-term LHS matches every constraint on that element with cosine 1, wherever the outage is,
    so its donors must also be in the same region (lhs_region). n_terms = the target's LHS term count.
    Ordering here is by cosine only; the fallback stage breaks ties by each donor's history before the held-out
    episode (a build uses all of its history). Returns (candidates, donors)."""
    import step1b_compare_rankings as s1b
    real = donor_real_hours()
    donors = sorted(g for g in ok["GENCONID"] if rhs_file(g).exists() and real.get(rhs_file(g).stem, 0) > 0)
    k = terms["TERM_TYPE"] + ":" + terms["TERM_ID"].astype(str)
    keys = sorted(set(k[terms["GENCONID"].isin(ids) | terms["GENCONID"].isin(donors)]))   # union of both sides' terms
    va = lhs_vectors(terms, ids, keys).to_numpy()
    vd = lhs_vectors(terms, donors, keys).to_numpy()
    na, nd = np.linalg.norm(va, axis=1), np.linalg.norm(vd, axis=1)
    dot = va @ vd.T
    cos = np.divide(dot, na[:, None] * nd[None, :], out=np.zeros_like(dot), where=(na[:, None] * nd[None, :]) > 0)
    scale = np.divide(dot, (nd ** 2)[None, :], out=np.full_like(dot, np.nan), where=(nd ** 2)[None, :] > 0)
    sense = ok.set_index("GENCONID")["CONSTRAINTTYPE"]
    d_sense = sense.reindex(donors).to_numpy()
    hours = ok.set_index("GENCONID")["invoked_hours"].reindex(donors).to_numpy()
    d_arr = np.array(donors)
    d_region = np.array([lhs_region(d) for d in donors])
    n_terms = (va != 0).sum(axis=1)
    rows = []
    for i, g in enumerate(ids):
        c = cos[i].copy()
        c[d_arr == g] = -1                                # never its own donor
        c[d_sense != sense[g]] = -1
        if n_terms[i] == 1:
            c[d_region != lhs_region(g)] = -1
        for j in np.where(c >= s1b.DUP_COSINE)[0]:
            rows.append((g, donors[j], c[j], scale[i, j], hours[j], int(n_terms[i])))
    cand = pd.DataFrame(rows, columns=["GENCONID", "donor", "cosine", "scale", "donor_hours", "n_terms"])
    cand = cand.sort_values(["GENCONID", "cosine", "donor_hours"], ascending=[True, False, False]).reset_index(drop=True)
    return cand, donors


def fallback_prep():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    ok = pop[pop["excluded"].isna() | (pop["excluded"] == "")].copy()
    terms = pd.read_csv(CACHE / "lhs_terms.csv")
    ids = ok["GENCONID"].tolist()
    cand, donors = family_candidates(ok, terms, ids)
    n_cand = cand.groupby("GENCONID").size()
    best = cand.drop_duplicates("GENCONID").set_index("GENCONID")
    rows = []
    for g in ids:
        if g not in best.index:
            rows.append({"GENCONID": g, "n_donors": 0})
            continue
        b = best.loc[g]
        rows.append({"GENCONID": g, "n_donors": int(n_cand[g]), "donor": b["donor"], "cosine": round(b["cosine"], 4),
                     "scale": round(b["scale"], 4), "donor_hours": b["donor_hours"],
                     "exact_lhs": bool(b["cosine"] > 0.9999 and abs(b["scale"] - 1) < 1e-6)})
    fam = pd.DataFrame(rows)
    ok = ok.merge(fam, on="GENCONID", how="left")
    cv = pd.to_numeric(ok["CONSTRAINTVALUE"], errors="coerce")
    ok["constraintvalue_usable"] = cv.notna() & (cv != 0) & (cv.abs() < s2.SWAMP_MW)
    has_lhs = ok["GENCONID"].isin(terms["GENCONID"])
    ok["has_lhs_terms"] = has_lhs
    ok.to_csv(OUT_DIR / "fallback_donors.csv", index=False,
              columns=["GENCONID", "in_test_set", "in_forward_book", "CONSTRAINTTYPE", "rhs_type", "rhs_class", "n_episodes",
                       "n_bound_episodes", "invoked_hours", "has_lhs_terms", "n_donors", "donor", "cosine", "scale",
                       "exact_lhs", "donor_hours", "CONSTRAINTVALUE", "constraintvalue_usable"])

    # Coverage of the forward book, for a few possible minimum-history settings (decided after the learning curve)
    f = ok[ok["in_forward_book"]]
    out = []
    for min_ep in [1, 2, 4, 8]:
        const = f["rhs_class"] == "constant"
        own = ~const & (f["n_episodes"] >= min_ep)
        fam_ok = ~const & ~own & (f["n_donors"].fillna(0) > 0)
        cv_ok = ~const & ~own & ~fam_ok & f["constraintvalue_usable"]
        none = ~const & ~own & ~fam_ok & ~cv_ok
        for name, m in [("1 constant RHS", const), ("2 own history", own), ("3a family", fam_ok),
                        ("3b CONSTRAINTVALUE", cv_ok), ("3c no limit", none)]:
            out.append({"min_episodes": min_ep, "method": name, "constraints": int(m.sum()),
                        "bound_last_24m": int((m & (f["binding_hours"] > 0)).sum()),
                        "binding_hours_24m": round(f.loc[m, "binding_hours"].sum())})
    cov = pd.DataFrame(out)
    cov.to_csv(OUT_DIR / "fallback_coverage.csv", index=False)
    print(f"Donor pool: {len(donors)} constraints with downloaded history. Non-excluded constraints: {len(ok)}, "
          f"with a family donor: {(ok['n_donors'].fillna(0) > 0).sum()} (exact same LHS: {ok['exact_lhs'].fillna(False).astype(bool).sum()}), "
          f"no LHS terms: {(~has_lhs).sum()}")
    print(f"CONSTRAINTVALUE usable: {ok['constraintvalue_usable'].sum()} of {len(ok)}")
    print(cov.pivot(index="method", columns="min_episodes", values="constraints").to_string())


# =============================================================================
# STAGE: FALLBACK
# How good are the fallbacks, compared with thin own history? On the hold-out constraints (dynamic, bound in 2+
# episodes, not equality), every episode after the first is held out (as variants, capped at MAX_HOLDOUTS) and scored
# with profiles built as if the constraint's own history were missing:
#   donor_best    the best family donor with real RHS data before the held-out episode (highest cosine, then most
#                 real half-hours before it)
#   donor_median  per half-hour, the median of the profiles of the best MAX_DONORS such donors. With an even count
#                 the tighter of the two middle values is taken, so the result is always one donor's value (a plain
#                 median of a real limit and an "off" value would be a meaningless number in between).
#   donor_median_loose  the same, but the looser of the two middle values (to show what the tie rule costs)
#   donor_pooled  one profile from all those donors' half-hours together
#   cv            CONSTRAINTVALUE, flat, where it is not a placeholder
#   no_limit      no limit at all
# and with own history: own_1 / own_2 (the last 1 / 2 earlier episodes), own_all (every earlier episode).
# Donor data is only used from before the held-out episode starts (a build has nothing later). Donor RHS is multiplied
# by the LHS scale factor, real values only: "off" and "no limit" values stay as they are.
# Chosen settings: hod_hh3, P40, swamped values mixed in (Blake, 2026-12-03). For ">=" constraints the tight side
# is a HIGH RHS, so the statistic is mirrored (P40 -> P60) and "no limit" is -NO_LIMIT_VALUE (Blake, 2026-12-03).
# =============================================================================
FALLBACK_POOL = "hod_hh3"
FALLBACK_STAT = "p40"
MAX_DONORS = 20                 # best-first, after the date filter; bounds run time (median candidates about 14)
FALLBACK_METHODS = ["own_1", "own_2", "own_all", "donor_best", "donor_median", "donor_median_loose", "donor_pooled", "cv", "no_limit"]


def sense_stat(stat, sense):
    """The statistic on the tight side for this sense: "pNN" for "<=", "p(100-NN)" for ">=" (a high RHS is tight)."""
    if sense == ">=" and stat.startswith("p"):
        return f"p{100 - rm.percentile_of(stat):g}"
    return stat


def sense_no_limit(df_hh, sense):
    """prepare_half_hours stores "no limit" as +NO_LIMIT_VALUE, which is the tightest possible limit for ">="."""
    if sense == ">=":
        df_hh = df_hh.copy()
        df_hh.loc[df_hh["no_limit"], "rhs"] = -rm.NO_LIMIT_VALUE
    return df_hh


def flat_profile(v):
    return profile_frame([float(v)] * 48)


def fallback_one(args):
    genconid, sense, cv, cands, n_terms = args
    stat = sense_stat(FALLBACK_STAT, sense)
    tight = np.max if sense == ">=" else np.min
    df_hh = sense_no_limit(with_episodes(rm.prepare_half_hours(load_rhs(genconid))), sense)
    eps = np.sort(df_hh["EP"].unique())
    if len(eps) < 2:
        return []
    eligible = eps[1:]
    held = eligible[np.unique(np.linspace(0, len(eligible) - 1, min(MAX_HOLDOUTS, len(eligible))).round().astype(int))]
    ep_hours = df_hh[df_hh["lhs"].notna()].groupby("EP").size() * 0.5
    weight = ep_hours.reindex(eligible).sum() / max(ep_hours.reindex(held).sum(), 1e-9)
    donors = []                                   # every candidate (no cap yet: the cap comes after the date filter)
    for d, cosine, scale in cands:
        dh = sense_no_limit(rm.prepare_half_hours(load_rhs(d))[["date", "hh", "rhs", "no_limit"]], sense)
        real = is_real(dh["rhs"].to_numpy(), dh["no_limit"].to_numpy())
        dh.loc[real, "rhs"] = dh.loc[real, "rhs"] * scale
        donors.append((d, cosine, dh.assign(real=real)))
    rows = []
    for e in held:
        test = df_hh[df_hh["EP"] == e]
        start = test["date"].min()
        prior_eps = eps[eps < e]
        profs = {"own_all": hod_profile(df_hh[df_hh["EP"] < e], FALLBACK_POOL, stat),
                 "own_1": hod_profile(df_hh[df_hh["EP"] == prior_eps[-1]], FALLBACK_POOL, stat),
                 "no_limit": flat_profile(-rm.NO_LIMIT_VALUE if sense == ">=" else rm.NO_LIMIT_VALUE)}
        if len(prior_eps) >= 2:
            profs["own_2"] = hod_profile(df_hh[df_hh["EP"].isin(prior_eps[-2:])], FALLBACK_POOL, stat)
        if pd.notna(cv):
            profs["cv"] = flat_profile(cv)
        # donors with real data before the held-out episode, best first: cosine, then real half-hours before it
        avail = []
        for d, cosine, dh in donors:
            t = dh[dh["date"] < start]
            n_real = int(t["real"].sum())
            if n_real:
                avail.append((-cosine, -n_real, d, t))
        avail = sorted(avail, key=lambda x: x[:3])[:MAX_DONORS]
        if avail:
            dprofs = [hod_profile(t, FALLBACK_POOL, stat) for *_, t in avail]
            profs["donor_best"] = dprofs[0]
            v = np.sort(np.vstack([p["value"].to_numpy() for p in dprofs]), axis=0)
            middle = np.vstack([v[(len(v) - 1) // 2], v[len(v) // 2]])     # the same row twice when the count is odd
            profs["donor_median"] = dprofs[0].assign(value=tight(middle, axis=0))
            profs["donor_median_loose"] = dprofs[0].assign(value=(np.min if sense == ">=" else np.max)(middle, axis=0))
            profs["donor_pooled"] = hod_profile(pd.concat([t for *_, t in avail]), FALLBACK_POOL, stat)
        for method, prof in profs.items():
            r = raw_scores(prof, test, sense)
            rows.append({"GENCONID": genconid, "sense": sense, "n_lhs_terms": n_terms, "episode": int(e),
                         "n_prior": len(prior_eps), "weight": weight, "method": method, "n_donors": len(cands),
                         "n_donors_avail": len(avail), "best_donor": avail[0][2] if avail else None, **r})
    return rows


def fallback():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    ok = pop[pop["excluded"].isna() | (pop["excluded"] == "")].copy()
    t = ok[ok["in_test_set"] & (ok["n_bound_episodes"] >= 2) & (ok["CONSTRAINTTYPE"] != "=") & (ok["rhs_class"] == "dynamic")]
    terms = pd.read_csv(CACHE / "lhs_terms.csv")
    cand, _ = family_candidates(ok, terms, t["GENCONID"].tolist())
    dl = {g: list(zip(c["donor"], c["cosine"], c["scale"])) for g, c in cand.groupby("GENCONID")}
    nt = (terms["TERM_TYPE"] + ":" + terms["TERM_ID"].astype(str)).groupby(terms["GENCONID"]).nunique()
    cv = pd.to_numeric(t["CONSTRAINTVALUE"], errors="coerce")
    cv = cv.where(cv.notna() & (cv != 0) & (cv.abs() < s2.SWAMP_MW))      # placeholder rule as fallback_prep
    jobs = [(g, s, v, dl.get(g, []), int(nt.get(g, 0)))
            for g, s, v in zip(t["GENCONID"], t["CONSTRAINTTYPE"].fillna("<="), cv)]
    print(f"Fallback test: {len(jobs)} dynamic constraints; with a family donor: {sum(1 for j in jobs if j[3])}; "
          f"usable CONSTRAINTVALUE: {int(cv.notna().sum())}; single-term LHS: {sum(1 for j in jobs if j[4] == 1)}")
    t0, rows = time.time(), []
    with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
        for k, r in enumerate(ex.map(fallback_one, jobs, chunksize=2), 1):
            rows += r
            if k % 50 == 0:
                print(f"  {k}/{len(jobs)} ({(time.time() - t0) / 60:.1f} min)")
    sc = pd.DataFrame(rows)
    sc.to_csv(OUT_DIR / "fallback_scores.csv.gz", index=False)
    summarise_fallback(sc)


def summarise_fallback(sc):
    """Each comparison is on the held-out episodes where every method in it exists, so all are scored on the same hours.
    Reported for all constraints, then split by single-term / multi-term LHS (single-term donors are weaker)."""
    keys = ["GENCONID", "episode"]
    have = sc.groupby(keys + ["method"]).size().unstack("method").reindex(columns=FALLBACK_METHODS).notna()
    first = sc.drop_duplicates(keys).set_index(keys).reindex(have.index)
    comparisons = {
        "A: donor exists": ["own_1", "own_all", "donor_best", "donor_median", "donor_median_loose", "donor_pooled", "no_limit"],
        "B: donor and CONSTRAINTVALUE exist": ["own_1", "own_all", "donor_best", "donor_median", "donor_median_loose", "cv", "no_limit"],
        "C: CONSTRAINTVALUE exists, no donor with data before the episode": ["own_1", "own_all", "cv", "no_limit"],
        "D: 2+ earlier episodes and a donor": ["own_1", "own_2", "own_all", "donor_best", "donor_median",
                                               "donor_median_loose", "donor_pooled"],
    }
    subsets = {"all": np.ones(len(have), bool), "single-term LHS": (first["n_lhs_terms"] == 1).to_numpy(),
               "multi-term LHS": (first["n_lhs_terms"] > 1).to_numpy()}
    out = []
    for subset, sm in subsets.items():
        for name, methods in comparisons.items():
            m = have[methods].all(axis=1).to_numpy() & sm
            if name.startswith("C"):
                m &= ~have["donor_best"].to_numpy()
            if name.startswith("D"):
                m &= (first["n_prior"] >= 2).to_numpy()
            idx = have.index[m].to_frame(index=False)
            if idx.empty:
                continue
            for method in methods:
                d = sc[sc["method"] == method].merge(idx, on=keys)
                out.append({"subset": subset, "comparison": name, "method": method, **shares(d),
                            "median_mae": d["mae"].median()})
    s = pd.DataFrame(out)
    s.to_csv(OUT_DIR / "fallback_summary.csv", index=False)
    held = sc.drop_duplicates(keys)
    print(f"Held-out episodes: {len(held)} over {held['GENCONID'].nunique()} constraints; with a donor available: "
          f"{(held['n_donors_avail'] > 0).mean():.0%}; with usable CONSTRAINTVALUE: "
          f"{have['cv'].mean():.0%}")
    th = sc.groupby(keys)["test_hours"].nunique()
    print(f"Check: held-out episodes with differing test_hours across methods: {int((th > 1).sum())}")
    cols = ["subset", "comparison", "method", "n_holdouts", "n_constraints", "flow_cut", "loose_binding", "bound_but_off",
            "flow_cut_while_off", "binding_ratio", "median_mae"]
    with pd.option_context("display.width", 260, "display.max_rows", 300, "display.max_colwidth", 40):
        print(s[cols].round(3).to_string(index=False))


# =============================================================================
# STAGE: BENCHMARK
# What does a PERFECT RHS score? The actual half-hourly RHS is scored as if it were the profile, on the same
# held-out episodes as variants / fallback (every episode after the first, capped at MAX_HOLDOUTS, same weights), with
# score_profile's rules: implied binding = half-hour MEAN flow within FLOW_TOLERANCE_MW of the limit; actually bound =
# ANY 5-minute interval in the half-hour with a non-zero marginal value. Because the RHS and flow move within a
# half-hour, a perfect RHS does not score a binding ratio of 1, and the profile results should be read against this.
# The same count at 5-minute resolution (flow within tolerance of that interval's RHS vs bound in that interval) shows
# how much of the gap is the half-hour averaging.
# =============================================================================
def benchmark_one(args):
    genconid, sense, rhs_class = args
    raw = load_rhs(genconid)
    df_hh = with_episodes(rm.prepare_half_hours(raw))
    eps = np.sort(df_hh["EP"].unique())
    if len(eps) < 2:
        return []
    eligible = eps[1:]
    held = eligible[np.unique(np.linspace(0, len(eligible) - 1, min(MAX_HOLDOUTS, len(eligible))).round().astype(int))]
    ep_hours = df_hh[df_hh["lhs"].notna()].groupby("EP").size() * 0.5
    weight = ep_hours.reindex(eligible).sum() / max(ep_hours.reindex(held).sum(), 1e-9)
    tol = s2.FLOW_TOLERANCE_MW
    # 5-minute rows, labelled with the half-hour date the same way as prepare_half_hours
    r5 = raw.assign(RHS=pd.to_numeric(raw["RHS"], errors="coerce"), LHS=pd.to_numeric(raw["LHS"], errors="coerce"))
    r5 = r5.dropna(subset=["RHS", "LHS"])
    r5 = r5[r5["RHS"].abs() < SENTINEL]
    r5["date"] = (r5["SETTLEMENTDATE"] - pd.Timedelta(minutes=5)).dt.normalize()
    r5["EP"] = r5["date"].map(df_hh.drop_duplicates("date").set_index("date")["EP"])
    rows = []
    for e in held:
        m = df_hh[(df_hh["EP"] == e) & df_hh["lhs"].notna()]
        x = r5[r5["EP"] == e]
        if sense == ">=":
            implied, cut = m["lhs"] <= m["rhs"] + tol, m["lhs"] < m["rhs"] - tol
            implied5 = x["LHS"] <= x["RHS"] + tol
        else:
            implied, cut = m["lhs"] >= m["rhs"] - tol, m["lhs"] > m["rhs"] + tol
            implied5 = x["LHS"] >= x["RHS"] - tol
        implied &= ~m["no_limit"]
        cut &= ~m["no_limit"]
        bound5 = x["MARGINALVALUE"] != 0
        rows.append({"GENCONID": genconid, "sense": sense, "rhs_class": rhs_class, "episode": int(e), "weight": weight,
                     "test_hours": len(m) * 0.5, "binding_hours": m["binding_hh"].sum() * 0.5,
                     "implied_binding_hours": implied.sum() * 0.5, "flow_cut_hours": cut.sum() * 0.5,
                     "implied_and_bound_hours": (implied & m["binding_hh"]).sum() * 0.5,
                     "bound_5min_hours": bound5.sum() / 12, "implied_5min_hours": implied5.sum() / 12})
    return rows


def benchmark():
    pop = pd.read_csv(OUT_DIR / "population.csv")
    t = pop[pop["in_test_set"] & (pop["n_bound_episodes"] >= 2) & (pop["CONSTRAINTTYPE"] != "=")]
    jobs = list(zip(t["GENCONID"], t["CONSTRAINTTYPE"].fillna("<="), t["rhs_class"]))
    print(f"Perfect-RHS benchmark: {len(jobs)} constraints ({(t['rhs_class'] == 'dynamic').sum()} dynamic)")
    rows = []
    with ProcessPoolExecutor(HOLDOUT_WORKERS) as ex:
        for r in ex.map(benchmark_one, jobs, chunksize=4):
            rows += r
    sc = pd.DataFrame(rows)
    sc.to_csv(OUT_DIR / "benchmark_scores.csv.gz", index=False)
    cols = [c for c in sc.columns if c.endswith("_hours")]
    out = []
    for cls, d in sc.groupby("rhs_class"):
        s = d[cols].mul(d["weight"], axis=0).sum()
        per = d.groupby("GENCONID")[cols].sum()
        per = per[per["binding_hours"] > 0]
        per5 = d.groupby("GENCONID")[cols].sum()
        per5 = per5[per5["bound_5min_hours"] > 0]
        out.append({"rhs_class": cls, "n_constraints": d["GENCONID"].nunique(), "n_holdouts": len(d),
                    "binding_ratio": s["implied_binding_hours"] / s["binding_hours"],
                    "binding_ratio_median": (per["implied_binding_hours"] / per["binding_hours"]).median(),
                    "flow_cut_share": s["flow_cut_hours"] / s["test_hours"],
                    "bound_and_implied_share": s["implied_and_bound_hours"] / s["binding_hours"],
                    "binding_ratio_5min": s["implied_5min_hours"] / s["bound_5min_hours"],
                    "binding_ratio_5min_median": (per5["implied_5min_hours"] / per5["bound_5min_hours"]).median()})
    s = pd.DataFrame(out)
    s.to_csv(OUT_DIR / "benchmark_summary.csv", index=False)
    with pd.option_context("display.width", 240):
        print(s.round(3).to_string(index=False))


STAGES = {"population": population, "download": download, "holdout": holdout, "sameset": sameset, "variants": variants,
          "fallback_prep": fallback_prep, "fallback": fallback, "benchmark": benchmark}

if __name__ == "__main__":
    for name in sys.argv[1:] or ["population"]:
        print(f"\n===== {name} =====")
        STAGES[name]()
