"""Step 2b: charts of how often the RHS profile binds compared with how often the constraint really bound.

Run from the repo root:  python analysis/step2b_binding_ratio_charts.py
Reads only the cache (cache/constraint_data/), so run step2 first. Nothing is downloaded.

Uses the same out-of-sample test as step2: build the profile on even ISO weeks and score it on odd weeks, then the other
way round. For each test half-hour of a ticked "<=" constraint:
  actual   the constraint really bound (MARGINALVALUE != 0 in any 5-minute interval)
  implied  the actual flow sits at or above the profile limit (lhs >= profile - FLOW_TOLERANCE_MW), i.e. step2's
           "implied binding". binding_ratio = implied hours / actual hours.
  both     actual AND implied: the profile binds at the right time
From these: recall = both / actual (share of real binding the profile catches), precision = both / implied (share of
profile binding that was real), and phi (correlation between the two yes/no series per constraint).

CAVEAT: "implied" uses the real flow, which was held down by the real RHS. When the profile limit is looser than the
real RHS, the real flow can't reach it, so implied binding is biased low. In PLEXOS the flow would rise to the profile
limit. Read the ratio as "how often the profile is at least as tight as reality was", not as a PLEXOS forecast.

PERFECT-RHS BENCHMARK: the ratio a profile should aim for is NOT 1. Scoring the actual RHS itself as the "profile" on
the same test half-hours gives a ratio of about 0.5 (checked 2026-12-03), because implied binding compares the
half-hour MEAN flow with the limit while actual binding counts a half-hour if ANY 5-minute interval bound, and the RHS
and flow move within the half-hour. Per 5-minute interval the perfect ratio is about 1, which confirms the cause. So
compare each P with the perfect-RHS line ("vs_perfect" = implied hours / the perfect RHS's implied hours).

Outputs go to outputs\\analysis\\rhs_method_test\\binding_ratio\\ (overwritten each run):
  1_ratio_by_time_of_day.png   binding hours by half-hour (actual vs implied), and the ratio by half-hour
  2_ratio_heatmap_month_hh.png binding ratio for each month x half-hour cell, P50
  3_implied_vs_actual.png      per constraint: implied vs actual binding hours, one panel per P
  4_ratio_by_constraint.png    spread of the per-constraint ratio at each P
  5_timing_agreement.png       recall / precision / phi against P, and recall / precision by time of day at P50
  binding_by_constraint.csv    per constraint x P: hours, ratio, recall, precision, phi, and the perfect RHS's
                               implied hours / ratio (perfect_*), its 5-minute ratio, and vs_perfect
  binding_by_hh.csv            totals per P x half-hour
"""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LogNorm, LinearSegmentedColormap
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
OUT_DIR = HERE / "outputs" / "analysis" / "rhs_method_test" / "binding_ratio"
METHOD = "roll3_hh1"
PS = [25, 40, 50, 60, 75]
LINE_PS = [25, 50, 75]                       # drawn as lines (three colours keep them distinguishable)
HEATMAP_P = 50
FLOW_TOLERANCE_MW = 1.0                      # same as step2
MIN_WEEKS_PER_FOLD = 4                       # same as step2
HOURS_PER_YEAR = 8766

# Colours (reference data-viz palette): three categorical slots, an ink for "actual", and grey for reference lines
INK, INK2, GRID = "#191919", "#666666", "#e4e4e4"
P_COLOURS = {25: "#257de0", 50: "#f47230", 75: "#00b894"}
ACTUAL_COLOUR = "#4a4a4a"
DIVERGING = LinearSegmentedColormap.from_list("ratio", ["#1757ac", "#84b9f3", "#efefef", "#f39a9a", "#c42a2b"])

plt.rcParams.update({
    "font.size": 10, "axes.edgecolor": INK2, "axes.labelcolor": INK, "xtick.color": INK2, "ytick.color": INK2,
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True, "grid.color": GRID,
    "grid.linewidth": 0.8, "axes.axisbelow": True, "axes.titleweight": "bold", "axes.titlesize": 11,
    "axes.titlelocation": "left", "legend.frameon": False,
})


