"""RHS of a planned-outage constraint: the rule chosen in docs/outage_rhs.md ("The rule").

For each constraint, the first method that applies:
  1 constant          the latest RHS formula has no data terms (only SPD types C / G / U / B), or no RHS rows
                      (fixed: CONSTRAINTVALUE). Used exactly.
  2 own_history       at least MIN_EPISODES past episode in dispatch: hour-of-day profile, P40 of each half-hour
                      with the half-hour either side ("hod_hh3"), all episodes pooled, switched-off values kept.
                      With a line rating (rating_profile), when the latest RHS formula has exactly one rating term:
                      the P40 is taken of RHS minus factor x rating (the "residual"), and factor x the rating's
                      2-year mean for that month and half-hour is added back. So the profile varies by month.
                      See "LINE RATINGS" below and docs/outage_rhs.md.
  3 family_donors     per half-hour, the median of up to MAX_DONORS similar constraints' profiles (tighter middle
                      value when the count is even).
  4 constraintvalue   CONSTRAINTVALUE, unless it is a placeholder (0, or |value| >= SWAMP_MW).
  5 no_limit          no limit, flagged for review.
">=" constraints: the tight side is a HIGH RHS, so P40 becomes P60 and "no limit" is -NO_LIMIT_VALUE.
"=" constraints: no tight side, so the median (P50); step5b builds them as an LE + GE pair.

The functions were moved here from outage_rhs_test.py (the analysis that chose the rule), which keeps its own copies
so its committed results stay reproducible. Used by step5a_outage_sets.py.
"""
import numpy as np
import pandas as pd

from lib import mms_queries as q
from lib import rhs_methods as rm

# =============================================================================
# SETTINGS
# =============================================================================
STAT = "p40"                # for "<="; mirrored to P60 for ">=" (sense_stat)
EQUALITY_STAT = "p50"       # for "=": the median (no tight side)
SWAMP_MW = 5000             # |RHS| at or above this = switched off (step2's SWAMP_MW)
REAL_MIN_MW = 1.0           # |RHS| below this is a "unit held at zero" placeholder, not a real limit (step2's FLOW_TOLERANCE_MW)
DUP_COSINE = 0.8            # LHS similarity for a family donor (step1b's DUP_COSINE)
MAX_DONORS = 20             # best donors used in the median
MIN_EPISODES = 1            # own history needs at least this many episodes
EPISODE_GAP_DAYS = 3        # whole days without the constraint that still don't split an episode
CONSTANT_SPD_TYPES = {"C", "G", "U", "B"}   # constant, group, stack operation, branch: no data in the formula
CONSTANT_TOLERANCE = 0.01   # MW: dispatch RHS within this of the formula value counts as "the same"
METHOD_NAMES = {1: "constant", 2: "own_history", 3: "family_donors", 4: "constraintvalue", 5: "no_limit"}
WEAK_METHODS = {3, 4, 5}    # flagged as weaker in the shortlist

