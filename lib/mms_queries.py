"""All NEOpoint (MMS) access for the MMS-constraints-to-PLEXOS tool.

Every function returns a pandas DataFrame with upper-case column names.
Run `python -m lib.mms_queries` from the repo root for a quick smoke test.
"""
import io
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# Use the operating system's certificate store (on a company network the traffic-inspection CA is in it), so HTTPS is
# properly verified. Needs `pip install truststore`; without it Python falls back to its own certifi bundle.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

HERE = Path(__file__).resolve().parents[1]    # repo root (this file is in lib)

# =============================================================================
# SETTINGS
# =============================================================================
NEOPOINT_URL = "https://www.neopoint.com.au/data/query"
# The NEOpoint key is read from the NEOPOINT_API_KEY environment variable, or else from neopoint_key.txt in this
# folder (one line, never commit it). It is not stored in the code.
KEY_FILE = HERE / "neopoint_key.txt"
API_KEY = os.environ.get("NEOPOINT_API_KEY") or (KEY_FILE.read_text().strip() if KEY_FILE.exists() else "")
if not API_KEY:
    sys.exit("No NEOpoint key: set the NEOPOINT_API_KEY environment variable or put the key in neopoint_key.txt.")
LOOKBACK_MONTHS = 12                  # length of the ranking / RHS window
CACHE_DIR = HERE / "cache" / "constraint_data"    # RHS / LHS / marginal value downloads (safe to delete)
COVERAGE_FILE = CACHE_DIR / "_coverage.csv"   # what period each cached constraint covers
ID_CHUNK = 100                       # GENCONIDs per LHS query


# =============================================================================
# HELPERS
# =============================================================================
BUSY_RETRIES = 30                     # waits (10 s, 20 s ... capped at 60 s) when the account is at its concurrent-request limit


def is_busy_reply(text):
    """True if NEOpoint answered with its concurrent-request limit message instead of data."""
    return "concurrent requests" in text[:300].lower()


def qt_post_request(sql, retries=3):
    """Send a query to NEOpoint and return a DataFrame (retries on failure)."""
    params = {"query": sql, "key": API_KEY, "format": "csv"}
    busy_tries = 0
    attempt = 0
    while attempt < retries:
        attempt += 1
        try:
            response = requests.post(NEOPOINT_URL, params=params, timeout=120)
            response.raise_for_status()
            if not response.text.strip():
                raise ValueError("NEOpoint returned an empty response.")
            if busy_tries < BUSY_RETRIES and is_busy_reply(response.text):
                # the account's concurrent-request limit: HTTP 200 with the message as the CSV header. Wait and ask again
                # (does not use up one of the `retries` attempts).
                busy_tries += 1
                wait = min(10 * busy_tries, 60)
                print(f"NEOpoint is at its concurrent-request limit; waiting {wait}s (try {busy_tries}/{BUSY_RETRIES})")
                time.sleep(wait)
                attempt -= 1
                continue
            return pd.read_csv(io.StringIO(response.text))
        except (requests.exceptions.RequestException, pd.errors.ParserError, ValueError) as exc:
            print(f"Query attempt {attempt}/{retries} failed: {exc}")
            if attempt < retries:
                time.sleep(5)
    raise RuntimeError(f"Query failed after {retries} attempts.")


def run_query(sql):
    """Run a query and upper-case the column names."""
    df = qt_post_request(sql)
    df.columns = [str(c).strip().upper() for c in df.columns]
    return df