# =============================================================================
# DATA
# =============================================================================
def cached_rhs(genconid):
    """5-minute data straight from the cache, limited to the period the cache says it covers (no download)."""
    name = mms_queries.safe_name(genconid)
    f = mms_queries.CACHE_DIR / f"{name}.csv"
    if not f.exists():
        return None
    df = pd.read_csv(f, parse_dates=["SETTLEMENTDATE"])
    cov = mms_queries.read_coverage()
    if name in cov.index:
        df = df[(df["SETTLEMENTDATE"] > cov.loc[name, "COVERED_FROM"]) & (df["SETTLEMENTDATE"] <= cov.loc[name, "COVERED_TO"])]
    return df if "LHS" in df.columns and len(df) else None


def counts_for_constraint(df_hh):
    """Out-of-sample counts. Returns (by_hh, by_month, n): arrays [P, 48 or 12, 3] of (actual, implied, both)
    half-hour counts, and the number of test half-hours n. Grouping uses numpy (pandas loops crashed before)."""
    fold_a = df_hh[df_hh["week"] % 2 == 0]
    fold_b = df_hh[df_hh["week"] % 2 == 1]
    if fold_a["week"].nunique() < MIN_WEEKS_PER_FOLD or fold_b["week"].nunique() < MIN_WEEKS_PER_FOLD:
        return None
    by_hh = np.zeros((len(PS) + 1, 48, 3))             # last row: the perfect RHS (the actual RHS as the profile)
    by_month = np.zeros((len(PS) + 1, 12, 3))
    n = 0
    stats = [f"p{p}" for p in PS]
    for train, test in [(fold_a, fold_b), (fold_b, fold_a)]:
        test = test.dropna(subset=["lhs"])
        n += len(test)
        month = test["month"].to_numpy()
        hh = test["hh"].to_numpy()
        lhs = test["lhs"].to_numpy()
        actual = test["binding_hh"].to_numpy()
        perfect = ~test["no_limit"].to_numpy() & (lhs >= test["rhs"].to_numpy() - FLOW_TOLERANCE_MW)
        for k, flag in enumerate([actual, perfect, actual & perfect]):
            by_hh[-1, :, k] += np.bincount(hh[flag] - 1, minlength=48)
            by_month[-1, :, k] += np.bincount(month[flag] - 1, minlength=12)
        for i, (stat, (prof, _)) in enumerate(rhs_methods.profile_many(train, METHOD, stats).items()):
            grid = np.full((13, 49), np.nan)
            grid[prof["month"].to_numpy(), prof["hh"].to_numpy()] = prof["value"].to_numpy()
            limit = grid[month, hh]
            ok = ~np.isnan(limit)
            implied = ok & (lhs >= limit - FLOW_TOLERANCE_MW)
            act = ok & actual
            for k, flag in enumerate([act, implied, act & implied]):
                by_hh[i, :, k] += np.bincount(hh[flag] - 1, minlength=48)
                by_month[i, :, k] += np.bincount(month[flag] - 1, minlength=12)
    return by_hh, by_month, n


def perfect_ratio_5min(rhs):
    """The perfect RHS's binding ratio per 5-minute interval: flow within FLOW_TOLERANCE_MW of that interval's RHS vs
    bound in that interval."""
    r = rhs.assign(RHS=pd.to_numeric(rhs["RHS"], errors="coerce"), LHS=pd.to_numeric(rhs["LHS"], errors="coerce"))
    r = r.dropna(subset=["RHS", "LHS"])
    r = r[r["RHS"].abs() < rhs_methods.SENTINEL]
    bound = (r["MARGINALVALUE"] != 0).sum()
    return (r["LHS"] >= r["RHS"] - FLOW_TOLERANCE_MW).sum() / bound if bound else np.nan


def phi(a, b, both, n):
    """Correlation of two yes/no series from their counts."""
    d = np.sqrt(a * b * (n - a) * (n - b))
    return (n * both - a * b) / d if d > 0 else np.nan


