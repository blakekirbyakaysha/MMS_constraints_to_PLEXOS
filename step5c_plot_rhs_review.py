"""Step 5c: charts to review the built RHS of each ticked outage constraint against its own history.

Run after step5a (and after you have ticked the shortlist):  python step5c_plot_rhs_review.py [--all]
Reads outage_constraint_shortlist.csv, outputs\\outage_sets\\ and the cached RHS history (cache\\constraint_data).
Nothing is downloaded.

Only ticked constraints are drawn. Method 1 (constant RHS) is skipped, since it is used exactly: --all includes it.
Order: weak RHS (methods 3 to 5) first, then constraints with an rhs_review flag, then the rest, each by hours in the
outage windows. --flagged draws only the flagged ones. A flagged panel's title says why and by how much (vs_last_pct, measured before the
step5a guard: positive = the own-history RHS was tighter than the last episode) and GUARDED if step5a raised it to the
looser of its own history and the last episode (rhs_guarded = y).

One panel per constraint, 12 to a page, in outputs\\outage_sets\\rhs_review\\page_N.png (overwritten each run):
  coloured lines        the RHS that will be built, one line per horizon month (they differ only with a line rating)
  blue band + line      the constraint's own history over the last 24 months: P10 to P90 and the median of each
                        half-hour (real values only: switched off, "no limit" and ~0 placeholders left out)
  black thin line       the RHS of its most recent episode (what AEMO last used; the same as step5a's vs_last_pct)
  purple dashed         method 2 + rating: the plain own-history P40 (no rating adjustment), to show what the rating changed
  grey lines            method 3: each donor's scaled profile (the built line is their half-hour median)
  dotted horizontal     method 4: CONSTRAINTVALUE
Half-hours where the built RHS is switched off (|RHS| >= 5,000 MW) are not drawn. Reading a panel: the built line should
sit inside the blue band (on the tight side: low for "<=", high for ">=") and near the last episode, unless you know why not.
Panel title: constraint, sense, method, episodes and hours in dispatch over 24 months, hours in the outage windows.
"""
import argparse
import calendar
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
import numpy as np
import pandas as pd

from lib import mms_queries as q
from lib import outage_rhs as orhs
from lib import rhs_methods as rm

HERE = Path(__file__).resolve().parent
SHORTLIST_FILE = HERE / "outage_constraint_shortlist.csv"
SETS_DIR = HERE / "outputs" / "outage_sets"
OUT_DIR = SETS_DIR / "rhs_review"
PER_PAGE = 12
COLS = 3
MONTH_COLOURS = ["tab:green", "tab:red", "darkorange"]   # horizon months in order (up to 3)
EMPTY_DONORS = ["GENCONID", "donor", "cosine", "scale", "hh", "value"]


def real_only(v):
    return v.where(v.abs() < orhs.SWAMP_MW)


