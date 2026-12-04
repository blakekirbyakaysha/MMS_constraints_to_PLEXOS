"""Backtest of recency rules for the outage RHS (analysis only; nothing is built).

Question: the built outage RHS (P40 of all past episodes pooled) is often much tighter than the most recent episode
(step5a's vs_last_pct column). Would a different rule have predicted the NEXT episode's RHS better, without making the
profile too loose?

Run from the repo root (reads only the cache; run step5a first so the shortlist and horizon exist):
    python analysis/outage_rhs_guard_test.py

Population: constraints in outage_constraint_shortlist.csv with method "2 own_history" (no line rating: the rating
adjustment is not replayed here), not "=", with at least 2 episodes in the 24-month history.

Test: for each constraint, hold out one episode at a time (all but the first; at most MAX_HOLDOUTS, evenly spread) and
build each rule's profile from the EARLIER episodes only, as a forward build would. Score it against the held-out
episode's real half-hour RHS values: rel = how much tighter the profile is than the actual limit (for "<=":
(actual - built) / |actual|; mirrored for ">="; capped at +-1; a switched-off profile counts as -1, very loose).
  too_tight   share of held-out half-hours where the profile is more than TOL (10%) tighter than the actual RHS
              (what would flag high prices that AEMO's constraint didn't create)
  too_loose   share where it is more than TOL looser (the constraint binds in reality but not in the model)
  close       the rest
  mean_rel    mean of rel (positive = tighter on average)
Hours-weighted (every held-out half-hour counts once, so long constraints and the 24 near-identical Q_2+1 members count
more) and constraint-weighted (each constraint's mean over its holdouts, then averaged; median is shown too).

Rules (all use the half-hour +-1 pool "hod_hh3"; P is on the tight side, mirrored for ">="):
  p40_all     current rule: P40 of every earlier episode pooled
  p50_all, p75_all, p90_all   the same with a looser statistic
  last1       the most recent earlier episode only (P40 of it, which is nearly its own profile)
  last2, last4   the 2 / 4 most recent earlier episodes pooled, P40
  looser_of   per half-hour, the looser of p40_all and last1
  guard_last1   p40_all, unless it is more than GUARD_TOL tighter than the last earlier episode (the flag), then last1
  guard_looser  the same, but then looser_of (p40_all and last1, the looser per half-hour)
  guard_masked  guard_looser, but only at half-hours where the last earlier episode has a real RHS value (elsewhere
                last1 is only a fill from a coarser pool, with no evidence behind it)
  guard_looser_5 / _25   guard_looser with the flag threshold at 5% / 25% instead of 10%
Groups: all; flagged (the p40_all profile was more than GUARD_TOL tighter than last1 at that holdout, using only earlier
episodes: the step5a flag); not flagged; stepping (the training RHS has spread (P90-P10)/|median| >= STEP_SPREAD:
state-dependent constraints); by number of earlier episodes.

Outputs go to outputs\\analysis\\outage_rhs_guard_test\\ (overwritten each run): summary.csv, by_constraint.csv, rules.png.
"""
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))   # repo root, so lib\ imports
from lib import mms_queries as q
from lib import outage_rhs as orhs
from lib import rhs_methods as rm

HERE = Path(__file__).resolve().parents[1]
SHORTLIST_FILE = HERE / "outage_constraint_shortlist.csv"
HORIZON_FILE = HERE / "outputs" / "outage_sets" / "horizon.csv"
OUT_DIR = HERE / "outputs" / "analysis" / "outage_rhs_guard_test"
TOL = 0.10            # a profile within +-10% of the actual RHS is "close"
GUARD_TOL = 0.10      # the flag / guard threshold (same as step5a's REVIEW_TIGHT_PCT)
STEP_SPREAD = 0.5     # (P90 - P10) / |median| of the training RHS at or above this = "stepping"
MAX_HOLDOUTS = 20
GUARD_TOLS = [0.05, 0.10, 0.25]
RULES = ["p40_all", "p50_all", "p75_all", "p90_all", "last1", "last2", "last4", "looser_of",
         "guard_last1", "guard_looser", "guard_masked", "guard_looser_5", "guard_looser_25"]


def profile(train, sense, p):
    """48-value hour-of-day profile (half-hour +-1 pool) at percentile p on the tight side."""
    stat = f"p{100 - p:g}" if sense == ">=" else f"p{p:g}"
    return orhs.hod_profile(orhs.for_sense(train, sense), stat)


