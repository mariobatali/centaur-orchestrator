# Updates

A page for Tern that shows which agent apps are behind and keeps them current. It draws what
`cent-orc updates` finds, so install this repo's command first (`uv tool install -e .`).

<img src="../../docs/plugins/updates.png" width="320" alt="The page on a phone, with made-up versions: Codex has an Update button, the phone app a Download button, the rest are up to date.">

| App | What happens |
|---|---|
| Claude Code, Codex, Antigravity | Updated here with their own `update` command, every three hours or when you press the button. Codex and Antigravity only while none is running. Switching **Automatic updates** to **Off** stops it. |
| Tern on a phone | **Download**, tapped on the phone, opens the newest Android build (arm64) in its browser. Open the file to install it over the old app. |
| Tern on the computer, T3 Code | Shown only. They install their own update when you restart them. |
| OMP | Shown only when Tern installed it, because Tern updates it. |

The arrows at the top (or **R**) check again, and **Sessions** opens that page.

What is waiting comes first, then what can't be told, then what is up to date. The layout uses Tern's own elements,
because the phone app ignores `updates.css`, which only polishes the desktop.

Tern never says which version a phone runs, only whether it is older than the computer. The page
compares the device that connected last, from Tern's own log.

```sh
tern plugin link tern-plugins/updates   # then open it: palette, Updates: Open
cent-orc updates                         # the same list in any terminal or agent chat
cent-orc updates --apply                 # update everything that is behind and idle
```
