# Sessions (Tern plugin)

A **Session Manager** inside Tern (desktop and phone) for live agents,
context/token usage, and scheduling or auto-continuing sessions that run out of
quota mid-turn.

<img src="../../docs/plugins/sessions.png" width="320" alt="The page on a phone, with made-up projects: a chat that needs you, one that resumes when Codex has quota again, one working with helpers and one done, each with a menu button, and quota left at the bottom.">

Choose **Rename tabs** in the **⋯** menu or **Session Manager: Rename all agent tabs**
in the command palette. A subscription model (or local Glimmer) uses recent chat
and delegate context to name live, single-pane agent tabs by project and task.
Split tabs, parked panes and delegate tabs keep their names.

## What it shows
- Sessions refreshes once a minute. It checks for major changes every 10 seconds
  and follows active operations every 2 seconds. Streaming replies stay quiet.
  **Refresh** or **r** requests fresh desktop state, stats and quota readings.
  A notice says so if the desktop does not confirm or stats are unavailable.
- The **headline** answers the first question: **2 need you**, or **Nothing needs you**.
  If it says **Paused**, open Tern on the PC to resume updates.
- **One list**, grouped by what each chat needs:
  - **Needs you**, right under the headline: waiting for an answer, a failed helper, or a
    route that ended unclear. A failed helper goes back under its lead once another helper
    of that lead, started after the failure, has finished in the same repo.
  - **Out of quota**, one group per provider and return time, soonest first. The heading
    says when it is back, and its button schedules every chat in the group for then.
  - **Working**, then **Done**, which folds to three and a count.
    After 10 minutes without a change in the agent's last message, a working
    chat shows **No new output for …**. A background job may still be running.
    Open the tab to check. Quiet chats keep all Working protections, including
    against parked cleanup, routing and automatic resume.
    The desktop plugin tracks working time and quiet time separately. Refreshing
    or reopening Sessions preserves both. Restarting the desktop plugin starts
    a new observation.
- **A row** is the tab's title, then what is going on, or its repo and model. Message
  previews stay hidden, except a failed helper's short error. Helpers that are fine are
  counted on their lead's row. Tap a row (or press `1`–`9` on desktop) to jump to its tab.
- **⋯ on a row** has everything else about that chat: **Resume now**, **Resume when quota is
  back**, **Cancel resume**, **Route to** each provider with quota left, its helpers, and its
  context, tokens and turns (from local Codex/Claude session logs, `tern_orchestrator`
  delegate state, and native `omp` transcripts — read-only, zero credentials, zero network).
- **⋯ at the top** has auto-resume, rename tabs, clean parked, the other pages (Limits, History,
  Downloads, Updates), and what the marks on delegate tabs mean.
- **Usage bar** at the bottom: what is left with each provider, read from the Usage Limits plugin
  (`../limits`) and in its order and colours: amber from 75% used, red from 90%; **out** means
  100% used. A provider that
  already has an out-of-quota heading is left out. Tap the bar for the full page.
- Work in progress and the latest result (for two minutes) show above the list; a hand-off
  shows on its own row.

## Font

On the PC the page uses [Atkinson Hyperlegible](https://www.brailleinstitute.org/freefont/) if it is
installed, else Tern's own font. Tern reads installed fonts only and ignores `@font-face` in a plugin's
CSS, so the plugin can't bring it along. To install it, select both `.ttf` files in `../showcase/fonts`,
right-click, **Install**, and restart Tern. The phone app ignores plugin CSS and keeps its own font.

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
- **Manual arming by default:** **Resume then** on an out-of-quota heading, or
  **Resume when quota is back** in one chat's **⋯**, sends `continue` 90 s after the
  provider's future reset time. **Resume now** and **Cancel resume** are in the same menu.
- **Auto-resume** in the **⋯** menu at the top (and palette:
  **Session Manager: Toggle Auto-continue on quota reset**): when turned on,
  a chat that stopped on its CLI's own quota error is sent `continue` 90 s after the
  reset. It is strict, because it types into chats by itself:
  - The error must be the chat's whole last message, in that CLI's own words, and the
    time in it must match a window the usage reading shows as used up. If they don't
    match, nothing is sent.
  - Everything is checked again right before sending. Moving the chat on yourself,
    cancelling, or switching the toggle off drops the resume.
  - Each stop is resumed once.
  - Claude and Codex chats only. Antigravity's error wording isn't known yet, and delegate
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
    **Resume now**, **Route to** or **Cancel** in its **⋯** menu. Cancel always works.
- Schedule persists in `plugin-data/inbox/resume.json` and runs while the
  desktop Tern window is open.
- A file in `plugin-data/inbox/requests/` can ask for a new agent, but only in the folder
  that holds this repo's checkout.

Tests: `node test.mjs` (needs the `luau` runner on PATH, or its path in `LUAU`)
and `node --test claude_stops.test.mjs`.

Install: `tern plugin link <this repo>\tern-plugins\sessions`
Open: palette › **Session Manager: Open Sessions**, or run `open-inbox.ps1`.
Keys (desktop): `1`–`9` jump to that session, `r` refreshes.
