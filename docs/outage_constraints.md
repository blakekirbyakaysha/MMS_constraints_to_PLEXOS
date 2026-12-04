# Planned-outage constraints: Phase 0 (checks before building)

Status (2026-12-02): **Phase 0 is closed** (checks done, results accepted). Nothing for outage constraints is built yet; the RHS approach is now chosen ([outage_rhs.md](outage_rhs.md), 2026-12-03) and the build is next. The work is analysis only, plus one change to step1 (see "Change to step1" below).

## What this is for

The main build (steps 1-3 in the README) models **system-normal** constraints only: those in force when no network equipment is out. In the 12 months to 2026-11-30, constraints that are *not* system normal made up about 60% of binding hours and 69% of capped marginal value (MV) among non-excluded constraints. Most of these are switched on by planned network outages.

The aim is to add the constraints that **planned outages** will switch on. AEMO's Network Outage Schedule (NOS, MMS table `NETWORK_OUTAGEDETAIL`) lists coming outages, and `NETWORK_OUTAGECONSTRAINTSET` gives the constraint sets (GENCONSETIDs) each outage switches on. Each set's constraints would be built into PLEXOS, active only during the outage window, under their own scenario (working name `Outage Constraints`) so they can be switched off as a group.

Phase 0 checks whether the idea holds up before anything is built.

## Terms

| Term | Meaning |
|---|---|
| Constraint set | A group of constraints (`GENCONSET`) that AEMO switches on together. A set is *invoked* for a period (`GENCONSETINVOKE`). |
| Outage set | A set listed against an outage in the NOS (`NETWORK_OUTAGECONSTRAINTSET`). |
| Binding | The constraint's marginal value is non-zero in a 5-minute dispatch interval (`DISPATCHCONSTRAINT`, intervention 0). |
| Capped MV | \|marginal value\| capped at $1,000 per interval so that violation intervals don't swamp the total. It measures how often and how hard constraints bind. It is not a dollar price impact. |
| Outage chain | An outage and its resubmissions. A resubmission withdraws the old record (`WDRAWN`, with `RESUBMITOUTAGEID` pointing to the new one). |

