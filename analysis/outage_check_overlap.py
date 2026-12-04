"""Planned-outage constraints, Phase 0 check 2 (see docs/outage_constraints.md): are system-normal constraints
  switched off while outages are on?

Method
  1. Population: every system-normal, non-excluded constraint (step1's rules, without its binding filter) that
     appeared in dispatch in the last 12 months.
  2. Set model: a constraint is in the dispatch run when a constraint set containing it is invoked. Membership changes
     by set version (GENCONSET.EFFECTIVEDATE); invocations come from GENCONSETINVOKE. Per constraint and 5-minute
     interval:  model_on = OR over its sets [ in the set version in force AND set invoked ].
     Validated against the real share of intervals in dispatch (all constraints) and interval by interval against
     the real presence series (step1 shortlist constraints that are sometimes missing).
  3. Model-off time is split into: before the model's first / after its last "on", in between but in no set
     version, and in between with its sets not invoked.
  4. Residual test: where the model says "on" but dispatch says "off" (the set is on, yet the constraint is missing),
     take every episode of 1 hour or more and ask whether a non-system-normal set invocation starts (and ends) with it,
     within 15 minutes. The constraint's own sets are left out (they switch the model on and off, so they would line
     up by construction). Compared with a placebo: the same test with all invocation times shifted by a random number
     of days. Episodes are split by what opens and closes them: dispatch dropping the constraint while its set stays
     on (the real test), or the model itself switching on / off (a set-model mismatch, reported separately).
     Constraints enter the residual test on the net difference (model share - real share >= 24 h), so a constraint
     whose real-on/model-off hours offset its gaps could be missed (175 h of real-on/model-off in the 60 checked).

Known data quirk: some GENCONSETINVOKE rows are open-ended (end year 9999) although the set has really ended. The
model then says "on" when it isn't. Columns *_open_ended show how much of each result rests on such rows.

Outputs: outputs\\analysis\\outage_checks\\check2_by_constraint.csv, check2_residual_episodes.csv.
Cache: cache\\outages\\ (population, set tables), cache\\presence\\ (real presence per constraint), delete to refresh.
"""
import hashlib
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))   # repo root, so lib\ and the step scripts import
from lib import mms_queries as q
from outage_checks import CACHE, OUT_DIR, SHORTLIST
from step1_find_constraints import (EXCLUDE_ID_PATTERNS, SYSTEM_NORMAL_DESC_PATTERNS, SYSTEM_NORMAL_ID_PATTERNS,
                                    first_match)

# =============================================================================
# SETTINGS
# =============================================================================
PRESENCE_DIR = CACHE.parent / "presence"
TOL = np.timedelta64(15, "m")     # an invocation "lines up" with a gap if it starts/ends within this of the gap
MIN_EPISODE = 12                  # 5-minute intervals (1 hour): shorter gaps are ignored
N_PLACEBO = 200
MAX_SET_DAYS = 400                # invocations longer than this are standing sets, not outages
TRUE_SN_SHARE = 0.5               # "genuinely system normal" = in dispatch at least this share of the year
OPEN_END_YEAR = 2200              # open-ended invocations (year 9999) are stored as this year
rng = np.random.default_rng(1)


def in_list(xs):
    return ",".join("'" + str(g).replace("'", "''") + "'" for g in xs)


# =============================================================================
# DATA
# =============================================================================
def population(start, end):
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / "sn_population.csv"
    if not f.exists():
        summary = q.get_binding_summary(start, end)
        df = summary.merge(q.get_gencondata(), left_on="CONSTRAINTID", right_on="GENCONID", how="left")
        df["GENCONID"] = df["GENCONID"].fillna(df["CONSTRAINTID"])
        sn = df["GENCONID"].apply(lambda s: first_match(s, SYSTEM_NORMAL_ID_PATTERNS) != "") | \
            df["DESCRIPTION"].apply(lambda s: first_match(s, SYSTEM_NORMAL_DESC_PATTERNS) != "")
        ex = df["GENCONID"].apply(lambda s: first_match(s, EXCLUDE_ID_PATTERNS) != "")
        df = df[sn & ~ex].copy()
        df["real_share"] = df["INTERVALS_INVOKED"] / ((end - start).total_seconds() / 300)
        df[["GENCONID", "DESCRIPTION", "INTERVALS_INVOKED", "INTERVALS_BINDING", "real_share"]].to_csv(f, index=False)
    return pd.read_csv(f)


