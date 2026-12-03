"""Line ratings as an input to the outage-constraint RHS (analysis only; nothing is built).

Most thermal outage constraints have a rating term (SPD_TYPE 'E') in their RHS formula: RHS = factor x rating minus
the flows not on the LHS. AEMO publishes the rating actually used in each dispatch interval
(mms.network_realtimerating), with full history whether or not the constraint was in dispatch. If the rating really
drives the RHS, the outage RHS profile could be built from RHS - factor x rating (the "residual") and the target
period's rating added back, which would correct thin history for season and time of day.

Stages (run from the repo root, e.g. `python -u analysis/outage_rating_test.py ratings check`):
    ratings  Step 1. E terms in every RHS formula version of the constraints analysis/outage_rhs_test.py downloaded,
             and the 5-minute ratings used in dispatch over the history window (cache/outage_rating/, run-length
             encoded: one row per change, NaN rows mark missing data). Writes formulas.csv, rating_ids.csv.
    check    Step 2. For formula versions with exactly one E term: does the RHS move with factor x rating?
             Writes check_by_constraint.csv, check_summary.csv.

Check measures (5-minute, intervals with |RHS| < SWAMP_MW and a rating, single-E versions only)
    Rating steps    Consecutive intervals (5 minutes apart, same formula version) where factor x rating changes by at
                    least STEP_MIN_MW. step_slope = median of dRHS / d(factor x rating); step_match = share of steps
                    with |dRHS - d(factor x rating)| <= STEP_TOL x |d(factor x rating)|. If the rating drives the RHS
                    as written, the slope is about 1 and most steps match.
    Episode spread  Std across episodes of the episode-mean RHS, and of the episode-mean residual. Lower residual
                    spread means the rating explains part of why episodes differ, which is what the build would use.
    Rating swing    Over the whole history window (not only in dispatch), on a half-hour grid: range of the
                    calendar-month means and of the hour-of-day means of factor x rating. The possible gain.
"""
import hashlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # repo root, so lib\ and the step scripts import
sys.path.insert(0, str(Path(__file__).resolve().parent))       # analysis\, for outage_rhs_test
from lib import mms_queries as q
import outage_rhs_test as ort

# =============================================================================
# SETTINGS
# =============================================================================
HISTORY_START, HISTORY_END = ort.HISTORY_START, ort.HISTORY_END
SWAMP_MW = 5000                 # |RHS| at or above this = switched off (step2's SWAMP_MW)
STEP_MIN_MW = 2.0               # a rating step smaller than this (after the factor) is ignored
STEP_TOL = 0.25                 # a step "matches" if dRHS is within this share of d(factor x rating)
MIN_EP_INTERVALS = 12           # an episode needs this many usable 5-minute intervals to count in the spread
ID_CHUNK = 100                  # rating IDs per query
THREADS = 3

HERE = Path(__file__).resolve().parents[1]
OUT_DIR = HERE / "outputs" / "outage_rating_test"
CACHE = HERE / "cache" / "outage_rating"     # safe to delete; re-downloaded on demand
RLE_DIR = CACHE / "rle"
FIVE = np.timedelta64(5, "m")
XB_TYPES = {"X", "B"}            # function / branch terms: the formula may not be a plain sum


# =============================================================================
# SCOPE AND FORMULAS
# =============================================================================
def scope():
    """Population rows for the constraints the RHS test downloaded (their 5-minute RHS is in cache/outage_rhs/rhs/)."""
    pop = pd.read_csv(ort.OUT_DIR / "population.csv")
    ids = set(ort.download_ids(pop))
    pop = pop[pop["GENCONID"].isin(ids)]
    return pop[[ort.rhs_file(g).exists() for g in pop["GENCONID"]]]


