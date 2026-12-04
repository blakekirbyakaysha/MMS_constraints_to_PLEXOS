"""Step 1b (analysis only): compare ways of ranking constraints for the shortlist. Never writes the shortlist.

Run from the repo root:  python analysis/step1b_compare_rankings.py

Two 12-month windows: Y1 = the year before step1's window, Y2 = step1's window (lookback_window()).
Eligibility uses step1's own rules (step1.eligible_constraints, FCAS drop, mapped_share), so the scripts can't drift.

Ranking methods (RANKERS below) each turn a features table into a score; a higher score ranks first.

Price impact: what is and isn't measured.
  The full effect of a constraint on regional prices (RRP) needs NEMDE re-runs with and without it, so it is out of
  scope. The proxies are:
  1. congestion_value = sum over binding intervals of min(|MV|, MV_CAP) x |LHS| x 5/60 ($). A binding constraint's
     MV is the $/MWh discount it applies to each LHS term per unit of factor (local price = RRP - sum MV x factor),
     so |MV| x LHS is roughly the $ that participants on the LHS lose per hour (congestion cost / interconnector
     residue). Caveats: region (demand) terms and feedback constraints make LHS only roughly MW; the sign is ignored.
  2. asset_price_discount (asset overlay): sum of capped |MV| x |factor on our asset terms| x 5/60 = the price our
     unit was paid below RRP, in $/MWh x hours.
  3. mean_ic_spread (descriptive column, not a ranker): mean |RRP difference| between the two regions of the
     constraint's interconnectors during its binding intervals. Several constraints often bind at once, so the
     spread can't be attributed to any one of them.
  4. Definitive check (outside this script): PLEXOS runs comparing two candidate shortlists.

Backtest: rank on Y1, take the top N, score on Y2. Read the scores together: hours_captured naturally favours the
`hours` ranker and mv_captured favours `mv_capped`. interval_coverage and dead_picks are neutral checks.
The oracle is the best possible top N of Y2 for each target, restricted to constraints eligible in Y1 (new Y2
constraints can't be picked by any method); unreachable_share is the Y2 hours from those new constraints.

LHS terms are the current (latest) version of each constraint, used for both years.

Outputs in outputs\\analysis\\ranking_test\\ (old copies go to previous\\<date_time>\\):
  backtest_scores.csv, coverage_curve.png, selections_today.csv, changes_vs_current.csv,
  near_duplicate_groups.csv / near_duplicate_pairs.csv, lhs_families.csv / lhs_similar_pairs.csv (Y2: constraints
  with near-identical LHS, whatever their timing), asset_constraints.csv (only if ASSET_DUIDS is set), run_info.txt

Finding (first run, 2026-11-27): same-LHS constraints (e.g. the N>NIL_94T family, cosine 0.97-1.0) hardly ever bind
together (Jaccard <= 0.16): they protect against different contingencies and take turns binding. So the near-duplicate
rule (Jaccard AND cosine) found no pairs and hours_dedup equals hours. lhs_families.csv lists them for review.
"""
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))   # repo root, so lib\ and the step scripts import
from lib import mms_queries as q
import step1_find_constraints as s1

# =============================================================================
# SETTINGS
# =============================================================================
TOP_NS = [25, 50, 75, 100]
MV_CAP = 1000            # $/MW per interval; mv_capped_hi uses MV_CAP_HI (about the market price cap)
MV_CAP_HI = 20000
HALF_LIFE_MONTHS = 3     # recency weighting; recency_6m uses 6
DUP_JACCARD = 0.5        # co-binding overlap for "near-duplicate"
DUP_COSINE = 0.8         # LHS factor-vector similarity for "near-duplicate"
ASSET_DUIDS = []         # our DUIDs (or PLEXOS object names: their proxy_DUID is used); empty = asset rule skipped
ASSET_MIN_HOURS = 10     # asset constraints must bind at least this much in the ranking year
CHANGES_N = s1.TOP_N      # N used for changes_vs_current.csv (step1's pre-tick count)
LOW_MAPPED = 0.8         # mapped_share below this counts as "low mapped"

