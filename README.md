# Centaur Orchestrator (`cent-orc`): multi-agent rules, skills, and Tern MCP orchestrator

![centaur orchestrator, cent-orc for short: orchestrate claude code, codex, and gemini (agy) on flat-rate subscriptions in tern and omp](docs/social_preview.png)

**Centaur Orchestrator** (**`cent-orc`** for short) lets you orchestrate **Claude Code**, **Codex**, and **Antigravity (`agy` / Gemini)** side by side on your existing flat-rate subscriptions (**Claude Pro**, **ChatGPT Plus**, **Google AI Pro**) — primarily inside **[Tern](https://github.com/stencil-hq/tern)** on desktop and phone, and also from **OMP (`oh-my-pi`)**.

**The core** is two parts, and all you need:
- **`cent-orc` CLI** (`open_centaur/`, pure Python 3.12+ stdlib only): syncs one rulebook and skill set into every CLI's home folder, routes tasks by live quota, shows who is working on what, and hands chats off between models.
- **[`tern-orchestrator/`](./tern-orchestrator)** (`mcp>=2.3.0`): stdio MCP server + **Delegate Tabs** plugin that spawns helpers as parked Tern cards, checks quotas, keeps judges independent, shares notes, wakes leads asynchronously, and moves running chats between leads.

**Optional extras**, each off until you set it up. Nothing in the core needs them:

| Extra | What it adds | Needs |
|---|---|---|
| [`tern-plugins/`](./tern-plugins) | Pages for desktop and phone: Sessions, Usage Limits, Usage History, Updates, Downloads | Tern; Downloads also needs Tailscale |
| Private wiki (`cent-orc wiki`) | Sourced lessons in your own Markdown repo, recalled by `cent-orc brief` | A git repo of yours |
| Local screenshot check (`cent-orc sys1`) | A `$0` yes/no look before a paid one | Ollama with `gemma4:12b` |
| Machine profile (`machine.json`) | One overview over all your repos | Nothing |

![You say what you want. A lead in Tern or OMP plans the work and calls agy, codex and claude through the tern-orchestrator MCP server, which refuses work a quota can't cover. Any lead can take over another lead's chat. Builders work side by side, a model from another family judges without seeing their notes, and you have the last look. Every answer ends in notes, which reach the next lead and builders with no setup. Centaur Orchestrator also keeps one set of rules and skills, a live board and an optional wiki.](docs/overview.svg)

*Day-to-day use is in [`docs/PLAYBOOK.md`](./docs/PLAYBOOK.md). The full engineering figure, with every gate and loop, is [`docs/system_architecture.svg`](./docs/system_architecture.svg); [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) explains it.*

## On your phone
[![Five phones side by side, with made-up data: Sessions, Usage Limits, Usage History, Downloads and Updates.](docs/plugins/showcase.png)](./tern-plugins)

*The five pages in [`tern-plugins/`](./tern-plugins), drawn by Tern at a phone's size with made-up data. Each page's README has bigger pictures.*

## How it's coordinated
One lead agent plans and splits the work, builders execute in isolated git worktrees, and an independent model from another family judges the raw diff and tests at least one counterfactual. Nobody judges their own work, and delegates never see API keys (only your subscriptions). The MCP server enforces that: a judge can't come from a family that wrote the change, has to give a verdict, and after three reviews of one chat's work in a repo you decide on more.

| Host | Role | How one agent calls another |
|---|---|---|
| **Tern** *(primary)* | Desktop + phone workspace running stock `agy`, `codex`, and `claude` CLIs (leads in tabs, helpers as parked cards) | Lead calls `delegate_spawn` / `chat_handoff` on [`tern-orchestrator`](./tern-orchestrator). Checks live 5h/7d quotas, injects relevant notes, isolates worktrees, wakes the lead when done |
| **OMP** *(secondary)* | Local (`llama.cpp`) or API-key lead on Linux or Windows | Shares the same `tern-orchestrator` MCP server so a local model can lead while `agy`, `codex`, and `claude` build and judge on your subscriptions |

T3 Code support is deprecated: `cent-orc route --runtime t3` still answers, with a notice, and `cent-orc chats` still finds old T3 chats, but the rules no longer cover it.

What keeps every agent in step across apps:
- **Quota-aware routing:** `cent-orc route` picks the model, effort, and fallback for each task, skipping providers low on quota. Prepaid OpenCode is off by default (`[overflow] off` in `core/routes.toml`); switched on, it comes last, after every included subscription, and is answered with `CONFIRM`.
- **Live board (`cent-orc status` / `cent-orc brief`):** shows open branches, active agents in Tern and OMP, uncommitted files, and playtest progress — computed directly from git and app files. Works on any repo directly (`cent-orc status <dir>` or `cent-orc brief --repo <dir>`); an optional `machine.json` allowlist chooses which repos appear in the workspace-wide `cent-orc status` overview and sets each repo's `push` policy (`auto` / `ask` / `never`).
- **Per-project delegate notes (`NOTES:` — zero setup):** every delegate ends with up to 5 `fact:`, `fail:`, or `done:` lines. `tern-orchestrator` automatically scopes notes by git repo/folder and injects them into later `share` delegates on that project (no `machine.json` entry needed), filtering by branch/task relevance and protecting recent `fail:` warnings. Judges and isolated explorers stay `blind`.
- **Live board between running helpers:** helpers at work on one repo at the same time see each other's dead ends and claim pieces of work mid-turn, across Claude, Codex and Gemini. The lead can correct all of them without stopping any (`delegate_board`). Judges never get it.
- **Chat handoff:** any lead can take over another's chat across models or apps (`chat_handoff` in Tern, or `cent-orc chats` + `cent-orc chat <id>` anywhere).

## Quickstart: Tern + 3 subscriptions (primary)
1. Install **Git**, **[uv](https://docs.astral.sh/uv/)**, **Node 22+**, **[Tern](https://github.com/stencil-hq/tern)**, and the official CLIs you subscribe to (`claude`, `codex`, `agy`), signed in under their normal accounts.
2. Clone the repo and sync rules + skills:
   ```powershell
   git clone https://github.com/mariobatali/centaur-orchestrator.git
   cd centaur-orchestrator
   uv sync
   uv run cent-orc check
   uv run cent-orc bootstrap --profile example-windows
   ```
3. Wire up the Tern MCP orchestrator:
   ```powershell
   uv sync --directory tern-orchestrator
   uv run --directory tern-orchestrator tern-orch setup
   uv run --directory tern-orchestrator tern-orch doctor
   tern plugin link tern-orchestrator/plugin
   ```
4. Open a new Tern chat and ask it to `call orchestrator_capabilities` — you're ready to orchestrate across Claude, Codex, and Gemini.
5. Optional: add the pages you want.
   ```powershell
   tern plugin link tern-plugins/sessions
   tern plugin link tern-plugins/limits
   tern plugin link tern-plugins/history
   tern plugin link tern-plugins/updates
   tern plugin link tern-plugins/downloads   # needs Tailscale, see its README
   ```

**After a CLI updates**, `tern-orch doctor` says its version is untested here. `tern-orch doctor --live codex` (or `claude`, `agy`) tries it with two short real turns: launch, live board, nudge and follow-up. It uses quota, so nothing runs it by itself.

## Also: OMP on a Linux server
```bash
git clone https://github.com/mariobatali/centaur-orchestrator.git
cd centaur-orchestrator
uv sync
uv run cent-orc bootstrap --profile linux-server
```
Headless-safe: OMP rules and skills are wired when `~/.omp` or `omp` is present.

## What you get
- **One global rulebook** ([`core/FLOW.md`](./core/FLOW.md), capped at 10 KB): model routing, delegation topologies, quota rules, and the `✦ Centaur Orchestrator` dispatch header, installed inside a marked block so your own instructions stay untouched.
- **Six skills** linked into every agent ([`core/skills.json`](./core/skills.json)):
  - `ams-debate`: isolated multi-family exploration with tension-preserving synthesis before coding.
  - `ams-judge`: fresh cross-family diff/visual verification + mandatory counterfactual check (`PASS / REVISE / BACKTRACK`).
  - `playtest-round`: turns long feedback/playtest notes into a script-checked list (`cent-orc playtest`).
  - `socratic-tutor` (Jane Street), `avoid-ai-writing` (Conor Bronsdon), `extract-taste` (ibelick).
- **Tern orchestrator & plugins:** [`tern-orchestrator/`](./tern-orchestrator) (MCP server + Delegate Tabs cards) and [`tern-plugins/`](./tern-plugins) (**Sessions**, **Usage Limits**, **Usage History**, **Downloads**, **Updates**).
- **Machine profiles:** portable templates in `profiles/`; keep machine-specific paths, project lists, and private wiki pointers outside this repo in gitignored `profiles.local/<name>/` or `$CENTAUR_PROFILES_DIR/<name>/`.

## What `bootstrap` touches
| Target | What happens |
|---|---|
| `~/.claude/CLAUDE.md`, `~/.gemini/GEMINI.md`, `~/.codex/AGENTS.md`, `~/.omp/agent/AGENTS.md` | Replaces only the `<!-- CENTAUR:BEGIN … -->` … `<!-- CENTAUR:END -->` block, adding it if missing. OMP is skipped unless installed. |
| `~/.claude/skills`, `~/.gemini/config/skills`, `~/.agents/skills`, `~/.omp/agent/skills` | Links each skill (symlinks on POSIX, directory junctions on Windows). |
| `../_toolchains/skills/_repos` (or `$CENTAUR_TOOLCHAINS_ROOT`) | Clones the three upstream skill repos. |
| `~/.t3/userdata/themes` | Copies a profile's `theme/` files if both exist (deprecated, T3 Code only). |

Run `uv run cent-orc check` first to audit without writing anything.

## Make it yours
`core/FLOW.md` and `core/routes.toml` reflect the author's 3-subscription panel (**Google AI Pro + ChatGPT Plus + Claude Pro**). Fork and edit:
- `core/routes.toml` to match your models and subscriptions (then run `uv run cent-orc sync-rules`);
- **Working with the owner** in `core/FLOW.md` to match your workflow;
- `core/skills.json` to add or drop skills.

Profile lookup order: `$CENTAUR_PROFILES_DIR/<profile>` → `profiles.local/<profile>` → `profiles/<profile>`.

## Common commands
```bash
uv run cent-orc check                  # read-only audit of rules, skills, theme, and configured wiki
uv run cent-orc sync-rules             # install core/FLOW.md + profile overlay for Claude, Gemini, Codex, OMP
uv run cent-orc sync-skills [--update] # link the 6 skills (symlinks on POSIX, junctions on Windows)
uv run cent-orc route build            # resolve model, effort, and fallback using live quota
uv run cent-orc status demo            # live board for one repo (or all repos in machine.json)
uv run cent-orc brief "build cache"    # catch up inside a repo: board + recent NOTES + matching wiki
uv run cent-orc chats demo             # list saved chats on a repo across apps
uv run cent-orc chat "build cache"     # generate a clean handoff from any chat id, title words, or `last`
uv run cent-orc updates                # check Tern, OMP, Claude, Codex, and agy versions
uv run cent-orc wiki add "Key cache by toolchain." --source "demo 12ab345"
uv run cent-orc sys1 --image shot.png --noul "Is the text legible?"
```

## Repository layout
- `open_centaur/`: pure-stdlib Python package behind the `cent-orc` CLI; `centaur`, its older name, still works (module map in [`AGENTS.md`](./AGENTS.md))
- `core/`: portable `FLOW.md`, `routes.toml`, and `skills.json`
- `skills/`: the three local skills (`ams-debate`, `ams-judge`, `playtest-round`)
- [`tern-orchestrator/`](./tern-orchestrator): optional stdio MCP orchestrator (`mcp>=2.3.0`, own `pyproject.toml`) + Delegate Tabs plugin
- [`tern-plugins/`](./tern-plugins): the Sessions, Usage Limits, Usage History, Downloads, and Updates pages for Tern
- `profiles/`: `example-windows` and `linux-server` templates
- `docs/`: [`ARCHITECTURE.md`](./docs/ARCHITECTURE.md), [`PLAYBOOK.md`](./docs/PLAYBOOK.md), [`WIKI.md`](./docs/WIKI.md), SVG figures, and the banner `social_preview.png`
- `tests/`: unit tests
- `AGENTS.md` / `CLAUDE.md`: instructions for agents working on this repo

## Provider terms
It runs the official, unmodified `claude`, `codex` and `agy` apps on your own computer, under your own login, through their documented scripting modes, and never touches your login tokens. We believe that fits each provider's terms as of December 2026, but none of them has endorsed it. [What each one says, and what stays uncertain](docs/PROVIDER_TERMS.md).

## Contributing
Issues and PRs are welcome. Before opening a PR:
```bash
uv run python -m unittest discover -s tests -v
uv run --directory tern-orchestrator pytest
uv run cent-orc check
```
The tests block personal home-directory paths from shipping in rules, overlays, docs, and figures, and keep `core/FLOW.md` under 10 KB.

## Changelog
- **2.3.0**: Reviews are gated in code. `delegate_spawn` takes `judge_of`, the families that wrote the change, and refuses a judge from one of them unless the owner agrees; a judge ends with a `VERDICT:`; and after three reviews of one chat's work in a repo the owner decides on more (`[review]` in `core/routes.toml`). `tern-orch doctor --live` tries a CLI's new version. Helpers at work together share a live board. T3 Code support is deprecated. The README tells the core from the extras.
- **2.2.0**: The project is now **Centaur Orchestrator**, `cent-orc` for short: repo, docs, figures, and dispatch header. The command is `cent-orc`; `centaur` still works, and so do old clones and links. Run `uv sync` and `uv run cent-orc sync-rules` once after pulling. A repo in `machine.json` can have `aliases`.
- **2.1.0**: Enforced cross-family `--author` judge guard, spawn-time quota and `confirm_effort` gates, 1-hour worker watchdog (`TERN_ORCH_WALL_TIMEOUT_S`), sandbox-safe quota caching, nested worktree fix, and GitLab secret blocking; added the 5-layer `docs/system_architecture.svg` figure and refreshed `docs/overview.svg`.
- **2.0.0**: Tern with three subscriptions is the main way to run this; OMP and T3 Code still work and come second. Dropped the `harness-rsi` and `workspace-health` skills and the `flow:rsi` mode; `sync-skills` now unlinks skills that left the manifest. Shared `NOTES:` are filtered by task across worktrees, keep recent `fail:` lines, and lose `file:///` links. Codex helpers keep their tab titles and resume with their tools.

Earlier versions: [`CHANGELOG.md`](./CHANGELOG.md).

## License
[MIT](./LICENSE)
