# Tern plugins

Five pages for [Tern](https://github.com/stencil-hq/tern) that work on the desktop and in the phone app:

![Five phones side by side, with made-up data. Sessions: who needs you and who is out of quota. Usage Limits: how much of each subscription is used. Usage History: a cost chart per app. Downloads: files with Save buttons. Updates: which agent apps are behind.](../docs/plugins/showcase.png)

*Tern's own drawing of each page at a phone's size, with [made-up data](./showcase). The phone app can differ in small ways.*

| Folder | Page | What it shows |
|---|---|---|
| [`sessions`](./sessions) | **Sessions** | Every running agent: who needs you, who is out of quota, and resuming a chat when its limit resets. It also keeps these pages on top of the tab list |
| [`limits`](./limits) | **Usage Limits** | How much of each subscription's 5-hour and weekly limit is used, and this PC's CPU, memory and GPU |
| [`history`](./history) | **Usage History** | Cost and tokens per app and model, from the last 24 hours to everything it ever read |
| [`downloads`](./downloads) | **Downloads** | Files your agents made, with a Save button that works on a phone. Needs Tailscale |
| [`updates`](./updates) | **Updates** | Checks `cent-orc updates`, auto-updates idle CLIs, and offers a one-tap Android Tern download link |

For multi-agent delegation cards in Tern, also link the companion **Delegate Tabs** plugin in [`../tern-orchestrator/plugin`](../tern-orchestrator/plugin).

Link the ones you want, once:

```powershell
tern plugin link <this repo>\tern-plugins\sessions
tern plugin link <this repo>\tern-plugins\limits
tern plugin link <this repo>\tern-plugins\history
tern plugin link <this repo>\tern-plugins\downloads
tern plugin link <this repo>\tern-plugins\updates
tern plugin link <this repo>\tern-orchestrator\plugin
```

They need Node 22 or newer. Built and tested on Windows with Tern 1.0.4+; `limits` reads this PC's load and
Antigravity's quota through PowerShell, so those two parts are Windows only. Each works alone, but `sessions`
puts the names on the tabs: without it `limits` and `history` are called `k9s` and `btop`, which is how they get an icon.

They read what the agents' own command-line apps report or already saved on this PC. None reads a credential.
`downloads` reads only the files you send with it.

Tests: `node --test tern-plugins/history/history.test.mjs` and `node tern-plugins/sessions/test.mjs` (needs the
`luau` runner on PATH, or its path in `LUAU`). `downloads` has its own, see its README. After changing how a page looks,
redraw the pictures with `node tern-plugins/showcase/make.mjs`.