HERE = Path(__file__).resolve().parents[1]    # repo root (this script is in analysis)
OUT_DIR = HERE / "outputs" / "analysis" / "ranking_test"
INTERVAL_H = 5 / 60
DAYS_PER_MONTH = 365.25 / 12
REGION_BY_PREFIX = {"N": "NSW1", "Q": "QLD1", "V": "VIC1", "S": "SA1", "T": "TAS1"}
IC_REGIONS = {           # interconnector -> (from region, to region)
    "N-Q-MNSP1": ("NSW1", "QLD1"), "NSW1-QLD1": ("NSW1", "QLD1"), "VIC1-NSW1": ("VIC1", "NSW1"),
    "V-SA": ("VIC1", "SA1"), "V-S-MNSP1": ("VIC1", "SA1"), "T-V-MNSP1": ("TAS1", "VIC1"),
}


# =============================================================================
# RANKERS: name -> fn(features) -> score (higher = better)
# =============================================================================
def pct_rank(s):
    return s.rank(pct=True)


def dedup_score(f):
    """hours, but within each near-duplicate group only the best member keeps its score; the others go to the end."""
    order = f["hours"].sort_values(ascending=False, kind="mergesort").index
    seen, score = set(), {}
    for g in order:
        grp = f.at[g, "dup_group"]
        score[g] = f.at[g, "hours"] - (1e9 if grp in seen else 0)
        seen.add(grp)
    return pd.Series(score).reindex(f.index)


RANKERS = {
    "hours": lambda f: f["hours"],                       # current method / baseline
    "mv_raw": lambda f: f["mv_raw"],
    "mv_capped": lambda f: f["mv_capped"],
    "mv_capped_hi": lambda f: f["mv_capped_hi"],
    "days": lambda f: f["days"],
    "recency": lambda f: f["recency"],
    "recency_6m": lambda f: f["recency_6m"],
    "no_peak_month": lambda f: f["hours_no_peak_month"],
    "congestion_value": lambda f: f["congestion_value"],
    "composite": lambda f: pd.concat([pct_rank(f[c]) for c in
                                      ["hours", "mv_capped", "congestion_value", "recency", "days"]], axis=1).mean(axis=1),
    "hours_dedup": dedup_score,
    "hours_modellable": lambda f: f["hours"] * f["mapped_share"].fillna(1.0),   # no CP terms (IC/region only) = 1.0
}


def ranked(f, ranker):
    """GENCONIDs in rank order for one ranker (ties broken by hours, then name, so runs are repeatable)."""
    tmp = pd.DataFrame({"score": RANKERS[ranker](f), "hours": f["hours"]}, index=f.index)
    tmp = tmp.rename_axis("GENCONID").reset_index()
    return tmp.sort_values(["score", "hours", "GENCONID"], ascending=[False, False, True])["GENCONID"].tolist()


# =============================================================================
# FEATURES
# =============================================================================
def build_features(bind, ids, start, end, prices):
    """One row per GENCONID in ids for one window, from its binding intervals."""
    b = bind[bind["CONSTRAINTID"].isin(ids)].copy()
    b["abs_mv"] = b["MARGINALVALUE"].abs()
    b["mv_c"] = np.minimum(b["abs_mv"], MV_CAP)
    b["mv_c_hi"] = np.minimum(b["abs_mv"], MV_CAP_HI)
    b["cong"] = b["mv_c"] * b["LHS"].abs() * INTERVAL_H
    age_months = (end - b["SETTLEMENTDATE"]).dt.total_seconds() / 86400 / DAYS_PER_MONTH
    b["w3"] = 0.5 ** (age_months / HALF_LIFE_MONTHS) * INTERVAL_H
    b["w6"] = 0.5 ** (age_months / 6) * INTERVAL_H
    b["viol"] = (b["VIOLATIONDEGREE"].fillna(0) > 0).astype(float) * INTERVAL_H
    period_start = b["SETTLEMENTDATE"] - pd.Timedelta(minutes=5)    # SETTLEMENTDATE is the interval end
    b["day"] = period_start.dt.normalize()
    b["month"] = period_start.dt.to_period("M")

    g = b.groupby("CONSTRAINTID")
    f = pd.DataFrame({
        "hours": g.size() * INTERVAL_H,
        "days": g["day"].nunique(),
        "mv_raw": g["abs_mv"].sum(),
        "mv_capped": g["mv_c"].sum() * INTERVAL_H,
        "mv_capped_hi": g["mv_c_hi"].sum() * INTERVAL_H,
        "recency": g["w3"].sum(),
        "recency_6m": g["w6"].sum(),
        "congestion_value": g["cong"].sum(),
        "violation_hours": g["viol"].sum(),
    })
    monthly = b.groupby(["CONSTRAINTID", "month"]).size() * INTERVAL_H
    f["peak_month_hours"] = monthly.groupby(level=0).max()
    f["months_binding"] = monthly.groupby(level=0).size()
    f = f.reindex(sorted(ids)).fillna(0.0)
    f["hours_no_peak_month"] = f["hours"] - f["peak_month_hours"]
    f.index.name = "GENCONID"
    return f, b


