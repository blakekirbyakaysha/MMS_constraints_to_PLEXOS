"""Step 5a: which constraints planned network outages will switch on in the next HORIZON_MONTHS, and their RHS.

Run:  python step5a_outage_sets.py

Reads AEMO's Network Outage Schedule (NOS) as it stands now (rules in nos_schedule.py), expands each outage's
constraint sets into their constraints, applies step1's exclusions and sets each constraint's RHS profile by the rule
in docs/outage_rhs.md (code in outage_rhs.py). Re-run it at every model build: the NOS changes daily.

Writes:
  outage_constraint_shortlist.csv   one row per constraint (GENCONID). Tick or untick the include column by hand;
                                    your edits are kept on reruns, as in step1. step5b builds the ticked rows.
  outputs\\outage_sets\\
    outage_windows.csv              one row per outage x constraint set in the horizon (set start / end, status,
                                    substations, equipment, reason, first submitted)
    outage_window_constraints.csv   which constraints each window switches on (step5b builds the RHS from this)
    outage_rhs_profiles.csv         RHS per constraint x month x half-hour (GENCONID, month, hh, value), for the
                                    horizon's months. The same on every day of a month; it differs between months
                                    only for "2 own_history + rating" constraints (line ratings, below)
    outage_donor_profiles.csv       method 3: each donor's scaled profile (GENCONID, donor, cosine, scale, hh, value),
                                    for step5c's RHS review charts
    outage_dates_unconfirmed.csv    outages whose dates are placeholders (year 2099): listed, not built
    outage_excluded.csv             constraints in the sets that step1's exclusions drop, with the reason
    horizon.csv                     NOS read time, horizon and history window (read by step5b)
    run_info.txt                    the same, plus counts
A dated copy of the previous shortlist is saved in shortlist_history\\ before it is overwritten.

Line ratings (docs/outage_rhs.md, "Line ratings"): a method-2 constraint whose latest RHS formula has exactly one
rating term (most thermal constraints) gets its profile from orhs.rating_profile: the P40 of RHS minus factor x
rating, plus factor x the rating's 2-year mean for each month and half-hour. Its rhs_method says
"2 own_history + rating" and rhs_rating names the rating and factor (e.g. "NRATSE_WLON947 x 3.868"). Ratings come
from mms.network_realtimerating, cached in cache\\ratings\\.

Default ticking (Blake, 2026-12-03): constraints that bound in the last HISTORY_MONTHS, plus those with a constant
RHS (method 1), as long as their RHS profile can bind (|RHS| < 5,000 in at least one half-hour; can_bind column).
A constraint already ticked in the system-normal shortlist is never ticked here: it is always on in the system-normal
build. Equality ("=") constraints are not ticked by default either: step5b builds each as an LE + GE pair (an RHS
can't switch an equality off), with the median as RHS. Tick them case by case.
"""
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from lib import mms_queries as q
from lib import nos_schedule as nos
from lib import outage_rhs as orhs
from lib import rhs_methods as rm
import step1_find_constraints as s1

# =============================================================================
# SETTINGS
# =============================================================================
HORIZON_MONTHS = 2            # plan decision 1 (confirmed by the Phase 0 backtest)
HISTORY_MONTHS = 24           # own history and donor history (docs/outage_rhs.md)
REVIEW_TIGHT = 0.10           # rhs_review "tight": built RHS more than this much tighter than the last episode (backtest: analysis/outage_rhs_guard_test.py)
GUARD = True                  # method 2 guard (docs/outage_rhs.md, "Review flags"): where the own-history profile is more than
                              # REVIEW_TIGHT tighter than the last episode, use the looser of it and the last episode's profile
STEPPING_PERCENTILE = 75      # method 2 on a stepping constraint (history spread >= REVIEW_STEPPING): use this percentile instead of P40
STEPPING_EXEMPT = "Q_2+1_"    # ...except this family, where the guard already lands on the top level (docs/outage_rhs.md, "Review flags")
REVIEW_STEPPING = 1.0         # rhs_review "stepping": history spread (P90-P10)/|median| at or above this (state-dependent limit)
HERE = Path(__file__).resolve().parent
SHORTLIST_FILE = HERE / "outage_constraint_shortlist.csv"
SYSTEM_NORMAL_SHORTLIST = HERE / "constraint_shortlist.csv"
HISTORY_DIR = HERE / "shortlist_history"
MAPPING_FILE = HERE / "DUID PLEXOS mapping with BESS.xlsx"
OUT_DIR = HERE / "outputs" / "outage_sets"
SHORTLIST_COLUMNS = [
    "include", "default_include", "GENCONID", "CONSTRAINTTYPE", "rhs_method", "rhs_weak", "rhs_review", "rhs_guarded", "vs_last_pct", "hist_spread", "rhs_note", "rhs_rating", "rhs_min", "rhs_max", "can_bind",
    "ticked_system_normal", "n_outages", "statuses", "first_start", "last_end", "window_hours", "long_outage", "sets",
    "rhs_formula", "spd_types", "episodes_24m", "invoked_hours_24m", "binding_hours_24m", "last_in_dispatch",
    "n_donors", "best_donor", "CONSTRAINTVALUE", "n_terms_cp", "n_terms_ic", "n_terms_region", "mapped_share", "DESCRIPTION"]


