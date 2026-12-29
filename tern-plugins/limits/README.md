# Usage Limits (Tern plugin)

How much of each subscription is used right now: Claude, Codex, Antigravity and omp pass. It has a page and a
small meter for each in the widget bar. The page also shows this PC's CPU, memory and GPU.

Each limit is one row: how much is **left** (the bar and the big figure), when it resets, and the used share the
widget bar shows. Yellow means 75% used, red 90%. The layout uses Tern's own elements because the phone app ignores
`quota.css`, which only polishes the desktop. The font is used if Atkinson Hyperlegible is installed.

<img src="../../docs/plugins/limits.png" width="320" alt="The page on a phone, with made-up numbers: Claude, Codex, Antigravity and the omp pass with 5-hour and 7-day bars and reset times, then this PC's meters.">

Open it from the palette (**Usage Limits: Open**). **Sessions** and **History** open those
plugins (`../sessions`, `../history`).
Link it once: `tern plugin link <this repo>\tern-plugins\limits`

## Where the numbers come from

Only from the vendors' own command-line apps, or logs they already wrote. It reads no credentials and calls no
vendor API itself.

| Provider | Source |
|---|---|
| omp pass | `omp usage --provider stencil --json` |
| Claude | `claude -p "/usage"`, answered locally: no turn, no tokens |
| Codex | `~/.codex` logs, through `codex_limits.mjs` |
| Antigravity | `agy usage --json`, through `agy_usage.ps1` on Windows |
| OpenCode | omp's cost log (`~/.omp/stats.db`), through `opencode_spend.mjs` |

Each is asked every 5 minutes. Another plugin can ask for a fresh reading by writing
`plugin-data/quota/refresh-request`; `sessions` does.

## OpenCode budget

OpenCode gets a card and a meter only if `plugin-data/quota/opencode.json` holds `{ "budget": 30 }`
(dollars). Reload the plugin after adding or removing the file (`tern plugin reload`). The number is
an estimate: what omp on this PC logged for `opencode-zen` models, not the account's balance. Use
from other apps or devices and `--no-session` runs are missing.

## Your own cards

Another plugin can put cards on this page, for example controls for a model you run yourself. While the page is
open (a pane whose program is `quota.usage`), write `plugin-data/quota/extra.json`:

```json
{ "at": 1798131600, "nodes": [], "toast": { "id": "1", "kind": "success", "title": "Started" } }
```

- `nodes` are `tern.ui` nodes, encoded with `tern.json.encode`. They show between the quotas and this
  PC's meters. A button without a `min` size gets one big enough for a thumb.
- `at` is `os.time()`. Cards older than 3 minutes are hidden, so write again now and then.
- `toast` is optional and shown once for each new `id`.
- A button's action that this page doesn't know is written to `plugin-data/quota/extra-action` as
  `{ "act": "...", "value": "...", "at": 1798131600 }`. Read it, then remove it, and ignore an old one. **Refresh** and opening the page send `refresh`.
- A tap on a `tabs` switch in `nodes` is written the same way: its `key` is the `act`, the tab's `id` the `value`.
  Give every node around it a `key` too.