def build_rules(df_hh, ep, prior_eps, sense):
    """{rule: 48-value profile} from the earlier episodes prior_eps (a sorted list of episode numbers)."""
    train = df_hh[ep.isin(prior_eps)]
    out = {"p40_all": profile(train, sense, 40), "p50_all": profile(train, sense, 50),
           "p75_all": profile(train, sense, 75), "p90_all": profile(train, sense, 90)}
    out["last1"] = profile(df_hh[ep == prior_eps[-1]], sense, 40)
    out["last2"] = profile(df_hh[ep.isin(prior_eps[-2:])], sense, 40)
    out["last4"] = profile(df_hh[ep.isin(prior_eps[-4:])], sense, 40)
    loose = np.maximum if sense != ">=" else np.minimum
    out["looser_of"] = loose(out["p40_all"], out["last1"])
    last_real = orhs.last_episode_profile(df_hh[ep == prior_eps[-1]])
    t = orhs.tightness(out["p40_all"], last_real, sense)
    flagged = bool(pd.notna(t) and t > GUARD_TOL)
    out["guard_last1"] = out["last1"] if flagged else out["p40_all"]
    out["guard_looser"] = out["looser_of"] if flagged else out["p40_all"]
    # masked: loosen only at half-hours where the last episode has a real value (elsewhere its profile is just a fill)
    out["guard_masked"] = (np.where(np.isfinite(last_real), out["looser_of"], out["p40_all"]) if flagged else out["p40_all"])
    out["guard_looser_5"] = out["looser_of"] if (pd.notna(t) and t > 0.05) else out["p40_all"]
    out["guard_looser_25"] = out["looser_of"] if (pd.notna(t) and t > 0.25) else out["p40_all"]
    return out, flagged, train


def score(built, test, sense):
    """(n half-hours, too_tight count, too_loose count, sum of rel) of one profile on the held-out half-hours."""
    real = test[orhs.is_real(test["rhs"].to_numpy(), test["no_limit"].to_numpy())]
    if real.empty:
        return 0, 0, 0, 0.0
    b = built[real["hh"].to_numpy() - 1]
    a = real["rhs"].to_numpy()
    rel = (a - b) / np.abs(a)
    rel = np.where(np.abs(b) >= orhs.SWAMP_MW, -1.0, np.clip(rel if sense != ">=" else -rel, -1, 1))
    return len(rel), int((rel > TOL).sum()), int((rel < -TOL).sum()), float(rel.sum())


def one_constraint(g, sense, start, end):
    raw = q.get_rhs(g, start, end)
    if raw.empty:
        return []
    df_hh = rm.prepare_half_hours(raw)
    ep = orhs.episode_numbers(df_hh)
    eps = sorted(ep.unique())
    if len(eps) < 2:
        return []
    eligible = eps[1:]
    held = [eligible[i] for i in np.unique(np.linspace(0, len(eligible) - 1, min(MAX_HOLDOUTS, len(eligible))).round().astype(int))]
    rows = []
    for e in held:
        prior = [x for x in eps if x < e]
        rules, flagged, train = build_rules(df_hh, ep, prior, sense)
        spread = orhs.history_spread(train)
        test = df_hh[ep == e]
        for rule in RULES:
            n, tight, loose, rel_sum = score(rules[rule], test, sense)
            if n:
                rows.append({"GENCONID": g, "sense": sense, "episode": int(e), "n_prior": len(prior), "flagged": flagged,
                             "stepping": bool(pd.notna(spread) and spread >= STEP_SPREAD), "rule": rule,
                             "n": n, "too_tight": tight, "too_loose": loose, "rel_sum": rel_sum})
    return rows