# Pools for the hour-of-day profile, finest first. A half-hour with nothing in its pool is filled from the next one.
HOD_POOLS = [
    ("hod_hh3", lambda h: [rm.wrap(h + d, 48) for d in (-1, 0, 1)]),          # half-hour +-1 (48 wraps to 1)
    ("hod_4h", lambda h: range((h - 1) // 8 * 8 + 1, (h - 1) // 8 * 8 + 9)),  # 4-hour block
    ("hod_flat", lambda h: range(1, 49)),                                     # the whole day
]


# =============================================================================
# FORMULA TYPE (method 1)
# =============================================================================
def rhs_formulas(gencon):
    """Per GENCONID of gencon (latest GENCONDATA rows: GENCONID, EFFECTIVEDATE, VERSIONNO, CONSTRAINTVALUE):
    formula ("fixed" / "constant" / "dynamic"), spd_types, formula_date and formula_value.

    Reads the GENERICCONSTRAINTRHS rows (SCOPE = 'DS') of the latest version. No rows = fixed (value CONSTRAINTVALUE).
    Only C / G / U / B terms = constant. Its value is the sum of the C factors when there are only C terms with no
    operation (every constant formula in the Dec 2026 forward book); otherwise formula_value is left empty and the
    caller takes the value from dispatch.
    """
    ids = sorted(gencon["GENCONID"])
    parts = []
    for i in range(0, len(ids), 100):
        in_list = ",".join("'" + g.replace("'", "''") + "'" for g in ids[i:i + 100])
        parts.append(q.run_query(f"SELECT GENCONID, EFFECTIVEDATE, VERSIONNO, SPD_TYPE, FACTOR, OPERATION "
                                 f"FROM mms.genericconstraintrhs WHERE SCOPE = 'DS' AND GENCONID IN ({in_list})"))
    rhs = pd.concat([p for p in parts if "GENCONID" in p.columns], ignore_index=True)
    rhs["EFFECTIVEDATE"] = pd.to_datetime(rhs["EFFECTIVEDATE"])
    latest = gencon[["GENCONID", "EFFECTIVEDATE", "VERSIONNO", "CONSTRAINTVALUE"]].copy()
    latest["EFFECTIVEDATE"] = pd.to_datetime(latest["EFFECTIVEDATE"])
    m = rhs.merge(latest[["GENCONID", "EFFECTIVEDATE", "VERSIONNO"]], on=["GENCONID", "EFFECTIVEDATE", "VERSIONNO"])
    out = latest.set_index("GENCONID")
    types = m.groupby("GENCONID")["SPD_TYPE"].agg(lambda s: set(s.astype(str)))
    out["spd_types"] = types.map(lambda t: "".join(sorted(t))).reindex(out.index).fillna("")
    out["formula"] = "fixed"
    has_rows = out.index.isin(types.index)
    out.loc[has_rows, "formula"] = ["constant" if types[g] <= CONSTANT_SPD_TYPES else "dynamic" for g in out.index[has_rows]]
    out["formula_date"] = out["EFFECTIVEDATE"]
    out["formula_value"] = np.where(out["formula"] == "fixed", pd.to_numeric(out["CONSTRAINTVALUE"], errors="coerce"), np.nan)
    simple = m.groupby("GENCONID").apply(lambda d: bool((d["SPD_TYPE"] == "C").all() and d["OPERATION"].isna().all()))
    sums = m.groupby("GENCONID")["FACTOR"].sum()
    for g in out.index[(out["formula"] == "constant")]:
        if simple.get(g, False):
            out.loc[g, "formula_value"] = float(sums[g])
    return out[["formula", "spd_types", "formula_date", "formula_value"]].reset_index()


# =============================================================================
# HISTORY HELPERS
# =============================================================================
def is_real(rhs, no_limit):
    """A real limit: not "no limit", not switched off (|RHS| >= SWAMP_MW) and not about 0 (|RHS| < REAL_MIN_MW, the
    "unit held at zero" placeholder, stored as 0 or e.g. 0.001)."""
    return ~no_limit & (np.abs(rhs) < SWAMP_MW) & (np.abs(rhs) >= REAL_MIN_MW)


def episode_count(df_hh):
    """Episodes: runs of days in dispatch, where gaps of up to EPISODE_GAP_DAYS whole days don't split a run."""
    if df_hh.empty:
        return 0
    dates = np.sort(df_hh["date"].unique())
    return int(1 + (np.diff(dates).astype("timedelta64[D]").astype(int) > EPISODE_GAP_DAYS + 1).sum())


def episode_numbers(df_hh):
    """Episode number (1, 2, ... chronological) of each row of df_hh, by the same gap rule as episode_count."""
    dates = np.sort(df_hh["date"].unique())
    ep = np.cumsum(np.r_[True, np.diff(dates).astype("timedelta64[D]").astype(int) > EPISODE_GAP_DAYS + 1])
    return df_hh["date"].map(dict(zip(dates, ep)))


def episode_profile(df_hh):
    """48 values (half-hours 1..48): the mean RHS of the half-hours in df_hh, NaN where there is no real limit
    (switched off, "no limit" or about 0). df_hh is usually one episode."""
    real = df_hh[is_real(df_hh["rhs"].to_numpy(), df_hh["no_limit"].to_numpy())]
    return real.groupby("hh")["rhs"].mean().reindex(range(1, 49)).to_numpy()


def last_episode_profile(df_hh):
    """episode_profile of the most recent episode in df_hh (all NaN if there is none)."""
    if df_hh is None or df_hh.empty:
        return np.full(48, np.nan)
    ep = episode_numbers(df_hh)
    return episode_profile(df_hh[ep == ep.max()])


MIN_COMPARE_HH = 4          # half-hours that must have a real value in both profiles for a comparison


def tightness(built, actual, sense):
    """How much tighter `built` is than `actual` (two 48-value profiles), as the mean over the half-hours where both
    are real: (actual - built) / |actual| for "<=", the mirror for ">=", each half-hour capped at +-1. So +0.25 means
    the built limit is on average 25% tighter than the actual one, -0.25 that it is 25% looser. NaN if fewer than
    MIN_COMPARE_HH half-hours can be compared. "=" has no tight side: returns NaN."""
    if sense == "=":
        return np.nan
    built, actual = np.asarray(built, float), np.asarray(actual, float)
    ok = (np.abs(built) < SWAMP_MW) & (np.abs(actual) >= REAL_MIN_MW) & (np.abs(actual) < SWAMP_MW)
    if ok.sum() < MIN_COMPARE_HH:
        return np.nan
    rel = (actual[ok] - built[ok]) / np.abs(actual[ok])
    return float(np.clip(rel if sense != ">=" else -rel, -1, 1).mean())


def history_spread(df_hh):
    """(P90 - P10) / |median| of the real half-hour RHS values in df_hh: how much the limit has moved over the
    history. 0 for a flat limit; large when it steps between levels (state-dependent constraints). NaN if no real values."""
    if df_hh is None or df_hh.empty:
        return np.nan
    v = df_hh.loc[is_real(df_hh["rhs"].to_numpy(), df_hh["no_limit"].to_numpy()), "rhs"].to_numpy()
    if len(v) == 0 or np.median(v) == 0:
        return np.nan
    return float((np.percentile(v, 90) - np.percentile(v, 10)) / abs(np.median(v)))


def no_limit_value(sense):
    return -rm.NO_LIMIT_VALUE if sense == ">=" else rm.NO_LIMIT_VALUE


def sense_stat(sense):
    """The statistic on the tight side: STAT for "<=", the mirror (P60 for P40) for ">=". An equality has no tight
    side (any value forces the flow), so it takes the median (EQUALITY_STAT; Blake 2026-12-03, untested: the RHS test
    left equality constraints out of scoring)."""
    if sense == "=":
        return EQUALITY_STAT
    return f"p{100 - rm.percentile_of(STAT):g}" if sense == ">=" else STAT


def for_sense(df_hh, sense):
    """prepare_half_hours stores "no limit" as +NO_LIMIT_VALUE, the tightest possible value for ">="; flip it."""
    if sense == ">=":
        df_hh = df_hh.copy()
        df_hh.loc[df_hh["no_limit"], "rhs"] = -rm.NO_LIMIT_VALUE
    return df_hh


def hod_profile(df_hh, stat):
    """48 values (half-hours 1..48): the stat of each half-hour's pool, filled from coarser pools where empty.

    "No limit" half-hours stay in the pool as +-NO_LIMIT_VALUE (switched-off values are mixed in, as tested).
    """
    by_hh = {h: v.to_numpy() for h, v in df_hh.groupby("hh")["rhs"]}
    vals = np.full(48, np.nan)
    for _, pool in HOD_POOLS:
        for h in range(1, 49):
            if np.isnan(vals[h - 1]):
                arrays = [by_hh[k] for k in pool(h) if k in by_hh]
                if arrays:
                    vals[h - 1] = rm.stat_of(np.concatenate(arrays), stat)
    return vals


def own_profile(df_hh, sense):
    return hod_profile(for_sense(df_hh, sense), sense_stat(sense))


def own_profile_at(df_hh, sense, p):
    """own_profile at percentile p on the tight side (P75 for "<=" is P25 for ">=")."""
    return hod_profile(for_sense(df_hh, sense), f"p{100 - p:g}" if sense == ">=" else f"p{p:g}")


def donor_profiles(donor_hh, sense):
    """The scaled hour-of-day profile (48 values) of each donor, best donor first, at most MAX_DONORS.

    donor_hh = [(half-hour DataFrame, scale), ...]. Each donor's real values are multiplied by its LHS scale factor
    (switched-off and "no limit" values stay as they are); its profile is built as in own_profile.
    """
    profs = []
    for dh, scale in donor_hh[:MAX_DONORS]:
        dh = for_sense(dh, sense)
        real = is_real(dh["rhs"].to_numpy(), dh["no_limit"].to_numpy())
        dh.loc[real, "rhs"] = dh.loc[real, "rhs"] * scale
        profs.append(hod_profile(dh, sense_stat(sense)))
    return profs


def donor_median(donor_hh, sense):
    """Method 3. Per half-hour the median of the donors' profiles (donor_profiles), with the tighter of the two
    middle values when the count is even, so the result is always one donor's value."""
    v = np.sort(np.vstack(donor_profiles(donor_hh, sense)), axis=0)
    middle = np.vstack([v[(len(v) - 1) // 2], v[len(v) // 2]])     # the same row twice when the count is odd
    return (np.max if sense == ">=" else np.min)(middle, axis=0)


def by_month(vals):
    """A 48-value profile as 12 x 48 (the same in every month); 12 x 48 profiles are returned as they are."""
    vals = np.asarray(vals, dtype=float)
    return vals if vals.ndim == 2 else np.tile(vals, (12, 1))


def cv_usable(cv):
    """Method 4: CONSTRAINTVALUE is usable unless missing, 0 or |value| >= SWAMP_MW (placeholders)."""
    cv = pd.to_numeric(cv, errors="coerce")
    return pd.notna(cv) and cv != 0 and abs(cv) < SWAMP_MW


# =============================================================================
# FAMILY DONORS (method 3)
# =============================================================================
def lhs_region(genconid):
    """Region letter from the constraint ID (AEMO naming: first character N / Q / S / T / V, or another letter)."""
    return str(genconid)[:1]


def family_candidates(terms, targets, donors, sense):
    """Possible donors for each target: (GENCONID, donor, cosine, scale), best cosine first.

    terms: LHS terms (GENCONID, TERM_TYPE, TERM_ID, FACTOR) of targets and donors. sense: {GENCONID: CONSTRAINTTYPE}.
    A donor has the same sense, cosine >= DUP_COSINE on the union of both LHS's terms, and is never the target itself.
    A target with a single-term LHS matches every constraint on that element with cosine 1, wherever the outage is,
    so its donors must also be in the same region (lhs_region). scale = the multiple of the donor's LHS vector that
    best matches the target's (least squares); donor RHS x scale is the candidate RHS.
    The real-history test and the final ranking (cosine, then real history) are done by the caller.
    """
    t = terms[terms["GENCONID"].isin(set(targets) | set(donors))].copy()
    t["key"] = t["TERM_TYPE"] + ":" + t["TERM_ID"].astype(str)
    v = t.pivot_table(index="GENCONID", columns="key", values="FACTOR", aggfunc="sum").fillna(0.0)
    targets = [g for g in targets if g in v.index]
    donors = [g for g in donors if g in v.index]
    if not targets or not donors:
        return pd.DataFrame(columns=["GENCONID", "donor", "cosine", "scale"])
    va, vd = v.loc[targets].to_numpy(), v.loc[donors].to_numpy()
    na, nd = np.linalg.norm(va, axis=1), np.linalg.norm(vd, axis=1)
    dot = va @ vd.T
    cos = np.divide(dot, na[:, None] * nd[None, :], out=np.zeros_like(dot), where=(na[:, None] * nd[None, :]) > 0)
    scale = np.divide(dot, (nd ** 2)[None, :], out=np.full_like(dot, np.nan), where=(nd ** 2)[None, :] > 0)
    d_arr = np.array(donors)
    d_sense = np.array([sense.get(d) for d in donors])
    d_region = np.array([lhs_region(d) for d in donors])
    n_terms = (va != 0).sum(axis=1)
    rows = []
    for i, g in enumerate(targets):
        c = cos[i].copy()
        c[d_arr == g] = -1
        c[d_sense != sense.get(g)] = -1
        if n_terms[i] == 1:
            c[d_region != lhs_region(g)] = -1
        for j in np.where(c >= DUP_COSINE)[0]:
            rows.append((g, donors[j], float(c[j]), float(scale[i, j])))
    cand = pd.DataFrame(rows, columns=["GENCONID", "donor", "cosine", "scale"])
    return cand.sort_values(["GENCONID", "cosine"], ascending=[True, False]).reset_index(drop=True)


# =============================================================================
# LINE RATINGS (method 2 with a rating)
#
# Most thermal constraints have one "E" (entered value) term in their RHS formula: the rating of the line they
# protect, e.g. NRATSE_WLON947. The formula is roughly
#     RHS = Scale x (rating - line flows - operating margin) + generators on the LHS
# so the rating enters the RHS as factor x rating, with factor = the E term's FACTOR x the FACTOR of each plain U
# ("Scale") term after it (the formula is a stack, and a U term with no OPERATION multiplies everything above it).
# AEMO publishes the rating dispatch used in every 5-minute interval (mms.network_realtimerating), including the
# seasonal / day-night / ambient-temperature changes that an outage constraint's few past episodes can't show.
#
# rating_profile splits each past RHS into factor x rating (known) and the residual (the flows, unknown), takes
# the P40 of the residual as method 2 does, and adds back factor x the rating expected in each month and half-hour
# (its mean over the CLIM_YEARS before the history end). Tested in analysis/outage_rating_test.py (docs/outage_rhs.md,
# "Line ratings"): at the same flow cut, about 3 points less loose binding than plain method 2, more when the
# outage falls in a season the history hasn't seen.
# =============================================================================
CLIM_YEARS = 2              # years of rating history averaged for the rating added back


def formula_versions(ids):
    """Every RHS formula version (SCOPE = 'DS', highest VERSIONNO per EFFECTIVEDATE) of these constraints, one row each:
    GENCONID, EFFECTIVEDATE, VERSIONNO, n_e (E terms), e_spd and e_factor (effective factor, see above) when n_e == 1."""
    ids = sorted(ids)
    cols = ["GENCONID", "EFFECTIVEDATE", "VERSIONNO", "n_e", "e_spd", "e_factor"]
    parts = []
    for i in range(0, len(ids), 100):
        in_list = ",".join("'" + g.replace("'", "''") + "'" for g in ids[i:i + 100])
        p = q.run_query(f"SELECT GENCONID, EFFECTIVEDATE, VERSIONNO, TERMID, SPD_ID, SPD_TYPE, FACTOR, OPERATION "
                        f"FROM mms.genericconstraintrhs WHERE SCOPE = 'DS' AND GENCONID IN ({in_list})")
        if "GENCONID" in p.columns:
            parts.append(p)
    if not parts:
        return pd.DataFrame(columns=cols)
    rhs = pd.concat(parts, ignore_index=True)
    rhs["EFFECTIVEDATE"] = pd.to_datetime(rhs["EFFECTIVEDATE"])
    rhs = rhs[rhs["VERSIONNO"] == rhs.groupby(["GENCONID", "EFFECTIVEDATE"])["VERSIONNO"].transform("max")]
    rhs["SPD_TYPE"] = rhs["SPD_TYPE"].astype(str)
    rows = []
    for (g, d), v in rhs.groupby(["GENCONID", "EFFECTIVEDATE"]):
        e = v[v["SPD_TYPE"] == "E"]
        row = {"GENCONID": g, "EFFECTIVEDATE": d, "VERSIONNO": int(v["VERSIONNO"].iloc[0]), "n_e": len(e),
               "e_spd": "", "e_factor": np.nan}
        if len(e) == 1:
            u = v[(v["SPD_TYPE"] == "U") & v["OPERATION"].isna() & (v["TERMID"] > e["TERMID"].iloc[0])]
            row["e_spd"] = str(e["SPD_ID"].iloc[0])
            row["e_factor"] = float(e["FACTOR"].iloc[0]) * float(u["FACTOR"].prod())
        rows.append(row)
    return pd.DataFrame(rows, columns=cols)


def rating_lookup(ratings):
    """{SPD_ID: (times as int64 ns, values)} from q.get_ratings' run-length table."""
    return {s: (d["SETTLEMENTDATE"].to_numpy("datetime64[ns]").astype(np.int64), d["RATINGVALUE"].to_numpy(float))
            for s, d in ratings.groupby("SPD_ID")}


def rating_at(lk, spd, times):
    """Rating of spd at each time (NaN where unknown): the last run-length row at or before the time."""
    if spd not in lk:
        return np.full(len(times), np.nan)
    t, v = lk[spd]
    i = np.searchsorted(t, np.asarray(times).astype("datetime64[ns]").astype(np.int64), side="right") - 1
    return np.where(i >= 0, v[np.clip(i, 0, None)], np.nan)


def factor_rating(versions_g, lk, times):
    """factor x rating at each 5-minute time, using the formula version in force then (NaN where that version has no
    single E term or the rating is unknown)."""
    v = versions_g.sort_values("EFFECTIVEDATE")
    vi = np.searchsorted(v["EFFECTIVEDATE"].to_numpy("datetime64[ns]"), times, side="right") - 1
    ok = vi >= 0
    vi = np.clip(vi, 0, None)
    single = ok & (v["n_e"].to_numpy()[vi] == 1)
    spd = np.where(single, v["e_spd"].to_numpy()[vi], "")
    fac = np.where(single, v["e_factor"].to_numpy(float)[vi], np.nan)
    fr = np.full(len(times), np.nan)
    for s in set(spd[single]):
        m = spd == s
        fr[m] = fac[m] * rating_at(lk, s, times[m])
    return fr


def rating_by_month(lk, spd, end):
    """12 x 48 mean rating of spd per (month, half-hour) over the CLIM_YEARS before end; where a month has no data,
    the half-hour's mean over all months. None if there is no rating at all."""
    start = pd.Timestamp(end) - pd.DateOffset(years=CLIM_YEARS)
    ends = pd.date_range(start + pd.Timedelta(minutes=5), pd.Timestamp(end), freq="5min").to_numpy("datetime64[ns]")
    n = len(ends) // 6 * 6
    v = rating_at(lk, spd, ends[:n]).reshape(-1, 6)
    ok = ~np.isnan(v)
    hh_mean = np.where(ok.any(axis=1), np.nansum(v, axis=1) / np.maximum(ok.sum(axis=1), 1), np.nan)
    keep = ~np.isnan(hh_mean)
    if not keep.any():
        return None
    starts = pd.DatetimeIndex(ends[:n:6]) - pd.Timedelta(minutes=5)
    s = pd.Series(hh_mean[keep])
    month = np.asarray(starts.month[keep])
    hh = np.asarray(starts.hour[keep] * 2 + starts.minute[keep] // 30 + 1)
    tab = s.groupby([month, hh]).mean()
    by_hh = s.groupby(hh).mean()
    out = np.full((12, 48), np.nan)
    for (m, h), x in tab.items():
        out[m - 1, h - 1] = x
    fill = np.tile(by_hh.reindex(range(1, 49)).to_numpy(), (12, 1))
    return np.where(np.isnan(out), fill, out)


def rating_profile(raw, sense, versions_g, lk, end):
    """Method 2 with a line rating. Returns (12 x 48 profile, None) or (None, reason it can't be used).

    raw: the constraint's 5-minute history (SETTLEMENTDATE, RHS, LHS, MARGINALVALUE). versions_g: its formula versions
    (formula_versions); the latest must have exactly one E term. lk: rating_lookup. end: history end (the rating added
    back is the mean over the CLIM_YEARS before it).

    1. factor x rating at each past interval, with the formula version in force then; half-hour means.
    2. Residual = RHS - factor x rating for half-hours with a real limit (not "no limit", |RHS| < SWAMP_MW);
       switched-off half-hours stay in the pool as they are. Real half-hours with no rating are left out.
    3. P40 (P60 for ">=") of the residual, pooled as own_profile (hod_hh3, coarser pools where empty).
    4. Add back latest factor x the rating's mean for each month and half-hour (rating_by_month). A switched-off
       profile value is used as it is. Where there is no rating mean, the plain own_profile value is used.
    """
    v = versions_g.sort_values("EFFECTIVEDATE")
    latest = v.iloc[-1]
    if latest["n_e"] != 1:
        return None, "latest formula has no single rating term"
    clim = rating_by_month(lk, latest["e_spd"], end)
    if clim is None:
        return None, f"no rating data for {latest['e_spd']}"
    t = raw["SETTLEMENTDATE"].to_numpy("datetime64[ns]")
    fr = factor_rating(v, lk, t)
    start = raw["SETTLEMENTDATE"] - pd.Timedelta(minutes=5)
    fr_hh = pd.DataFrame({"date": start.dt.normalize(), "hh": start.dt.hour * 2 + start.dt.minute // 30 + 1, "fr": fr}
                         ).groupby(["date", "hh"], as_index=False)["fr"].mean()
    df_hh = for_sense(rm.prepare_half_hours(raw), sense).merge(fr_hh, on=["date", "hh"], how="left")
    real = ~df_hh["no_limit"] & (df_hh["rhs"].abs() < SWAMP_MW)
    if not (real & df_hh["fr"].notna()).any():
        return None, f"no past half-hour with both a rating and a real RHS (|RHS| < {SWAMP_MW:g})"
    resid = df_hh.assign(rhs=np.where(real, df_hh["rhs"] - df_hh["fr"], df_hh["rhs"]))
    resid = resid[~(real & df_hh["fr"].isna())]
    rv = hod_profile(resid, sense_stat(sense))
    plain = own_profile(df_hh, sense)
    prof = np.where(np.abs(rv) >= SWAMP_MW, rv, rv + latest["e_factor"] * clim)      # 12 x 48 (rv broadcasts)
    return np.where(np.isnan(prof), plain, prof), None