def in_list(xs):
    return ",".join("'" + str(x).replace("'", "''") + "'" for x in xs)


def chunked_query(sql_template, ids, size=100):
    """Run sql_template.format(ids=...) for chunks of ids and stack the results."""
    ids = sorted(set(ids))
    parts = [q.run_query(sql_template.format(ids=in_list(ids[i:i + size]))) for i in range(0, len(ids), size)]
    parts = [p for p in parts if len(p.columns) and not p.empty]
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


# =============================================================================
# WINDOWS AND SET MEMBERS
# =============================================================================
def set_versions(set_ids):
    """GENCONSET rows of these sets (all versions), the highest VERSIONNO on each EFFECTIVEDATE."""
    gs = chunked_query("SELECT GENCONSETID, GENCONID, EFFECTIVEDATE, VERSIONNO FROM mms.genconset WHERE GENCONSETID IN ({ids})", set_ids)
    gs["EFFECTIVEDATE"] = pd.to_datetime(gs["EFFECTIVEDATE"])
    return gs[gs["VERSIONNO"] == gs.groupby(["GENCONSETID", "EFFECTIVEDATE"])["VERSIONNO"].transform("max")]


def window_members(windows, gs):
    """(W, GENCONID): each window's set, at the version in force when the window starts (a version dated after the
    start is not used; a window before the set's first version uses the first version)."""
    rows = []
    for sid, d in windows.reset_index().rename(columns={"index": "W"}).groupby("GENCONSETID"):
        g = gs[gs["GENCONSETID"] == sid]
        if g.empty:
            continue
        dates = np.sort(g["EFFECTIVEDATE"].unique())
        for w, start in zip(d["W"], d["SET_START"]):
            k = max(np.searchsorted(dates, np.datetime64(start), side="right") - 1, 0)
            rows += [(w, c) for c in g.loc[g["EFFECTIVEDATE"] == dates[k], "GENCONID"]]
    return pd.DataFrame(rows, columns=["W", "GENCONID"]).drop_duplicates()


def union_hours(spans):
    """Hours covered by the union of (start, end) Timestamp pairs."""
    total, cur_s, cur_e = 0.0, None, None
    for s, e in sorted(spans):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += (cur_e - cur_s).total_seconds() / 3600
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += (cur_e - cur_s).total_seconds() / 3600
    return round(total, 1)


# =============================================================================
# HISTORY
# =============================================================================
def history_stats(genconid, hist_start, hist_end):
    """(half-hour DataFrame, stats dict) from the cached 5-minute data over the history window."""
    raw = q.get_rhs(genconid, hist_start, hist_end)
    if raw.empty:
        return None, {"episodes_24m": 0, "invoked_hours_24m": 0.0, "binding_hours_24m": 0.0, "last_in_dispatch": None}
    df_hh = rm.prepare_half_hours(raw)
    return df_hh, {"episodes_24m": orhs.episode_count(df_hh),
                   "invoked_hours_24m": round(len(raw) * 5 / 60, 1),
                   "binding_hours_24m": round(int((raw["MARGINALVALUE"] != 0).sum()) * 5 / 60, 1),
                   "last_in_dispatch": (raw["SETTLEMENTDATE"].max() - pd.Timedelta(minutes=5)).normalize()}


def constant_check(genconid, formula_value, formula_date, hist_start, hist_end):
    """Method 1 guard. Returns (value or None, note). The value is the formula's; dispatch RHS since the formula took
    effect must agree with it. A constant formula that can't be evaluated here takes its value from dispatch, if
    dispatch has used one value since then."""
    raw = q.get_rhs(genconid, hist_start, hist_end)
    rhs = pd.to_numeric(raw.loc[raw["SETTLEMENTDATE"] > formula_date, "RHS"], errors="coerce").dropna()
    rhs = rhs[rhs.abs() < rm.SENTINEL]
    if pd.notna(formula_value):
        if len(rhs) and (rhs - formula_value).abs().max() > orhs.CONSTANT_TOLERANCE:
            return None, (f"formula says constant {formula_value:g}, but dispatch RHS since {formula_date:%Y-%m-%d} "
                          f"ranged {rhs.min():g} to {rhs.max():g}: treated as dynamic")
        return float(formula_value), ""
    if len(rhs) and rhs.max() - rhs.min() <= orhs.CONSTANT_TOLERANCE:
        return float(rhs.iloc[-1]), "constant formula not evaluated here: value taken from dispatch"
    return None, "constant formula not evaluated here and no single dispatch value: treated as dynamic"


