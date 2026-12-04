"""Step 2: compare ways of pooling 5-minute RHS history into a month x half-hour profile.

Run from the repo root:  python analysis/step2_test_rhs_methods.py
Reads the ticked constraints in constraint_shortlist.csv, downloads their RHS (cached in
cache/constraint_data/, the first run takes several minutes), and scores each method.

Flow-cut score (plain words): for each half-hour in the test fold, did the ACTUAL flow (the constraint's left-hand
side, LHS) exceed the limit the profile would have set? If so, the market model would have had to cut a flow that
really happened. That is over-constraining, measured directly. Reported as hours per year:
  flow_cut_hours          all hours where actual flow was above the profile limit (by more than FLOW_TOLERANCE_MW)
  flow_cut_swamped_hours  the part of that where the real constraint was swamped (RHS >= SWAMP_MW, or <= -SWAMP_MW for ">=", i.e. switched off)
  bound_but_off_hours     hours the constraint really bound (MARGINALVALUE != 0) but the profile says "off" (as above):
                          under-constraining, the opposite risk
Needs the actual flow, downloaded once to cache/constraint_data/ (several minutes the first time). It is an indicator, not
proof: the market model can push harder than actual dispatch did.

The flow-cut score respects the constraint's sense (from CONSTRAINTTYPE in the shortlist): for "<=" a cut is flow above the
limit, for ">=" flow below it, for "=" any difference bigger than the tolerance.

The percentile grid (plain words): the profile limit is a percentile (P10 ... P90) of the RHS values pooled for each cell.
A HIGHER P gives a higher limit, so fewer real flows are cut (flow_cut_hours falls). But the model then also allows more flow
than reality did. So flow-cut alone is only half the picture, and these under-constraint scores sit beside it:
  flow_cut_mwh            MWh per year of real flow the profile would cut (how big the cuts are, not just how many)
  loose_binding_hours     hours the constraint really bound but the profile limit is looser than the real RHS, so the
                          model allows more flow than the real market did (under-constraining)
  loose_binding_mwh       how much looser (MWh per year; each half-hour's looseness is capped at SWAMP_MW)
  implied_binding_hours   hours the actual flow sits at or past the profile limit (an indicator only: the real flow was
                          capped by the real RHS, not by the profile)
  binding_ratio           implied_binding_hours / hours the constraint really bound. NOT 1 for a perfect profile:
                          implied uses the half-hour MEAN flow, bound counts ANY 5-minute interval, so the actual RHS
                          itself scores about 0.5 (system normal; see step2b's "perfect RHS"). Compare with that.
All of these are hours or MWh per year (shares of the test fold scaled to a year). "=" constraints have no loose / implied
scores (NaN). Every pooling method is run at every P, and all runs are scored. Only a few runs are drawn in the plots.
percentile_tradeoff.png shows flow-cut hours against loose-binding hours (totals across constraints): pick P where the
curve bends (the "knee"), not just where flow-cut is lowest.

Test: 2-fold, alternate ISO weeks. Build the profile on the even weeks and score it on the odd
weeks, then the other way round, and average the two.

Outputs (outputs\\analysis\\rhs_method_test\\; old copies go to previous\\<date_time>\\, nothing is overwritten):
  scores_by_constraint.csv        one row per constraint x run
  scores_summary.csv              one row per run: medians across constraints, TOTALS (sum across constraints) and win counts
  percentile_tradeoff.csv/.png    one row per (pool method, P): totals of flow-cut and loose-binding hours / MWh
  best_percentile_by_constraint.csv  for PRIMARY_METHOD, the P with the lowest flow-cut + loose-binding hours per constraint.
                                  INFORMATIVE ONLY: choosing P per constraint would overfit this one year of data.
  best_percentile_counts.csv      how many constraints each P wins in the table above
  plots\\<constraint>.png          top PLOT_TOP_N constraints: actual P10-P90 band, median and the PLOT_RUNS
"""
import shutil
from pathlib import Path