NOS status codes: SUBMIT and RESUBMIT (not yet assessed by AEMO); MTLTP, STLTP and PDLTP (likely to proceed, from AEMO's medium-term, short-term and pre-dispatch assessments); PTP (permission to proceed: starting or under way); PTR (permission to restore); COMPLETE; UTP (unlikely to proceed); WD REQ (withdrawal requested); WDRAWN (withdrawn or replaced); INFO (information only).

## How much can the NOS see?

Sizing, 12 months to 2026-11-30:
- 76% of the weight of non-system-normal set invocations matched a NOS outage that carried the same set and started within a day. Weight = the yearly capped MV of each set's constraints, so this is a rough figure.
- Outages are submitted late. Of completed outages with sets, 41% were first submitted at least 30 days ahead, 14% at least 90 days ahead and 7% at least 180 days ahead.
- Planned start dates hold: 99% of completed outages started within a day of plan.
- About 29% of planned outages with sets were withdrawn outright. The further ahead an outage was submitted, the more often it was withdrawn: 12% (under 7 days ahead), 28% (7-30 days), 36% (30-90 days), 43% (90-180 days) and 46% (over 180 days).

So the NOS gives useful foresight for only the first month or two. Further out, the model would look clear only because those outages haven't been submitted yet.

## The four checks

Scripts (analysis only; neither writes anything the build uses):
- `python analysis/outage_checks.py [1] [3]` runs checks 1 and 3 (no argument runs both). About 5 minutes from cache; over an hour cold.
- `python analysis/outage_check_overlap.py` runs check 2. About 5 minutes from cache; 30-60 minutes cold.

Outputs go to `outputs\analysis\outage_checks\`. Downloads are cached in `cache\outages\`, `cache\presence\<window>\` and `cache\binding_intervals\` (gitignored; delete a folder to refresh it). NEOpoint queries are slow and sometimes time out (the code retries). Run with `python -u` and redirect to a log file.

Both scripts were checked by an independent code review. The review found real biases in the first versions (for example, check 1 counted outages that had already been withdrawn at T, and check 2 counted the constraint's own sets as lining up with its gaps). These are fixed, and the results below are from the corrected code.

### Check 1: how far ahead to look (horizon backtest)

**Question:** if the model had used the NOS as it stood on date T, how much of the outage binding in the following months would it have caught, and how much would it have switched on for nothing?

**Method** (`analysis/outage_checks.py`, check 1):
- T = the 1st of each month from 2025-06 to 2026-08: 15 dates, each with 3 later months of data.
- For each T, rebuild the schedule from the record of each outage chain that was in force at T, with that record's own sets and dates. Outages already withdrawn by T are left out.
- Set membership is taken as it stood at each outage's start.
- *Caught* = binding inside an outage that actually happened, by a constraint that the schedule at T had switched on at that time.
- *Withdrawn* = outages visible at T that were later withdrawn. *Wasted hours* = constraint-hours the schedule at T switched on with no actual outage behind them.

**Results** (`check1_summary.csv`; per-T detail in `check1_backtest.csv`):

| Month ahead | Outage binding caught (capped MV, pooled over T) | Median across T | Outages visible at T later withdrawn | Switched-on constraint-hours with no actual outage |
|---|---|---|---|---|
| 1 | 74% | 85% | 26% | 19% |
| 2 | 60% | 57% | 38% | 27% |
| 3 | 43% | 42% | 42% | 30% |

**Decision: a 2-month horizon.** Beyond it, the model is system-normal only. Month 3 was rejected because it catches under half the binding, and 3 in 10 of the constraint-hours it switches on are wasted. Caveats that go with the 2-month horizon:
- Month 1: about 1 in 4 outages shown will be withdrawn, and about 1 in 5 switched-on constraint-hours will have no actual outage.
- Month 2 gives partial foresight only: about 6 in 10 of the outage binding is caught, and nearly 4 in 10 outages shown will be withdrawn.

**Limits:**
- Only binding inside outages that happened, by constraints in their sets, is counted. Measured against *all* binding by those constraints (including forced outages and binding outside planned windows), the shares caught fall to about 61%, 51% and 36%. Commissioning (`C_*_ZERO`), network support (`NSA_*`) and discretionary constraints are not in either figure; the NOS never lists them.
- Status at T can't be rebuilt, because MMS overwrites it. Every record in force at T is treated as visible.
- The withdrawal date is approximated by the record's last change, which is on or after the actual withdrawal, so the withdrawn shares are slightly high.

### Check 2: do system-normal constraints stay on during outages?

**Question:** when an outage set is switched on, does AEMO switch off any system-normal constraints? If so, those constraints shouldn't stay active in the model alongside the outage set.

**Method** (`analysis/outage_check_overlap.py`; full detail in the script's docstring):
1. Population: the 927 system-normal, non-excluded constraints (step1's rules, without its binding filter) that appeared in dispatch in the 12 months to 2026-11-30.
2. Set model: a constraint is counted as in dispatch when a set containing it is invoked (using the set version in force at the time). This matches the real share of time in dispatch within 1 percentage point for 95% of the 927. Most of those are always on, so that test is easy. The stricter test, interval by interval on the 60 shortlist constraints that are sometimes missing, gives a median agreement of 99.8%.
3. Residual test: take each episode of 1 hour or more in which dispatch dropped a constraint while its set stayed on (224 episodes). Check whether some other set (the constraint's own sets excluded) started and ended within 15 minutes of the gap. As a placebo, rerun the same test with invocation times shifted by a random number of days.

**Results** (`check2_by_constraint.csv`, `check2_residual_episodes.csv`):
- Most time out of dispatch is not caused by outages. Of about 2.82 million model-off constraint-hours, 2.06 million fall before a constraint's first "on" or after its last one, and 0.74 million belong to conditional constraints whose sets simply weren't invoked.
- Outage switching is real but rare. 42% of the residual episodes line up with another set, against 2.2% in the placebo.
- Of the 597 genuinely system-normal constraints (in dispatch at least half the year), only 6 are clearly switched off during outages:
  - **Q>NIL_BI_FB**: about 1,700 h/yr; 19 of its 22 gaps line up with Calliope River / Boyne outage sets.
  - **The five Tasmanian T::T_NIL_1-family constraints**: about 170 h/yr each; 15 of 20 gaps line up with Burnie, Farrell and Hummocks outage sets.
  Their own sets are configuration sets (Boyne Island "intact", West Coast 220 kV "closed") with open-ended invocation rows. So the data can't tell whether AEMO ends the set or drops the constraint; the effect is the same either way.
- N>NIL_998_18, N>NIL_9R5_9R6_N and its twin, and T>T_NIL_*_HM look affected only because of open-ended `GENCONSETINVOKE` rows (end year 9999) for sets that have really ended (for example, N-NIL_991 ended on 2025-12-18). This is a data quirk, not outage switching. The script maps year 9999 to 2200 and reports results that rest only on such rows separately (`*_open_ended` columns).
- 217 further episodes are set-model mismatches: a set listing the constraint was invoked, but the constraint was not in dispatch. They are reported separately and not counted as outage switching.

**Decision: system-normal constraints stay on alongside outage constraints.** The 6 exceptions above will **not** get special handling. During the matching outages (about 1,700 h/yr for Q>NIL_BI_FB and 170 h/yr each for the T::T_NIL_1 family), the model will keep a constraint that AEMO had switched off, which slightly over-constrains it at those times. Revisit this if those outages turn out to matter for results.

**Limits:** a gap counts as lined up only if a set starts and ends within 15 minutes of it. Gaps under 1 hour are ignored. Constraints enter the residual test on the net model-versus-real difference, so offsetting differences could hide a few hours.

### Check 3: are long outages really on for their whole window?

**Question:** for outages already under way (status PTP or PTR), is the set switched on for the whole outage window, or only part of it?

**Method** (`analysis/outage_checks.py`, check 3): for each PTP/PTR outage x set window, the share of the elapsed window covered by `GENCONSETINVOKE` invocations.

**Results** (`check3_ptp_rows.csv`): of 29 windows, 11 run 14 days or more. These are switched on for a median of 100% of the elapsed window (91% are at 95% or more, and none is never on). One exception: S-CLPL (PT_L_T, 21 days) is on for only 29% of its window. The results are the same with open-ended invocation rows left out.

**Decision: long outages are kept**, with no cut-off by length. Only placeholder dates (year 2099) are dropped, and they are listed for review.

### Check 4: PLEXOS mechanics

Settled without a model test. The outputs follow the same style as the system-normal build. Outside its outage windows, an outage constraint is either "swamped" (given a no-limit RHS, as the system-normal build does for months with no data) or switched off with `Date From` / `Date To` on `Include in ST Schedule`; the choice is made per build. The `Outage Constraints` scenario gates all of them. To confirm on first import: with the scenario off, nothing is left active.

## Other decisions

- **Statuses to include:** SUBMIT, RESUBMIT, MTLTP, STLTP, PDLTP, PTP and PTR. Exclude UTP, WD REQ, WDRAWN and COMPLETE. Keep only the latest record in each resubmission chain. Keep a `status` column so that a firm-only build stays possible. A firm-only build would cut the horizon to about one month, because past 60 days everything is SUBMIT or RESUBMIT.
- **RHS:** never leave a constraint out for lack of history; a fallback is needed. P40 was tuned on system-normal constraints and must be revisited for outage constraints. Their history is thin: those that bound did so in a median of one month a year. The RHS approach is the next piece of work.

## Change to step1: outage constraints with NIL names

Step1 classes a constraint as system normal by its name (`NIL`) or description ("Out = Nil", "system normal", "no outages"). The checks found constraints that pass this text test but are switched on only by outage sets. For example:
- Q>NIL_CPWU_CLWU_RAD is in set Q-NIL_BI_RADIAL (Boyne Island potlines radialised). It was on only once, for 7.7 days in Oct 2026, during an outage.
- N^^N_6CGH_WGLT is in set N-X_6C_6G_6H (lines 6C, 6G and 6H out). It was on only once, for 34 days in Oct-Nov 2026.

Built as always on, such a constraint imposes an outage-only limit all year, using an RHS from one week or one month.

`outage_only_ids()` in `step1_find_constraints.py` now drops a constraint if **every** set that switched it on in the window is a NOS outage set. A constraint with at least one other invoked set is kept. Examples: N-NIL; L-PEC_NIL, a new standing set; and the T::T_NIL_1 and Q>NIL_BI_FB configuration sets.

Step1 was re-run on 2026-12-02 (window 2025-12-02 to 2026-12-02) with this test and with `TOP_N = 75`, which was used for the first time. The previous shortlist is saved in `shortlist_history\`.
- The outage-set test dropped 421 of 1,383 constraints that passed the text test (most of them never bound, so they would not have made the shortlist anyway). Q>NIL_CPWU_CLWU_RAD and N^^N_6CGH_WGLT, which had been unticked by hand, are now dropped by the code.
- The shortlist has 147 rows, and 74 are ticked: the top 75 minus S>NIL_HUWT_STBG3 (rank 45), which had been unticked by hand earlier and stays unticked. Nothing that was ticked before is unticked now. 27 constraints are newly ticked, mostly because `TOP_N` went from 50 to 75. Q>NIL_BI_FB (rank 54) and T::T_NIL_1 (rank 19) are ticked; see check 2 for how they behave during outages.
- Four ticked constraints were in dispatch less than a third of the window. None of them is an outage constraint: each is a **new** standing system-normal constraint, still in dispatch on 2026-12-02. Each has only a few months of RHS history, so step3 will flag it with "RHS history covers few months" and copy its RHS into the other months. Check these after the first build:

  | Rank | Constraint | Standing set | In dispatch since |
  |---|---|---|---|
  | 11 | L_PEC_NIL | L-PEC_NIL | 2026-11-04 (continuously since 2026-11-19) |
  | 50 | N^^N_NIL_LTWG | N-NIL | 2026-11-03 |
  | 58 | N>NIL_94T_72 | N-NIL | 2026-08-10 |
  | 69 | N>>NIL_BUTX_BUTX_LV | N-NIL | 2026-11-10 |

  N^^N_NIL_LTWG does **not** replace N^^N_NIL_WGLT (rank 5); keep both. They are the two directions of the same line 51 (Wagga-Lower Tumut) voltage-collapse limit. Every factor in LTWG is the negative of WGLT's. Since 2026-11-03 both have been in dispatch in every interval: LTWG bound in 1,138 intervals and WGLT in 956, never in the same one. WGLT caps the flow from above (RHS median about 1,477 MW), and LTWG sets a floor under the same quantity (-RHS median about 304 MW). Before 2026-11-03 only the upper cap existed (checked 2026-12-02).

**L_PEC_NIL** stays ticked. It is a new standing constraint: the Project EnergyConnect loop has been closed since 2026-11-19, with no end date. Take care with it: it is an **equality** constraint (it pins a flow rather than capping it) with only about 3 weeks of history, and its RHS swings from about -430 to +620 MW. Its RHS profile is therefore a guess.

## Next steps

1. ~~Decide the RHS approach for outage constraints.~~ Done 2026-12-03: see [outage_rhs.md](outage_rhs.md).
2. Build: read the NOS for the next 2 months, map sets to constraints, and write PLEXOS memberships, properties and RHS under the `Outage Constraints` scenario and their own category. Follow the same conventions as step3 (the `_MMS` suffix, the mapping workbook and issues files).
