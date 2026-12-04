---
name: resolve-build-issues
description: Work through issues.csv from step3 or step5b (unmapped DUID, CP with no DUID, thin RHS history, weak RHS) and decide fix vs ignore. Use after any build that reports issues.
---

Read `issues.csv` in the latest build folder (`outputs\build\<ts>\` or `outputs\build_outage\<ts>\`). Group by `issue`.

| Issue | Action |
|---|---|
| `unmapped DUID` | Find the object in PLEXOS (it may already exist as a new project with a `proxy_DUID`: the real DUID replaces the proxy). Add `DUID`, `PLEXOS_Object`, `Category` to `DUID PLEXOS mapping with BESS.xlsx`. The user edits the workbook (or approves you doing it); it must be closed in Excel. |
| `CP with no DUID` | Paired with a DUID in the same constraint. MMS has not linked the connection point to a DUID, so adding the DUID does not clear it. Usually accept: add to `issues_ignore.csv` with a reason. |
| `RHS history covers few months` / `RHS months filled` | Usually a new constraint that binds a lot now. Check it is still in use; otherwise untick it in `constraint_shortlist.csv`. |
| Equality pair / weak RHS (methods 3 to 5) | Informational in the outage build; review in the step5c charts. |
| Equality WARNING (system normal) | Check it or untick it. |

Rules:
- Check `build_summary.csv` `built_factor_share`: only a share below 0.9 changes the model materially. Prioritise those.
- `issues_ignore.csv` columns: `issue, term_id, GENCONID, reason`; a blank cell matches anything. Always write a reason.
- After editing the workbook or ignore file, rerun the same step (new dated folder); never edit an old build folder.
- List the decisions for the user in one table (DUID, constraints affected, factor-share effect, recommended action)
  and ask; don't ignore or map on a guess.