import matplotlib
matplotlib.use("Agg")                       # draw to files, no window
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))   # repo root, so lib\ and the step scripts import
from lib import mms_queries
from lib import rhs_methods

HERE = Path(__file__).resolve().parents[1]    # repo root (this script is in analysis)

# =============================================================================
# SETTINGS
# =============================================================================
SHORTLIST_FILE = HERE / "constraint_shortlist.csv"
OUT_DIR = HERE / "outputs" / "analysis" / "rhs_method_test"
PERCENTILES = [10, 25, 40, 50, 60, 75, 90]
POOL_METHODS = ["roll3_hh1", "month_hh", "season_hh", "month_4h"]
# (pooling method, statistic) pairs to test: every pool method at every P, plus month_hh with the mean as the baseline
# for the current approach (29 runs). p50 is the same number as the median.
RUNS = [(m, f"p{p}") for m in POOL_METHODS for p in PERCENTILES] + [("month_hh", "mean")]
PRIMARY_METHOD = "roll3_hh1"                # used for best_percentile_by_constraint.csv
PLOT_RUNS = [("roll3_hh1", "p25"), ("roll3_hh1", "p50"), ("roll3_hh1", "p75"), ("month_hh", "mean")]   # drawn in each constraint plot
PLOT_TOP_N = 100                            # plots for this many top-ranked ticked constraints (100 = all)
PLOT_MONTHS = [1, 4, 7, 10]                 # panels in each plot
MIN_WEEKS_PER_FOLD = 4                      # skip a constraint with less data than this in either fold
SWAMP_MW = 5000                             # an RHS at or above this means the constraint is switched off ("swamped")
FLOW_TOLERANCE_MW = 1.0                     # actual flow must exceed the profile limit by more than this to count
HOURS_PER_YEAR = 8766


# =============================================================================
# SCORING
# =============================================================================
def score_profile(prof, test_hh, sense="<="):
    """Compare a profile (month, hh, value) with the actual half-hourly RHS and flow in the test fold.

    sense is the constraint's CONSTRAINTTYPE: "<=", ">=" or "=" (anything else is treated as "<=").
    """
    # Errors are measured on half-hours with a real limit. A profile that says "no limit" (1e5)
    # where the actual RHS is finite is penalised, so pooling that over-smooths shows up here.
    merged = test_hh[~test_hh["no_limit"]].merge(prof, on=["month", "hh"], how="left").dropna(subset=["value"])
    err = merged["value"] - merged["rhs"]               # + means the profile is above actual
    binding = merged[merged["binding_hh"]]

    # P10 gap: for each month, profile P10 minus actual P10 (negative = profile misses the low end)
    gaps = []
    for month, actual in test_hh.groupby("month"):
        p = prof[prof["month"] == month]["value"].dropna()
        if len(p):
            gaps.append(np.percentile(p, 10) - np.percentile(actual["rhs"], 10))

    # Flow-based scores: need the actual flow (lhs) in test_hh. All are hours or MWh per year (x a year / n half-hours).
    keys = ["flow_cut_hours", "flow_cut_swamped_hours", "bound_but_off_hours", "flow_cut_mwh",
            "loose_binding_hours", "loose_binding_mwh", "implied_binding_hours", "binding_ratio"]
    flow = dict.fromkeys(keys, np.nan)
    if "lhs" in test_hh.columns:
        m = test_hh.merge(prof, on=["month", "hh"], how="left").dropna(subset=["value", "lhs"])
        if len(m):
            tol = FLOW_TOLERANCE_MW
            n = len(m)
            scale = HOURS_PER_YEAR / n
            dev = m["lhs"] - m["value"]                  # + means the real flow is above the profile limit
            gap = m["value"] - m["rhs"]                  # + means the profile limit is above the real RHS
            if sense == ">=":
                cut_amount, loose_amount, implied = -dev, -gap, m["lhs"] <= m["value"] + tol
            elif sense == "=":
                cut_amount, loose_amount, implied = dev.abs(), None, None
            else:                                        # "<="
                cut_amount, loose_amount, implied = dev, gap, m["lhs"] >= m["value"] - tol
            cut = cut_amount > tol                       # model would cut a real flow (over-constraining)
            # switched off ("swamped"): a very loose limit, i.e. >= SWAMP_MW for "<=" and <= -SWAMP_MW for ">="
            off_sign = -1 if sense == ">=" else 1
            swamped = m["rhs"] * off_sign >= SWAMP_MW
            flow["flow_cut_hours"] = cut.sum() * scale
            flow["flow_cut_swamped_hours"] = (cut & swamped).sum() * scale
            flow["bound_but_off_hours"] = (m["binding_hh"] & (m["value"] * off_sign >= SWAMP_MW)).sum() * scale
            flow["flow_cut_mwh"] = cut_amount[cut].sum() * scale        # sum(MW) x 0.5 h, over (n x 0.5 h) of data, x a year
            if loose_amount is not None:
                # really bound, finite real RHS, but the profile limit is looser (model allows more flow than reality)
                loose = m["binding_hh"] & ~m["no_limit"] & (loose_amount > tol)
                flow["loose_binding_hours"] = loose.sum() * scale
                flow["loose_binding_mwh"] = loose_amount[loose].clip(upper=SWAMP_MW).sum() * scale
                flow["implied_binding_hours"] = implied.sum() * scale
                actual_binding_hours = m["binding_hh"].sum() * scale
                if actual_binding_hours > 0:
                    flow["binding_ratio"] = flow["implied_binding_hours"] / actual_binding_hours

    return {
        **flow,
        "mae": err.abs().mean(),
        "bias": err.mean(),
        "mae_binding": (binding["value"] - binding["rhs"]).abs().mean() if len(binding) else np.nan,
        "p10_gap": float(np.mean(gaps)) if gaps else np.nan,
        "roughness": roughness(prof),
    }