def formula_versions(ids):
    """One row per (GENCONID, EFFECTIVEDATE) RHS formula version (highest VERSIONNO that day) before HISTORY_END,
    with its E terms: n_e, e_spd (if one), e_factor, types, has_xb, ops."""
    rhs = pd.read_csv(ort.CACHE / "rhs_terms_v2.csv", parse_dates=["EFFECTIVEDATE"],
                      usecols=["GENCONID", "EFFECTIVEDATE", "VERSIONNO", "TERMID", "GROUPID", "SPD_ID", "SPD_TYPE",
                               "FACTOR", "OPERATION"])
    rhs = rhs[rhs["GENCONID"].isin(ids) & (rhs["EFFECTIVEDATE"] < HISTORY_END)]
    rhs = rhs[rhs["VERSIONNO"] == rhs.groupby(["GENCONID", "EFFECTIVEDATE"])["VERSIONNO"].transform("max")]
    rhs["SPD_TYPE"] = rhs["SPD_TYPE"].astype(str)
    rows = []
    for (g, d), v in rhs.groupby(["GENCONID", "EFFECTIVEDATE"]):
        v = v.sort_values("TERMID")
        e = v[v["SPD_TYPE"] == "E"]
        types = set(v["SPD_TYPE"])
        # The formula is a stack: a U term with no OPERATION ("Scale") multiplies everything above it. So a single
        # E term's effective factor is its FACTOR times the factors of the plain U terms after it. Any other U
        # operation (MIN, STEP, ...) or an E term inside a group makes the formula "complex".
        u = v[v["SPD_TYPE"] == "U"]
        complex_ = bool(u["OPERATION"].notna().any() or u["GROUPID"].notna().any() or e["GROUPID"].notna().any())
        scale = np.nan
        if len(e) == 1:
            scale = float(u.loc[u["OPERATION"].isna() & (u["TERMID"] > e["TERMID"].iloc[0]), "FACTOR"].prod())
        rows.append({"GENCONID": g, "EFFECTIVEDATE": d, "VERSIONNO": int(v["VERSIONNO"].iloc[0]), "n_e": len(e),
                     "e_spd": e["SPD_ID"].iloc[0] if len(e) == 1 else "",
                     "e_factor": float(e["FACTOR"].iloc[0]) * scale if len(e) == 1 else np.nan,
                     "e_raw_factor": float(e["FACTOR"].iloc[0]) if len(e) == 1 else np.nan,
                     "e_scale": scale, "complex": complex_,
                     "e_spds": " ".join(sorted(e["SPD_ID"].astype(str))),
                     "types": "".join(sorted(types)), "has_xb": bool(types & XB_TYPES),
                     "ops": " ".join(sorted(set(v["OPERATION"].dropna().astype(str))))})
    return pd.DataFrame(rows)


# =============================================================================
# STAGE: RATINGS (step 1)
# =============================================================================
def rle(df, m_end):
    """Run-length encode 5-minute ratings: keep a row where the value changes, the ID starts, or after a gap;
    add a NaN row 5 minutes after the last value before a gap (or before the month end if data stops early)."""
    df = df.sort_values(["SPD_ID", "SETTLEMENTDATE"]).reset_index(drop=True)
    if df.empty:
        return df
    s, t, v = df["SPD_ID"].to_numpy(), df["SETTLEMENTDATE"].to_numpy(), df["RATINGVALUE"].to_numpy(float)
    first = np.r_[True, s[1:] != s[:-1]]
    gap = np.r_[False, (t[1:] - t[:-1]) != FIVE] & ~first
    keep = first | gap | np.r_[True, v[1:] != v[:-1]]
    out = [df.loc[keep, ["SPD_ID", "SETTLEMENTDATE", "RATINGVALUE"]]]
    gi = np.where(gap)[0]
    out.append(pd.DataFrame({"SPD_ID": s[gi], "SETTLEMENTDATE": t[gi - 1] + FIVE, "RATINGVALUE": np.nan}))
    last = np.r_[first[1:], True]
    stop = last & (t < np.datetime64(m_end))
    out.append(pd.DataFrame({"SPD_ID": s[stop], "SETTLEMENTDATE": t[stop] + FIVE, "RATINGVALUE": np.nan}))
    return pd.concat(out, ignore_index=True).sort_values(["SPD_ID", "SETTLEMENTDATE"])


