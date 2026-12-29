# Usage History (Tern plugin)

What Claude Code, Codex, Antigravity and OMP used over time: estimated API cost, tokens, sessions,
cost by type and every model, for 24 hours, 7 days, 14 days, 30 days, 90 days, 1 year, all time, or a
**Custom** date range. The Usage Limits page (`../limits`) stays the quick look at limits; its
**History** button opens this page, and **Limits** goes back.

<img src="../../docs/plugins/history.png" width="640" alt="Two phone screens with made-up numbers: 30 days of cost as stacked bars per app, and a custom date range with its day steppers.">

Open it from the palette (**Usage History: Open**) or with `tern ctl plugins run plugin.history.open`.
Link it once: `tern plugin link <this repo>\tern-plugins\history`

Each app's part of a bar runs on into its part of the next, so you can follow one app across the days. The flat
stretches are the real numbers, the slopes only join them.

**Share %** makes every bar the same height, to compare apps when the days differ a lot. It shows with
**All** apps selected.

**Custom** picks any inclusive local-day range up to today with `−7d`, `−1d`, `+1d`, `+7d`, and
`Today` steppers. Queries run directly against the existing ledger without rescanning logs:
`node history.mjs DIR --custom YYYY-MM-DD YYYY-MM-DD` (writes `custom.json` and `pictures/custom-*.png`).

## How it keeps more than 90 days

`history.mjs` copies each model call's token counts from the logs already on this PC into
`%LOCALAPPDATA%\tern\plugin-data\history\ledger.db`, and never removes one. That matters because
the logs can go away: Claude Code deletes its own after 30 days by default. It reads new calls every
5 minutes while the page is open and every hour while Tern runs. The first read takes under a
minute, later ones about a second. **The ledger is the only copy of anything whose log is gone:
don't delete it.**

It stores times, model names, session ids and token counts. No prompts, replies or credentials.

| App | Read from |
|---|---|
| Claude Code | `~/.claude/projects` |
| Codex | `~/.codex/sessions` and `archived_sessions` (also `.jsonl.zst`), T3's Codex samples |
| Antigravity | `conversations/*.db` of the app, the CLI and T3. The older `.pb` chats aren't readable |
| OMP | `~/.omp/stats.db`, which OMP updates itself |

## What the numbers mean

- **Cost** is what the calls would have cost at API prices, not what the subscriptions charged. Prices
  come from LiteLLM's public list, fetched at most daily (the only network request; nothing is sent).
  Older calls are priced at today's list. A model that leaves the list keeps its last price.
- **Unpriced** calls have no listed price. Their tokens count, their cost doesn't.
- Counting follows T3 Code's Usage page. Over the same 30 days and time zone, Codex and Antigravity came
  out the same to the cent (2026-12-24). T3 leaves OMP out, so this page's total is higher.
- Days are this PC's local days. T3 on a phone uses the phone's time zone.

## On a phone

The phone app ignores this plugin's style sheet, and an older one can't draw stacked bars (seen on
2026-12-24). So under 80 columns the page uses layout props only, and `history.mjs` draws the chart and
colour dots as small PNGs in `pictures/`. `host.luau` swaps their palette for one that reads on light and dark
themes, since a page can't tell which one the phone uses. To see that view on the PC, narrow the window and drop the
sheet: `tern ctl css "plugin:local:history:styles"`.

Tests: `node --test tern-plugins/history/history.test.mjs`