def outage_set_members(hist_start, hist_end):
    """GENCONIDs in any set carried by a NOS outage (any status) whose set window overlaps the history window."""
    sets = q.run_query(f"SELECT DISTINCT GENCONSETID FROM mms.network_outageconstraintset "
                       f"WHERE STARTINTERVAL < '{hist_end:%Y-%m-%d %H:%M:%S}' AND ENDINTERVAL > '{hist_start:%Y-%m-%d %H:%M:%S}'")
    m = chunked_query("SELECT DISTINCT GENCONID FROM mms.genconset WHERE GENCONSETID IN ({ids})", sets["GENCONSETID"], 200)
    return set(m["GENCONID"])


def sharing_a_term(terms):
    """GENCONIDs (any version) with at least one LHS term in common with these terms."""
    out = set()
    for term_type, table, col in [("CP", "spdconnectionpointconstraint", "CONNECTIONPOINTID"),
                                  ("IC", "spdinterconnectorconstraint", "INTERCONNECTORID"),
                                  ("REGION", "spdregionconstraint", "REGIONID")]:
        ids = terms.loc[terms["TERM_TYPE"] == term_type, "TERM_ID"]
        if len(ids):
            r = chunked_query(f"SELECT DISTINCT GENCONID FROM mms.{table} WHERE {col} IN ({{ids}})", ids)
            out |= set(r.get("GENCONID", []))
    return out


REAL_COUNTS_DIR = q.CACHE_DIR / "real_counts"      # per full past month: real-RHS interval counts per constraint


def real_interval_counts(ids, start, end):
    """{GENCONID: 5-minute intervals in (start, end] with a real RHS (REAL_MIN_MW <= |RHS| < SWAMP_MW)}.

    One aggregate query per month and 100 constraints (a 24-month query times out). Whole past months are cached in
    cache/constraint_data/real_counts/ (zeros included), so reruns only query what is missing."""
    REAL_COUNTS_DIR.mkdir(parents=True, exist_ok=True)
    ids = sorted(set(ids))
    total = pd.Series(0, index=ids, dtype="int64")
    jobs, cached = [], []
    for m_start, m_end in q.month_edges(start, end):
        f = REAL_COUNTS_DIR / f"{m_start:%Y%m}.csv"
        full = q.is_full_past_month(m_start, m_end)
        have = pd.read_csv(f) if (full and f.exists()) else pd.DataFrame(columns=["GENCONID", "N"])
        cached.append(have)
        todo = sorted(set(ids) - set(have["GENCONID"]))
        jobs += [(m_start, m_end, todo[i:i + 100], f if full else None) for i in range(0, len(todo), 100)]

    def run(job):
        m_start, m_end, chunk, f = job
        r = q.run_query(f"SELECT CONSTRAINTID, SUM(CASE WHEN ABS(RHS) >= {orhs.REAL_MIN_MW} AND ABS(RHS) < {orhs.SWAMP_MW} "
                        f"THEN 1 ELSE 0 END) AS N FROM mms.dispatchconstraint WHERE INTERVENTION = 0 AND "
                        f"{q.sql_period(m_start, m_end)} AND CONSTRAINTID IN ({in_list(chunk)}) GROUP BY CONSTRAINTID")
        if "CONSTRAINTID" not in r.columns:   # an empty result still has its header, so this is an error message
            raise RuntimeError(f"real-RHS count query {m_start:%Y-%m} returned {list(r.columns)}")
        got = dict(zip(r["CONSTRAINTID"], r["N"]))
        return f, pd.DataFrame({"GENCONID": chunk, "N": [int(got.get(g, 0)) for g in chunk]})

    print(f"  real-RHS counts: {len(jobs)} month x chunk queries for {len(ids)} constraints")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(q.BULK_THREADS) as ex:
        results = list(ex.map(run, jobs))
    new_by_file = {}
    for f, d in results:
        if f is not None:
            new_by_file.setdefault(f, []).append(d)
        total = total.add(d.set_index("GENCONID")["N"].reindex(ids).fillna(0).astype("int64"), fill_value=0)
    for f, parts in new_by_file.items():
        old = pd.read_csv(f) if f.exists() else pd.DataFrame(columns=["GENCONID", "N"])
        pd.concat([old] + parts, ignore_index=True).drop_duplicates("GENCONID").to_csv(f, index=False)
    for have in cached:
        h = have[have["GENCONID"].isin(ids)].set_index("GENCONID")["N"]
        total = total.add(h.reindex(ids).fillna(0).astype("int64"), fill_value=0)
    return total.to_dict()