def set_tables(ids, start, end):
    """Membership history and invocations of every set that has ever contained one of the ids."""
    f1, f2 = CACHE / "model_genconset.csv", CACHE / "model_invoke.csv"
    if not (f1.exists() and f2.exists()):
        ids = sorted(ids)
        sets = set()
        for i in range(0, len(ids), 200):
            sets |= set(q.run_query(f"SELECT DISTINCT GENCONSETID FROM mms.genconset WHERE GENCONID IN ({in_list(ids[i:i + 200])})")["GENCONSETID"])
        sets = sorted(sets)
        print(f"{len(sets)} sets contain at least one of {len(ids)} constraints", flush=True)
        gs = pd.concat([q.run_query(f"SELECT GENCONSETID, GENCONID, EFFECTIVEDATE, VERSIONNO FROM mms.genconset "
                                    f"WHERE GENCONSETID IN ({in_list(sets[i:i + 50])})") for i in range(0, len(sets), 50)])
        inv = pd.concat([q.run_query(f"""SELECT GENCONSETID, STARTINTERVALDATETIME S, ENDINTERVALDATETIME E FROM mms.genconsetinvoke
            WHERE INTERVENTION = 'N' AND GENCONSETID IN ({in_list(sets[i:i + 50])})
                  AND ENDINTERVALDATETIME >= '{start:%Y-%m-%d}' AND STARTINTERVALDATETIME < '{end:%Y-%m-%d}'""")
                         for i in range(0, len(sets), 50)])
        for c in ("S", "E"):
            inv[c] = inv[c].astype(str).str.replace("^9999", str(OPEN_END_YEAR), regex=True)
        gs.to_csv(f1, index=False)
        inv.to_csv(f2, index=False)
    gs = pd.read_csv(f1, parse_dates=["EFFECTIVEDATE"])
    inv = pd.read_csv(f2)
    for c in ("S", "E"):
        inv[c] = pd.to_datetime(inv[c], errors="coerce")
    return gs, inv.dropna(subset=["S", "E"])


def all_invocations(start, end):
    """Every non-intervention set invocation overlapping the window, NEM-wide (candidates for the residual test)."""
    f = CACHE / "invoke_all.csv"
    if not f.exists():
        df = q.run_query(f"""SELECT GENCONSETID, STARTINTERVALDATETIME S, ENDINTERVALDATETIME E FROM mms.genconsetinvoke
            WHERE INTERVENTION = 'N' AND ENDINTERVALDATETIME >= '{start:%Y-%m-%d}' AND STARTINTERVALDATETIME < '{end:%Y-%m-%d}'""")
        for c in ("S", "E"):
            df[c] = df[c].astype(str).str.replace("^9999", str(OPEN_END_YEAR), regex=True)
        df.to_csv(f, index=False)
    df = pd.read_csv(f)
    for c in ("S", "E"):
        df[c] = pd.to_datetime(df[c], errors="coerce")
    return df.dropna(subset=["S", "E"])


def presence(g, start, end, grid):
    """Real presence of one constraint in dispatch (bool per 5-minute interval), cached."""
    # One folder per window (the arrays carry no timestamps); a hash keeps names that safe_name merges apart
    f = PRESENCE_DIR / f"{start:%Y%m%d}_{end:%Y%m%d}" / f"{q.safe_name(g)}_{hashlib.md5(g.encode()).hexdigest()[:6]}.npy"
    if f.exists():
        return np.load(f)
    d = q.run_query(f"SELECT SETTLEMENTDATE FROM mms.dispatchconstraint WHERE INTERVENTION = 0 "
                    f"AND CONSTRAINTID = '{g}' AND {q.sql_period(start, end)}")
    p = np.isin(grid, pd.to_datetime(d["SETTLEMENTDATE"]).values)
    f.parent.mkdir(parents=True, exist_ok=True)
    np.save(f, p)
    return p


