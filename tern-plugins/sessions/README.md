# Sessions (Tern plugin)

A **Session Manager** inside Tern (desktop and phone) for live agents,
context/token usage, and scheduling or auto-continuing sessions that run out of
quota mid-turn.

<img src="../../docs/plugins/sessions.png" width="640" alt="Two phone screens with made-up projects: agents that need you, are out of quota or are working, with Route and Resume buttons, and the legend at the bottom.">

Choose **Rename tabs** in the footer or **Session Manager: Rename all agent tabs**
in the command palette. A subscription model (or local Glimmer) uses recent chat
and delegate context to name live, single-pane agent tabs by project and task.
Split tabs, parked panes and delegate tabs keep their names.

## What it shows
- Sessions refreshes once a minute. It checks for major changes every 10 seconds
  and follows active operations every 2 seconds. Streaming replies stay quiet.
  **Refresh** or **r** requests fresh desktop state, stats and quota readings.
  The status bar warns if the desktop does not confirm or stats are unavailable.
- **Live Quota Strip** at the top: Claude, Codex, and Gemini 5h/7d usage and
  reset times read from the Usage Limits plugin (`../limits`), with
  **Usage ›** or any quota badge opening the full page.
- The **status bar** shows snapshot age, auto-resume, scheduled resumes and
  active operations. The latest result stays visible for two minutes. If you
  see **Paused**, open Tern on the PC to resume updates.
- **Legend** toggles the guide at the bottom. It starts open and explains
  Delegate Tabs marks, session icons and the scheduled resume alarm.
- **Ongoing Agent Cards** sorted **Needs you → Out of quota → Working → Done**:
  - Tab titles with message previews hidden. Failed delegates keep a short error line.
  - Shorthand model name (`astra`, `opus`, `neon`, `helium`),
    working repo, state, and age.
  - Context window % / tokens and turn counts (from local Codex/Claude session
    logs, `tern_orchestrator` delegate state, and native `omp` transcripts —
    read-only, zero credentials, zero network).
  - Tap a card (or press `1`–`9` on desktop) to jump to that agent's tab.

## Pinned pages

The window half keeps the plugin pages on top of the tab list: Sessions, Usage Limits, Usage History. The
order is the `PINNED` list in `window.luau`. A page in a split tab is left where it is, and nothing is
reopened. It also names these tabs (`NAMES`). Tern picks a tab's icon from the page's own title and gives
plugins none, so each page is titled after a program whose icon fits: `htop`, `k9s`, `btop`. A name you
type yourself stays. It needs a Tern window open on the PC; the phone shows the same order.

Your own plugin's page can join them: write `plugin-data/inbox/pages/<id>.json` with
`{ "block": "<plugin>.<block>", "name": "<tab name>" }`. It goes below the three, within 10 seconds.

## Mid-turn quota recovery & scheduling
- Detects usage/weekly/5h/rate-limit errors at the head **or** tail of an
  agent's last message (and in `delivery_error`), even when quota runs out
  mid-turn after partial output.
  On Windows, if an idle Claude pane shows only a turn timer and clock, Sessions
  checks the chat saved for that exact pane. It shows a quota stop only when the
  final Claude event is a matching rate-limit error, and checks the same turn
  again before resuming. This fallback needs Node with built-in zstd support.
- **Manual arming by default:** Out-of-quota cards show **Resume at reset**
  (sends `continue` 90 s after the provider's future reset time) and **Resume
  now**. Choose **Cancel** to remove a scheduled resume.
- **Auto-resume: OFF / ON** toggle in the footer (and palette:
  **Session Manager: Toggle Auto-continue on quota reset**): when turned on,
  a chat that stopped on its CLI's own quota error is sent `continue` 90 s after the
  reset. It is strict, because it types into chats by itself:
  - The error must be the chat's whole last message, in that CLI's own words, and the
    time in it must match a window the usage reading shows as used up. If they don't
    match, nothing is sent.
  - Everything is checked again right before sending. Moving the chat on yourself,
    cancelling, or switching the toggle off drops the resume.
  - Each stop is resumed once.
  - Claude and Codex chats only. Gemini's error wording isn't known yet, and delegate
    tabs are left to their lead.
- **Route pauses a scheduled resume**, so only one chat carries on. If the route lands, the
  resume is dropped, and late **Resume** or **Route** clicks on the old turn are refused. If it
  fails before a new tab could open, the resume is back at its old time ("Route to Codex failed ·
  still resumes 11:21 AM"), unless you cancelled it or the chat moved on meanwhile.
  - A route that takes over 3 minutes, or that a Tern restart cut off, shows as **unclear**.
    Nothing is sent while Sessions looks for the new chat, for up to 40 minutes with Tern running
    (sleep hardly counts): the handoff can take about 30 when every step runs into its time
    limit. Then the resume is back.
  - If a new tab may have opened but left no record, the resume stays **on hold**, also when the
    route failed with an error that doesn't rule a tab out. Look for the tab, then choose
    **Resume now**, **Route** or **Cancel**. Cancel always works.
- Schedule persists in `plugin-data/inbox/resume.json` and runs while the
  desktop Tern window is open.
- A file in `plugin-data/inbox/requests/` can ask for a new agent, but only in the folder
  that holds this repo's checkout.

Tests: `node test.mjs` (needs the `luau` runner on PATH, or its path in `LUAU`)
and `node --test claude_stops.test.mjs`.

Install: `tern plugin link <this repo>\tern-plugins\sessions`
Open: palette › **Session Manager: Open Sessions**, or run `open-inbox.ps1`.
Keys (desktop): `1`–`9` jump to that session, `r` refreshes.