def roughness(prof):
    """Mean absolute change between neighbouring cells (half-hour to half-hour, month to month)."""
    grid = prof.pivot(index="month", columns="hh", values="value").to_numpy()   # 12 x 48
    d_hh = np.abs(np.diff(grid, axis=1, append=grid[:, :1]))      # last half-hour wraps to first
    d_month = np.abs(np.diff(grid, axis=0, append=grid[:1, :]))   # Dec wraps to Jan
    return float(np.nanmean(np.concatenate([d_hh.ravel(), d_month.ravel()])))


def runs_by_method(runs=None):
    """{pool method: [stats]} for the runs, keeping order."""
    out = {}
    for method, stat in (RUNS if runs is None else runs):
        out.setdefault(method, []).append(stat)
    return out


def test_constraint(df_hh, sense="<="):
    """Score every run on one constraint. Returns a list of dicts (one per run)."""
    fold_a = df_hh[df_hh["week"] % 2 == 0]
    fold_b = df_hh[df_hh["week"] % 2 == 1]
    if fold_a["week"].nunique() < MIN_WEEKS_PER_FOLD or fold_b["week"].nunique() < MIN_WEEKS_PER_FOLD:
        return None
    # scores[(method, stat)] = one score dict per fold. The cell pools are built once per (method, fold).
    scores = {run: [] for run in RUNS}
    n_filled = {run: [] for run in RUNS}
    for method, stats in runs_by_method().items():
        for train, test in [(fold_a, fold_b), (fold_b, fold_a)]:
            for stat, (prof, filled) in rhs_methods.profile_many(train, method, stats).items():
                scores[(method, stat)].append(score_profile(prof, test, sense))
                n_filled[(method, stat)].append(filled)
    rows = []
    for method, stat in RUNS:
        sc = scores[(method, stat)]
        row = {"method": f"{method}_{stat}", "pool": method, "stat": stat}
        for key in sc[0]:
            row[key] = np.nanmean([x[key] for x in sc]) if not all(np.isnan(x[key]) for x in sc) else np.nan
        row["cells_filled"] = np.mean(n_filled[(method, stat)])
        rows.append(row)
    return rows