def presence_many(ids, start, end, grid):
    with ThreadPoolExecutor(4) as ex:
        return dict(zip(ids, ex.map(lambda g: presence(g, start, end, grid), ids)))


# =============================================================================
# SET MODEL
# =============================================================================
class SetModel:
    def __init__(self, gs, inv, grid):
        self.g64 = grid.values
        n = len(grid)
        self.inv_all, self.inv_closed = {}, {}
        for sid, d in inv.groupby("GENCONSETID"):
            a, b = np.zeros(n, bool), np.zeros(n, bool)
            lo = np.clip(np.searchsorted(self.g64, d["S"].values), 0, n)
            hi = np.clip(np.searchsorted(self.g64, d["E"].values, side="right"), 0, n)
            for x, y, open_ in zip(lo, hi, d["E"].dt.year >= OPEN_END_YEAR):
                a[x:y] = True
                if not open_:
                    b[x:y] = True
            self.inv_all[sid], self.inv_closed[sid] = a, b
        # membership: for each EFFECTIVEDATE only the highest VERSIONNO counts
        self.ver, self.vidx = {}, {}
        for sid, d in gs.groupby("GENCONSETID"):
            top = d[d["VERSIONNO"] == d.groupby("EFFECTIVEDATE")["VERSIONNO"].transform("max")]
            dates = sorted(top["EFFECTIVEDATE"].unique())
            self.ver[sid] = (np.array(dates, dtype="datetime64[ns]"),
                             [set(top.loc[top["EFFECTIVEDATE"] == x, "GENCONID"]) for x in dates])
            self.vidx[sid] = np.searchsorted(self.ver[sid][0], self.g64, side="right") - 1
        self.sets_of = gs.groupby("GENCONID")["GENCONSETID"].apply(lambda s: sorted(set(s))).to_dict()

    def predict(self, c):
        """(model_on, model_on_without_open_ended_rows, member_of_some_set_version) per 5-minute interval."""
        n = len(self.g64)
        member, on, on_closed = np.zeros(n, bool), np.zeros(n, bool), np.zeros(n, bool)
        for sid in self.sets_of.get(c, []):
            if sid not in self.ver:
                continue
            v = self.ver[sid]
            mv = np.array([c in m for m in v[1]] + [False])          # last slot = before the first version
            mem = mv[np.where(self.vidx[sid] < 0, len(v[1]), self.vidx[sid])]
            member |= mem
            if sid in self.inv_all:
                on |= mem & self.inv_all[sid]
                on_closed |= mem & self.inv_closed[sid]
        return on, on_closed, member


def episodes(mask, min_len=MIN_EPISODE):
    d = np.diff(np.concatenate([[0], mask.astype(int), [0]]))
    return [(a, b) for a, b in zip(np.where(d == 1)[0], np.where(d == -1)[0]) if b - a >= min_len]


