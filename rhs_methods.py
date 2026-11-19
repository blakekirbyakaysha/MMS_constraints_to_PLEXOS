"""RHS half-hour preparation and pooling methods.

Used by step2_test_rhs_methods.py (to compare methods) and step3_build_plexos.py
(to build the final month x half-hour profile).

Flow:  5-minute RHS  ->  prepare_half_hours()  ->  profile(method, stat)  ->  576 cells (12 months x 48 half-hours)
"""
import numpy as np
import pandas as pd

# =============================================================================
# SETTINGS
# =============================================================================
SENTINEL = 1e20          # |RHS| at or above this is a "no limit" placeholder (constraint swamped)
NO_LIMIT_VALUE = 1e5     # MW. Half-hours with only "no limit" values are kept as this large number,
                         # so the median / P10 show a cell as "mostly not limiting". Mean ignores them.
SEASONS = [[12, 1, 2], [3, 4, 5], [6, 7, 8], [9, 10, 11]]   # used by the season_hh method
BLOCK_SIZE = 8           # half-hours per block in the month_4h method (8 = 4 hours)


# =============================================================================
# DATA PREP
# =============================================================================
def prepare_half_hours(rhs_5min):
    """Turn 5-minute RHS rows into half-hourly rows.

    df_hh columns: date, month, hh (1..48), week (ISO), rhs, no_limit, binding_hh (and lhs, the actual flow, if the input has an LHS column).
    Half-hour RHS = mean of its finite 5-minute values (a finite value wins over a "no limit" one).
    If all its values are "no limit", rhs = NO_LIMIT_VALUE and no_limit = True.
    """
    df = rhs_5min.copy()
    df["RHS"] = pd.to_numeric(df["RHS"], errors="coerce")
    df = df.dropna(subset=["RHS"])
    df["is_limit"] = df["RHS"].abs() >= SENTINEL     # swamped / "no limit"
    df["RHS"] = df["RHS"].where(~df["is_limit"])     # sentinel -> NaN so the mean skips it

    # SETTLEMENTDATE is the END of the 5-minute interval, so shift back 5 min to get the
    # interval start. Then 00:00-00:25 belongs to half-hour 1 and 23:30-23:55 to half-hour 48.
    t = df["SETTLEMENTDATE"] - pd.Timedelta(minutes=5)
    df["date"] = t.dt.normalize()
    df["month"] = t.dt.month
    df["hh"] = t.dt.hour * 2 + t.dt.minute // 30 + 1
    df["binding"] = (df["MARGINALVALUE"] != 0).astype(int)

    aggs = {"rhs": ("RHS", "mean"), "binding_hh": ("binding", "max")}
    if "LHS" in df.columns:          # optional: actual flow, used only by step2's flow-cut score
        df["LHS"] = pd.to_numeric(df["LHS"], errors="coerce")
        aggs["lhs"] = ("LHS", "mean")
    df_hh = df.groupby(["date", "month", "hh"], as_index=False).agg(**aggs)
    df_hh["binding_hh"] = df_hh["binding_hh"].astype(bool)
    df_hh["no_limit"] = df_hh["rhs"].isna()
    df_hh["rhs"] = df_hh["rhs"].fillna(NO_LIMIT_VALUE)
    df_hh["week"] = df_hh["date"].dt.isocalendar().week.astype(int)
    return df_hh


# =============================================================================
# POOLING METHODS
# Each method says which (month, hh) cells feed the value of cell (month m, half-hour h).
# =============================================================================
def wrap(x, n):
    """Wrap a 1..n number around (0 -> n, n+1 -> 1)."""
    return (x - 1) % n + 1


def pool_month_hh(m, h):
    return [(m, h)]


def pool_roll3_hh1(m, h):
    # months m-1..m+1 (Dec wraps to Jan) x half-hours h-1..h+1 (48 wraps to 1)
    return [(wrap(m + dm, 12), wrap(h + dh, 48)) for dm in (-1, 0, 1) for dh in (-1, 0, 1)]


def pool_season_hh(m, h):
    season = next(s for s in SEASONS if m in s)
    return [(mm, h) for mm in season]


def pool_month_4h(m, h):
    first = (h - 1) // BLOCK_SIZE * BLOCK_SIZE + 1
    return [(m, hh) for hh in range(first, first + BLOCK_SIZE)]


METHODS = {
    "month_hh": pool_month_hh,
    "roll3_hh1": pool_roll3_hh1,
    "season_hh": pool_season_hh,
    "month_4h": pool_month_4h,
}