def collect():
    shortlist = pd.read_csv(SHORTLIST_FILE)
    ticked = shortlist[shortlist["include"].astype(str).str.strip().str.lower() == "y"].sort_values("rank")
    ticked = ticked[ticked["CONSTRAINTTYPE"].fillna("<=") == "<="]      # ratio is defined for "<=" only (step2)
    rows, hh_tot, month_tot = [], np.zeros((len(PS) + 1, 48, 3)), np.zeros((len(PS) + 1, 12, 3))
    for genconid in ticked["GENCONID"]:
        rhs = cached_rhs(genconid)
        if rhs is None:
            print(f"  {genconid}: not in cache, skipped")
            continue
        df_hh = rhs_methods.prepare_half_hours(rhs)
        res = counts_for_constraint(df_hh)
        if res is None:
            print(f"  {genconid}: too little data, skipped")
            continue
        by_hh, by_month, n = res
        scale = HOURS_PER_YEAR / n / 2                    # half-hour counts -> hours per year
        hh_tot += by_hh * scale
        month_tot += by_month * scale
        pa, pb, pboth = by_hh[-1].sum(axis=0)
        perfect = {"perfect_implied_hours": pb * scale, "perfect_both_hours": pboth * scale,
                   "perfect_ratio": pb / pa if pa else np.nan, "perfect_ratio_5min": perfect_ratio_5min(rhs)}
        for i, p in enumerate(PS):
            a, b, both = by_hh[i].sum(axis=0)
            rows.append({"GENCONID": genconid, "P": p, "actual_hours": a * scale, "implied_hours": b * scale,
                         "both_hours": both * scale, "binding_ratio": b / a if a else np.nan,
                         "recall": both / a if a else np.nan, "precision": both / b if b else np.nan,
                         "phi": phi(a, b, both, n), **perfect, "vs_perfect": b / pb if pb else np.nan})
        print(f"  {genconid}: {n} test half-hours")
    return pd.DataFrame(rows), hh_tot, month_tot


def heatmap_cells():
    """Month x half-hour totals at HEATMAP_P (second pass, kept separate so collect() stays simple)."""
    shortlist = pd.read_csv(SHORTLIST_FILE)
    ticked = shortlist[(shortlist["include"].astype(str).str.strip().str.lower() == "y")
                       & (shortlist["CONSTRAINTTYPE"].fillna("<=") == "<=")]
    cells = np.zeros((12, 48, 2))
    stat = f"p{HEATMAP_P}"
    for genconid in ticked["GENCONID"]:
        rhs = cached_rhs(genconid)
        if rhs is None:
            continue
        df_hh = rhs_methods.prepare_half_hours(rhs)
        fa, fb = df_hh[df_hh["week"] % 2 == 0], df_hh[df_hh["week"] % 2 == 1]
        if fa["week"].nunique() < MIN_WEEKS_PER_FOLD or fb["week"].nunique() < MIN_WEEKS_PER_FOLD:
            continue
        n = 0
        c = np.zeros((12, 48, 2))
        for train, test in [(fa, fb), (fb, fa)]:
            test = test.dropna(subset=["lhs"])
            n += len(test)
            prof, _ = rhs_methods.profile_many(train, METHOD, [stat])[stat]
            grid = np.full((13, 49), np.nan)
            grid[prof["month"].to_numpy(), prof["hh"].to_numpy()] = prof["value"].to_numpy()
            m, h = test["month"].to_numpy(), test["hh"].to_numpy()
            limit = grid[m, h]
            ok = ~np.isnan(limit)
            act = ok & test["binding_hh"].to_numpy()
            imp = ok & (test["lhs"].to_numpy() >= limit - FLOW_TOLERANCE_MW)
            idx = (m - 1) * 48 + (h - 1)
            c[:, :, 0] += np.bincount(idx[act], minlength=576).reshape(12, 48)
            c[:, :, 1] += np.bincount(idx[imp], minlength=576).reshape(12, 48)
        cells += c * HOURS_PER_YEAR / n / 2
    return cells


# =============================================================================
# CHARTS
# =============================================================================
HOURS = (np.arange(48) + 0.5) / 2                     # half-hour midpoints in hours


def hour_axis(ax):
    ax.set_xlim(0, 24)
    ax.set_xticks(range(0, 25, 3))
    ax.set_xticklabels([f"{h:02d}:00" for h in range(0, 25, 3)])


