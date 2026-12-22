---
name: shortlist
description: Scan every target, rescore, and write today's shortlist CSV, replacing the old one. Use when asked to "run a scan and give me a csv" or for today's jobs.
---

# Today's shortlist

1. **Scan.** It takes 20–40 minutes, mostly Workday, so run it in the background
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

3. **Recheck FreeHire.** Closes FreeHire jobs that FreeHire has closed since
   it last listed them; many Foundit, LinkedIn and Unstop postings last a day or
   two. About three minutes.

   ```bash
   uv run jobhunter recheck
   ```

4. **Replace the old shortlist.** Delete earlier `shortlist-*.csv` files in the
   repo root, then export:

   ```bash
   uv run jobhunter export "shortlist-$(date +%F).csv" --min-score 50 --reachable --collapse
   ```

   Leave other CSVs, such as hand-checked `top20-*.csv`, unless asked.
5. **Report** in a few lines:
   - the row count, the scan's seen, new, closed and failed totals, and how many
     jobs `recheck` closed
   - any target in the log with `0 postings returned; N were open`, since that
     means an adapter stopped parsing (FreeHire did on 2026-11-30), and say so
     first
   - targets flagged as failing three or more scans in a row, as candidates for
     `resolve --stale`

Don't touch outreach.
