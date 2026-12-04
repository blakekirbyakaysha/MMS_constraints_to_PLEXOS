# Planned-outage constraints: how to set the RHS

Status (2026-12-03): **the RHS method is chosen** (by Blake, after the tests below and an independent code review) and built in `step5a_outage_sets.py` / `lib/outage_rhs.py`. Later the same day Blake adopted a refinement of method 2 that uses line ratings (see "Line ratings" below). Background on the outage constraints themselves (what they are, the 2-month horizon, which statuses count) is in [outage_constraints.md](outage_constraints.md).

## The rule

For each constraint in an outage set due within the 2-month horizon, take the first method that applies:

| # | Method | When | Forward book (Dec 2026 - Jan 2027) |
|---|---|---|---|
| 1 | **Constant RHS**, used exactly | The latest RHS formula has no data terms (see "RHS type" below) | 150 |
| 2 | **Own history**: hour-of-day profile, P40 | At least 1 past episode in dispatch | 638 |
| 3 | **Family donors**: median of similar constraints' profiles | No own history, but a constraint with a near-identical LHS has history | 19 |
| 4 | **CONSTRAINTVALUE** (the static RHS in `GENCONDATA`) | None of the above, and the value is not a placeholder (0, or \|value\| ≥ 5,000) | 5 |
| 5 | **No limit**, flagged for review | Nothing else | 1 |

813 constraints in total, after step1's exclusions. Details of each method:

- **Own history (method 2).**
  - Use every past episode pooled together, from the last 24 months.
  - Build one value per half-hour of the day (48 values, the same in every month). Each value is the P40 of that half-hour's RHS values plus those of the half-hour either side ("hod_hh3").
  - Switched-off values (\|RHS\| ≥ 5,000 MW) stay in the pool.
  - Don't key the profile by outage set, formula version or season.
  - **With a line rating** (`rhs_method` = "2 own_history + rating"; 186 of the 580 method-2 constraints in the step5a run of 2026-12-03): if the latest RHS formula has exactly one rating term, take the P40 of RHS − factor × rating instead, and add back factor × the rating's mean for that month and half-hour over the last 2 years. The profile then differs by month. Not used for "=" constraints. Details and evidence in "Line ratings" below.
- **"=" constraints** (none in the Dec 2026 forward book): an equality has no tight side, so the RHS is the median (P50). Decided by Blake on 2026-12-03, but not tested: the tests left equality constraints out of scoring. Because no RHS value switches an equality off, step5b builds it as an LE + GE pair with the same LHS (no limit in both outside its windows, and in any half-hour where the profile is switched off). Equalities are not ticked by default; tick them case by case.
- **">=" constraints** (31 in the forward book, mostly battery charging limits): the tight side is a *high* RHS. So use P60 instead of P40, and "no limit" is −100,000 instead of +100,000.
- **Family donors (method 3).**
  - Donors are constraints with the same sense and an LHS factor vector with cosine similarity ≥ 0.8 (step1b's `DUP_COSINE`).
  - Each donor's RHS is multiplied by the LHS scale factor (the multiple of the donor's LHS that best matches this one). The factor is applied to real values only; switched-off values stay as they are.
  - A donor must have had a real RHS (between 1 and 5,000 MW, either sign) at some point.
  - If this constraint's LHS has a single term, donors must also be in the same region (first letter of the constraint ID).
  - Take the median across the best 20 donors, half-hour by half-hour. With an even count, take the tighter of the two middle values, so the result is always one donor's real value.

## The question

An outage constraint is in dispatch only while an outage set containing it is switched on. Its history is therefore a few short windows, and the constraints that bound did so in a median of about one month a year. The system-normal build sets its RHS profile as a percentile of the past RHS, pooled by month and half-hour (`roll3_hh1`, P40). That pooling mostly comes up empty for outage constraints. Three things had to be decided:

1. For constraints with history: how to pool it, and which statistic to use.
2. Whether the RHS depends on which outage switched the constraint on, or on formula version or season.
3. What to do for constraints with too little or no history. Decision 4 in the plan says no constraint is left out for lack of history.

