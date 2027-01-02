# trader.kblab.me UI audit, 2026-11-30

Superseded 2027-01-02: the site now has nine tabs (`web/nav.py`), and most routes below no longer exist. Kept as the record of that audit.

Item tr-499, under tr-281. Method: the `ui-audit` skill, against ui.md (`~/.local/src/docs/ui.md`). Screenshots are not committed; they live in `~/.agent/evals/trader/ui-audit-2026-11-30/` (call it `$EV`), with `results.json` holding the per-page console errors, failed requests and measurements.

## What was audited, and how it differs from the live site

The live site needs a Forgejo sign-in and this session holds no cluster context, so the audit ran the web app from `master` at a067569 locally (`uvicorn web.app:app`) on an empty, freshly migrated Postgres, signed in with a session cookie signed by a throwaway local key. Every layout, state and rule below is real; every table is in its empty state, so the audit shows empty-state copy and the page chrome but not a populated table. Browser: Chromium via Playwright, 1280x900 light, 390x844 light, 1280x900 dark. `phone tap<44 / field<16` counts anchors, buttons and inputs under 44px in either dimension, and inputs and selects under 16px, at 390px.

## Coverage

The app serves 25 HTML routes (every `@app.get` in `web/app.py` that returns a page) and each has a screenshot at 1280 and 390 (plus dark). `done=25/25`, `na=0`. Routes that return no page are out of scope (see the end).

| Route | HTTP | Desktop 1280 | Phone 390 | Dark 1280 | Phone tap<44 / field<16 | Note |
|---|---|---|---|---|---|---|
| `/` | 200 | home-1280.png | home-390.png | home-1280-dark.png | 20 / 0 | empty-data page |
| `/cohorts` | 200 | cohorts-1280.png | cohorts-390.png | cohorts-1280-dark.png | 4 / 0 | empty-data page |
| `/today` | 200 | today-1280.png | today-390.png | today-1280-dark.png | 4 / 0 | empty-data page |
| `/desk` | 200 | desk-1280.png | desk-390.png | desk-1280-dark.png | 3 / 0 | empty-data page |
| `/leagues` | 200 | leagues-1280.png | leagues-390.png | leagues-1280-dark.png | 7 / 0 | empty-data page |
| `/live` | 200 | live-1280.png | live-390.png | live-1280-dark.png | 2 / 0 | empty-data page |
| `/bots/audit-bot` | 404 | bots-audit-bot-1280.png | bots-audit-bot-390.png | bots-audit-bot-1280-dark.png | 0 / 0 | not found with the empty database: bare JSON error (T8) |
| `/trades/bot/1` | 404 | trades-bot-1-1280.png | trades-bot-1-390.png | trades-bot-1-1280-dark.png | 0 / 0 | not found with the empty database: bare JSON error (T8) |
| `/data` | 200 | data-1280.png | data-390.png | data-1280-dark.png | 2 / 0 | empty-data page |
| `/strategies` | 200 | strategies-1280.png | strategies-390.png | strategies-1280-dark.png | 7 / 0 | empty-data page |
| `/strategies/AuditStrategy` | 404 | strategies-AuditStrategy-1280.png | strategies-AuditStrategy-390.png | strategies-AuditStrategy-1280-dark.png | 0 / 0 | not found with the empty database: bare JSON error (T8) |
| `/walkforward` | 200 | walkforward-1280.png | walkforward-390.png | walkforward-1280-dark.png | 2 / 0 | empty-data page |
| `/suggestions` | 200 | suggestions-1280.png | suggestions-390.png | suggestions-1280-dark.png | 2 / 0 | empty-data page |
| `/guide` | 200 | guide-1280.png | guide-390.png | guide-1280-dark.png | 21 / 0 | empty-data page |
| `/confidence` | 200 | confidence-1280.png | confidence-390.png | confidence-1280-dark.png | 2 / 0 | empty-data page |
| `/book` | 200 | book-1280.png | book-390.png | book-1280-dark.png | 2 / 0 | empty-data page |
| `/coverage` | 200 | coverage-1280.png | coverage-390.png | coverage-1280-dark.png | 211 / 1 | empty-data page |
| `/runs` | 200 | runs-1280.png | runs-390.png | runs-1280-dark.png | 2 / 0 | empty-data page |
| `/runs/1` | 404 | runs-1-1280.png | runs-1-390.png | runs-1-1280-dark.png | 0 / 0 | not found with the empty database: bare JSON error (T8) |
| `/markets` | 200 | markets-1280.png | markets-390.png | markets-1280-dark.png | 6 / 0 | empty-data page |
| `/links` | 200 | links-1280.png | links-390.png | links-1280-dark.png | 9 / 0 | empty-data page |
| `/markets/book` | 200 | markets-book-1280.png | markets-book-390.png | markets-book-1280-dark.png | 9 / 1 | empty-data page |
| `/calls` | 200 | calls-1280.png | calls-390.png | calls-1280-dark.png | 3 / 0 | empty-data page |
| `/accounts` | 200 | accounts-1280.png | accounts-390.png | accounts-1280-dark.png | 11 / 6 | empty-data page |
| `/avenues` | 200 | avenues-1280.png | avenues-390.png | avenues-1280-dark.png | 53 / 0 | empty-data page |

