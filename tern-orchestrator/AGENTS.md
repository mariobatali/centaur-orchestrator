# tern_orchestrator

Stdio MCP server + Tern window plugin for headless multi-model delegates (`claude`, `codex`, `agy`).

## Commands
- Test suite: `uv run pytest`
- Bootstrap Tern `settings.json`: `uv run tern-orch setup` (supports `--dry-run`)
- Zero-quota diagnostics: `uv run tern-orch doctor` (`--json` supported)
- Prune old `.state/` records: `uv run tern-orch prune --max-age-days 14` (`--dry-run` supported)

## Tern Plugin Wiring
- Link the companion plugin once (delegates as cards, `plugin/window.luau`; `tests/plugin_test.luau` runs it outside Tern): `tern plugin link <repo>\plugin`
- Windows link pointer lives at `%APPDATA%\Tern\plugins\orchestrator.path` (pointing to `<repo>\plugin`).

## Model Defaults & Contract
- Model IDs come from `../core/routes.toml` through `panel.py` (or `CENTAUR_ROUTES`). Never type one here. Each provider's default slot is in `panel.DEFAULT_SLOTS` (`medium` effort; efforts in `confirm_efforts` — above `high` on `astra`, `opus`, and `sonnet` — require owner approval and `confirm_effort=true`).
- `tern-orch quota --json` is the probe `cent-orc route` calls. Keep its keys (`available`, `session_used`, `week_used`, `reason`, `problem`) stable.
- Rules only Tern leads need live in `server.LANE_RULES` and are returned by `orchestrator_capabilities`.

## Hygiene
- `<workspace>/.tern_handoffs` (beside `centaur-orchestrator`, override via `TERN_ORCH_HANDOFFS`) holds the text of moved chats (`handover.py`), deleted by the first handoff after a week. Never commit it.
- `.state/` holds per-job transcripts (`jobs/<id>/turn-N/`) and pane records (`panes/<pane>.json`); prune inactive jobs with `tern-orch prune` (never delete active/running jobs).
- `.state/boards/<run>/` holds the live boards (`runboard.py`; the delegate's tool is `board_server.py`, the hook `badge.py`). `badge.py` runs after every tool call of every delegate: keep it to the standard library, about 50 ms, and silent on any error. A changed hook command or entry in `providers._codex_board` needs a new pinned hash in `test_runboard.py`, from Codex's own `hooks/list`.
- Delegate git worktrees live outside this repo under `<workspace>/.tern_worktrees` (beside `centaur-orchestrator`, override via `TERN_ORCH_WORKTREES`) on `tern/<id>` branches and are never auto-deleted: clean up with `git worktree remove <path>` and `git branch -d tern/<id>`.