# =============================================================================
# MAIN
# =============================================================================
def main():
    start, end = q.lookback_window()
    grid = pd.date_range(start + pd.Timedelta(minutes=5), end, freq="5min")
    g64, n, hours = grid.values, len(grid), len(grid) / 12
    pop = population(start, end)
    print(f"{len(pop)} system-normal constraints appeared in dispatch ({start:%Y-%m-%d} to {end:%Y-%m-%d})", flush=True)
    gs, inv = set_tables(pop["GENCONID"], start, end)
    model = SetModel(gs, inv, grid)

    # Real presence for validation: step1 shortlist constraints that are sometimes missing
    sl = pd.read_csv(SHORTLIST)
    val_ids = [g for g in sl.loc[sl["invoked_share"] < 0.999, "GENCONID"] if g in set(pop["GENCONID"])]
    real = presence_many(val_ids, start, end, grid)

    rows, resid_masks = [], {}
    for r in pop.itertuples():
        c = r.GENCONID
        on, on_closed, member = model.predict(c)
        row = {"GENCONID": c, "real_share": r.real_share, "model_share": on.mean(),
               "model_share_excl_open_ended": on_closed.mean(), "abs_error": abs(on.mean() - r.real_share),
               "n_sets": len(model.sets_of.get(c, []))}
        if c in real:
            p = real[c]
            row.update({"interval_agreement": (p == on).mean(), "real_on_model_off_h": (p & ~on).sum() / 12,
                        "real_off_model_on_h": (~p & on).sum() / 12})
        if on.any():
            fi, la = int(np.argmax(on)), n - 1 - int(np.argmax(on[::-1]))
            inner, mem_in = ~on[fi:la + 1], member[fi:la + 1]
        else:
            fi, la, inner, mem_in = 0, -1, np.zeros(0, bool), np.zeros(0, bool)
        row.update({"off_outside_life_h": (n - inner.size) / 12,
                    "off_in_life_not_member_h": (inner & ~mem_in).sum() / 12,
                    "off_in_life_sets_not_invoked_h": (inner & mem_in).sum() / 12})
        row["model_over_real_h"] = (on.mean() - r.real_share) * hours
        if row["model_over_real_h"] >= 24:          # model on but dispatch off for a day or more: residual test
            resid_masks[c] = (on, on_closed)
        rows.append(row)
    res = pd.DataFrame(rows)

    # Residual test
    print(f"Residual test: {len(resid_masks)} constraints where the model says 'on' for 24+ h more than dispatch", flush=True)
    real.update(presence_many([c for c in resid_masks if c not in real], start, end, grid))
    cand = all_invocations(start, end)
    cand = cand[~cand["GENCONSETID"].str.startswith(("#", "F_", "F-")) & ~cand["GENCONSETID"].str.contains("NIL", case=False)]
    cand = cand[(cand["E"] - cand["S"]).dt.days < MAX_SET_DAYS]
    order = np.argsort(cand["S"].values)
    S, E, N = cand["S"].values[order], cand["E"].values[order], cand["GENCONSETID"].values[order]
    shifts = [np.timedelta64(int(d) * int(s), "D") for d, s in zip(rng.integers(20, 150, N_PLACEBO), rng.choice([-1, 1], N_PLACEBO))]

    def lines_up(ta, tb, sh, own):
        """(a set starts with the gap, a set starts and ends with it, names). The constraint's own sets don't count:
        they switch the model on and off, so they would line up by construction."""
        lo, hi = np.searchsorted(S, ta + sh - TOL), np.searchsorted(S, ta + sh + TOL, side="right")
        keep = ~np.isin(N[lo:hi], own)
        both = keep & (np.abs(E[lo:hi] - (tb + sh)) <= TOL)
        return bool(keep.any()), bool(both.any()), sorted(set(N[lo:hi][both]))[:3]

    share = pop.set_index("GENCONID")["real_share"]
    eps = []
    for c, (on, on_closed) in resid_masks.items():
        gap = on & ~real[c]
        own = np.array(model.sets_of.get(c, []), dtype=object)
        for a, b in episodes(gap):
            ta, tb = g64[a], g64[b - 1]
            # What opens and closes the gap: dispatch dropping / restoring the constraint while the model stays on,
            # or the model itself switching on / off (a set listing the constraint invoked without it being in dispatch)
            start_dispatch = bool(a > 0 and on[a - 1])
            end_dispatch = bool(b < n and on[b])
            kind = ("dispatch dropped, set on" if start_dispatch and end_dispatch else
                    "model on/off (set-model mismatch)" if not start_dispatch and not end_dispatch else "mixed")
            st, both, names = lines_up(ta, tb, np.timedelta64(0, "D"), own)
            null = [lines_up(ta, tb, sh, own)[:2] for sh in shifts]
            eps.append({"GENCONID": c, "real_share": share[c], "from": pd.Timestamp(ta), "to": pd.Timestamp(tb),
                        "hours": (b - a) / 12, "kind": kind, "only_open_ended": not on_closed[a:b].any(),
                        "set_starts_with": st, "set_starts_and_ends_with": both, "sets": ",".join(names),
                        "placebo_starts": np.mean([x[0] for x in null]), "placebo_both": np.mean([x[1] for x in null])})
    e = pd.DataFrame(eps)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    res.to_csv(OUT_DIR / "check2_by_constraint.csv", index=False)
    e.to_csv(OUT_DIR / "check2_residual_episodes.csv", index=False)

    # Report
    pd.set_option("display.width", 250)
    v = res.dropna(subset=["interval_agreement"])
    print("\n== 1. Does the set model reproduce dispatch? ==")
    print(f"Share of year in dispatch, model vs real: within 1 pp for {(res.abs_error <= 0.01).mean():.0%} of {len(res)} constraints, "
          f"within 5 pp for {(res.abs_error <= 0.05).mean():.0%}")
    print(f"Interval by interval ({len(v)} constraints with a real series): median agreement {v.interval_agreement.median():.4f}")
    print("\n== 2. Where the model-off time sits (constraint-hours, all constraints) ==")
    model_off = res.off_outside_life_h.sum() + res.off_in_life_not_member_h.sum() + res.off_in_life_sets_not_invoked_h.sum()
    print(f"Real missing {((1 - res.real_share) * hours).sum():,.0f} h; model off {model_off:,.0f} h, of which: before the model's first / "
          f"after its last 'on' {res.off_outside_life_h.sum():,.0f}; in between, in no set version {res.off_in_life_not_member_h.sum():,.0f}; "
          f"in between, its sets not invoked {res.off_in_life_sets_not_invoked_h.sum():,.0f}")
    print("\n== 3. Set on, constraint missing: do the gaps line up with outage sets (own sets excluded)? ==")
    if len(e):
        print(f"Episodes >= 1 h: {len(e)} ({e.hours.sum():,.0f} h); {e.only_open_ended.sum()} rest only on open-ended invocation rows")
        print(e.groupby("kind").agg(episodes=("hours", "size"), hours=("hours", "sum"), both_ends=("set_starts_and_ends_with", "mean"),
                                    placebo_both=("placebo_both", "mean"), starts=("set_starts_with", "mean"),
                                    placebo_starts=("placebo_starts", "mean")).round(3).to_string())
        clean = e[e["kind"] == "dispatch dropped, set on"]
        print("\nHeadline uses 'dispatch dropped, set on' episodes only (the constraint left dispatch while its set stayed on).")
        for lab, m in [(f"Genuinely system normal (in dispatch >= {TRUE_SN_SHARE:.0%} of year, {(res.real_share >= TRUE_SN_SHARE).sum()} constraints)", clean.real_share >= TRUE_SN_SHARE),
                       (f"Conditional (< {TRUE_SN_SHARE:.0%} of year, {(res.real_share < TRUE_SN_SHARE).sum()} constraints)", clean.real_share < TRUE_SN_SHARE)]:
            x = clean[m]
            print(f"\n{lab}: {x.GENCONID.nunique()} constraints, {len(x)} episodes, {x.hours.sum():,.0f} h; "
                  f"line up at both ends {x.set_starts_and_ends_with.sum()} (placebo {x.placebo_both.sum():.1f}); "
                  f"a set starts with the gap {x.set_starts_with.sum()} (placebo {x.placebo_starts.sum():.1f})")
            if len(x):
                t = x.groupby("GENCONID").agg(episodes=("hours", "size"), hours=("hours", "sum"), both_ends=("set_starts_and_ends_with", "sum"),
                                              starts=("set_starts_with", "sum"), only_open_ended=("only_open_ended", "sum"),
                                              sets=("sets", lambda s: ",".join(sorted(set(",".join(s).split(",")) - {""}))[:60]))
                print(t.sort_values("hours", ascending=False).head(15).round(0).to_string())


if __name__ == "__main__":
    main()