def fetch_month(m_start, m_end, ids):
    key = hashlib.md5("|".join(ids).encode()).hexdigest()[:10]
    f = RLE_DIR / f"{m_start:%Y%m}_{key}.csv"
    if f.exists():
        return f, 0, 0.0
    t0 = time.time()
    df = q.run_query(f"""SELECT SETTLEMENTDATE, SPD_ID, RATINGVALUE FROM mms.network_realtimerating
        WHERE {q.sql_period(m_start, m_end)} AND SPD_ID IN ({ort.in_list(ids)})""")
    if "SPD_ID" not in df.columns:
        if df.empty or len(df.columns) == 0:
            df = pd.DataFrame(columns=["SETTLEMENTDATE", "SPD_ID", "RATINGVALUE"])
        else:
            raise RuntimeError(f"ratings {m_start:%Y-%m}: unexpected columns {list(df.columns)}")
    df["SETTLEMENTDATE"] = pd.to_datetime(df["SETTLEMENTDATE"])
    n = len(df)
    tmp = f.with_suffix(".tmp")
    rle(df, m_end).to_csv(tmp, index=False)
    tmp.replace(f)
    return f, n, time.time() - t0


def ratings():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    RLE_DIR.mkdir(parents=True, exist_ok=True)
    pop = scope()
    fv = formula_versions(set(pop["GENCONID"]))
    fv.to_csv(OUT_DIR / "formulas.csv", index=False)
    spds = sorted({s for x in fv["e_spds"] for s in x.split()})
    with_e = fv.loc[fv["n_e"] > 0, "GENCONID"].nunique()
    print(f"{len(pop)} constraints with 5-minute RHS; {fv['GENCONID'].nunique()} have DS formula rows, "
          f"{with_e} have an E term in some version; {len(spds)} distinct rating IDs")

    # what each rating ID is (latest NETWORK_RATING row)
    nr = pd.concat([q.run_query(f"SELECT SPD_ID, VALIDFROM, REGIONID, SUBSTATIONID, EQUIPMENTTYPE, EQUIPMENTID, "
                                f"RATINGLEVEL, ISDYNAMIC FROM mms.network_rating WHERE SPD_ID IN "
                                f"({ort.in_list(spds[i:i + ID_CHUNK])})") for i in range(0, len(spds), ID_CHUNK)],
                   ignore_index=True)
    nr = nr.sort_values("VALIDFROM").groupby("SPD_ID").tail(1).drop(columns="VALIDFROM")

    jobs = [(a, b, spds[i:i + ID_CHUNK]) for a, b in q.month_edges(HISTORY_START, HISTORY_END)
            for i in range(0, len(spds), ID_CHUNK)]
    print(f"Downloading ratings: {len(jobs)} month x chunk queries")
    t0 = time.time()
    with ThreadPoolExecutor(THREADS) as ex:
        for k, (f, n, secs) in enumerate(ex.map(lambda j: fetch_month(*j), jobs), 1):
            if secs:
                print(f"  [{k}/{len(jobs)}] {f.name}: {n} rows, {secs:.0f}s (elapsed {(time.time() - t0) / 60:.1f} min)")
    r = load_ratings_table()
    cov = rating_coverage(r)
    ids = pd.DataFrame({"SPD_ID": spds}).merge(nr, on="SPD_ID", how="left").merge(cov, on="SPD_ID", how="left")
    ids["share_of_history"] = ids["share_of_history"].fillna(0.0)
    ids.to_csv(OUT_DIR / "rating_ids.csv", index=False)
    print(f"Rating IDs with data: {(ids['share_of_history'] > 0).sum()} of {len(ids)}; "
          f">= 95% of the window: {(ids['share_of_history'] >= 0.95).sum()}; "
          f"dynamic: {int((ids['ISDYNAMIC'] == 1).sum())}; not in NETWORK_RATING: {int(ids['ISDYNAMIC'].isna().sum())}")