## Terms

| Term | Meaning |
|---|---|
| Episode | A run of days with the constraint in dispatch. Gaps of up to 3 whole days don't split it, so an outage paused over a weekend is one episode. Otherwise hold-one-out would train on the other half of the same outage. |
| Switched off ("swamped") | \|RHS\| ≥ 5,000 MW (step2's `SWAMP_MW`). The constraint is in dispatch but can't bind; AEMO uses values such as 9,999.999 or 10,000. Checked: such intervals bound in 38 of 1.7 million. |
| RHS type | From the latest `GENERICCONSTRAINTRHS` rows with `SCOPE = 'DS'`. No rows means a fixed RHS (`CONSTRAINTVALUE`). Otherwise the `SPD_TYPE` of each term says what it is (below). |
| RHS class (test only) | "Constant" if the RHS type is fixed or constants-only *and* the RHS never varied in dispatch over the 24 months; otherwise "dynamic". The tests score dynamic constraints only, because constant ones are used exactly and score zero error, which flatters every result. |
| Test set | Constraints in a NOS outage set over the 24 months to 2026-12-01 that were in dispatch at some point, were never switched on by a standing (system-normal) set, and pass step1's exclusions: 6,115. Of these, 813 bound in 2 or more episodes (595 dynamic, 218 constant); these are the ones tested. |
| Forward book | Constraints in sets of NOS outages due between 2026-12-01 and 2027-02-01, latest record of each resubmission chain, statuses as in the Phase 0 decision: 813 after exclusions. |

**SPD types** (AEMO [Constraint Implementation Guidelines](https://www.aemo.com.au/-/media/files/stakeholder_consultation/consultations/nem-consultations/2023/constraints-implementation-guidelines/final-constraint-implementation-guidelines-v3.pdf), v3 May 2026, section 2.4.1, Table 2):

| Code | Meaning | Code | Meaning |
|---|---|---|---|
| C | Constant | M / N | MNSP max available bid, from / to end (Basslink) |
| A | SCADA analog value | W | Switch-run status (NEMDE runs with the status and with 0) |
| S | SCADA status (1 or 0, e.g. capacitor bank in or out) | G | Group: brackets around terms |
| R | Region demand | X | Function: a shared calculation |
| I | Interconnector flow | B | Branch (if / then / else) |
| T | Trader: a unit's output (DUID.connection point) | U | Stack operation (ADD, MAX, ...) |
| E | Entered value: time-varying input such as equipment ratings and wind or sub-regional forecasts | | |

G, U and B are structure, not data. So for the build, a formula made only of C, G, U and B terms is constant (method 1). The tests used "only C terms"; that changes one constraint (V_V_HYMO_1), which is not in the forward book. X can hide data, so treat it as dynamic.

## How the tests work

Script: `analysis/outage_rhs_test.py`, run by stage (see "Re-running" below). Outputs are in `outputs\analysis\outage_rhs_test\`.

**Hold one episode out.**
- For each tested constraint, hold out one episode at a time.
- Build a profile from the constraint's **earlier** episodes only ("prior" training), because a forward build never has later data. The first episode is therefore never held out.
- Score the profile on the held-out episode, over the half-hours the constraint was in dispatch.
- Each constraint has up to 20 held-out episodes, spread evenly. A weight scales its held-out hours back up to all its eligible hours, so constraints with many episodes aren't under-counted.
- All results are shares of hours, totalled across constraints (so constraints with more switched-on hours count for more).

**Scores** (step2's `score_profile`, on half-hours):

| Score | Meaning | Direction |
|---|---|---|
| Flow cut | Share of switched-on hours where the real flow was more than 1 MW past the profile's limit: the model would cut a flow that really happened | Over-constraining |
| Loose binding | Share of really-binding hours where the profile's limit was more than 1 MW looser than the real RHS | Under-constraining |
| Bound but off | Share of really-binding hours where the profile said "switched off" | Under-constraining |
| Binding ratio | Hours where the flow sat at the profile's limit ÷ hours the constraint really bound | See below |

A higher percentile lowers flow cut and raises loose binding; the choice is a trade-off between the two.

**Equal hours.** Every option in a comparison is scored on exactly the same held-out half-hours. Half-hours with no training data in a fine pool are filled from the next coarser pool, as a build would have to. After each run the code checks that `test_hours` is identical across options for each held-out episode (0 mismatches in every run below). An early version silently scored finer pools on fewer hours.

**The binding ratio target is not 1.** "Implied binding" compares the half-hour *average* flow with the limit. "Really bound" counts a half-hour if *any* of its six 5-minute intervals bound, and the RHS and flow move within the half-hour. So a perfect profile, the actual RHS itself, scores well under 1 (`benchmark` stage):

| | Ratio per half-hour (pooled / median constraint) | Ratio per 5-minute interval |
|---|---|---|
| Outage, dynamic (590) | 0.62 / 0.44 | 1.06 |
| Outage, constant (218) | 2.18 / 0.88 | 2.65 |
| System normal (46 ticked "<=" constraints, step2b) | 0.53 / 0.49 | 1.04 |

The 5-minute column shows the gap is the half-hour averaging. Read every binding ratio below against about 0.6, not 1. Above that the profile binds more often than reality; below it, less.

The constant-class figure is high because most of those half-hours have an RHS of 0 and a flow of 0 (a unit held off), which counts as "at the limit".

The same applies to the system-normal build. There, P40 binds 0.88× as often as a perfect RHS would, P50 0.60× and P25 1.46×, so the P40 choice stands.

## Results

All figures are for dynamic constraints with "prior" training, shown as flow cut / loose binding / binding ratio, unless stated otherwise.

### Pooling: hour of day, each half-hour with its neighbours

At P40 (590 constraints, 4,209 held-out episodes):

| Pool | Flow cut | Loose binding | Bound but off |
|---|---|---|---|
| One value for the whole day | 3.3% | 62% | 22% |
| 4-hour blocks | 2.6% | 53% | 16% |
| Half-hour ± 1 (hod_hh3) | 2.5% | 51% | 13% |
| Each half-hour on its own | 2.5% | 51% | 14% |

Month and season pools are not usable: most months have no data for a given constraint. hod_hh3 and hod_hh score the same; hod_hh3 was kept.

### Statistic: P40

hod_hh3:

| | P10 | P25 | P40 | P50 | P60 | P75 |
|---|---|---|---|---|---|---|
| Flow cut | 5.2% | 3.5% | 2.5% | 2.1% | 1.7% | 1.2% |
| Loose binding | 31% | 42% | 51% | 56% | 61% | 76% |
| Binding ratio | 1.19 | 0.85 | 0.67 | 0.58 | 0.50 | 0.31 |
| Binding ratio, median constraint | 0.84 | 0.47 | 0.28 | 0.21 | 0.13 | 0.05 |

- **No sharp knee.** Flow-cut hours saved per loose-binding hour added fall steadily: 2.6 (P10-P25), 2.0 (P25-P40), 1.7 (P40-P50), 1.5 (P50-P60), then 0.55 (P60-P75).
- **P40 binds about as often as a perfect RHS** (0.67 against 0.62), and matches the system-normal build.
- **Counted per constraint, the typical constraint would prefer a lower P** (median ratio 0.28 at P40 against 0.44 for a perfect RHS). The hours-weighted figures were used, as for system normal.
- **Loose binding is high at every P.** The RHS level differs from one episode to the next, because the RHS is the limit minus everything not on the LHS: it moves with ratings, flows, unit targets and switching terms, and for some constraints the formula itself changed.
- **Training on every other episode, including later ones, is about the same:** 2.6% / 51% / 0.66.

### Outage set, formula version and season don't help

- **Same outage set.** Each episode gets a signature: the outage sets that contained the constraint and were switched on during it. Profiles built only from episodes with the same signature are no better than profiles from all episodes: 3.7% / 53% at P40, against 3.5% / 52% (525 constraints). Episodes sharing no set at all are worse (57% loose against 43%), so pooling all episodes already carries the set effect. The signature explains a median 5% of the spread in episode RHS (adjusted R²).
- **Formula version.** Training on episodes under the same formula version only: 4.0% / 59%, against 3.9% / 59% (157 constraints where it differs).
- **Season.** Same-season training: 2.1% / 49%, against 2.0% / 49% (448 constraints).

### Switched-off values: keep them in the pool

204 of the 590 tested constraints switch between "off" and a real limit. The alternative to pooling everything is an on/off split: set the half-hour "on" if at least a share θ of its values are real, and if on, take the percentile of the real values only.

| P40 | Flow cut | Loose | Bound but off |
|---|---|---|---|
| All values pooled (chosen) | 2.5% | 51% | 13% |
| Split, θ = 0.25 | 2.8% | 48% | 11% |
| Split, θ = 0 (on if any real value) | 7.4% | 43% | 4% |

θ = 0.25 sits on roughly the same trade-off curve. On switching constraints with 3 or more episodes it was slightly better, but with only 2 episodes it fails (5.7% flow cut), because it switches the limit on too readily. Not adopted.

### History length: 1 episode is enough to beat every fallback

Learning curve, on held-out episodes with at least 2 earlier episodes (3,619):

| Trained on | Flow cut | Loose | Bound but off |
|---|---|---|---|
| Last 1 episode | 2.8% | 60% | 24% |
| Last 2 episodes | 2.9% | 50% | 13% |
| All earlier episodes | 2.1% | 51% | 15% |

One episode is noticeably weaker, mostly because it says "off" too often. Two are about as good as all. But even one episode beats every fallback (next section), so the minimum is 1.

### Fallbacks: donors beat CONSTRAINTVALUE, which beats nothing

- **How they were tested.** The fallbacks were tested on the same constraints and held-out episodes, pretending the constraint's own history was missing. Donor data was used only from before the held-out episode starts. Donors were ranked by cosine similarity, then by how much real RHS history each had before the episode.
- **Groups.** Each comparison uses only the held-out episodes where every method in it exists.
  - A: a donor exists.
  - B: a donor and a usable CONSTRAINTVALUE exist.
  - C: a usable CONSTRAINTVALUE exists, but no donor with data before the episode.

| | A (521 constraints) | B (373) | C (55) |
|---|---|---|---|
| Own history, all earlier episodes | 2.7% / 50% | 4.4% / 54% | 1.7% / 56% |
| Own history, last episode only | 3.5% / 58% | 5.6% / 52% | 2.2% / 53% |
| Best donor | 5.0% / 62% | 8.3% / 66% | |
| **Median of donors** | 5.7% / 57% | 6.8% / 64% | |
| Median of donors, looser middle value | 4.2% / 66% | 5.3% / 70% | |
| One profile from all donors' data | 4.0% / 64% | | |
| CONSTRAINTVALUE | | 10.0% / 64% | 6.0% / 78% |
| No limit | 0% / 100% | 0% / 100% | 0% / 100% |

Reading:
- **Own history from even one episode beats every fallback on both scores.**
- **Donor methods lie on one trade-off curve;** none beats another on both scores. The median was chosen because it has less flow cut than the best donor where CONSTRAINTVALUE also exists (B: 6.8% against 8.3%), and it rarely says "off" when the constraint really bound (3% against 12% in A).
- **Donors are better on constraints with a multi-term LHS.** For single-term targets, every constraint on the same element looks identical. Best donor flow cut: 4.4% on single-term targets against 1.7% from own history; 5.7% against 4.0% on multi-term ones.
- **CONSTRAINTVALUE is poor but better than nothing.** 25% of the usable values lie outside the constraint's observed RHS range.

## Line ratings

Added 2026-12-03 after a colleague suggested using AEMO's line ratings. Script: `analysis/outage_rating_test.py`; outputs in `outputs\analysis\outage_rating_test\`. Build: `rating_profile` in `lib/outage_rhs.py`, called by step5a.

### What it does

A rating is not the RHS. A thermal constraint's RHS formula is roughly

  RHS = Scale × (rating − flows on the monitored and nearby lines − operating margin) + output of the generators on the LHS

so the RHS is the rating minus everything that isn't on the LHS. Those flows are often most of the line's loading, so the bare rating would be far too loose. What the rating does give is the part of the RHS that changes with season, time of day and temperature, which an outage constraint's few past episodes can't show. So, for each constraint whose latest formula has exactly one rating term:

1. **Rating in each past interval.** `mms.network_realtimerating` holds the rating dispatch actually used every 5 minutes, keyed by the formula term's SPD_ID (e.g. `NRATSE_LDNC81`, the emergency rating of line 81).
2. **Factor.** The rating's FACTOR in the formula times the FACTOR of each plain U ("Scale") term after it. The formula is evaluated as a stack, and a U term with no OPERATION multiplies everything above it (in the example above, Scale = 3.868).
3. **Residual.** RHS − factor × rating, for half-hours with a real limit. Switched-off half-hours stay in the pool unchanged, as in plain method 2.
4. **Profile.** P40 of the residual per half-hour, pooled as in plain method 2 (hod_hh3; P60 for ">=").
5. **Add the rating back.** Add factor × the rating's mean for that month and half-hour over the last 2 years. If the rating has no data in a month, use its mean for that half-hour across all months. A switched-off profile value is used unchanged. Wherever there is no rating mean at all, use the plain method-2 value.

The result is 48 half-hour values per month instead of one set for the whole year. In the shortlist, `rhs_method` says "2 own_history + rating" and `rhs_rating` names the rating and factor (e.g. `NRATSE_WLON947 x 3.868`).

**Not used for:** formulas with several rating terms (parallel lines, or the lowest of several ratings); "=" constraints (not tested); and constraints with no past half-hour that has both a rating and a real RHS. These keep plain method 2. Step5a writes a note when a single-rating constraint falls back.

Don't use AEMO's static rating tables (`network_staticrating`) instead. Their seasonal values didn't match what dispatch used: line 81's emergency rating is 1,588-1,845 MW in the static table, but dispatch used 1,480-1,538 MW on 1 Nov 2026.

### Evidence 1: the rating drives the RHS as the formula says

Checked on 203 constraints with a single rating term whose rating changed while they were in dispatch (`check` stage).

| Measure | Result |
|---|---|
| Change in RHS ÷ change in factor × rating, between consecutive 5-minute intervals where the rating steps | median **1.00**; within 0.9-1.1 for 69% of constraints, 82% of those with 100+ steps |
| Timing | Same interval. One interval earlier or later shows no relationship |
| Spread of episode-mean RHS after taking factor × rating out | lower for 76% of constraints, by a median of 17% |
| Swing in factor × rating (forward book, median) | 51 MW between calendar months, 30 MW across the hours of the day |

Without the Scale factor the median slope was 1.67; that is how the factor rule was found. The constraints outside 0.9-1.1 mostly have rating steps of 2-5 MW, about the size of ordinary 5-minute RHS movement.

### Evidence 2: hold-one-episode-out

The same test as "How the tests work" above (`holdout` stage): the same held-out episodes, prior training only, hod_hh3, scored on identical half-hours. The new scorer reproduces `raw_scores` to within 1e-11. 128 test-set constraints with a single rating term; 649 held-out episodes. The rating added back is the mean over the 2 years before the held-out episode, as a build would have it. It existed for 96% of held-out hours; the rest used the plain value.

| P40 | Flow cut | Loose binding | Binding ratio |
|---|---|---|---|
| Plain method 2 | 4.5% | 52.5% | 0.70 |
| **With the rating, 2-year mean (adopted)** | 3.9% | 54.5% | 0.60 |
| With the actual rating (the most the rating could add) | 3.8% | 53.1% | 0.60 |

With the rating, each percentile is slightly looser, so compare at equal flow cut. Loose binding, interpolating plain method 2 to the rating method's flow cut:

| Group | Points less loose binding than plain method 2 |
|---|---|
| All (P25 / P40 / P50) | 3.5 / 2.9 / 2.7 |
| Held-out season not in the training episodes | 3.5 (P40) |
| Held-out season in the training episodes | 2.0 (P40) |
| Dynamic ratings (31 constraints) / static (97) | 4.7 / 2.5 (P40) |
| Actual rating instead of the 2-year mean | 4.8 (P40) |

- **Per constraint**, P40 with the rating beats plain P40 on both flow cut and loose binding for 59% of constraints, and loses on both for 5%.
- **The flow-cut gain is concentrated:** 10 constraints give 72% of it.
- **P40 stays.** With the rating it binds 0.60 times as often as the constraint really bound, about what a perfect RHS scores (0.62).
- **Why this helps when same-season training didn't** ("Outage set, formula version and season don't help" above): picking same-season episodes throws data away, whereas the rating corrects every episode for the season and keeps them all.
- These 128 constraints score worse than the 590 in the main test (4.5% flow cut at plain P40, against 2.5%): thermal constraints with a rating term are among the harder ones.

### Review flags

Added 2026-12-04, after Blake saw built RHS profiles well under the most recent episode (the Q_2+1_R2 / R4 families, N>V_MSSGG_TX, N^^V_CNCW_1, N::Q_LDTM_LDTW). **Adopted 2026-12-04 (Blake): the method 2 guard** (below). Everything else about the rule is unchanged.

step5a writes three columns to `outage_constraint_shortlist.csv`:

| Column | Meaning |
|---|---|
| `vs_last_pct` | How much tighter the built RHS (first horizon month) is than the most recent episode's RHS, as a mean over the half-hours where both are real, each half-hour capped at +-100%. Positive = tighter. `lib/outage_rhs.py` `tightness()`. |
| `hist_spread` | (P90 - P10) / \|median\| of the real RHS values over the 24-month history. Large = the limit steps between levels (state-dependent: it depends on which units are on). |
| `rhs_review` | `tight` if `vs_last_pct` > 10 (`REVIEW_TIGHT`); `stepping` if `hist_spread` >= 1.0 (`REVIEW_STEPPING`); `tight+stepping` for both. Blank otherwise and always for method 1. |

`python step5c_plot_rhs_review.py --flagged` charts only the flagged, ticked constraints (built RHS against the history band and the last episode).

**Backtest** (`analysis/outage_rhs_guard_test.py`, 2026-12-04; 295 constraints with method "2 own_history", 1,803 held-out episodes, each rule built from earlier episodes only and scored against the next episode's real RHS; "too tight" = the profile is more than 10% tighter than the actual RHS):

| Rule | All: too tight / too loose | Flagged `tight`: too tight / too loose |
|---|---|---|
| p40_all (the build rule) | 20.1% / 15.1% | 58.7% / 5.7% |
| last1 (most recent episode) | 18.8% / 14.3% | 23.6% / 18.2% |
| looser_of (looser of p40_all and last1) | 13.4% / 19.5% | 22.1% / 18.5% |
| p75_all | 8.6% / 29.6% | 24.7% / 17.0% |
| guard_looser (looser_of only when flagged) | 16.0% / 16.6% | 22.1% / 18.5% |

- Where P40 is more than 10% tighter than the last earlier episode, it is more than 10% too tight on 59% of half-hours; elsewhere it is balanced (15% / 16%).
- Falling back to the looser of P40 and the last episode when flagged cuts the flagged group's too-tight share to 22% and costs 13 points of too-loose there. Not adopted yet: it is a decision for Blake.
- Stepping constraints (spread >= 0.5, 78 constraints) stay poor under every rule (best: 27% too tight, 31% too loose). A profile from past episodes cannot predict which unit-status state an outage will produce.

**The guard (adopted).** For a constraint on method 2 (plain or "2 own_history + rating"; not "="), if the own-history P40 is more than 10% tighter than the most recent episode (`vs_last_pct` > 10), step5a builds the looser, half-hour by half-hour, of that P40 profile and the last episode's profile (P40 of the last episode alone, with empty half-hours filled from coarser pools as in method 2). The shortlist then has `rhs_guarded = y` and an `rhs_note`; `vs_last_pct` and `rhs_review` stay as they were BEFORE the guard so you can see what triggered it. Set `GUARD = False` in step5a to switch it off. `rhs_guarded = looser` marks it. In the 2026-12-04 run (with the stepping rule below) it raised 38 constraints (30 ticked). From 2026-12-04 the guard also covers line-rating constraints (rating profiles are 12 x 48, so the last episode's profile is broadcast across the months). **This is untested**: the backtest only covers plain method 2. It was added because two rating constraints (V>>X5_WBBA_KGBE, V>>DBT_DDTX3_DDTX) were flagged `tight` (rating step change and formula-factor change that the calendar-month rating average does not handle). The count above predates this change.

Tested and rejected: loosening only at half-hours where the last episode has a real value (`guard_masked`). It scored worse on the flagged group (28.9% too tight, 13.8% too loose, against 22.1% / 18.5% for the adopted rule), so the fill outside the last episode's hours carries information.

**Stepping rule (adopted 2026-12-04, Blake).** A plain method-2 constraint whose history spread (`hist_spread`) is at least 1.0 (`REVIEW_STEPPING`) gets the P75 of its history (P25 for ">=") instead of P40, and does not get the guard. The Q_2+1_* family is exempt (`STEPPING_EXEMPT`): its guard result already equals its P90. Marked `rhs_guarded = p75`. Backtest on the 22 stepping constraints outside Q_2+1 (194 holdouts across all stepping): P40 49% too tight / 34% too loose; guard 39% / 41%; P75 21% / 57%; P90 11% / 70%. P75 trades fewer false constraints for a looser limit: on some constraints it is switched off in every half-hour (|RHS| >= 5,000 MW), so `can_bind` goes blank and they are no longer ticked by default (2026-12-04: S_PPT+SNPT+BLVR_220, V::N_HWSM_V1). Tick them by hand to build them anyway.

**What the guard does not fix.** For the state-dependent families (Q_2+1_R2 / R3 / R4, whose limit is set by the status of other units) the guard puts the RHS at the last episode's level, which for the Q_2+1_R4 members is the loosest state (100% of capacity). That removes false constraint but may understate real far-north Queensland limits during an outage that puts the units in a more restricted state. The backtest cannot say which state an outage will produce; these need a decision per outage window (see the override-file idea in the plan).

## Caveats

- **The rating added back is a 2-year average.** Dispatch uses the rating of the day, which moves with weather for dynamic ratings. The actual rating would add about 2 more points.
- **Some ratings are published only intermittently.** AEMO seems to publish some only while a constraint using them is in dispatch: 72% of the ratings tested had values for at least 95% of the 24 months. The mean is over the times a rating was published.
- **Formulas with other stack operations** (MIN, STEP, if/then/else, shared functions) were included in the test with the same factor rule. For these the factor may be approximate.
- **RHS values above 5,000 MW.** A large Scale factor can push a real limit above the 5,000 MW switched-off threshold. 14 forward-book constraints (NSW line 81 / 82 outages, factor about 3.96) have an RHS that is always above 5,000, so they are treated as switched off and fall back to plain method 2. None of them bound in the last 24 months, and they aren't ticked.
- **">=" constraints:** none of the 128 tested constraints and none of the 186 in the 2026-12-03 forward book is a ">=" constraint, so this is untested for ">=". If one appears, the build mirrors to P60 as plain method 2 does.

### Re-running the analysis

`python -u analysis/outage_rating_test.py ratings check holdout` from the repo root. `ratings` downloads 48 months of ratings (about 10 minutes, about 700 MB in `cache\outage_rating\`). `check` and `holdout` take a few minutes each. The holdout reads the RHS test's `population.csv` and its 5-minute cache in `cache\outage_rhs\rhs\`.

## Caveats

- **The fallbacks were tested on constraints that do have history,** pretending it was missing. The 25 forward-book constraints that really lack it may behave differently.
- **Donors are flattered somewhat.** In about 12% of held-out episodes the best donor is effectively the same constraint under another ID: it was in dispatch on the same days.
- **Donor selection uses some whole-history information:** CONSTRAINTVALUE and LHS factors come from the latest version, which can postdate a held-out episode. This affects selection only, not the RHS values scored.
- **Implied binding is biased low when a profile is looser than reality.** The real flow was held down by the real RHS, so it can't reach a looser limit; in PLEXOS it would. Read loose binding as the more reliable under-constraining measure.
- **Few ">=" constraints were tested.** Only 7 are in the test set, and they are switched off nearly all the time, so they score the same at every percentile. The P60 rule for ">=" rests on its logic, not on test evidence.
- **Loose binding of about 50% is the price of thin history.** Half the time an outage constraint really binds, the profile is looser than the real RHS was. A tighter statistic trades this for more flow cut: between P25 and P40, about 2 flow-cut hours for each loose-binding hour removed.

## Test classification is not the build rule

- In the test, "constant" needs the RHS never to have varied in dispatch over 24 months. So a constraint whose formula became constant only recently (e.g. S:V_PA_SVC_470, constant since 2026-10) was tested as dynamic.
- In the build, method 1 looks at the **latest** formula: constant-only (C, G, U, B terms) or fixed means use it exactly.

## Reviews

Both rounds of analysis code were checked by an independent review, given the code and the questions but not our conclusions.

**First review (2026-12-02).** It found:
- constant-RHS constraints scored together with dynamic ones, flattering every result;
- an episode rule that split paused outages, leaking the same outage into training;
- training on later episodes;
- 877 never-dispatched constraints in the test set;
- formula "versions" that didn't change the terms.

All were fixed and re-run; earlier figures are superseded.

**Second review (2026-12-03).** It found:
- ">=" constraints treated as "<=" ("no limit" was the tightest possible limit, and P40 the loose side);
- single-term donors from unrelated places;
- donor ranking using whole-history hours, with the 20-donor cap applied before the date filter;
- scaling that turned "off" values into fake limits;
- a median that averaged a real limit with an "off" value.

All were fixed. One fix had to be corrected along the way: an RHS of 0.001 (a unit held at zero) briefly counted as a real limit, which made "zero" constraints the best donors of inverter constraints. Real limits now need \|RHS\| ≥ 1 MW. The review confirmed:
- equal hours everywhere;
- no test-period data in any profile;
- the learning-curve comparison is correct;
- the benchmark matches step2's scoring.

## Re-running

`python -u analysis/outage_rhs_test.py <stage> [<stage> ...] > outputs/analysis/outage_rhs_test/<stage>.log 2>&1`. Run the longer stages in the background. They use 6 of 8 cores.

| Stage | What it does | Time |
|---|---|---|
| population | Test set, forward book, RHS types, episodes (`population.csv`) | A few minutes (first run also downloads RHS terms) |
| download | 5-minute RHS, LHS and marginal value into `cache\outage_rhs\rhs\` (about 1.2 GB) | Hours. **Don't re-run:** file names hash each chunk's ID list, so a changed population re-downloads everything |
| holdout | Pools × statistics × training (`holdout_tradeoff.csv`, `holdout_tradeoff_dynamic_prior.png`) | About 20 minutes with sameset |
| sameset | Same outage set or not (`sameset_summary.csv`) | (with holdout) |
| variants | Switched-off handling, version, season, learning curve (`variants_summary.csv`) | About 40 minutes |
| fallback_prep | Donors and forward-book coverage (`fallback_donors.csv`, `fallback_coverage.csv`) | About 2 minutes |
| fallback | Fallbacks against own history (`fallback_summary.csv`) | About 2 minutes |
| benchmark | The perfect RHS (`benchmark_summary.csv`) | About 3 minutes |

After any run, check that the log reports 0 held-out episodes with differing test hours before reading any share. `cache\outage_rhs\` is safe to delete except for `rhs\`; the rest rebuilds on demand.

## Next: the build

Implement the rule above for the forward book, as set out in the Build section of the plan:
- one PLEXOS constraint per GENCONID, active over its outage windows;
- its own scenario and category;
- a column recording which method set each RHS.

Re-run step1 first so `constraint_shortlist.csv` picks up the `^DSNAP` exclusion; no change is expected.