# =============================================================================
# PLOTS
# =============================================================================
def plot_constraint(genconid, df_hh, out_file):
    fig, axes = plt.subplots(2, 2, figsize=(12, 8), sharex=True)
    profiles = {}                                     # only PLOT_RUNS: 29 lines would be unreadable
    for method, stats in runs_by_method(PLOT_RUNS).items():
        for stat, (prof, _) in rhs_methods.profile_many(df_hh, method, stats).items():
            profiles[f"{method}_{stat}"] = prof
    for ax, month in zip(axes.ravel(), PLOT_MONTHS):
        actual = df_hh[df_hh["month"] == month].groupby("hh")["rhs"]
        hh = np.arange(1, 49)
        if len(actual.size()):
            ax.fill_between(actual.quantile(0.1).index, actual.quantile(0.1), actual.quantile(0.9),
                            color="lightgrey", label="actual P10-P90")
            ax.plot(actual.median().index, actual.median(), color="black", lw=2, label="actual median")
        for name, prof in profiles.items():
            p = prof[prof["month"] == month]
            ax.plot(p["hh"], p["value"], lw=1.2, label=name)
        ax.set_title(f"month {month}")
        ax.set_xlabel("half-hour")
        ax.set_ylabel("RHS (MW)")
    axes[0, 0].legend(fontsize=7)
    # "No limit" half-hours are 1e5 MW and would flatten the plot, so cut the axis to the real values
    finite = df_hh.loc[~df_hh["no_limit"], "rhs"]
    if len(finite):
        for ax in axes.ravel():
            ax.set_ylim(finite.min() * 0.9 if finite.min() > 0 else finite.min() * 1.1, finite.quantile(0.95) * 1.15)
    fig.suptitle(f"{genconid}  (no-limit share {df_hh['no_limit'].mean():.0%}; lines above the axis = no limit)")
    fig.tight_layout()
    fig.savefig(out_file, dpi=100)
    plt.close(fig)


# =============================================================================
# TRADE-OFF TABLE, PLOT AND CHECKS
# =============================================================================
HOUR_MWH_COLS = ["flow_cut_hours", "flow_cut_swamped_hours", "bound_but_off_hours", "flow_cut_mwh",
                 "loose_binding_hours", "loose_binding_mwh"]


def percentile_tradeoff(scores):
    """One row per run: totals across constraints (hours / MWh per year) and a couple of medians."""
    g = scores.groupby(["pool", "stat"], sort=False)
    out = g[HOUR_MWH_COLS].sum(min_count=1).add_prefix("total_")
    out["median_mae"] = g["mae"].median()
    out["median_binding_ratio"] = g["binding_ratio"].median()
    out["n_constraints"] = g["GENCONID"].nunique()
    return out.reset_index()