def load_ratings_table():
    files = sorted(RLE_DIR.glob("*.csv"))
    r = pd.concat([pd.read_csv(f, parse_dates=["SETTLEMENTDATE"]) for f in files], ignore_index=True)
    return r.sort_values(["SPD_ID", "SETTLEMENTDATE"]).drop_duplicates(["SPD_ID", "SETTLEMENTDATE"], keep="last")


def rating_lookup(r):
    """{SPD_ID: (times int64, values)} from the run-length table."""
    out = {}
    for s, d in r.groupby("SPD_ID"):
        out[s] = (d["SETTLEMENTDATE"].to_numpy("datetime64[ns]").astype(np.int64), d["RATINGVALUE"].to_numpy(float))
    return out


def rating_at(lk, spd, times):
    """Rating at each time (datetime64[ns] array); NaN where missing or before the first value."""
    if spd not in lk:
        return np.full(len(times), np.nan)
    t, v = lk[spd]
    i = np.searchsorted(t, times.astype(np.int64), side="right") - 1
    out = np.where(i >= 0, v[np.clip(i, 0, None)], np.nan)
    return out


def rating_coverage(r):
    """Share of the window's 5-minute intervals with a rating, per SPD_ID."""
    total = (HISTORY_END - HISTORY_START) / pd.Timedelta(minutes=5)
    rows = []
    for s, d in r.groupby("SPD_ID"):
        t = d["SETTLEMENTDATE"].to_numpy("datetime64[ns]")
        v = d["RATINGVALUE"].to_numpy(float)
        ends = np.r_[t[1:], np.datetime64(HISTORY_END + pd.Timedelta(minutes=5))]
        n = ((ends - t) / FIVE)[~np.isnan(v)].sum()
        rows.append({"SPD_ID": s, "share_of_history": round(min(n / total, 1.0), 4)})
    return pd.DataFrame(rows, columns=["SPD_ID", "share_of_history"])


# =============================================================================
# STAGE: CHECK (step 2)
# =============================================================================
def swing(lk, spd, factor):
    """Range of calendar-month means and of hour-of-day means of factor x rating over the window (half-hour grid)."""
    grid = pd.date_range(HISTORY_START + pd.Timedelta(minutes=30), HISTORY_END, freq="30min")
    fr = factor * rating_at(lk, spd, grid.to_numpy("datetime64[ns]"))
    ok = ~np.isnan(fr)
    if ok.sum() < 48 * 30:
        return np.nan, np.nan
    s = pd.Series(fr[ok], index=grid[ok] - pd.Timedelta(minutes=5))
    by_m = s.groupby(s.index.month).mean()
    by_h = s.groupby(s.index.hour).mean()
    return by_m.max() - by_m.min(), by_h.max() - by_h.min()