All files are under `$EV`.

## Findings (clusters, one per root cause)

### T1 | every page | both | ui.md 7 | P2
Every page opens with its title and a paragraph of subtitle prose, and no page has a head with a primary action on the right (Overview has no title at all, see T4). Rule 7 allows no subtitle and wants web-kit `pageHead`. Evidence: `$EV/today-1280.png`, `$EV/today-390.png`, `$EV/cohorts-1280.png`.

### T2 | /accounts | both | ui.md 7, 10 | P2
The Create setup form is drawn inline in the page, inside a bordered panel, with a second bordered "Historical evidence" panel beside it: rule 7 (a create form opens from the head's action in `dialog`) and rule 10 (a box inside a box). Evidence: `$EV/accounts-1280-dark.png`, `$EV/accounts-390.png`.

### T3 | /accounts, / | both | ui.md 4 | P2
State words are plain coloured text where rule 4 wants soft pills with a dot: "missing" down the Venues table and "broken" on Overview's Calls card. Rule 4. Evidence: `$EV/accounts-1280.png`, `$EV/home-1280.png`.

### T4 | / | both | ui.md 7, 8, 9 | P2
Overview has no `<h1>` and no title row (the page starts at a grid of cards), the cards differ in height and leave empty space under short ones, and the headline numbers ("0 of 10 venues connected") sit inline in a sentence instead of a KPI row. Rules 7 and 8. Evidence: `$EV/home-1280.png`.

### T5 | /accounts | 1280 | ui.md 9, 14 | P2
The Venues table's Checks column is cut off at the right edge of the panel ("broker alpaca_paper: mis"), so the reader cannot read the state of a check without scrolling inside the panel. Evidence: `$EV/accounts-1280.png`.

### T6 | /coverage, /accounts, /markets/book | 390 | ui.md 14 | P2
Fields under 16px at phone width (/coverage 1, /accounts 6, /markets/book 1), which makes iOS zoom on focus, and /coverage draws a 10,747px-tall page with 211 tap targets under 44px (230 at desktop): one unpaged list of every strategy. Evidence: `$EV/coverage-390.png`, `$EV/accounts-390.png`, `results.json`.

### T7 | every page | 390 | ui.md 14 | P3
Between 2 and 53 tap targets under 44px per page at phone width (sidebar links in the opened menu, inline links, small buttons such as Sign out); /guide 21, /avenues 53. Evidence: `$EV/results.json` (`tiny`), `$EV/guide-390.png`, `$EV/avenues-390.png`.

### T8 | /bots/{name}, /trades/{source}/{id}, /strategies/{name}, /runs/{id} | both | ui.md 12 | P2
A not-found record returns the raw FastAPI JSON (`{"detail":"No bot named audit-bot"}`) with no site chrome, no navigation and no way back. The words rule wants an empty state that says what is missing and what to do. Evidence: `$EV/bots-audit-bot-390.png`, `$EV/runs-1-1280.png`.

### T9 | / | 1280 | console | P3
One resource returns 404 on loading Overview (not identified in this run; no other page logs a console error apart from the four not-found pages above). Evidence: `$EV/results.json` (route `/`).

Nothing was found against rules 2, 3 or 11 in the screens seen: the page is white and flat, accent blue is on links and the selected nav item only, and dark mode inverts cleanly (`$EV/accounts-1280-dark.png`).

## Out of scope

- The live site and live data: no sign-in or cluster access here, so populated tables, long rows, clamped cells and chart rendering are not audited. Re-run against a populated database (or the live site with a person's sign-in) for those.
- The detail pages `/bots/{name}`, `/trades/...`, `/strategies/{name}` and `/runs/{id}` were seen only in their not-found state, for the same reason.
- `/login` (redirects to Forgejo), `/oauth/callback`, `POST /logout`, `/healthz`, the fragment `/live/rows` and the data download `/accounts/evidence` return no page.
- Phone dark mode, hover and focus states, and keyboard and screen-reader behaviour.
