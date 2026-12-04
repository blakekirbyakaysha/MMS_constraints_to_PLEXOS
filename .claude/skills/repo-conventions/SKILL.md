---
name: repo-conventions
description: Conventions and environment gotchas for this repo (MMS constraints to PLEXOS). Read before running, editing or committing anything here.
---

**What this is:** an analyst tool, not production software. Readable and editable first: plain functions, CAPS constants
at the top of each script with a one-line comment, no classes or config frameworks. Human decisions live in CSV columns
(`include`, `confirmed`) that the user edits in Excel; reruns keep their edits.

**Run rules**
- From the repo root: `python <script>.py`. Never `python -I` (it drops site-packages).
- Close the mapping workbook and shortlists in Excel first.
- Ask before runs over about 20 minutes; run long ones in the background with `python -u ... > log 2>&1`.
- step1 and step5a overwrite their shortlists (edits kept, a copy goes to `shortlist_history\`).
- NEOpoint allows 10 concurrent requests; the code waits and retries when it is saturated.

**Editing**
- README.md has CRLF endings. Use the Edit tool; avoid Python heredocs with `\n` in strings; write scripts to files.
- Method changes are tested with a script in `analysis\` first and written up in `docs\` for a new reader. Have
  analysis and build code reviewed independently.
- Tick decisions, proxies and ignores are the user's. Ask before changing them.

**Git**
- Branch from `main`; commit at stages when asked; ask before committing build outputs or opening a PR. Keep only the
  latest build folder per type in `outputs\build*`. `PLAN_*.md`, `cache\` and `neopoint_key.txt` are gitignored.
- Open items live in `docs\known_issues_and_future_work.md`; update it rather than creating handoff files.