def save(fig, name):
    fig.savefig(OUT_DIR / name, dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def chart_time_of_day(hh_tot):
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(11, 8), sharex=True, gridspec_kw={"height_ratios": [1.2, 1]})
    ax1.fill_between(HOURS, hh_tot[0, :, 0], step="mid", color="#d9d9d9", lw=0)
    ax1.step(HOURS, hh_tot[0, :, 0], where="mid", color=ACTUAL_COLOUR, lw=2, label="Actual binding")
    for p in LINE_PS:
        i = PS.index(p)
        ax1.plot(HOURS, hh_tot[i, :, 1], color=P_COLOURS[p], lw=2, label=f"Implied, P{p}")
    ax1.plot(HOURS, hh_tot[-1, :, 1], color=INK, lw=1.5, ls="--", label="Implied, perfect RHS (the target)")
    ax1.set_ylabel("Binding hours per year\n(sum over constraints, per half-hour)")
    ax1.set_title(f"When constraints bind: actual vs implied by the {METHOD} profile (out-of-sample)")
    ax1.legend(loc="upper left", ncol=1)
    ax1.set_ylim(bottom=0)

    for p in LINE_PS:
        i = PS.index(p)
        ratio = hh_tot[i, :, 1] / np.where(hh_tot[i, :, 0] > 0, hh_tot[i, :, 0], np.nan)
        ax2.plot(HOURS, ratio, color=P_COLOURS[p], lw=2, label=f"P{p}")
        ax2.text(24.2, ratio[-1], f"P{p}", color=INK, va="center", fontsize=9)
    perfect = hh_tot[-1, :, 1] / np.where(hh_tot[-1, :, 0] > 0, hh_tot[-1, :, 0], np.nan)
    ax2.plot(HOURS, perfect, color=INK, lw=1.5, ls="--")
    ax2.text(24.2, perfect[-1], "Perfect RHS", color=INK, va="center", fontsize=9)
    ax2.text(12, np.nanmax(perfect) * 1.03, "perfect RHS = the target (not 1: half-hour scoring)", color=INK2,
             fontsize=8, va="bottom", ha="center")
    ax2.set_ylabel("Binding ratio\n(implied ÷ actual hours)")
    ax2.set_title("Binding ratio by time of day")
    ax2.set_ylim(bottom=0)
    hour_axis(ax2)
    ax2.set_xlabel("Time of day (half-hour start, market time)")
    save(fig, "1_ratio_by_time_of_day.png")


def chart_heatmap(cells):
    act, imp = cells[:, :, 0], cells[:, :, 1]
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(act >= 1, imp / act, np.nan)          # cells with < 1 actual binding hour/yr are left blank
    fig, ax = plt.subplots(figsize=(12, 5))
    im = ax.imshow(ratio, aspect="auto", cmap=DIVERGING, norm=LogNorm(vmin=1 / 8, vmax=8),
                   extent=[0, 24, 12.5, 0.5], interpolation="nearest")
    hour_axis(ax)
    ax.set_yticks(range(1, 13))
    ax.set_yticklabels(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])
    ax.grid(False)
    cb = fig.colorbar(im, ax=ax, ticks=[1 / 8, 1 / 4, 1 / 2, 1, 2, 4, 8], pad=0.01)
    cb.ax.minorticks_off()
    cb.ax.set_yticklabels(["⅛", "¼", "½", "1", "2", "4", "8"])
    cb.set_label("Binding ratio (log scale)\nblue = binds less than reality, red = more")
    cb.outline.set_visible(False)
    ax.set_title(f"Binding ratio by month and half-hour, {METHOD} P{HEATMAP_P} (blank = under 1 h/yr of actual binding)")
    ax.set_xlabel("Time of day (half-hour start, market time)")
    save(fig, "2_ratio_heatmap_month_hh.png")


