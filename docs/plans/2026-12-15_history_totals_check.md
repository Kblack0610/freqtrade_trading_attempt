# /history totals against the database (tr-634)

Checked 2026-12-15 07:24 UTC on revision `cdba2ed` (the digest live in `trader-web`, `sha-cdba2ed`, home-config #2433). `web.app` ran locally against the production database through a port-forward of `databases/svc/postgres` with the read-only `web-database-url` role; every query was a SELECT. Range 2026-11-04 to 2026-12-15 UTC, rendered with Playwright. Screenshots and the raw numbers: `~/.agent/outcomes/trader/tr-634/`. The ask it answers, g7cUuV, was already cancelled when this ran, so the table is filed here.

## Result

All five renders returned 200 with no error block, and every total equals its SQL total.

| View | Rows | Orders | Fills | Closed | P&L |
|---|---|---|---|---|---|
| SQL, same range | - | 402,217 | 45,551 | 44,003 | -23,585.98 |
| by=day | 42 | 402,217 | 45,551 | 44,003 | -23,585.98 |
| by=source | 2 | 402,217 | 45,551 | 44,003 | -23,585.98 |
| by=venue | 8 | 402,217 | 45,551 | 44,003 | -23,585.98 |
| by=family | 7 | 402,217 | 45,551 | 44,003 | -23,585.98 |
| by=account | 104 | 402,217 | 45,551 | 44,003 | -23,585.98 |

The SQL, as `web/history.py` counts: orders are 394,452 `paper_orders` by `sent_at` plus 7,765 freqtrade fills by `open_date` (a freqtrade bot's fill is its own order); fills are `fills` by `open_date`; closed and P&L are `fills` by `close_date` with a non-null profit; sources `freqtrade` and `paper` only; the range is `[2026-11-04, 2026-12-16)` UTC. Each category view's rows sum to the by=day total. P&L rows are shown to the cent, so the sum of the rounded rows differs from the total by 0.01 in the source and family views.

## Reading the page

The 60 s query cache (`CACHE_TTL` in `web/app.py`) is shared by requests. A first run showed by=day 25 orders and 4 fills short of the other views: ingest had landed rows between the by=day render and the others, and the cached by=day answer stayed for the next 60 s. Per-day counts on the page matched SQL for all 42 days once the cache expired. Compare views only within one cache window.