def ic_spread(b, terms, prices):
    """Mean |RRP spread| across the constraint's interconnectors during its binding intervals (descriptive)."""
    rrp = prices.pivot_table(index="SETTLEMENTDATE", columns="REGIONID", values="RRP")
    ics = terms[(terms["TERM_TYPE"] == "IC") & terms["TERM_ID"].isin(IC_REGIONS)]
    times_by_id = {g: t for g, t in b.groupby("CONSTRAINTID")["SETTLEMENTDATE"]}
    out = {}
    for gid, ic_list in ics.groupby("GENCONID")["TERM_ID"]:
        times = times_by_id.get(gid)
        if times is None or times.empty:
            continue
        sub = rrp.reindex(times.unique())
        spreads = [(sub[IC_REGIONS[ic][1]] - sub[IC_REGIONS[ic][0]]).abs() for ic in set(ic_list)
                   if set(IC_REGIONS[ic]) <= set(sub.columns)]
        if spreads:
            out[gid] = pd.concat(spreads, axis=1).max(axis=1).mean()
    return pd.Series(out, dtype=float)


def constraint_region(gid, terms):
    return REGION_BY_PREFIX.get(str(gid)[:1], "other")


# =============================================================================
# NEAR-DUPLICATES
# =============================================================================
def interval_matrix(b, ids):
    """Boolean matrix (constraint x binding interval) for the given IDs, plus the interval index."""
    times = np.sort(b["SETTLEMENTDATE"].unique())
    row = pd.Series(range(len(ids)), index=ids)
    sub = b[b["CONSTRAINTID"].isin(row.index)]
    m = np.zeros((len(ids), len(times)), dtype=np.float32)
    m[row[sub["CONSTRAINTID"]].to_numpy(), np.searchsorted(times, sub["SETTLEMENTDATE"].to_numpy())] = 1
    return m, times


def similar_lhs_pairs(b, ids, terms):
    """All pairs with LHS cosine >= DUP_COSINE, with their binding-interval Jaccard.

    Near-duplicates are the subset with jaccard >= DUP_JACCARD. Same-LHS pairs with a low Jaccard are "families":
    the same units protected against different contingencies, which take turns binding.
    """
    ids = list(ids)
    m, _ = interval_matrix(b, ids)
    inter = m @ m.T
    n = np.diag(inter)
    union = n[:, None] + n[None, :] - inter
    jac = np.divide(inter, union, out=np.zeros_like(inter), where=union > 0)

    t = terms[terms["GENCONID"].isin(ids)].copy()
    t["key"] = t["TERM_TYPE"] + ":" + t["TERM_ID"].astype(str)
    vec = t.pivot_table(index="GENCONID", columns="key", values="FACTOR", aggfunc="sum").reindex(ids).fillna(0).to_numpy()
    norm = np.linalg.norm(vec, axis=1)
    cos = np.divide(vec @ vec.T, norm[:, None] * norm[None, :], out=np.zeros((len(ids), len(ids))),
                    where=(norm[:, None] * norm[None, :]) > 0)

    i, j = np.where(np.triu(cos >= DUP_COSINE, k=1))   # same-LHS pairs; near-duplicates also need the Jaccard
    return pd.DataFrame({"a": [ids[k] for k in i], "b": [ids[k] for k in j],
                         "jaccard": jac[i, j].round(3), "cosine": cos[i, j].round(3)})