def stat_of(values, stat):
    """One number from a pool of values. stat = "median", "mean" or "pNN" (e.g. "p25", "p90").

    "p50" and "median" give the same answer.
    """
    if stat == "median":
        return float(np.median(values))
    if stat == "mean":
        return float(np.mean(values))
    return float(np.percentile(values, percentile_of(stat)))


def percentile_of(stat):
    """"p25" -> 25.0. Raises ValueError for anything that is not "pNN" with NN between 0 and 100."""
    if len(stat) > 1 and stat[0] == "p":
        try:
            q = float(stat[1:])
        except ValueError:
            q = None
        if q is not None and 0 <= q <= 100:
            return q
    raise ValueError(f"Unknown stat: {stat}")


def _fill_empty_cells(value):
    """Fill cells with no data (e.g. the constraint was not invoked that month) from the nearest
    month that has data at the same half-hour. Returns (DataFrame[month, hh, value], n_filled)."""
    n_filled = 0
    have_data = set(value)               # snapshot, so a filled cell never copies another filled cell
    for m in range(1, 13):
        for h in range(1, 49):
            if (m, h) in have_data:
                continue
            n_filled += 1
            donors = [mm for mm in range(1, 13) if (mm, h) in have_data]
            if not donors:
                value[(m, h)] = np.nan       # nothing to copy from; caller reports this
                continue
            # nearest month, counting Dec and Jan as neighbours
            nearest = min(donors, key=lambda mm: min(abs(mm - m), 12 - abs(mm - m)))
            value[(m, h)] = value[(nearest, h)]
    rows = [{"month": m, "hh": h, "value": value[(m, h)]} for m in range(1, 13) for h in range(1, 49)]
    return pd.DataFrame(rows), n_filled


def _cell_pools(df_hh, method):
    """For every (month, hh) cell, the pooled array of RHS values that feed it (cells with no data are left out)."""
    # Group the RHS values by (month, hh) with plain numpy (fast, and avoids thousands of small DataFrame slices)
    key = df_hh["month"].to_numpy() * 100 + df_hh["hh"].to_numpy()
    order = np.argsort(key, kind="stable")
    key_sorted = key[order]
    rhs_sorted = df_hh["rhs"].to_numpy()[order]
    uniq, start = np.unique(key_sorted, return_index=True)
    cells = {(int(k // 100), int(k % 100)): chunk
             for k, chunk in zip(uniq, np.split(rhs_sorted, start[1:]))}
    pool_fn = METHODS[method]
    pools = {}
    for m in range(1, 13):
        for h in range(1, 49):
            arrays = [cells[k] for k in pool_fn(m, h) if k in cells]
            if arrays:
                pools[(m, h)] = np.concatenate(arrays)
    return pools


def profile(df_hh, method, stat="median"):
    """Month x half-hour profile. Returns (DataFrame[month, hh, value] with 576 rows, n_filled).

    Cells with no data are filled from the nearest month that has data at the same half-hour.
    """
    # The mean can't cope with one huge "no limit" value, so it skips those half-hours
    if stat == "mean":
        df_hh = df_hh[~df_hh["no_limit"]]
    pools = _cell_pools(df_hh, method)
    return _fill_empty_cells({k: stat_of(v, stat) for k, v in pools.items()})


def profile_many(df_hh, method, stats):
    """Same as profile() for several stats at once. Returns {stat: (profile DataFrame, n_filled)}.

    The cell pools are built once and all percentiles come from one np.percentile call per cell, which
    keeps a big grid of runs fast. Each result is identical to profile(df_hh, method, stat).

    Note on "no limit" half-hours: they are kept as NO_LIMIT_VALUE, so at a high percentile more cells land on that
    value and the profile says "constraint off" there. That is intended: step2 picks it up as bound_but_off_hours.
    """
    results = {}
    pct_stats = [s for s in stats if s not in ("median", "mean")]
    if pct_stats:
        qs = [percentile_of(s) for s in pct_stats]
        pools = _cell_pools(df_hh, method)
        vals = {k: np.percentile(v, qs) for k, v in pools.items()}      # one call per cell, all percentiles
        for j, s in enumerate(pct_stats):
            results[s] = _fill_empty_cells({k: float(v[j]) for k, v in vals.items()})
    for s in stats:
        if s in ("median", "mean"):
            results[s] = profile(df_hh, method, s)
    return {s: results[s] for s in stats}