def find_donors(targets, terms, forward_ok, sense, hist_start, hist_end):
    """Method 3 donors: {target: [(donor, cosine, scale, real_intervals), ...]} best first (cosine, then real
    history), at most MAX_DONORS. Real history is counted in 5-minute intervals with one aggregate query per 100
    candidates (the test counted half-hours; only the tie-break order can differ), and full history is downloaded
    for the donors used only. Donor pool, as tested: non-excluded constraints in NOS outage sets (last
    HISTORY_MONTHS or the forward book) with a real RHS in their history. Only constraints sharing an LHS term with a
    target can reach the cosine threshold, so only those are looked at."""
    if not targets:
        return {}
    t_terms = terms[terms["GENCONID"].isin(targets)]
    pool = (sharing_a_term(t_terms) & outage_set_members(hist_start, hist_end)) | set(forward_ok)
    pool = {g for g in pool if not s1.first_match(g, s1.EXCLUDE_ID_PATTERNS)}
    pool_terms = q.get_lhs_terms(sorted(pool - set(terms["GENCONID"])))
    all_terms = pd.concat([terms, pool_terms], ignore_index=True)
    pool -= s1.fcas_ids(all_terms)
    gencon = q.get_gencondata().set_index("GENCONID")
    sense = {**gencon["CONSTRAINTTYPE"].to_dict(), **sense}
    cand = orhs.family_candidates(all_terms, targets, sorted(pool), sense)
    print(f"  donor search: {len(pool)} constraints in the pool, {cand['donor'].nunique()} pass the LHS test for "
          f"{cand['GENCONID'].nunique()} of {len(targets)} targets")
    real = real_interval_counts(cand["donor"].unique(), hist_start, hist_end)
    cand["real_intervals"] = cand["donor"].map(real).fillna(0).astype(int)
    cand = cand[cand["real_intervals"] > 0].sort_values(["GENCONID", "cosine", "real_intervals"], ascending=[True, False, False])
    cand = cand.groupby("GENCONID").head(orhs.MAX_DONORS)
    q.cache_rhs_many(cand["donor"].unique(), hist_start, hist_end, "(donors used)")
    return {g: list(zip(c["donor"], c["cosine"], c["scale"], c["real_intervals"]))
            for g, c in cand.groupby("GENCONID")}


# =============================================================================
# SHORTLIST EDITS (as step1)
# =============================================================================
def keep_edits(new):
    """Carry over hand edits of include from the previous shortlist (an edit = include differs from that run's
    default_include). Saves a dated copy of the previous shortlist first. Returns the number of edits kept."""
    if not SHORTLIST_FILE.exists():
        return 0
    old = pd.read_csv(SHORTLIST_FILE, dtype=str).fillna("")
    HISTORY_DIR.mkdir(exist_ok=True)
    shutil.copyfile(SHORTLIST_FILE, HISTORY_DIR / f"outage_constraint_shortlist_{pd.Timestamp.now():%Y-%m-%d_%H%M}.csv")
    edited = old[old["include"] != old["default_include"]]
    edits = dict(zip(edited["GENCONID"], edited["include"]))
    kept = 0
    for i, g in new["GENCONID"].items():
        if g in edits and edits[g] != new.at[i, "include"]:
            new.at[i, "include"] = edits[g]
            kept += 1
    return kept