def safe_name(genconid):
    """File-safe version of a constraint ID (same rule as the old notebook)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", genconid)


def month_edges(start, end):
    """Split (start, end] into month-sized pieces: list of (from, to) Timestamps."""
    edges = list(pd.date_range(start, end, freq="MS"))
    edges = [start] + [e for e in edges if start < e < end] + [end]
    return list(zip(edges[:-1], edges[1:]))


def keep_latest_version(df, key_cols):
    """Keep only rows at the latest (EFFECTIVEDATE, VERSIONNO) per key_cols.

    Only versions already effective (EFFECTIVEDATE <= today) are considered.
    """
    df = df.copy()
    df["EFFECTIVEDATE"] = pd.to_datetime(df["EFFECTIVEDATE"], errors="coerce")
    df["VERSIONNO"] = pd.to_numeric(df["VERSIONNO"], errors="coerce")
    df = df[df["EFFECTIVEDATE"] <= pd.Timestamp.today()]
    # Step 1: latest effective date per key. Step 2: highest version on that date.
    # (Two separate maxes would fail where an older date has a higher version number.)
    df = df[df["EFFECTIVEDATE"] == df.groupby(key_cols)["EFFECTIVEDATE"].transform("max")]
    df = df[df["VERSIONNO"] == df.groupby(key_cols)["VERSIONNO"].transform("max")]
    return df


# =============================================================================
# TIME WINDOW
# =============================================================================
def latest_dispatch_time():
    """Latest SETTLEMENTDATE in DISPATCHCONSTRAINT."""
    df = run_query("SELECT MAX(SETTLEMENTDATE) AS LATEST FROM mms.dispatchconstraint")
    return pd.to_datetime(df["LATEST"].iloc[0])


def lookback_window(offset_months=0):
    """(start, end): end = latest MMS data floored to midnight, start = end - 12 months.

    offset_months shifts both ends back, e.g. lookback_window(12) is the year before the default window.
    """
    end = latest_dispatch_time().floor("D") - pd.DateOffset(months=offset_months)
    start = end - pd.DateOffset(months=LOOKBACK_MONTHS)
    return start, end


# =============================================================================
# CONSTRAINT DEFINITIONS
# =============================================================================
def get_gencondata():
    """Latest version of every GENCONID."""
    sql = """
    SELECT GENCONID, CONSTRAINTTYPE, CONSTRAINTVALUE, DESCRIPTION, EFFECTIVEDATE, VERSIONNO
    FROM mms.gencondata
    """
    df = run_query(sql)
    df = keep_latest_version(df, ["GENCONID"])
    df = df.drop_duplicates(subset=["GENCONID"], keep="last")
    return df[["GENCONID", "CONSTRAINTTYPE", "CONSTRAINTVALUE", "DESCRIPTION", "EFFECTIVEDATE", "VERSIONNO"]].reset_index(drop=True)


def get_binding_summary(start, end):
    """One row per CONSTRAINTID: intervals invoked / binding, sum |MV|, months binding.

    Aggregation is done on the server, one month at a time. If NEOpoint rejects
    GROUP BY / CASE, falls back to pulling binding rows only (no INTERVALS_INVOKED).
    """
    pieces = []
    for m_start, m_end in month_edges(start, end):
        sql = f"""
        SELECT CONSTRAINTID,
               COUNT(*) AS INTERVALS_INVOKED,
               SUM(CASE WHEN MARGINALVALUE <> 0 THEN 1 ELSE 0 END) AS INTERVALS_BINDING,
               SUM(ABS(MARGINALVALUE)) AS SUM_ABS_MV
        FROM mms.dispatchconstraint
        WHERE INTERVENTION = 0 AND SETTLEMENTDATE > '{m_start:%Y-%m-%d %H:%M:%S}'
              AND SETTLEMENTDATE <= '{m_end:%Y-%m-%d %H:%M:%S}'
        GROUP BY CONSTRAINTID
        """
        t0 = time.time()
        df = run_query(sql)
        print(f"  binding summary {m_start:%Y-%m-%d} to {m_end:%Y-%m-%d}: {len(df)} constraints, {time.time() - t0:.1f}s")
        pieces.append(df)
    all_months = pd.concat(pieces, ignore_index=True)
    all_months["MONTH_BINDING"] = (all_months["INTERVALS_BINDING"] > 0).astype(int)
    out = all_months.groupby("CONSTRAINTID", as_index=False).agg(
        INTERVALS_INVOKED=("INTERVALS_INVOKED", "sum"),
        INTERVALS_BINDING=("INTERVALS_BINDING", "sum"),
        SUM_ABS_MV=("SUM_ABS_MV", "sum"),
        MONTHS_BINDING=("MONTH_BINDING", "sum"),
    )
    return out


# =============================================================================
# CONSTRAINT LEFT-HAND SIDE
# =============================================================================
def get_lhs_terms(ids):
    """Long table of LHS terms: GENCONID, TERM_TYPE (CP/IC/REGION), TERM_ID, FACTOR, BIDTYPE."""
    tables = [
        # (type, table, id column, BIDTYPE column; the IC table has none)
        ("CP", "mms.spdconnectionpointconstraint", "CONNECTIONPOINTID", "BIDTYPE"),
        ("IC", "mms.spdinterconnectorconstraint", "INTERCONNECTORID", "NULL"),
        ("REGION", "mms.spdregionconstraint", "REGIONID", "BIDTYPE"),
    ]
    ids = list(ids)
    pieces = []
    for term_type, table, id_col, bid_col in tables:
        for i in range(0, len(ids), ID_CHUNK):
            chunk = ids[i:i + ID_CHUNK]
            in_list = ",".join("'" + g.replace("'", "''") + "'" for g in chunk)
            sql = f"""
            SELECT GENCONID, {id_col} AS TERM_ID, FACTOR, {bid_col} AS BIDTYPE, EFFECTIVEDATE, VERSIONNO
            FROM {table} WHERE GENCONID IN ({in_list})
            """
            df = run_query(sql)
            if "TERM_ID" not in df.columns:  # query failed: don't silently lose terms
                raise RuntimeError(f"LHS query on {table} returned unexpected columns: {list(df.columns)}")
            if df.empty:
                continue
            df = keep_latest_version(df, ["GENCONID"])  # latest version per constraint
            df["TERM_TYPE"] = term_type
            pieces.append(df[["GENCONID", "TERM_TYPE", "TERM_ID", "FACTOR", "BIDTYPE"]])
    if not pieces:
        return pd.DataFrame(columns=["GENCONID", "TERM_TYPE", "TERM_ID", "FACTOR", "BIDTYPE"])
    return pd.concat(pieces, ignore_index=True)


def get_cp_to_duid():
    """Connection point -> DUID (all DUIDs still current). One CP can have several DUIDs."""
    df = run_query("SELECT DUID, CONNECTIONPOINTID, REGIONID, START_DATE, END_DATE FROM mms.dudetailsummary")
    df["END_DATE"] = pd.to_datetime(df["END_DATE"], errors="coerce")
    return df[df["END_DATE"] > pd.Timestamp.today()].reset_index(drop=True)


def get_duid_types():
    """DUID -> DISPATCHTYPE (GENERATOR / LOAD / BIDIRECTIONAL), read live from MMS (a Series indexed by DUID).

    Replaces the old df_infomation.xlsx. Uses the latest DUDETAILSUMMARY row per DUID.
    (It agrees with GENUNITS.GENSETTYPE for every DUID in both, and also covers newer DUIDs.)
    """
    df = run_query("SELECT DUID, DISPATCHTYPE, END_DATE FROM mms.dudetailsummary")
    df["END_DATE"] = pd.to_datetime(df["END_DATE"], errors="coerce")
    df = df.sort_values("END_DATE").drop_duplicates("DUID", keep="last")
    return df.set_index("DUID")["DISPATCHTYPE"]


def get_duid_schedule_types():
    """DUID -> SCHEDULE_TYPE (SCHEDULED / SEMI-SCHEDULED / NON-SCHEDULED), latest DUDETAILSUMMARY row per DUID."""
    df = run_query("SELECT DUID, SCHEDULE_TYPE, END_DATE FROM mms.dudetailsummary")
    df["END_DATE"] = pd.to_datetime(df["END_DATE"], errors="coerce")
    df = df.sort_values("END_DATE").drop_duplicates("DUID", keep="last")
    return df.set_index("DUID")["SCHEDULE_TYPE"]


# =============================================================================
# RHS / LHS HISTORY
# =============================================================================
COLUMNS = ["SETTLEMENTDATE", "RHS", "LHS", "MARGINALVALUE"]


def read_coverage():
    """cache/constraint_data/_coverage.csv: for each cached constraint, the period already downloaded.

    Needed because a constraint that was not invoked for a while has no rows, so the data
    alone can't tell us whether that period was downloaded or not.
    """
    if COVERAGE_FILE.exists():
        cov = pd.read_csv(COVERAGE_FILE, parse_dates=["COVERED_FROM", "COVERED_TO"])
        return cov.set_index("NAME")
    return pd.DataFrame(columns=["COVERED_FROM", "COVERED_TO"]).rename_axis("NAME")


def download_constraint_data(genconid, start, end):
    """Download 5-minute RHS, LHS (actual flow) and MARGINALVALUE for (start, end], one month at a time."""
    pieces = []
    for m_start, m_end in month_edges(start, end):
        sql = f"""
        SELECT SETTLEMENTDATE, RHS, LHS, MARGINALVALUE
        FROM mms.dispatchconstraint
        WHERE CONSTRAINTID = '{genconid}' AND INTERVENTION = 0
              AND SETTLEMENTDATE > '{m_start:%Y-%m-%d %H:%M:%S}'
              AND SETTLEMENTDATE <= '{m_end:%Y-%m-%d %H:%M:%S}'
        """
        pieces.append(run_query(sql))
    pieces = [p for p in pieces if not p.empty]
    df = pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame(columns=COLUMNS)
    df["SETTLEMENTDATE"] = pd.to_datetime(df["SETTLEMENTDATE"])
    return df


def get_rhs_with_lhs(genconid, start, end):
    """5-minute RHS, LHS (actual flow) and MARGINALVALUE for one constraint, cached to cache/constraint_data/.

    If the cache already covers the start of the window, only the new period (from the end of
    the cached data to `end`) is downloaded and appended. Otherwise the whole window is downloaded.
    A cache file without the LHS column (older format) is re-downloaded in full.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    name = safe_name(genconid)
    cache_file = CACHE_DIR / f"{name}.csv"
    cov = read_coverage()

    cached = None
    fetch_from = start
    # usable only if it starts early enough AND reaches the window (otherwise there would be a gap between
    # COVERED_TO and start that the coverage record would wrongly claim)
    if (cache_file.exists() and name in cov.index and cov.loc[name, "COVERED_FROM"] <= start
            and cov.loc[name, "COVERED_TO"] >= start):
        cached = pd.read_csv(cache_file, parse_dates=["SETTLEMENTDATE"])
        if "LHS" in cached.columns:
            fetch_from = max(cov.loc[name, "COVERED_TO"], start)   # only the part not yet downloaded
        else:
            cached = None

    if cached is None or fetch_from < end:
        new = download_constraint_data(genconid, fetch_from, end)
        df = new if cached is None else pd.concat([cached, new], ignore_index=True)
        df = df.drop_duplicates(subset="SETTLEMENTDATE").sort_values("SETTLEMENTDATE").reset_index(drop=True)
        # Older history is kept (the outage build reads 24 months, the system-normal build 12), so the file
        # covers from the earlier of the old coverage start and this window's start.
        covered_from = start if cached is None else min(cov.loc[name, "COVERED_FROM"], start)
        df.to_csv(cache_file, index=False)
        cov.loc[name, ["COVERED_FROM", "COVERED_TO"]] = [covered_from, end]
        cov.reset_index().to_csv(COVERAGE_FILE, index=False)
        cached = df
        print(f"  downloaded {fetch_from:%Y-%m-%d} to {end:%Y-%m-%d}: {len(new)} rows")
    return cached[(cached["SETTLEMENTDATE"] > start) & (cached["SETTLEMENTDATE"] <= end)].reset_index(drop=True)