def chart_scatter(per):
    fig, axes = plt.subplots(1, len(LINE_PS), figsize=(14, 5), sharex=True, sharey=True)
    d0 = per[per["P"] == LINE_PS[0]]
    lo = max(1, min(d0["actual_hours"].min(), per["implied_hours"][per["implied_hours"] > 0].min()) * 0.7)
    hi = max(per["actual_hours"].max(), per["implied_hours"].max()) * 1.4
    for ax, p in zip(axes, LINE_PS):
        d = per[per["P"] == p]
        y = d["implied_hours"].clip(lower=lo)                   # zeros drawn on the floor of the log axis
        ax.plot([lo, hi], [lo, hi], color=INK2, lw=1, ls="--")
        ax.scatter(d["actual_hours"], y, s=40, color=P_COLOURS[p], edgecolor="white", linewidth=1.2, zorder=3)
        rho = d[["actual_hours", "implied_hours"]].corr(method="spearman").iloc[0, 1]
        med = d["binding_ratio"].median()
        ax.text(0.03, 0.97, f"Spearman ρ = {rho:.2f}\nmedian ratio = {med:.2f}", transform=ax.transAxes,
                va="top", fontsize=9, color=INK)
        n_zero = int((d["implied_hours"] < lo).sum())
        if n_zero:
            ax.text(0.97, 0.06, f"{n_zero} on the floor = never implied", transform=ax.transAxes, ha="right", fontsize=8, color=INK2)
        above = d[d["implied_hours"] >= lo]
        for _, r in above.assign(gap=np.abs(np.log(above["implied_hours"] / above["actual_hours"]))).nlargest(3, "gap").iterrows():
            ax.annotate(r["GENCONID"], (r["actual_hours"], max(r["implied_hours"], lo)), fontsize=7, color=INK2,
                        xytext=(4, 3), textcoords="offset points")
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlim(lo, hi)
        ax.set_ylim(lo, hi)
        ax.set_title(f"P{p}")
        ax.set_xlabel("Actual binding hours per year")
    axes[0].set_ylabel("Implied binding hours per year")
    for ax in axes:
        ax.text(hi / 1.6, hi / 1.25, "equal", rotation=45, fontsize=8, color=INK2, ha="right", va="top")
    fig.suptitle(f"Per constraint: implied vs actual binding hours ({METHOD}, out-of-sample, log scales)",
                 x=0.06, ha="left", fontweight="bold", fontsize=11)
    fig.tight_layout()
    save(fig, "3_implied_vs_actual.png")


def chart_ratio_spread(per):
    fig, ax = plt.subplots(figsize=(9, 5))
    rng = np.random.default_rng(0)
    floor = 0.01
    cols = [("perfect", per.drop_duplicates("GENCONID")["perfect_ratio"])] + \
           [(p, per.loc[per["P"] == p, "binding_ratio"]) for p in PS]
    for j, (p, r) in enumerate(cols):
        r = r.dropna().clip(lower=floor)
        x = j + rng.uniform(-0.18, 0.18, len(r))
        ax.scatter(x, r, s=22, color=INK2 if p == "perfect" else "#257de0", alpha=0.55, edgecolor="white",
                   linewidth=0.8, zorder=3)
        q1, med, q3 = np.percentile(r, [25, 50, 75])
        ax.plot([j - 0.28, j + 0.28], [med, med], color=INK, lw=2.5, zorder=4)
        ax.plot([j, j], [q1, q3], color=INK, lw=1.2, zorder=4)
        ax.text(j + 0.32, med, f"{med:.2f}", va="center", fontsize=9, color=INK)
    ax.axhline(per.drop_duplicates("GENCONID")["perfect_ratio"].median(), color=INK2, lw=1, ls="--")
    ax.set_yscale("log")
    ax.set_xticks(range(len(cols)))
    ax.set_xticklabels(["Perfect\nRHS"] + [f"P{p}" for p in PS])
    ax.set_xlabel(f"Profile percentile ({METHOD})")
    ax.set_ylabel(f"Binding ratio per constraint (log; zeros shown at {floor})")
    ax.set_title("Spread of the binding ratio across constraints (bar = median, line = middle half;\n"
                 "dashed = perfect RHS median, the target)")
    ax.grid(axis="x", visible=False)
    save(fig, "4_ratio_by_constraint.png")