def history_layers(g, sense, hist_start, hist_end):
    """(per-half-hour P10/P50/P90 DataFrame indexed by hh, last-episode Series by hh, plain own profile) from the cache."""
    raw = q.get_rhs(g, hist_start, hist_end)
    if raw.empty:
        return None, None, None
    df = rm.prepare_half_hours(raw)
    real = df[orhs.is_real(df["rhs"].to_numpy(), df["no_limit"].to_numpy())]
    stats = real.groupby("hh")["rhs"].quantile([0.1, 0.5, 0.9]).unstack() if len(real) else None
    last = pd.Series(orhs.last_episode_profile(df), index=range(1, 49))
    return stats, last, orhs.own_profile(df, sense)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="include method 1 (constant) constraints")
    ap.add_argument("--flagged", action="store_true", help="only constraints with an rhs_review flag (step5a)")
    args = ap.parse_args()

    sl = pd.read_csv(SHORTLIST_FILE, dtype=str).fillna("")
    sl = sl[sl["include"].str.lower() == "y"].copy()
    if not args.all:
        sl = sl[~sl["rhs_method"].str.startswith("1")]
    if sl.empty:
        raise SystemExit("No ticked constraints to draw.")
    if args.flagged:
        sl = sl[sl["rhs_review"] != ""]
        if sl.empty:
            raise SystemExit("No ticked constraints with an rhs_review flag.")
    sl["window_hours"] = pd.to_numeric(sl["window_hours"])
    sl["_weak"] = sl["rhs_weak"] == "y"
    sl["_flag"] = sl["rhs_review"] != ""
    sl = sl.sort_values(["_weak", "_flag", "window_hours"], ascending=False).reset_index(drop=True)

    hz = pd.read_csv(SETS_DIR / "horizon.csv", parse_dates=["history_start", "history_end", "horizon_start"]).iloc[0]
    prof = pd.read_csv(SETS_DIR / "outage_rhs_profiles.csv")
    prof = prof[prof["GENCONID"].isin(sl["GENCONID"])]
    first = hz["horizon_start"].month if "horizon_start" in hz else 1
    months = sorted(set(prof["month"]), key=lambda m: (m - first) % 12)      # horizon months, in calendar order from the start
    month_colour = {m: MONTH_COLOURS[i % 3] for i, m in enumerate(months)}
    donor_file = SETS_DIR / "outage_donor_profiles.csv"
    donors = pd.read_csv(donor_file) if donor_file.exists() else pd.DataFrame(columns=EMPTY_DONORS)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for old in OUT_DIR.glob("page_*.png"):
        old.unlink()
    n_pages = -(-len(sl) // PER_PAGE)
    nrows = PER_PAGE // COLS
    for page in range(n_pages):
        chunk = sl.iloc[page * PER_PAGE:(page + 1) * PER_PAGE]
        fig, axes = plt.subplots(nrows, COLS, figsize=(18, 3.4 * nrows + 0.6))
        axes = axes.ravel()
        for ax, (_, r) in zip(axes, chunk.iterrows()):
            g, method, sense = r["GENCONID"], r["rhs_method"], r["CONSTRAINTTYPE"]
            stats, last, plain = history_layers(g, sense, hz["history_start"], hz["history_end"])
            if stats is not None:
                ax.fill_between(stats.index, stats[0.1], stats[0.9], color="tab:blue", alpha=0.18, lw=0)
                ax.plot(stats.index, stats[0.5], color="tab:blue", lw=1)
            if last is not None:
                ax.plot(last.index, last.values, color="k", lw=0.8)
            if plain is not None and "rating" in method:
                ax.plot(range(1, 49), np.where(np.abs(plain) < orhs.SWAMP_MW, plain, np.nan), ls="--", color="tab:purple", lw=1.2)
            for _, dd in donors[donors["GENCONID"] == g].groupby("donor"):
                v = dd.sort_values("hh")
                ax.plot(v["hh"], real_only(v["value"]), color="0.75", lw=0.8)
            for i, m in enumerate(months):
                v = prof[(prof["GENCONID"] == g) & (prof["month"] == m)].sort_values("hh")
                ax.plot(v["hh"], real_only(v["value"]), lw=2.4 - 0.5 * i, color=month_colour[m], zorder=5 - i)
            if method.startswith("4") and r["CONSTRAINTVALUE"]:
                ax.axhline(float(r["CONSTRAINTVALUE"]), ls=":", color="k", lw=1)
            if (prof.loc[prof["GENCONID"] == g, "value"].abs() >= orhs.SWAMP_MW).all():
                ax.text(0.5, 0.5, "built RHS: no limit", transform=ax.transAxes, ha="center", color="firebrick")
            donor_txt = f" | {r['n_donors']} donors" if method.startswith("3") else ""
            flag = ""
            if r["_flag"]:
                flag = f"REVIEW {r['rhs_review']}" + (f" ({r['vs_last_pct']}% tighter than last)" if r["vs_last_pct"] else "")
                flag += {"looser": ", GUARDED (looser of P40 and last episode)", "p75": ", P75 (stepping rule)"}.get(r.get("rhs_guarded"), "")
                flag += "\n"
            ax.set_title(f"{g}  {sense}  {'[WEAK] ' if r['_weak'] else ''}{method}{donor_txt}\n{flag}"
                         f"{r['episodes_24m']} episodes, {r['invoked_hours_24m']} h in dispatch | {r['window_hours']:g} h in windows",
                         fontsize=7.5, loc="left", color="firebrick" if r["_flag"] else "black")
            ax.tick_params(labelsize=7)
            ax.grid(alpha=0.25)
        for ax in axes[len(chunk):]:
            ax.axis("off")
        for ax in axes[:len(chunk)]:
            ax.set_xlabel("half-hour of day (1 = 00:00-00:30)", fontsize=7)
        handles = [Line2D([], [], color=month_colour[m], lw=2.4 - 0.5 * i, label=f"Built RHS, {calendar.month_abbr[m]}")
                   for i, m in enumerate(months)] + [
                   Patch(color="tab:blue", alpha=0.25, label="Own history P10-P90 (24 months)"),
                   Line2D([], [], color="tab:blue", lw=1, label="Own history median"),
                   Line2D([], [], color="k", lw=0.8, label="Most recent episode"),
                   Line2D([], [], color="tab:purple", lw=1.2, ls="--", label="Plain own P40, no rating (rating methods)"),
                   Line2D([], [], color="0.75", lw=1, label="Donor profiles (method 3)"),
                   Line2D([], [], color="k", lw=1, ls=":", label="CONSTRAINTVALUE (method 4)")]
        fig.suptitle(f"Built outage RHS vs own history, MW. Page {page + 1} of {n_pages}", fontsize=11, y=0.995)
        fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 0.985), ncol=5, fontsize=8, frameon=False)
        fig.tight_layout(rect=(0, 0, 1, 0.945))
        fig.savefig(OUT_DIR / f"page_{page + 1}.png", dpi=110)
        plt.close(fig)
    print(f"{len(sl)} ticked constraints ({int(sl['_weak'].sum())} weak) -> {n_pages} pages in {OUT_DIR}")


if __name__ == "__main__":
    main()