# =============================================================================
# MAIN
# =============================================================================
def main():
    nos_read = nos.nem_now()
    h_start = nos_read.normalize()
    h_end = h_start + pd.DateOffset(months=HORIZON_MONTHS)
    hist_end = q.latest_dispatch_time().floor("D")
    hist_start = hist_end - pd.DateOffset(months=HISTORY_MONTHS)
    print(f"NOS read {nos_read:%Y-%m-%d %H:%M} (NEM time). Horizon {h_start:%Y-%m-%d} to {h_end:%Y-%m-%d}. "
          f"RHS history {hist_start:%Y-%m-%d} to {hist_end:%Y-%m-%d}")

    # 1. Outage x set windows
    det, sets = nos.read_outages(h_start, h_end)
    windows, unconfirmed = nos.tidy(det, sets, h_start, h_end)
    first = nos.first_submitted(windows["OUTAGEID"].unique())
    windows["FIRST_SUBMITTED"] = windows["OUTAGEID"].map(first)
    print(f"NOS: {windows['OUTAGEID'].nunique()} outages with {len(windows)} outage x set windows in the horizon "
          f"({windows['long_outage'].sum()} longer than {nos.LONG_OUTAGE_DAYS} days); "
          f"{unconfirmed['OUTAGEID'].nunique()} outages with placeholder dates (not built)")

    # 2. Set members, exclusions
    gs = set_versions(windows["GENCONSETID"].unique())
    members = window_members(windows, gs)
    missing_sets = set(windows["GENCONSETID"]) - set(gs["GENCONSETID"])
    if missing_sets:
        print(f"  {len(missing_sets)} sets have no GENCONSET rows: {sorted(missing_sets)[:10]}")
    ids = sorted(members["GENCONID"].unique())
    gencon = q.get_gencondata()
    gencon = gencon[gencon["GENCONID"].isin(ids)]
    excluded = pd.DataFrame({"GENCONID": ids})
    excluded["reason"] = excluded["GENCONID"].apply(lambda g: s1.first_match(g, s1.EXCLUDE_ID_PATTERNS))
    terms = q.get_lhs_terms([g for g in ids if not s1.first_match(g, s1.EXCLUDE_ID_PATTERNS)])
    fcas = s1.fcas_ids(terms)
    excluded.loc[(excluded["reason"] == "") & excluded["GENCONID"].isin(fcas), "reason"] = "FCAS (non-energy LHS term)"
    excluded.loc[(excluded["reason"] == "") & ~excluded["GENCONID"].isin(gencon["GENCONID"]), "reason"] = "not in GENCONDATA"
    ok = sorted(excluded.loc[excluded["reason"] == "", "GENCONID"])
    excluded = excluded[excluded["reason"] != ""]
    print(f"Constraints in those sets: {len(ids)}; after step1's exclusions: {len(ok)} ({len(excluded)} excluded)")

    # 3. History (bulk download into cache\constraint_data\; later runs fetch only the new days)
    q.cache_rhs_many(ok, hist_start, hist_end, "(forward book)")
    g_idx = gencon.set_index("GENCONID")
    formulas = orhs.rhs_formulas(gencon[gencon["GENCONID"].isin(ok)]).set_index("GENCONID")

    # 3b. Line ratings, for method 2 on constraints whose latest RHS formula has a single rating ("E") term and that
    #     aren't equalities (not tested). See orhs.rating_profile and docs/outage_rhs.md, "Line ratings".
    rating_ids = [g for g in ok if formulas.loc[g, "formula"] == "dynamic" and "E" in formulas.loc[g, "spd_types"]
                  and g_idx.loc[g, "CONSTRAINTTYPE"] != "="]
    versions = orhs.formula_versions(rating_ids)
    # up to each constraint's latest GENCONDATA version (the one rhs_formulas reads), so "latest" means the same here
    versions = versions[versions["EFFECTIVEDATE"] <= versions["GENCONID"].map(pd.to_datetime(g_idx["EFFECTIVEDATE"]))]
    versions_by = dict(tuple(versions.groupby("GENCONID")))
    spds = set(versions.loc[versions["n_e"] == 1, "e_spd"])
    rating_start = min(hist_start, hist_end - pd.DateOffset(years=orhs.CLIM_YEARS))
    print(f"Line ratings: {len(rating_ids)} constraints have a rating term; downloading {len(spds)} ratings "
          f"{rating_start:%Y-%m-%d} to {hist_end:%Y-%m-%d}")
    lk = orhs.rating_lookup(q.get_ratings(spds, rating_start, hist_end))

    # 4. RHS method per constraint (first that applies). Profiles are 12 x 48 (month x half-hour).
    rows, profiles, donor_rows = {}, {}, []
    p_step = {}                   # stepping constraints: the STEPPING_PERCENTILE profile
    last_ep, last_prof, spread = {}, {}, {}   # per constraint: last episode's real 48 values; its filled P40 profile; history spread
    need_donors = []
    for g in ok:
        sense = g_idx.loc[g, "CONSTRAINTTYPE"]
        df_hh, stats = history_stats(g, hist_start, hist_end)
        last_ep[g] = orhs.last_episode_profile(df_hh)
        if df_hh is not None and not df_hh.empty:
            ep_no = orhs.episode_numbers(df_hh)
            last_prof[g] = orhs.own_profile(df_hh[ep_no == ep_no.max()], g_idx.loc[g, "CONSTRAINTTYPE"])
        spread[g] = orhs.history_spread(df_hh)
        if pd.notna(spread[g]) and spread[g] >= REVIEW_STEPPING and df_hh is not None and not g.startswith(STEPPING_EXEMPT):
            p_step[g] = orhs.own_profile_at(df_hh, g_idx.loc[g, "CONSTRAINTTYPE"], STEPPING_PERCENTILE)
        r = {"GENCONID": g, "CONSTRAINTTYPE": sense, "rhs_formula": formulas.loc[g, "formula"],
             "spd_types": formulas.loc[g, "spd_types"], "rhs_note": "", "rhs_rating": "", **stats}
        if r["rhs_formula"] in ("fixed", "constant"):
            value, note = constant_check(g, formulas.loc[g, "formula_value"], formulas.loc[g, "formula_date"], hist_start, hist_end)
            r["rhs_note"] = note
            if value is not None:
                r["rhs_method"] = 1
                profiles[g] = orhs.by_month(np.full(48, value))
        if "rhs_method" not in r and stats["episodes_24m"] >= orhs.MIN_EPISODES:
            r["rhs_method"] = 2
            prof, why_not = None, None
            if g in versions_by:
                prof, why_not = orhs.rating_profile(q.get_rhs(g, hist_start, hist_end), sense, versions_by[g], lk, hist_end)
            if prof is not None:
                latest = versions_by[g].sort_values("EFFECTIVEDATE").iloc[-1]
                r["rhs_rating"] = f"{latest['e_spd']} x {latest['e_factor']:.4g}"
                profiles[g] = prof
            else:
                # a formula with several rating terms is expected to fall back: note only the surprising cases
                if why_not and not why_not.startswith("latest formula has no single"):
                    r["rhs_note"] = (r["rhs_note"] + f" rating not used: {why_not}").strip()
                profiles[g] = orhs.by_month(orhs.own_profile(df_hh, sense))
        if "rhs_method" not in r:
            need_donors.append(g)
        rows[g] = r

    sense_of = g_idx["CONSTRAINTTYPE"].to_dict()
    donors = find_donors(need_donors, terms, ok, sense_of, hist_start, hist_end)
    for g in need_donors:
        r, sense = rows[g], sense_of[g]
        dl = donors.get(g, [])
        r["n_donors"] = len(dl)
        if dl:
            r["rhs_method"] = 3
            r["best_donor"] = dl[0][0]
            dh = [(rm.prepare_half_hours(q.get_rhs(d, hist_start, hist_end)), scale) for d, _, scale, _ in dl]
            profiles[g] = orhs.by_month(orhs.donor_median(dh, sense))
            for (d, cos, scale, _), prof in zip(dl, orhs.donor_profiles(dh, sense)):
                donor_rows += [{"GENCONID": g, "donor": d, "cosine": round(float(cos), 3), "scale": round(float(scale), 4),
                                "hh": h + 1, "value": round(float(v), 4)} for h, v in enumerate(prof)]
        elif orhs.cv_usable(g_idx.loc[g, "CONSTRAINTVALUE"]):
            r["rhs_method"] = 4
            profiles[g] = orhs.by_month(np.full(48, float(g_idx.loc[g, "CONSTRAINTVALUE"])))
        else:
            r["rhs_method"] = 5
            profiles[g] = orhs.by_month(np.full(48, orhs.no_limit_value(sense)))

    # 4b. Method 2 guard. The backtest (analysis/outage_rhs_guard_test.py) found that where the own-history P40 is more than
    #     REVIEW_TIGHT tighter than the most recent episode, it is more than 10% too tight on 59% of the next episode's
    #     half-hours; the looser of it and the last episode's profile cuts that to 22% (too loose 6% -> 18%). Applied to
    #     method 2 incl. line-rating constraints (rating case untested: the backtest did not replay ratings), never to "=".
    #     vs_last_pct keeps the value
    #     BEFORE the guard so the flag still shows what drove it.
    first_m = h_start.month - 1          # the horizon's first month (h_months is in calendar order, which can differ)
    vs_last = {g: orhs.tightness(profiles[g][first_m], last_ep[g], g_idx.loc[g, "CONSTRAINTTYPE"]) for g in profiles}
    n_guarded = n_step = 0
    for g, r in rows.items():
        sense = g_idx.loc[g, "CONSTRAINTTYPE"]
        if g in p_step and r.get("rhs_method") == 2 and not r["rhs_rating"] and sense != "=":
            profiles[g] = orhs.by_month(p_step[g])
            r["rhs_guarded"] = f"p{STEPPING_PERCENTILE}"
            r["rhs_note"] = (r["rhs_note"] + f" stepping constraint: P{STEPPING_PERCENTILE} of its history, not P40").strip()
            n_step += 1
            continue
        if (GUARD and r.get("rhs_method") == 2 and sense != "=" and g in last_prof
                and pd.notna(vs_last[g]) and vs_last[g] > REVIEW_TIGHT):
            loose = np.maximum if sense != ">=" else np.minimum
            profiles[g] = loose(profiles[g], last_prof[g][None, :])
            r["rhs_guarded"] = "looser"
            r["rhs_note"] = (r["rhs_note"] + f" raised to the last episode's level (was {100 * vs_last[g]:.0f}% tighter)").strip()
            n_guarded += 1
    print(f"Method 2 guard: {n_guarded} constraints raised to the looser of their own-history P40 and the last episode; "
          f"{n_step} stepping constraints set to P{STEPPING_PERCENTILE} of their history")

    # 5. Window measures per constraint
    wm = members[members["GENCONID"].isin(ok)].merge(windows, left_on="W", right_index=True)
    wm["S"] = wm["SET_START"].clip(lower=h_start)
    wm["E"] = wm["SET_END"].clip(upper=h_end)
    per = wm.groupby("GENCONID").agg(
        n_outages=("OUTAGEID", "nunique"), statuses=("STATUS", lambda s: ";".join(sorted(set(s)))),
        first_start=("SET_START", "min"), last_end=("SET_END", "max"), long_outage=("long_outage", "any"),
        sets=("GENCONSETID", lambda s: ";".join(sorted(set(s)))))
    per["window_hours"] = wm.groupby("GENCONID").apply(lambda d: union_hours(list(zip(d["S"], d["E"]))))

    # 6. Shortlist
    sl = pd.DataFrame(rows.values()).set_index("GENCONID").join(per)
    sl = sl.join(g_idx[["CONSTRAINTVALUE", "DESCRIPTION"]])
    # profile values in the horizon's months only (a rating profile varies by month)
    h_months = sorted(set(pd.date_range(h_start, h_end - pd.Timedelta(minutes=1), freq="D").month))
    prof = pd.DataFrame({g: p[[m - 1 for m in h_months]].ravel() for g, p in profiles.items()}).T
    sl["rhs_min"] = prof.min(axis=1).round(3)
    sl["rhs_max"] = prof.max(axis=1).round(3)
    sl["rhs_weak"] = sl["rhs_method"].isin(orhs.WEAK_METHODS).map({True: "y", False: ""})
    # Review flags (docs/outage_rhs.md, "Review flags"): how far the built RHS (first horizon month) sits from what AEMO
    # last used, and how much the limit has moved over the history. Method 1 (constant) is exact: never flagged.
    sl["vs_last_pct"] = [round(100 * vs_last[g], 1) if pd.notna(vs_last[g]) else np.nan for g in sl.index]   # before the guard
    sl["hist_spread"] = [round(spread[g], 2) if pd.notna(spread[g]) else np.nan for g in sl.index]
    is_const = sl["rhs_method"] == 1
    tight = (pd.Series([vs_last[g] for g in sl.index], index=sl.index) > REVIEW_TIGHT) & ~is_const    # unrounded, as the guard
    stepping = (sl["hist_spread"] >= REVIEW_STEPPING) & ~is_const
    sl["rhs_review"] = np.select([tight & stepping, tight, stepping], ["tight+stepping", "tight", "stepping"], "")
    sl["rhs_method"] = sl["rhs_method"].map(lambda m: f"{m} {orhs.METHOD_NAMES[m]}")
    sl.loc[sl["rhs_rating"].fillna("") != "", "rhs_method"] = "2 own_history + rating"
    counts = terms.pivot_table(index="GENCONID", columns="TERM_TYPE", values="TERM_ID", aggfunc="count").reindex(
        columns=["CP", "IC", "REGION"]).fillna(0).astype(int)
    sl = sl.join(counts.rename(columns={"CP": "n_terms_cp", "IC": "n_terms_ic", "REGION": "n_terms_region"}))
    for c in ["n_terms_cp", "n_terms_ic", "n_terms_region"]:
        sl[c] = sl[c].fillna(0).astype(int)
    sl["mapped_share"] = s1.mapped_share(terms, q.get_cp_to_duid(), set(pd.read_excel(MAPPING_FILE)["DUID"]))
    sn = pd.read_csv(SYSTEM_NORMAL_SHORTLIST, dtype=str).fillna("") if SYSTEM_NORMAL_SHORTLIST.exists() else pd.DataFrame(columns=["GENCONID", "include"])
    sl["ticked_system_normal"] = sl.index.isin(sn.loc[sn["include"].str.strip().str.lower() == "y", "GENCONID"])
    # A profile that is switched off (|RHS| >= SWAMP_MW) in every half-hour can never bind: not ticked by default.
    can_bind = prof.abs().min(axis=1).reindex(sl.index) < orhs.SWAMP_MW
    sl["can_bind"] = can_bind.map({True: "y", False: ""})
    eq = sl["CONSTRAINTTYPE"] == "="
    sl.loc[eq, "rhs_note"] = ("equality: built as an LE + GE pair, RHS = median; check before ticking. "
                              + sl.loc[eq, "rhs_note"].fillna("")).str.strip()
    # equality constraints are not ticked by default: tick them case by case
    tick = (((sl["binding_hours_24m"] > 0) | sl["rhs_method"].str.startswith("1")) & can_bind
            & ~sl["ticked_system_normal"] & (sl["CONSTRAINTTYPE"] != "="))
    sl["default_include"] = np.where(tick, "y", "")
    sl["include"] = sl["default_include"]
    sl = sl.reset_index().sort_values(["default_include", "binding_hours_24m", "window_hours"], ascending=False)
    sl["n_donors"] = sl["n_donors"].fillna(0).astype(int) if "n_donors" in sl else 0
    for c in SHORTLIST_COLUMNS:
        if c not in sl.columns:
            sl[c] = ""
    sl = sl[SHORTLIST_COLUMNS].reset_index(drop=True)
    kept = keep_edits(sl)

    # 7. Write
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    n_cons = wm.groupby("W")["GENCONID"].nunique()
    windows.assign(n_constraints=windows.index.map(n_cons).fillna(0).astype(int)).to_csv(OUT_DIR / "outage_windows.csv", index=False)
    wm[["OUTAGEID", "GENCONSETID", "SET_START", "SET_END", "STATUS", "GENCONID"]].sort_values(
        ["GENCONID", "SET_START"]).to_csv(OUT_DIR / "outage_window_constraints.csv", index=False)
    long_prof = pd.DataFrame([{"GENCONID": g, "month": m, "hh": h + 1, "value": round(float(v[m - 1, h]), 4)}
                              for g, v in profiles.items() for m in h_months for h in range(48)])
    long_prof.to_csv(OUT_DIR / "outage_rhs_profiles.csv", index=False)
    pd.DataFrame(donor_rows, columns=["GENCONID", "donor", "cosine", "scale", "hh", "value"]).to_csv(
        OUT_DIR / "outage_donor_profiles.csv", index=False)
    unconfirmed.to_csv(OUT_DIR / "outage_dates_unconfirmed.csv", index=False)
    excluded.to_csv(OUT_DIR / "outage_excluded.csv", index=False)
    pd.DataFrame([{"nos_read": nos_read, "horizon_start": h_start, "horizon_end": h_end, "history_start": hist_start,
                   "history_end": hist_end}]).to_csv(OUT_DIR / "horizon.csv", index=False)
    by_method = sl["rhs_method"].value_counts().sort_index()
    info = [f"step5a_outage_sets.py run {pd.Timestamp.now():%Y-%m-%d %H:%M} (local)",
            f"NOS read: {nos_read:%Y-%m-%d %H:%M} NEM time",
            f"Horizon: {h_start:%Y-%m-%d} to {h_end:%Y-%m-%d} ({HORIZON_MONTHS} months)",
            f"RHS history: {hist_start:%Y-%m-%d} to {hist_end:%Y-%m-%d}",
            f"Statuses kept: {', '.join(nos.KEEP_STATUSES)}",
            f"Outages: {windows['OUTAGEID'].nunique()}, outage x set windows: {len(windows)}, unconfirmed outages: {unconfirmed['OUTAGEID'].nunique()}",
            f"Constraints: {len(ids)} in the sets, {len(excluded)} excluded, {len(sl)} in the shortlist, "
            f"{(sl['default_include'] == 'y').sum()} ticked by default, {(sl['include'] == 'y').sum()} ticked after {kept} kept edits",
            "RHS method: " + ", ".join(f"{m}: {n}" for m, n in by_method.items())]
    (OUT_DIR / "run_info.txt").write_text("\n".join(info) + "\n")
    try:                      # written last: if it is open in Excel, the other outputs are already saved
        sl.to_csv(SHORTLIST_FILE, index=False)
    except PermissionError:
        raise SystemExit(f"*** Could not write {SHORTLIST_FILE.name} (open in Excel?). Close it and re-run step5a: "
                         f"the files in {OUT_DIR} are from this run and no longer match the old shortlist.")
    print("\n" + "\n".join(info))
    print(f"\nWrote {SHORTLIST_FILE.name} and {OUT_DIR}")
    notes = sl[sl["rhs_note"] != ""]
    if len(notes):
        print(f"\nRHS notes ({len(notes)}):")
        print(notes[["GENCONID", "rhs_method", "rhs_note"]].to_string(index=False))


if __name__ == "__main__":
    main()