def check_one(g, fv_g, lk):
    """Step-2 measures for one constraint (dict), using only intervals in single-E formula versions."""
    d = ort.load_rhs(g)
    t = d["SETTLEMENTDATE"].to_numpy("datetime64[ns]")
    rhs = d["RHS"].to_numpy(float)
    res = {"GENCONID": g, "intervals": len(d)}
    if fv_g is None or fv_g.empty or not len(d):
        return res
    fv_g = fv_g.sort_values("EFFECTIVEDATE")
    vd = fv_g["EFFECTIVEDATE"].to_numpy("datetime64[ns]")
    vi = np.searchsorted(vd, t, side="right") - 1                       # version in force (-1 = before the first)
    vi_c = np.clip(vi, 0, None)
    n_e = np.where(vi >= 0, fv_g["n_e"].to_numpy()[vi_c], -1)
    res["share_any_e"] = round(float((n_e >= 1).mean()), 3)
    res["share_single_e"] = round(float((n_e == 1).mean()), 3)
    single = n_e == 1
    if not single.any():
        return res
    spd = fv_g["e_spd"].to_numpy()[vi_c]
    fac = fv_g["e_factor"].to_numpy(float)[vi_c]
    fr = np.full(len(d), np.nan)
    for s in np.unique(spd[single]):
        m = single & (spd == s)
        fr[m] = fac[m] * rating_at(lk, s, t[m])
    used = single & (np.abs(rhs) < SWAMP_MW)
    ok = used & ~np.isnan(fr)
    main = pd.Series(spd[single]).value_counts()
    s_main = main.index[0]
    f_main = float(fac[single & (spd == s_main)][0])
    res.update({"main_spd": s_main, "main_factor": f_main, "n_spds": len(main),
                "has_xb": bool(fv_g.loc[fv_g["n_e"] == 1, "has_xb"].any()),
                "complex": bool(fv_g.loc[fv_g["n_e"] == 1, "complex"].any()),
                "usable_intervals": int(used.sum()), "rating_coverage": round(float(ok.sum() / max(used.sum(), 1)), 3)})
    if ok.sum() < MIN_EP_INTERVALS:
        return res
    resid = rhs - fr

    # rating steps between consecutive intervals of the same version
    pair = ok[1:] & ok[:-1] & ((t[1:] - t[:-1]) == FIVE) & (vi[1:] == vi[:-1])
    d_rhs, d_fr = np.diff(rhs)[pair], np.diff(fr)[pair]
    step = np.abs(d_fr) >= STEP_MIN_MW
    res["n_steps"] = int(step.sum())
    res["median_abs_drhs_no_step"] = round(float(np.median(np.abs(d_rhs[d_fr == 0]))), 2) if (d_fr == 0).any() else np.nan
    if step.any():
        res["step_slope"] = round(float(np.median(d_rhs[step] / d_fr[step])), 3)
        res["step_match"] = round(float((np.abs(d_rhs[step] - d_fr[step]) <= STEP_TOL * np.abs(d_fr[step])).mean()), 3)
        res["median_abs_step_mw"] = round(float(np.median(np.abs(d_fr[step]))), 1)

    # level: spread of RHS vs residual, over intervals and across episodes
    res["std_rhs"] = round(float(np.std(rhs[ok])), 2)
    res["std_resid"] = round(float(np.std(resid[ok])), 2)
    res["fr_range_in_dispatch"] = round(float(np.nanmax(fr[ok]) - np.nanmin(fr[ok])), 1)
    day = ((t - FIVE).astype("datetime64[D]")).astype(np.int64)
    ep = np.r_[0, np.cumsum(np.diff(day) > ort.EPISODE_GAP_DAYS + 1)]
    e_ok = ep[ok]
    cnt = np.bincount(e_ok)
    good = cnt >= MIN_EP_INTERVALS
    res["n_episodes"] = int(good.sum())
    if good.sum() >= 2:
        m_rhs = np.bincount(e_ok, weights=rhs[ok])[good] / cnt[good]
        m_res = np.bincount(e_ok, weights=resid[ok])[good] / cnt[good]
        res["ep_std_rhs"] = round(float(np.std(m_rhs)), 2)
        res["ep_std_resid"] = round(float(np.std(m_res)), 2)
    res["swing_month_mw"], res["swing_hour_mw"] = [round(float(x), 1) for x in swing(lk, s_main, f_main)]
    return res


