"""RHS of a planned-outage constraint: the rule chosen in docs/outage_rhs.md ("The rule").

For each constraint, the first method that applies:
  1 constant          the latest RHS formula has no data terms (only SPD types C / G / U / B), or no RHS rows
                      (fixed: CONSTRAINTVALUE). Used exactly.
  2 own_history       at least MIN_EPISODES past episode in dispatch: hour-of-day profile, P40 of each half-hour
                      with the half-hour either side ("hod_hh3"), all episodes pooled, switched-off values kept.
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


def donor_median(donor_hh, sense):
    """Method 3. donor_hh = [(half-hour DataFrame, scale), ...], best donor first, at most MAX_DONORS.

    Each donor's real values are multiplied by its LHS scale factor (switched-off and "no limit" values stay as they
    are); its profile is built as in own_profile. Per half-hour the median is taken, with the tighter of the two middle
    values when the count is even, so the result is always one donor's value.
    """
    profs = []
    for dh, scale in donor_hh[:MAX_DONORS]:
        dh = for_sense(dh, sense)
        real = is_real(dh["rhs"].to_numpy(), dh["no_limit"].to_numpy())
        dh.loc[real, "rhs"] = dh.loc[real, "rhs"] * scale
        profs.append(hod_profile(dh, sense_stat(sense)))
    v = np.sort(np.vstack(profs), axis=0)
    middle = np.vstack([v[(len(v) - 1) // 2], v[len(v) // 2]])     # the same row twice when the count is odd
    return (np.max if sense == ">=" else np.min)(middle, axis=0)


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
