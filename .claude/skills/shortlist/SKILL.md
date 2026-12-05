---
name: shortlist
description: Scan every target, rescore, and write today's shortlist CSV, replacing the old one. Use when asked to "run a scan and give me a csv" or for today's jobs.
---

# Today's shortlist

1. **Scan.** It takes over an hour, mostly Workday, so run it in the background
   and wait for it to finish. Never raise `max_concurrency` to speed it up:
   Workday rate-limits per IP.

   ```bash
   uv run jobhunter scan > "$SCRATCH/scan-$(date +%F).log" 2>&1
   ```

   `$SCRATCH` is the session scratchpad.
2. **Score.** The scan stores postings but doesn't score them.

   ```bash
   uv run jobhunter score
   ```

3. **Replace the old shortlist.** Delete earlier `shortlist-*.csv` files in the
   repo root, then export:

   ```bash
   uv run jobhunter export "shortlist-$(date +%F).csv" --min-score 50 --reachable --collapse
   ```

   Leave other CSVs, such as hand-checked `top20-*.csv`, unless asked.
4. **Report** in a few lines:
   - the row count and the scan's seen, new, closed and failed totals
   - any target in the log with `0 postings returned; N were open`, since that
     means an adapter stopped parsing (FreeHire did on 2026-11-30), and say so
     first
   - targets flagged as failing three or more scans in a row, as candidates for
     `resolve --stale`

Don't touch outreach.