def plot_tradeoff(tradeoff, out_file):
    """x = total loose-binding hours (under-constraining), y = total flow-cut hours (over-constraining).

    Down and to the left is better on both. One line per pooling method; the points of PRIMARY_METHOD are labelled with their P.
    """
    surface, ink, ink2, grid = "#fcfcfb", "#0b0b0b", "#52514e", "#e1e0d9"
    colours = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100"]          # fixed categorical order (dataviz skill)
    markers = ["o", "s", "^", "D"]
    fig, ax = plt.subplots(figsize=(10, 7), facecolor=surface)
    ax.set_facecolor(surface)
    pct = tradeoff[tradeoff["stat"].str.match(r"^p\d+$")].copy()
    pct["p"] = pct["stat"].str[1:].astype(int)
    for i, (pool, d) in enumerate(pct.groupby("pool", sort=False)):
        d = d.sort_values("p")
        ax.plot(d["total_loose_binding_hours"], d["total_flow_cut_hours"], color=colours[i % 4], lw=2,
                marker=markers[i % 4], ms=8, mec=surface, mew=2, label=pool)
        for _, r in d.iterrows():
            if pool != PRIMARY_METHOD:        # the curves nearly overlap, so only one set of P labels stays readable
                continue
            ax.annotate(f"P{r['p']}", (r["total_loose_binding_hours"], r["total_flow_cut_hours"]),
                        textcoords="offset points", xytext=(6, 6), fontsize=8, color=ink2)
    base = tradeoff[tradeoff["stat"] == "mean"]
    for _, r in base.iterrows():
        ax.plot(r["total_loose_binding_hours"], r["total_flow_cut_hours"], marker="X", ms=11, color=ink2, ls="none",
                mec=surface, mew=1.5, label=f"{r['pool']} mean (baseline)")
    ax.set_xlabel("Total loose-binding hours per year (profile limit looser than the real RHS while really bound)", color=ink2)
    ax.set_ylabel("Total flow-cut hours per year (real flow above the profile limit)", color=ink2)
    ax.set_title("RHS percentile trade-off: summed across constraints (lower left is better)", color=ink, loc="left")
    ax.grid(color=grid, lw=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#898781")
    ax.tick_params(colors=ink2)
    ax.legend(frameon=False, labelcolor=ink2)
    fig.tight_layout()
    fig.savefig(out_file, dpi=110, facecolor=surface)
    plt.close(fig)


def best_percentile(scores, senses):
    """For PRIMARY_METHOD, the P that minimises flow_cut_hours + loose_binding_hours for each constraint.

    INFORMATIVE ONLY: choosing P per constraint would overfit one year of data.
    """
    d = scores[(scores["pool"] == PRIMARY_METHOD) & scores["stat"].str.match(r"^p\d+$")].copy()
    d = d.dropna(subset=["flow_cut_hours"])
    d["cost_hours"] = d["flow_cut_hours"] + d["loose_binding_hours"].fillna(0)
    best = d.loc[d.groupby("GENCONID")["cost_hours"].idxmin()]
    p50 = d[d["stat"] == "p50"].set_index("GENCONID")
    out = pd.DataFrame({"GENCONID": best["GENCONID"].values, "sense": best["GENCONID"].map(senses).values,
                        "best_stat": best["stat"].values,
                        "flow_cut_hours": best["flow_cut_hours"].values,
                        "loose_binding_hours": best["loose_binding_hours"].values,
                        "cost_hours": best["cost_hours"].values})
    out["cost_hours_at_p50"] = out["GENCONID"].map(p50["cost_hours"])
    counts = out["best_stat"].value_counts().rename_axis("best_stat").reset_index(name="n_constraints")
    counts["_p"] = counts["best_stat"].str[1:].astype(int)
    return out.round(2), counts.sort_values("_p").drop(columns="_p")


def check_regression(scores, senses):
    """roll3_hh1_p50 should equal the old roll3_hh1_median (flow_cut_hours, mae, bias), except where the sense fix applies."""
    print("\nCheck 1: roll3_hh1_p50 vs the previous roll3_hh1_median")
    # the newest archived scores that still have the old roll3_hh1_median rows (older runs, before the percentile grid)
    found = None
    for f in sorted((OUT_DIR / "previous").glob("*/scores_by_constraint.csv"), reverse=True):
        old = pd.read_csv(f)
        if (old["method"] == "roll3_hh1_median").any():
            found = f
            break
    if found is None:
        print("  no previous scores with roll3_hh1_median rows to compare with")
        return
    files = [found]
    old = old[old["method"] == "roll3_hh1_median"].set_index("GENCONID")
    new = scores[scores["method"] == "roll3_hh1_p50"].set_index("GENCONID")
    n_diff = 0
    for col in ("flow_cut_hours", "mae", "bias"):
        both = old[col].dropna().index.intersection(new[col].dropna().index)
        bad = both[~np.isclose(old.loc[both, col], new.loc[both, col], rtol=1e-6, atol=1e-6)]
        for g in bad:
            n_diff += 1
            if senses.get(g, "<=") != "<=":
                why = f"expected: sense {senses.get(g)}"
            elif old.loc[g, "half_hours"] != new.loc[g, "half_hours"] or old.loc[g, "binding_half_hours"] != new.loc[g, "binding_half_hours"]:
                why = "data window moved, not comparable"       # the lookback window rolls with today's date
            else:
                why = "UNEXPECTED"
            print(f"  {g:28s} {col:15s} old {old.loc[g, col]:10.3f}  new {new.loc[g, col]:10.3f}  ({why})")
    print(f"  compared with {files[-1].parent.name}: {n_diff} differences" + ("" if n_diff else " (none)"))
    if n_diff:
        print("  (differences marked 'data window moved' come from new data in the rolling window; only UNEXPECTED ones matter)")


def check_monotonic(scores, senses):
    """For "<=" constraints, a higher P can only lower flow_cut_hours and raise loose_binding_hours."""
    print("\nCheck 2: monotonic in P (<= constraints; for >= the direction flips and = has no fixed direction)")
    n_bad = 0
    d = scores[scores["stat"].str.match(r"^p\d+$") & scores["GENCONID"].map(lambda g: senses.get(g, "<=") == "<=")].copy()
    d["p"] = d["stat"].str[1:].astype(int)
    for (g, pool), grp in d.sort_values("p").groupby(["GENCONID", "pool"]):
        fc = grp["flow_cut_hours"].to_numpy()
        lb = grp["loose_binding_hours"].to_numpy()
        if (np.diff(fc) > 1e-6).any():
            n_bad += 1
            print(f"  {g} {pool}: flow_cut_hours rises with P: {np.round(fc, 1)}")
        if (np.diff(lb) < -1e-6).any():
            n_bad += 1
            print(f"  {g} {pool}: loose_binding_hours falls with P: {np.round(lb, 1)}")
    print(f"  violations: {n_bad}" + (" (none, as expected)" if not n_bad else ""))


# =============================================================================
# MAIN
# =============================================================================
ARCHIVE_FILES = ["scores_by_constraint.csv", "scores_summary.csv", "percentile_tradeoff.csv", "percentile_tradeoff.png",
                 "best_percentile_by_constraint.csv", "best_percentile_counts.csv"]


def main():
    shortlist = pd.read_csv(SHORTLIST_FILE)
    ticked = shortlist[shortlist["include"].astype(str).str.strip().str.lower() == "y"].sort_values("rank")
    ids = list(ticked["GENCONID"])
    senses = dict(zip(ticked["GENCONID"], ticked["CONSTRAINTTYPE"].fillna("<=")))   # "<=", ">=" or "="
    print(f"{len(ids)} ticked constraints in {SHORTLIST_FILE.name}; senses: {pd.Series(senses).value_counts().to_dict()}")

    start, end = mms_queries.lookback_window()
    print(f"RHS window: {start} -> {end}")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "plots").mkdir(exist_ok=True)
    old_scores = [f for f in ARCHIVE_FILES if (OUT_DIR / f).exists()]
    archive = None
    if old_scores:                       # never overwrite: keep a dated copy of the previous outputs
        archive = OUT_DIR / "previous" / pd.Timestamp.now().strftime("%Y-%m-%d_%H%M")
        archive.mkdir(parents=True, exist_ok=True)
        for f in old_scores:
            shutil.copyfile(OUT_DIR / f, archive / f)
        print(f"Previous outputs saved to {archive}")

    all_rows = []
    skipped = []
    for i, genconid in enumerate(ids, 1):
        print(f"[{i}/{len(ids)}] {genconid}")
        rhs = mms_queries.get_rhs_with_lhs(genconid, start, end)
        if rhs.empty:
            skipped.append((genconid, "no RHS data"))
            continue
        df_hh = rhs_methods.prepare_half_hours(rhs)
        rows = test_constraint(df_hh, senses[genconid])
        if rows is None:
            skipped.append((genconid, f"under {MIN_WEEKS_PER_FOLD} weeks of data in a fold"))
            continue
        for row in rows:
            row.update({"GENCONID": genconid, "sense": senses[genconid], "half_hours": len(df_hh),
                        "binding_half_hours": int(df_hh["binding_hh"].sum()),
                        "no_limit_share": round(df_hh["no_limit"].mean(), 3)})
            all_rows.append(row)
        if i <= PLOT_TOP_N:
            try:
                plot_constraint(genconid, df_hh, OUT_DIR / "plots" / f"{mms_queries.safe_name(genconid)}.png")
            except OSError as exc:      # e.g. the picture is open in a viewer: keep going, the scores matter more
                print(f"  could not save the plot for {genconid}: {exc}")

    scores = pd.DataFrame(all_rows)
    first_cols = ["GENCONID", "method", "pool", "stat", "sense",
                  "flow_cut_hours", "flow_cut_mwh", "flow_cut_swamped_hours", "bound_but_off_hours",
                  "loose_binding_hours", "loose_binding_mwh", "implied_binding_hours", "binding_ratio",
                  "mae", "bias", "mae_binding", "p10_gap", "roughness",
                  "cells_filled", "half_hours", "binding_half_hours", "no_limit_share"]
    scores = scores[first_cols]
    scores.to_csv(OUT_DIR / "scores_by_constraint.csv", index=False)

    # Summary: median of each score across constraints, TOTALS across constraints (the medians hide the big
    # constraints), plus how often each run wins. Rows keep the order of RUNS.
    order = [f"{m}_{s}" for m, s in RUNS]
    median_cols = ["flow_cut_hours", "flow_cut_mwh", "flow_cut_swamped_hours", "bound_but_off_hours",
                   "loose_binding_hours", "loose_binding_mwh", "implied_binding_hours", "binding_ratio",
                   "mae", "bias", "mae_binding", "p10_gap", "roughness", "cells_filled", "no_limit_share"]
    by_run = scores.groupby("method")
    summary = by_run[median_cols].median()
    totals = by_run[HOUR_MWH_COLS].sum(min_count=1).add_prefix("total_")
    best_mae = scores.loc[scores.groupby("GENCONID")["mae"].idxmin(), "method"].value_counts()
    with_binding = scores.dropna(subset=["mae_binding"])
    best_binding = with_binding.loc[with_binding.groupby("GENCONID")["mae_binding"].idxmin(), "method"].value_counts()
    fc = scores.dropna(subset=["flow_cut_hours"])
    best_fc = fc.loc[fc.groupby("GENCONID")["flow_cut_hours"].idxmin(), "method"].value_counts() if len(fc) else pd.Series(dtype=int)
    summary = summary.join(totals)
    summary["n_lowest_flow_cut"] = best_fc.reindex(summary.index).fillna(0).astype(int)
    summary["n_lowest_mae"] = best_mae.reindex(summary.index).fillna(0).astype(int)
    summary["n_lowest_mae_binding"] = best_binding.reindex(summary.index).fillna(0).astype(int)
    summary["n_constraints"] = by_run["GENCONID"].nunique()
    summary = summary.reindex(order).round(2).reset_index()
    summary.to_csv(OUT_DIR / "scores_summary.csv", index=False)

    tradeoff = percentile_tradeoff(scores).round(2)
    tradeoff.to_csv(OUT_DIR / "percentile_tradeoff.csv", index=False)
    plot_tradeoff(tradeoff, OUT_DIR / "percentile_tradeoff.png")
    best, counts = best_percentile(scores, senses)
    best.to_csv(OUT_DIR / "best_percentile_by_constraint.csv", index=False)
    counts.to_csv(OUT_DIR / "best_percentile_counts.csv", index=False)

    print("\nSkipped:", skipped if skipped else "none")
    pd.set_option("display.width", 250)
    print("\nPercentile trade-off (totals across constraints, hours / MWh per year):")
    print(tradeoff.to_string(index=False))
    print(f"\nBest P per constraint for {PRIMARY_METHOD} (informative only; choosing P per constraint would overfit):")
    print(counts.to_string(index=False))
    check_regression(scores, senses)
    check_monotonic(scores, senses)
    print(f"\nFiles written to {OUT_DIR}")


if __name__ == "__main__":
    main()