def get_rhs(genconid, start, end):
    """Same cached data as get_rhs_with_lhs (the LHS column is simply ignored by callers that don't need it)."""
    return get_rhs_with_lhs(genconid, start, end)


BULK_THREADS = 3                     # parallel NEOpoint queries in cache_rhs_many


def _fetch_bulk(m_start, m_end, ids):
    """5-minute rows for several constraints in (m_start, m_end] (one query)."""
    in_list = ",".join("'" + g.replace("'", "''") + "'" for g in ids)
    df = run_query(f"""
        SELECT CONSTRAINTID, SETTLEMENTDATE, RHS, LHS, MARGINALVALUE FROM mms.dispatchconstraint
        WHERE INTERVENTION = 0 AND {sql_period(m_start, m_end)} AND CONSTRAINTID IN ({in_list})""")
    if "CONSTRAINTID" not in df.columns:      # an empty result still has its header, so this is an error message
        raise RuntimeError(f"bulk RHS query {m_start:%Y-%m} returned unexpected columns: {list(df.columns)}")
    return df


def cache_rhs_many(ids, start, end, label=""):
    """Make sure cache/constraint_data/ covers (start, end] for every constraint in ids, downloading in bulk.

    Same files and _coverage.csv as get_rhs_with_lhs, so get_rhs(genconid, start, end) afterwards reads from the cache.
    Constraints are grouped by the date their missing period starts; each group is fetched one month at a time,
    ID_CHUNK constraints per query, and the cache and coverage are updated after every month, so a stopped run
    resumes where it left off. Meant for the outage build, where hundreds of constraints are rarely in dispatch
    and one query per constraint per month would take hours.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cov = read_coverage()
    need = {}                                     # fetch_from -> [(genconid, fresh)]
    for g in sorted(set(ids)):
        name = safe_name(g)
        covered = (CACHE_DIR / f"{name}.csv").exists() and name in cov.index and cov.loc[name, "COVERED_FROM"] <= start
        if covered and cov.loc[name, "COVERED_TO"] >= end:
            continue
        if covered and cov.loc[name, "COVERED_TO"] >= start:
            need.setdefault(cov.loc[name, "COVERED_TO"], []).append((g, False))
        else:
            need.setdefault(start, []).append((g, True))
    n_ids = sum(len(v) for v in need.values())
    if not n_ids:
        return
    print(f"  RHS history {label}: downloading for {n_ids} constraints ({len(set(ids)) - n_ids} already cached)")
    t0 = time.time()
    for fetch_from, group in sorted(need.items()):
        fresh = {g for g, f in group if f}
        gids = [g for g, _ in group]
        chunks = [gids[i:i + ID_CHUNK] for i in range(0, len(gids), ID_CHUNK)]
        months = month_edges(fetch_from, end)
        for k, (m_start, m_end) in enumerate(months, 1):
            with ThreadPoolExecutor(BULK_THREADS) as ex:
                parts = list(ex.map(lambda c: _fetch_bulk(m_start, m_end, c), chunks))
            got = pd.concat(parts, ignore_index=True)
            got["SETTLEMENTDATE"] = pd.to_datetime(got["SETTLEMENTDATE"])
            by_id = dict(tuple(got.groupby("CONSTRAINTID")))
            for g in gids:
                name = safe_name(g)
                f = CACHE_DIR / f"{name}.csv"
                new = by_id.get(g, pd.DataFrame(columns=["CONSTRAINTID"] + COLUMNS))[COLUMNS]
                if g in fresh:                     # first month of a fresh download replaces any old file
                    new.drop_duplicates(subset="SETTLEMENTDATE").sort_values("SETTLEMENTDATE").to_csv(f, index=False)
                    covered_from = start
                    fresh.discard(g)
                else:
                    if len(new):
                        old = pd.read_csv(f, parse_dates=["SETTLEMENTDATE"])
                        df = pd.concat([old, new], ignore_index=True)
                        df.drop_duplicates(subset="SETTLEMENTDATE").sort_values("SETTLEMENTDATE").to_csv(f, index=False)
                    covered_from = cov.loc[name, "COVERED_FROM"]
                cov.loc[name, ["COVERED_FROM", "COVERED_TO"]] = [covered_from, m_end]
            cov.reset_index().to_csv(COVERAGE_FILE, index=False)
            print(f"    {m_start:%Y-%m-%d} to {m_end:%Y-%m-%d}: {len(got)} rows for {len(gids)} constraints "
                  f"({k}/{len(months)}, {(time.time() - t0) / 60:.1f} min)")


# =============================================================================
# BINDING INTERVALS AND REGIONAL PRICES (used by step1b)
# =============================================================================
BINDING_CACHE_DIR = HERE / "cache" / "binding_intervals"
PRICE_CACHE_DIR = HERE / "cache" / "prices"
BINDING_COLUMNS = ["SETTLEMENTDATE", "CONSTRAINTID", "MARGINALVALUE", "LHS", "RHS", "VIOLATIONDEGREE"]


def is_full_past_month(m_start, m_end):
    """True if (m_start, m_end] is one whole calendar month that has already ended, so it can be cached."""
    return (m_start == m_start.normalize() and m_start.day == 1
            and m_end == m_start + pd.DateOffset(months=1)
            and m_end <= pd.Timestamp.today().normalize())


def sql_period(m_start, m_end):
    return (f"SETTLEMENTDATE > '{m_start:%Y-%m-%d %H:%M:%S}' "
            f"AND SETTLEMENTDATE <= '{m_end:%Y-%m-%d %H:%M:%S}'")


def download_binding(ids, m_start, m_end):
    """Binding 5-minute rows (MARGINALVALUE <> 0) for the given IDs in (m_start, m_end], ID_CHUNK IDs per query."""
    ids = list(ids)
    pieces = []
    for i in range(0, len(ids), ID_CHUNK):
        in_list = ",".join("'" + g.replace("'", "''") + "'" for g in ids[i:i + ID_CHUNK])
        sql = f"""
        SELECT {", ".join(BINDING_COLUMNS)}
        FROM mms.dispatchconstraint
        WHERE INTERVENTION = 0 AND MARGINALVALUE <> 0 AND CONSTRAINTID IN ({in_list})
              AND {sql_period(m_start, m_end)}
        """
        df = run_query(sql)
        if not df.empty and "CONSTRAINTID" not in df.columns:
            raise RuntimeError(f"Binding query returned unexpected columns: {list(df.columns)}")
        if not df.empty:
            pieces.append(df[BINDING_COLUMNS])
    return pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame(columns=BINDING_COLUMNS)


def get_binding_intervals(ids, start, end):
    """Every binding 5-minute interval (MARGINALVALUE <> 0, INTERVENTION = 0) for the given IDs in (start, end].

    Columns: SETTLEMENTDATE, CONSTRAINTID, MARGINALVALUE, LHS, RHS, VIOLATIONDEGREE.
    Downloaded one month at a time. Whole past months are cached in cache/binding_intervals/<YYYY-MM>.csv, with
    <YYYY-MM>_ids.txt listing the IDs already queried for that month (a constraint that never bound has no rows,
    so the data alone can't say whether it was queried). On a rerun only the missing IDs are fetched.
    Partial months at the window edges are always downloaded fresh.
    """
    BINDING_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ids = sorted(set(ids))
    pieces = []
    for m_start, m_end in month_edges(start, end):
        t0 = time.time()
        if not is_full_past_month(m_start, m_end):
            df = download_binding(ids, m_start, m_end)
            print(f"  binding {m_start:%Y-%m-%d} to {m_end:%Y-%m-%d} (partial month): {len(df)} rows, {time.time() - t0:.0f}s")
        else:
            data_file = BINDING_CACHE_DIR / f"{m_start:%Y-%m}.csv"
            ids_file = BINDING_CACHE_DIR / f"{m_start:%Y-%m}_ids.txt"
            done = set(ids_file.read_text().splitlines()) if ids_file.exists() and data_file.exists() else set()
            cached = pd.read_csv(data_file) if done else pd.DataFrame(columns=BINDING_COLUMNS)
            missing = [g for g in ids if g not in done]
            if missing:
                new = download_binding(missing, m_start, m_end)
                cached = pd.concat([cached, new], ignore_index=True) if len(cached) else new
                cached.to_csv(data_file, index=False)
                ids_file.write_text("\n".join(sorted(done | set(missing))))
                print(f"  binding {m_start:%Y-%m}: {len(missing)} IDs downloaded, {len(new)} rows, {time.time() - t0:.0f}s")
            df = cached[cached["CONSTRAINTID"].isin(ids)]
        pieces.append(df)
    pieces = [p for p in pieces if len(p)]
    out = pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame(columns=BINDING_COLUMNS)
    out["SETTLEMENTDATE"] = pd.to_datetime(out["SETTLEMENTDATE"])
    return out.drop_duplicates(subset=["SETTLEMENTDATE", "CONSTRAINTID"]).reset_index(drop=True)


def get_region_prices(start, end):
    """5-minute regional RRP (INTERVENTION = 0) in (start, end]: SETTLEMENTDATE, REGIONID, RRP.

    One month at a time; whole past months are cached in cache/prices/<YYYY-MM>.csv.
    """
    PRICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    pieces = []
    for m_start, m_end in month_edges(start, end):
        cache_file = PRICE_CACHE_DIR / f"{m_start:%Y-%m}.csv"
        full = is_full_past_month(m_start, m_end)
        if full and cache_file.exists():
            df = pd.read_csv(cache_file)
        else:
            df = run_query(f"SELECT SETTLEMENTDATE, REGIONID, RRP FROM mms.dispatchprice "
                           f"WHERE INTERVENTION = 0 AND {sql_period(m_start, m_end)}")
            if "RRP" not in df.columns:
                raise RuntimeError(f"Price query returned unexpected columns: {list(df.columns)}")
            if full:
                df.to_csv(cache_file, index=False)
            print(f"  prices {m_start:%Y-%m-%d} to {m_end:%Y-%m-%d}: {len(df)} rows")
        pieces.append(df)
    out = pd.concat(pieces, ignore_index=True)
    out["SETTLEMENTDATE"] = pd.to_datetime(out["SETTLEMENTDATE"])
    return out.drop_duplicates(subset=["SETTLEMENTDATE", "REGIONID"]).reset_index(drop=True)


# =============================================================================
# EQUIPMENT RATINGS (used by the outage RHS, lib/outage_rhs.py)
# =============================================================================
RATING_CACHE_DIR = HERE / "cache" / "ratings"
RATING_COLUMNS = ["SPD_ID", "SETTLEMENTDATE", "RATINGVALUE"]


def rating_runs(df, m_end):
    """Run-length encode 5-minute ratings to keep the cache small (a rating often holds for hours).

    Keeps a row where an SPD_ID starts, its value changes, or it resumes after a gap. Adds a NaN row 5 minutes after
    the last value before a gap, and after the last value if the data stops before m_end, so a lookup never carries
    a value across missing data. Read a value back with "the last row at or before this time"."""
    df = df.sort_values(["SPD_ID", "SETTLEMENTDATE"]).reset_index(drop=True)
    if df.empty:
        return df[RATING_COLUMNS]
    five = pd.Timedelta(minutes=5).to_timedelta64()
    s, t = df["SPD_ID"].to_numpy(), df["SETTLEMENTDATE"].to_numpy("datetime64[ns]")
    v = pd.to_numeric(df["RATINGVALUE"], errors="coerce").to_numpy(float)
    first = pd.Series(s).ne(pd.Series(s).shift()).to_numpy()
    gap = ~first & pd.Series(t).diff().ne(pd.Timedelta(minutes=5)).to_numpy()
    changed = pd.Series(v).ne(pd.Series(v).shift()).to_numpy()
    keep = first | gap | changed
    last = pd.Series(first).shift(-1, fill_value=True).to_numpy()
    gap_idx = np.where(gap)[0] - 1                    # the last row before each gap
    stop = last & (t < m_end.to_datetime64())
    parts = [pd.DataFrame({"SPD_ID": s[keep], "SETTLEMENTDATE": t[keep], "RATINGVALUE": v[keep]}),
             pd.DataFrame({"SPD_ID": s[gap_idx], "SETTLEMENTDATE": t[gap_idx] + five, "RATINGVALUE": float("nan")}),
             pd.DataFrame({"SPD_ID": s[stop], "SETTLEMENTDATE": t[stop] + five, "RATINGVALUE": float("nan")})]
    return pd.concat(parts, ignore_index=True).sort_values(["SPD_ID", "SETTLEMENTDATE"])[RATING_COLUMNS]


def get_ratings(spd_ids, start, end):
    """Equipment ratings used by dispatch (mms.network_realtimerating, MW, one value per 5-minute interval) for these
    SPD_IDs in (start, end], run-length encoded (rating_runs): SPD_ID, SETTLEMENTDATE, RATINGVALUE.

    SPD_ID is the ID of an E ("entered value") term in a constraint's RHS formula (GENERICCONSTRAINTRHS), e.g.
    NRATSE_LDNC81 = the emergency rating of line 81. AEMO publishes some ratings only while a constraint using them
    is in dispatch, so expect gaps. Whole past months are cached in cache/ratings/<YYYY-MM>.csv, with the IDs already
    queried listed in <YYYY-MM>_ids.txt; a rerun only queries IDs that month hasn't seen.
    """
    RATING_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    spd_ids = sorted(set(spd_ids))
    pieces = []
    for m_start, m_end in month_edges(start, end):
        full = is_full_past_month(m_start, m_end)
        f, f_ids = RATING_CACHE_DIR / f"{m_start:%Y-%m}.csv", RATING_CACHE_DIR / f"{m_start:%Y-%m}_ids.txt"
        have = pd.read_csv(f, parse_dates=["SETTLEMENTDATE"]) if (full and f.exists()) else pd.DataFrame(columns=RATING_COLUMNS)
        seen = set(f_ids.read_text().split()) if (full and f_ids.exists()) else set()
        todo = [s for s in spd_ids if s not in seen]
        new = []
        for i in range(0, len(todo), ID_CHUNK):
            chunk = todo[i:i + ID_CHUNK]
            in_list = ",".join("'" + s.replace("'", "''") + "'" for s in chunk)
            df = run_query(f"SELECT SPD_ID, SETTLEMENTDATE, RATINGVALUE FROM mms.network_realtimerating "
                           f"WHERE {sql_period(m_start, m_end)} AND SPD_ID IN ({in_list})")
            if "SPD_ID" not in df.columns:
                if len(df.columns):
                    raise RuntimeError(f"rating query {m_start:%Y-%m} returned unexpected columns: {list(df.columns)}")
                df = pd.DataFrame(columns=RATING_COLUMNS)
            df["SETTLEMENTDATE"] = pd.to_datetime(df["SETTLEMENTDATE"])
            new.append(rating_runs(df, m_end))
        if todo:
            print(f"  ratings {m_start:%Y-%m}: {len(todo)} IDs downloaded")
        month = pd.concat([have] + new, ignore_index=True)
        if full and todo:
            month.to_csv(f, index=False)
            f_ids.write_text("\n".join(sorted(seen | set(todo))) + "\n")
        pieces.append(month[month["SPD_ID"].isin(spd_ids)])
    out = pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame(columns=RATING_COLUMNS)
    out["SETTLEMENTDATE"] = pd.to_datetime(out["SETTLEMENTDATE"])
    out["RATINGVALUE"] = pd.to_numeric(out["RATINGVALUE"], errors="coerce")
    return out.sort_values(["SPD_ID", "SETTLEMENTDATE"]).drop_duplicates(["SPD_ID", "SETTLEMENTDATE"], keep="last")


# =============================================================================
# SMOKE TEST
# =============================================================================
if __name__ == "__main__":
    TEST_IDS = ["N^^V_NIL_1", "V::N_NIL_V2"]

    print("1. Lookback window")
    start, end = lookback_window()
    print(f"   {start} -> {end}")

    print("2. Binding summary, last week only")
    wk_start = end - pd.Timedelta(days=7)
    t0 = time.time()
    summary = get_binding_summary(wk_start, end)
    print(f"   {len(summary)} constraints, {time.time() - t0:.1f}s")
    print(summary.sort_values("INTERVALS_BINDING", ascending=False).head(10).to_string(index=False))

    print("3. LHS terms for", TEST_IDS)
    terms = get_lhs_terms(TEST_IDS)
    print(terms.groupby(["GENCONID", "TERM_TYPE"]).size().to_string())
    print("   BIDTYPE values:", sorted(terms["BIDTYPE"].dropna().unique()))

    print("4. CP -> DUID")
    cp_map = get_cp_to_duid()
    cps = terms[terms["TERM_TYPE"] == "CP"]
    merged = cps.merge(cp_map, left_on="TERM_ID", right_on="CONNECTIONPOINTID", how="left")
    no_duid = merged[merged["DUID"].isna()]
    print(f"   {len(cps)} CP terms, {len(no_duid)} with no DUID")
    if len(no_duid):
        print(no_duid[["GENCONID", "TERM_ID", "FACTOR"]].to_string(index=False))
    for g in TEST_IDS:
        print(f"   {g}: {merged[merged['GENCONID'] == g]['DUID'].nunique()} DUIDs")

    print("5. RHS for V::N_NIL_V2, last week")
    rhs = get_rhs("V::N_NIL_V2", wk_start, end)
    print("  ", rhs.shape)
    print(rhs.head().to_string(index=False))