def dup_groups(ids, pairs):
    """Union-find: GENCONID -> group label (the alphabetically first member)."""
    parent = {g: g for g in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in zip(pairs["a"], pairs["b"]):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    return pd.Series({g: find(g) for g in ids})


# =============================================================================
# EVALUATION
# =============================================================================
def backtest(f1, f2, b2, pairs1, rank_lists_y1, rank_lists_y2, ns):
    """One row per ranker x N: rank on Y1, score on Y2."""
    y1_ids = set(f1.index)
    y2_eligible = f2.index[f2["hours"] > 0]
    total = {t: f2.loc[y2_eligible, t].sum() for t in ["hours", "mv_capped", "congestion_value"]}
    reachable = f2.loc[[g for g in f2.index if g in y1_ids]]
    unreachable = 1 - reachable["hours"].sum() / total["hours"]
    oracle = {t: reachable[t].sort_values(ascending=False).cumsum().to_numpy() for t in total}

    # interval coverage: which Y2 intervals have any eligible constraint binding
    times = np.sort(b2["SETTLEMENTDATE"].unique())
    b2i = b2.assign(ti=np.searchsorted(times, b2["SETTLEMENTDATE"].to_numpy()))
    times_by_id = b2i.groupby("CONSTRAINTID")["ti"].apply(np.asarray).to_dict()
    pair_set = set(zip(pairs1["a"], pairs1["b"])) | set(zip(pairs1["b"], pairs1["a"]))

    rows = []
    for name, order in rank_lists_y1.items():
        for n in ns:
            pick = order[:n]
            sel = f2.reindex(pick).fillna(0)
            covered = np.zeros(len(times), dtype=bool)
            for g in pick:
                if g in times_by_id:
                    covered[times_by_id[g]] = True
            row = {"ranker": name, "N": n}
            for t, short in [("hours", "hours"), ("mv_capped", "mv"), ("congestion_value", "congestion")]:
                cap = sel[t].sum() / total[t]
                best = oracle[t][min(n, len(oracle[t])) - 1] / total[t]
                row[f"{short}_captured"] = round(cap, 4)
                row[f"{short}_pct_of_oracle"] = round(cap / best, 4) if best > 0 else np.nan
                row[f"{short}_oracle"] = round(best, 4)
            row["interval_coverage"] = round(covered.mean(), 4)
            row["dead_picks"] = int((sel["hours"] == 0).sum())
            row["unreachable_share"] = round(unreachable, 4)
            row["n_dup_pairs"] = sum((a, b) in pair_set for i, a in enumerate(pick) for b in pick[i + 1:])
            ms = f1.loc[pick, "mapped_share"]
            row["mean_mapped_share"] = round(ms.mean(), 3)
            row["n_low_mapped"] = int((ms < LOW_MAPPED).sum())
            row["stability"] = round(len(set(pick) & set(rank_lists_y2[name][:n]))
                                     / len(set(pick) | set(rank_lists_y2[name][:n])), 3)
            for reg, cnt in f1.loc[pick, "region"].value_counts().items():
                row[f"n_{reg}"] = int(cnt)
            rows.append(row)
    return pd.DataFrame(rows).fillna({c: 0 for c in [f"n_{r}" for r in list(REGION_BY_PREFIX.values()) + ["other"]]})


def coverage_curve(f1, f2, rank_lists_y1, path):
    """x = N, y = share of Y2 binding hours captured; one line per ranker, oracle dashed."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker

    INK, INK2, GRID, OTHER = "#191919", "#666666", "#e4e4e4", "#c4c4c4"
    # validated default categorical palette, fixed order (dataviz skill)
    # (hours_dedup and hours_modellable currently equal hours, so they are left grey)
    HIGHLIGHT = {"hours": "#257de0", "mv_capped": "#f47230", "recency_6m": "#00b894",
                 "composite": "#f2a600", "days": "#ee7fac", "congestion_value": "#008a17"}
    total = f2.loc[f2["hours"] > 0, "hours"].sum()
    max_n = len(f1)
    ns = np.arange(1, max_n + 1)
    y1_ids = set(f1.index)
    oracle = f2.loc[[g for g in f2.index if g in y1_ids], "hours"].sort_values(ascending=False).cumsum() / total

    fig, ax = plt.subplots(figsize=(10, 6.2), dpi=150)
    for name, order in rank_lists_y1.items():
        if name in HIGHLIGHT:
            continue
        y = f2.reindex(order)["hours"].fillna(0).cumsum().to_numpy() / total
        ax.plot(ns, y, color=OTHER, lw=1, zorder=1)
    for name, colour in HIGHLIGHT.items():
        y = f2.reindex(rank_lists_y1[name])["hours"].fillna(0).cumsum().to_numpy() / total
        ax.plot(ns, y, color=colour, lw=2, label=name, zorder=3)
    ax.plot(ns[:len(oracle)], oracle.to_numpy(), color=INK, lw=1.5, ls=(0, (4, 3)), label="oracle (best possible)", zorder=4)
    for n in TOP_NS:
        ax.axvline(n, color=GRID, lw=1, zorder=0)
    ax.plot([], [], color=OTHER, lw=1, label="other rankers")

    ax.set_xlim(0, min(150, max_n))
    ax.set_ylim(0, 1)
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    ax.set_xlabel("N (constraints picked from Y1 ranking)", color=INK2)
    ax.set_ylabel("Share of Y2 binding hours captured", color=INK2)
    ax.set_title("Backtest: rank on Y1, score on Y2 binding hours", color=INK, loc="left", fontsize=13)
    ax.grid(axis="y", color=GRID, lw=0.8)
    for s in ["top", "right"]:
        ax.spines[s].set_visible(False)
    for s in ["left", "bottom"]:
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2)
    ax.legend(loc="lower right", frameon=False, labelcolor=INK)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


# =============================================================================
# MAIN
# =============================================================================
def archive_old_outputs():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    old = [p for p in OUT_DIR.iterdir() if p.is_file()]
    if old:
        dest = OUT_DIR / "previous" / pd.Timestamp.now().strftime("%Y-%m-%d_%H%M")
        dest.mkdir(parents=True, exist_ok=True)
        for p in old:
            shutil.move(str(p), dest / p.name)


def asset_duid_set(mapping):
    """ASSET_DUIDS plus the proxy_DUID of any workbook row whose PLEXOS object is listed."""
    assets = set(ASSET_DUIDS)
    rows = mapping[mapping["PLEXOS_Object"].isin(ASSET_DUIDS) & mapping["proxy_DUID"].notna()]
    return assets | set(rows["proxy_DUID"].astype(str)) - {"0"}


def asset_table(f2, b2, terms, cp_map, assets, base_top):
    cp = terms[terms["TERM_TYPE"] == "CP"].merge(cp_map[["CONNECTIONPOINTID", "DUID"]].drop_duplicates(),
                                                left_on="TERM_ID", right_on="CONNECTIONPOINTID", how="left")
    hit = cp[cp["DUID"].isin(assets) & cp["GENCONID"].isin(f2.index)]
    rows = []
    for gid, grp in hit.groupby("GENCONID"):
        if f2.at[gid, "hours"] < ASSET_MIN_HOURS:
            continue
        factor = grp.drop_duplicates("TERM_ID")["FACTOR"].abs().sum()
        mv = b2.loc[b2["CONSTRAINTID"] == gid, "MARGINALVALUE"].abs().clip(upper=MV_CAP).sum()
        rows.append({"GENCONID": gid, "asset_duids": " ".join(sorted(set(grp["DUID"]))),
                     "factors": " ".join(f"{d}:{x:g}" for d, x in zip(grp["DUID"], grp["FACTOR"])),
                     "hours": round(f2.at[gid, "hours"], 1),
                     "asset_price_discount": round(mv * factor * INTERVAL_H, 0),
                     "in_base_top_n": gid in base_top})
    cols = ["GENCONID", "asset_duids", "factors", "hours", "asset_price_discount", "in_base_top_n"]
    return pd.DataFrame(rows, columns=cols).sort_values("asset_price_discount", ascending=False)


def main():
    t_start = pd.Timestamp.now()
    y1 = q.lookback_window(12)
    y2 = q.lookback_window()
    print(f"Y1: {y1[0]:%Y-%m-%d} to {y1[1]:%Y-%m-%d}   Y2: {y2[0]:%Y-%m-%d} to {y2[1]:%Y-%m-%d}")

    # 1. Eligible constraints in each year (step1 rules)
    print("\nY1 eligible constraints")
    e1 = s1.eligible_constraints(*y1)
    print("\nY2 eligible constraints")
    e2 = s1.eligible_constraints(*y2)
    union = sorted(set(e1["GENCONID"]) | set(e2["GENCONID"]))
    terms = q.get_lhs_terms(union)
    cp_map = q.get_cp_to_duid()
    mapping = pd.read_excel(HERE / s1.MAPPING_FILE)
    fcas = s1.fcas_ids(terms)
    if fcas:
        print(f"Dropped {len(fcas)} FCAS constraints: {sorted(fcas)}")
    ids1 = sorted(set(e1["GENCONID"]) - fcas)
    ids2 = sorted(set(e2["GENCONID"]) - fcas)
    union = sorted(set(ids1) | set(ids2))
    share = s1.mapped_share(terms, cp_map, set(mapping["DUID"]))
    print(f"Eligible: Y1 {len(ids1)}, Y2 {len(ids2)}, union {len(union)}, both {len(set(ids1) & set(ids2))}")

    # 2. Binding intervals and prices
    print("\nBinding intervals")
    bind = q.get_binding_intervals(union, y1[0], y2[1])
    print("\nRegional prices")
    prices = q.get_region_prices(y1[0], y2[1])

    # 3. Features per year
    feats, binds = {}, {}
    for label, (start, end), ids in [("Y1", y1, ids1), ("Y2", y2, ids2)]:
        in_win = bind[(bind["SETTLEMENTDATE"] > start) & (bind["SETTLEMENTDATE"] <= end)]
        f, b = build_features(in_win, union, start, end, prices)
        f["mapped_share"] = f.index.map(share)
        f["region"] = [constraint_region(g, terms) for g in f.index]
        f["mean_ic_spread"] = ic_spread(b, terms, prices).reindex(f.index).round(1)
        feats[label], binds[label] = f, b
    f1_all, f2_all = feats["Y1"], feats["Y2"]
    f1, f2 = f1_all.loc[ids1].copy(), f2_all.loc[ids2].copy()

    # Sanity check: Y2 hours match step1's binding_hours
    step1_hours = e2.set_index("GENCONID")["binding_hours"].reindex(ids2)
    diff = (f2["hours"].round(1) - step1_hours).abs()
    bad = diff[diff > 0.1]
    print(f"\nCheck: Y2 hours vs step1 binding_hours: {len(ids2) - len(bad)}/{len(ids2)} match within 0.1 h")
    if len(bad):
        print(pd.DataFrame({"step1": step1_hours[bad.index], "step1b": f2.loc[bad.index, "hours"].round(1)}).head(20).to_string())

    # 4. Near-duplicates (per year, among that year's candidates)
    pairs, sims = {}, {}
    for label, f in [("Y1", f1), ("Y2", f2)]:
        sim = similar_lhs_pairs(binds[label], list(f.index), terms)
        p = sim[sim["jaccard"] >= DUP_JACCARD]
        f["dup_group"] = dup_groups(list(f.index), p)
        f["lhs_family"] = dup_groups(list(f.index), sim)
        pairs[label], sims[label] = p, sim
        print(f"{label}: {len(p)} near-duplicate pairs, {f['dup_group'].duplicated(keep=False).sum()} constraints in groups; "
              f"{f['lhs_family'].duplicated(keep=False).sum()} constraints in {f.loc[f['lhs_family'].duplicated(keep=False), 'lhs_family'].nunique()} same-LHS families")

    # 5. Rankings
    ranks1 = {name: ranked(f1, name) for name in RANKERS}
    ranks2 = {name: ranked(f2, name) for name in RANKERS}

    # Check: hours ranker on Y2 reproduces step1's order (up to ties)
    step1_order_hours = e2[e2["GENCONID"].isin(ids2)]["binding_hours"].tolist()
    ok = np.allclose(f2.loc[ranks2["hours"], "hours"].round(1).to_numpy(), step1_order_hours, atol=0.1)
    print(f"Check: hours ranker on Y2 reproduces step1's order (up to ties): {'OK' if ok else 'MISMATCH'}")

    # 6. Backtest
    ns = sorted(set(TOP_NS) | {len(ids1)})
    scores = backtest(f1, f2_all, binds["Y2"][binds["Y2"]["CONSTRAINTID"].isin(ids2)], pairs["Y1"], ranks1, ranks2, ns)
    allrow = scores[(scores["ranker"] == "hours") & (scores["N"] == len(ids1))].iloc[0]
    print(f"Check: at N = all ({len(ids1)}), hours_captured {allrow['hours_captured']:.4f} "
          f"vs 1 - unreachable {1 - allrow['unreachable_share']:.4f}")
    worse = scores[(scores["hours_captured"] > scores["hours_oracle"] + 1e-9)
                   | (scores["mv_captured"] > scores["mv_oracle"] + 1e-9)
                   | (scores["congestion_captured"] > scores["congestion_oracle"] + 1e-9)]
    print(f"Check: oracle >= every ranker: {'OK' if worse.empty else f'{len(worse)} rows beat the oracle'}")

    # 7. Today's selection (rank on Y2)
    shortlist = pd.read_csv(HERE / s1.OUTPUT_FILE, dtype=str).fillna("")
    ticked = set(shortlist.loc[shortlist["include"] == "y", "GENCONID"])
    sel = f2.copy()
    for name, order in ranks2.items():
        sel[f"rank_{name}"] = sel.index.map({g: i + 1 for i, g in enumerate(order)})
    sel["ticked_now"] = sel.index.isin(ticked)
    sel = sel.sort_values("rank_hours")
    changes = []
    for name, order in ranks2.items():
        top = set(order[:CHANGES_N])
        for change, gids in [("enter", top - ticked), ("leave", ticked - top)]:
            for g in gids:
                changes.append({"ranker": name, "change": change, "GENCONID": g,
                                "rank": sel.at[g, f"rank_{name}"] if g in sel.index else np.nan,
                                "hours": round(f2_all.at[g, "hours"], 1) if g in f2_all.index else np.nan,
                                "mv_capped": round(f2_all.at[g, "mv_capped"], 0) if g in f2_all.index else np.nan,
                                "mapped_share": share.get(g, np.nan)})
    changes = pd.DataFrame(changes).sort_values(["ranker", "change", "rank"])

    groups = []
    for label, f in [("Y1", f1), ("Y2", f2)]:
        multi = f[f["dup_group"].duplicated(keep=False)]
        for grp, members in multi.groupby("dup_group"):
            for g, r in members.sort_values("hours", ascending=False).iterrows():
                groups.append({"year": label, "group": grp, "GENCONID": g, "hours": round(r["hours"], 1),
                               "group_size": len(members)})
    groups = pd.DataFrame(groups, columns=["year", "group", "GENCONID", "hours", "group_size"])
    pair_out = pd.concat([p.assign(year=label) for label, p in pairs.items()], ignore_index=True)
    fam = f2[f2["lhs_family"].duplicated(keep=False)].copy()
    fam["family_size"] = fam.groupby("lhs_family")["hours"].transform("size")
    fam["family_hours"] = fam.groupby("lhs_family")["hours"].transform("sum")
    fam["rank_hours"] = fam.index.map({g: i + 1 for i, g in enumerate(ranks2["hours"])})
    fam["ticked_now"] = fam.index.isin(ticked)
    fam = fam.reset_index()[["lhs_family", "family_size", "family_hours", "GENCONID", "hours", "rank_hours", "ticked_now"]]
    fam = fam.sort_values(["family_hours", "hours"], ascending=False).round(1)
    sim_out = sims["Y2"].sort_values("jaccard", ascending=False)

    # 8. Write
    archive_old_outputs()
    float_cols = sel.select_dtypes("float").columns
    sel[float_cols] = sel[float_cols].round(2)
    scores.to_csv(OUT_DIR / "backtest_scores.csv", index=False)
    sel.reset_index().to_csv(OUT_DIR / "selections_today.csv", index=False)
    changes.to_csv(OUT_DIR / "changes_vs_current.csv", index=False)
    groups.to_csv(OUT_DIR / "near_duplicate_groups.csv", index=False)
    pair_out.to_csv(OUT_DIR / "near_duplicate_pairs.csv", index=False)
    fam.to_csv(OUT_DIR / "lhs_families.csv", index=False)
    sim_out.to_csv(OUT_DIR / "lhs_similar_pairs.csv", index=False)
    coverage_curve(f1, f2_all, ranks1, OUT_DIR / "coverage_curve.png")

    if ASSET_DUIDS:
        assets = asset_duid_set(mapping)
        at = asset_table(f2, binds["Y2"], terms, cp_map, assets, set(ranks2["hours"][:CHANGES_N]))
        at.to_csv(OUT_DIR / "asset_constraints.csv", index=False)
        print(f"\nAsset rule: {len(assets)} asset DUIDs, {len(at)} constraints "
              f"({(~at['in_base_top_n']).sum()} added on top of the hours top {CHANGES_N})")
        print(at.head(10).to_string(index=False))
    else:
        print("\nASSET_DUIDS is empty: asset rule skipped")

    info = [f"Run: {t_start:%Y-%m-%d %H:%M} ({(pd.Timestamp.now() - t_start).total_seconds() / 60:.1f} min)",
            f"Y1: {y1[0]:%Y-%m-%d} to {y1[1]:%Y-%m-%d}, eligible {len(ids1)}",
            f"Y2: {y2[0]:%Y-%m-%d} to {y2[1]:%Y-%m-%d}, eligible {len(ids2)}",
            f"FCAS dropped: {len(fcas)}", f"Binding rows downloaded (union, both years): {len(bind)}",
            f"Settings: TOP_NS={TOP_NS} MV_CAP={MV_CAP} MV_CAP_HI={MV_CAP_HI} HALF_LIFE_MONTHS={HALF_LIFE_MONTHS} "
            f"DUP_JACCARD={DUP_JACCARD} DUP_COSINE={DUP_COSINE} ASSET_DUIDS={ASSET_DUIDS} ASSET_MIN_HOURS={ASSET_MIN_HOURS}",
            f"Near-duplicate pairs: Y1 {len(pairs['Y1'])}, Y2 {len(pairs['Y2'])}",
            f"Unreachable share (Y2 hours from constraints not eligible in Y1): {allrow['unreachable_share']:.3f}",
            "Note: hours_captured favours the hours ranker and mv_captured favours mv_capped; read them together."]
    (OUT_DIR / "run_info.txt").write_text("\n".join(info) + "\n")

    show = ["ranker", "hours_captured", "hours_pct_of_oracle", "mv_captured", "congestion_captured",
            "interval_coverage", "dead_picks", "n_dup_pairs", "mean_mapped_share", "stability"]
    print(f"\nBacktest at N={CHANGES_N} (rank on Y1, score on Y2), sorted by hours_captured:")
    print(scores[scores["N"] == CHANGES_N][show].sort_values("hours_captured", ascending=False).to_string(index=False))
    print(f"\nOutputs in {OUT_DIR}")


if __name__ == "__main__":
    main()