def chart_timing(per, hh_tot):
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 5), gridspec_kw={"width_ratios": [1, 1.6]})
    tot = per.groupby("P")[["actual_hours", "implied_hours", "both_hours"]].sum()
    recall = tot["both_hours"] / tot["actual_hours"]
    precision = tot["both_hours"] / tot["implied_hours"]
    phi_med = per.groupby("P")["phi"].median()
    series = [("Recall: real binding caught", recall, "#257de0"),
              ("Precision: profile binding that was real", precision, "#f47230"),
              ("Median phi (timing correlation)", phi_med, "#00b894")]
    for label, s, c in series:
        ax1.plot(PS, s.reindex(PS).values, color=c, lw=2, marker="o", ms=8, mec="white", mew=1.5, label=label)
    ax1.set_xticks(PS)
    ax1.set_xticklabels([f"P{p}" for p in PS])
    ax1.set_ylim(0, 1)
    ax1.set_xlabel("Profile percentile")
    ax1.set_ylabel("Share (0-1)")
    ax1.set_title("Does the profile bind at the right times?")
    ax1.legend(loc="upper right", fontsize=8.5)

    i = PS.index(HEATMAP_P)
    a, b, both = hh_tot[i, :, 0], hh_tot[i, :, 1], hh_tot[i, :, 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        ax2.plot(HOURS, both / a, color="#257de0", lw=2, label="Recall")
        ax2.plot(HOURS, both / b, color="#f47230", lw=2, label="Precision")
    ax2.text(24.2, (both / a)[-1], "Recall", fontsize=9, color=INK, va="center")
    ax2.text(24.2, (both / b)[-1], "Precision", fontsize=9, color=INK, va="center")
    ax2.set_ylim(0, 1)
    hour_axis(ax2)
    ax2.set_xlabel("Time of day (half-hour start, market time)")
    ax2.set_title(f"Recall and precision by time of day, P{HEATMAP_P} (all constraints pooled)")
    ax2.legend(loc="upper left", ncol=2)
    fig.tight_layout()
    save(fig, "5_timing_agreement.png")


# =============================================================================
def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("Scoring constraints from the cache...")
    per, hh_tot, month_tot = collect()
    per.round(4).to_csv(OUT_DIR / "binding_by_constraint.csv", index=False)
    hh_rows = [{"P": p, "hh": h + 1, "actual_hours": hh_tot[i, h, 0], "implied_hours": hh_tot[i, h, 1],
                "both_hours": hh_tot[i, h, 2]} for i, p in enumerate(PS) for h in range(48)]
    pd.DataFrame(hh_rows).round(3).to_csv(OUT_DIR / "binding_by_hh.csv", index=False)

    chart_time_of_day(hh_tot)
    chart_heatmap(heatmap_cells())
    chart_scatter(per)
    chart_ratio_spread(per)
    chart_timing(per, hh_tot)

    tot = per.groupby("P")[["actual_hours", "implied_hours", "both_hours"]].sum()
    tot["ratio"] = tot["implied_hours"] / tot["actual_hours"]
    tot["recall"] = tot["both_hours"] / tot["actual_hours"]
    tot["precision"] = tot["both_hours"] / tot["implied_hours"]
    tot["median_ratio"] = per.groupby("P")["binding_ratio"].median()
    tot["median_phi"] = per.groupby("P")["phi"].median()
    tot["spearman_hours"] = per.groupby("P").apply(lambda d: d["actual_hours"].corr(d["implied_hours"], method="spearman"))
    one = per.drop_duplicates("GENCONID")
    tot["vs_perfect"] = tot["implied_hours"] / one["perfect_implied_hours"].sum()
    tot["median_vs_perfect"] = per.groupby("P")["vs_perfect"].median()
    print(f"\n{per['GENCONID'].nunique()} constraints. Totals (hours per year) and agreement by P:")
    print(tot.round(2).to_string())
    print(f"\nPerfect RHS (the actual RHS as the profile), the target for the ratio: pooled ratio "
          f"{one['perfect_implied_hours'].sum() / one['actual_hours'].sum():.2f}, median {one['perfect_ratio'].median():.2f}, "
          f"recall {one['perfect_both_hours'].sum() / one['actual_hours'].sum():.2f}; per 5-minute interval: median "
          f"{one['perfect_ratio_5min'].median():.2f}. vs_perfect = implied hours / the perfect RHS's implied hours.")
    print(f"\nFiles written to {OUT_DIR}")


if __name__ == "__main__":
    main()