def check():
    pop = scope()
    fv = pd.read_csv(OUT_DIR / "formulas.csv", parse_dates=["EFFECTIVEDATE"])
    ids_info = pd.read_csv(OUT_DIR / "rating_ids.csv")
    lk = rating_lookup(load_ratings_table())
    with_e = sorted(set(fv.loc[fv["n_e"] > 0, "GENCONID"]))
    by_g = dict(tuple(fv.groupby("GENCONID")))
    print(f"Checking {len(with_e)} constraints with an E term in some formula version")
    rows, t0 = [], time.time()
    for k, g in enumerate(with_e, 1):
        rows.append(check_one(g, by_g.get(g), lk))
        if k % 100 == 0:
            print(f"  {k}/{len(with_e)} ({time.time() - t0:.0f}s)")
    out = pd.DataFrame(rows)
    out = out.merge(pop[["GENCONID", "in_test_set", "in_forward_book", "rhs_class", "n_bound_episodes"]],
                    on="GENCONID", how="left")
    out = out.merge(ids_info[["SPD_ID", "ISDYNAMIC", "RATINGLEVEL", "share_of_history"]]
                    .rename(columns={"SPD_ID": "main_spd", "share_of_history": "rating_share_of_history"}),
                    on="main_spd", how="left")
    out["region"] = out["GENCONID"].str[0]
    out.to_csv(OUT_DIR / "check_by_constraint.csv", index=False)
    summarise(out)


def summarise(out):
    c = out[out["n_steps"].fillna(0) > 0].copy()
    c["slope_ok"] = c["step_slope"].between(0.9, 1.1)
    c["match_ok"] = c["step_match"] >= 0.8
    c["ep_better"] = c["ep_std_resid"] < c["ep_std_rhs"]
    c["ep_ratio"] = c["ep_std_resid"] / c["ep_std_rhs"]
    c["rating"] = np.where(c["ISDYNAMIC"] == 1, "dynamic", "static")

    def block(d):
        has_ep = d["ep_std_rhs"].notna()
        return pd.Series({
            "constraints": len(d),
            "median_steps": d["n_steps"].median(),
            "median_slope": d["step_slope"].median(),
            "share_slope_0.9_1.1": d["slope_ok"].mean(),
            "median_step_match": d["step_match"].median(),
            "share_match_ge_0.8": d["match_ok"].mean(),
            "with_2plus_episodes": int(has_ep.sum()),
            "share_ep_spread_lower": d.loc[has_ep, "ep_better"].mean(),
            "median_ep_spread_ratio": d.loc[has_ep, "ep_ratio"].median(),
            "median_swing_month_mw": d["swing_month_mw"].median(),
            "median_swing_hour_mw": d["swing_hour_mw"].median(),
            "median_rating_cov_in_dispatch": d["rating_coverage"].median(),
            "share_rating_ge_95pct_of_window": (d["rating_share_of_history"] >= 0.95).mean(),
        })
    groups = {"all": c, "forward book": c[c["in_forward_book"] == True],
              "test set, 2+ bound episodes": c[(c["in_test_set"] == True) & (c["n_bound_episodes"] >= 2)],
              "static rating": c[c["rating"] == "static"], "dynamic rating": c[c["rating"] == "dynamic"],
              "no X/B terms": c[~c["has_xb"].astype(bool)],
              "simple formula (no X/B, no U ops)": c[~c["has_xb"].astype(bool) & ~c["complex"].astype(bool)],
              "complex formula": c[c["complex"].astype(bool)]}
    for reg, d in c.groupby("region"):
        groups[f"region {reg}"] = d
    s = pd.DataFrame({k: block(v) for k, v in groups.items() if len(v)}).T
    s.to_csv(OUT_DIR / "check_summary.csv")
    print(f"\n{len(out)} constraints with an E term; {out['share_single_e'].fillna(0).gt(0).sum()} have single-E "
          f"versions in dispatch; {len(c)} have rating steps while in dispatch")
    with pd.option_context("display.width", 250, "display.max_columns", 20, "display.float_format", "{:.2f}".format):
        print(s)


if __name__ == "__main__":
    stages = {"ratings": ratings, "check": check}
    for name in sys.argv[1:] or ["ratings", "check"]:
        print(f"=== {name} ===")
        stages[name]()