def summarise(sc, by):
    """Hours-weighted shares and constraint-weighted means, per rule, for the groups in `by` (a Series aligned to sc)."""
    out = []
    for name, d in sc.groupby(by, sort=False):
        for rule, r in d.groupby("rule", sort=False):
            n = r["n"].sum()
            pc = r.groupby("GENCONID")[["n", "too_tight", "too_loose", "rel_sum"]].sum()
            tight_c, loose_c = pc["too_tight"] / pc["n"], pc["too_loose"] / pc["n"]
            out.append({"group": name, "rule": rule, "n_constraints": r["GENCONID"].nunique(), "n_holdouts": len(r),
                        "hours": n / 2, "too_tight": r["too_tight"].sum() / n, "too_loose": r["too_loose"].sum() / n,
                        "close": 1 - (r["too_tight"].sum() + r["too_loose"].sum()) / n, "mean_rel": r["rel_sum"].sum() / n,
                        "too_tight_by_constraint": tight_c.mean(), "too_tight_median_constraint": tight_c.median(),
                        "too_loose_by_constraint": loose_c.mean()})
    return pd.DataFrame(out)


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    hz = pd.read_csv(HORIZON_FILE, parse_dates=["history_start", "history_end"]).iloc[0]
    sl = pd.read_csv(SHORTLIST_FILE, dtype=str).fillna("")
    sl = sl[(sl["rhs_method"] == "2 own_history") & (sl["CONSTRAINTTYPE"] != "=")]
    print(f"{len(sl)} constraints with method '2 own_history' (history {hz['history_start']:%Y-%m-%d} to {hz['history_end']:%Y-%m-%d})")
    rows = []
    for k, (g, sense) in enumerate(zip(sl["GENCONID"], sl["CONSTRAINTTYPE"]), 1):
        rows += one_constraint(g, sense, hz["history_start"], hz["history_end"])
        if k % 100 == 0:
            print(f"  {k}/{len(sl)}")
    sc = pd.DataFrame(rows)
    ticked = set(sl.loc[sl["include"] == "y", "GENCONID"])
    groups = {"all": sc.assign(g="all"),
              "flagged": sc[sc["flagged"]].assign(g="flagged"),
              "not flagged": sc[~sc["flagged"]].assign(g="not flagged"),
              "stepping": sc[sc["stepping"]].assign(g="stepping"),
              "not stepping": sc[~sc["stepping"]].assign(g="not stepping"),
              "ticked": sc[sc["GENCONID"].isin(ticked)].assign(g="ticked"),
              "n_prior = 1": sc[sc["n_prior"] == 1].assign(g="n_prior = 1"),
              "n_prior 2-4": sc[sc["n_prior"].between(2, 4)].assign(g="n_prior 2-4"),
              "n_prior 5+": sc[sc["n_prior"] >= 5].assign(g="n_prior 5+")}
    s = summarise(pd.concat(groups.values(), ignore_index=True), "g")
    s.to_csv(OUT_DIR / "summary.csv", index=False)
    bc = sc[sc["rule"].isin(["p40_all", "last1", "guard_looser"])].groupby(["GENCONID", "rule"])[["n", "too_tight", "too_loose"]].sum()
    bc = (bc["too_tight"] / bc["n"]).unstack().add_prefix("too_tight_").join(
        (sc[sc["rule"] == "p40_all"].groupby("GENCONID")["flagged"].mean()).rename("share_holdouts_flagged"))
    bc.reset_index().to_csv(OUT_DIR / "by_constraint.csv", index=False)

    show = ["rule", "n_constraints", "n_holdouts", "hours", "too_tight", "close", "too_loose", "mean_rel", "too_tight_by_constraint"]
    with pd.option_context("display.width", 200, "display.float_format", lambda x: f"{x:.3f}"):
        for name in groups:
            print(f"\n=== {name} ===")
            print(s[s["group"] == name][show].to_string(index=False))

    fig, axes = plt.subplots(1, 3, figsize=(19, 5.5), sharey=True)
    for ax, name in zip(axes, ["all", "flagged", "stepping"]):
        d = s[s["group"] == name].set_index("rule").reindex(RULES)
        x = np.arange(len(RULES))
        ax.bar(x, d["too_tight"], color="tab:red", label="too tight (>10% tighter than actual)")
        ax.bar(x, d["too_loose"], bottom=d["too_tight"], color="tab:blue", label="too loose (>10% looser)")
        ax.set_xticks(x)
        ax.set_xticklabels(RULES, rotation=45, ha="right")
        ax.set_title(f"{name}: {int(d['n_constraints'].iloc[0])} constraints, {int(d['n_holdouts'].iloc[0])} holdouts")
        ax.grid(axis="y", alpha=0.3)
    axes[0].set_ylabel("share of held-out half-hours")
    axes[0].legend(fontsize=8, loc="upper left")
    fig.suptitle("Outage RHS rules: how often the profile is far from the next episode's actual RHS (lower is better; "
                 "red = over-restrictive)")
    fig.tight_layout()
    fig.savefig(OUT_DIR / "rules.png", dpi=110)
    print(f"\nWrote {OUT_DIR}")


if __name__ == "__main__":
    main()
