"""Subscription quota probes (omp pass / OpenCode) and mid-job quota handoff writer.

When a delegate or lead chat hits quota max, this module:
  1. Probes `omp pass` (`stencil`) and OpenCode Console (`opencode`, respecting the Tern plugin's
     `opencode.json` spend budget and `~/.omp/stats.db`).
  2. Builds a bounded handoff note from the original brief, partial logs, and live worktree git diff.
  3. Authors the handoff in the order `[handoff]` in routes.toml sets:
        the subscription with the most quota left -> local Glimmer -> equivalent model on
        omp pass (`stencil`); OpenCode (`opencode`) only where the order names it and it isn't switched off
     falling back to a deterministic markdown summary if no LLM writer is reachable.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import DelegateError, panel, providers, teamnotes

GLIMMER_HEALTH_URL = "http://127.0.0.1:8080/health"
GLIMMER_BOOT_TIMEOUT_S = 45.0
HANDOFF_TIMEOUT_S = 120.0
GLIMMER_TIMEOUT_S = 180.0  # a full-length record took it 95 s at high on 2026-12-27
MAX_CONTEXT_CHARS = 40_000
GLIMMER_CONTEXT_CHARS = 22_000
AGY_CONTEXT_CHARS = 22_000  # agy takes its prompt on the command line, which Windows caps
SUBSCRIPTION_MAX_USED = 95.0  # a window this full may run out before the note is written
MAX_DIFF_CHARS = 16_000

_WRITER_SYSTEM_PROMPT = (
    "You are a technical writer summarizing an interrupted coding job into a plain Markdown "
    "handoff note. You have no tools; never call tools or run commands. Output only the Markdown handoff."
)

_HANDOFF_INSTRUCTIONS = """You are writing a concise engineering handoff note for another agent that will IMMEDIATELY continue
this exact job in the SAME working directory/git worktree because the previous subscription hit its
quota limit mid-turn.

Write plain Markdown under 400 words with these exact headings:
## Goal
## Already done on disk
## What failed or stopped
## Exact next steps

Rules:
- Be concrete: exact file paths, symbols, commands already run, and uncommitted edits seen in the diff.
- Do not repeat the whole original brief verbatim; preserve every constraint and acceptance check.
- Do not claim tests passed unless the log shows they passed.
- Output ONLY the handoff note.
"""


def _fmt_pct(value: float) -> str:
    rounded = round(value, 1)
    return f"{int(rounded)}%" if rounded == int(rounded) else f"{rounded:.1f}%"


def format_writer_label(label: str | None) -> str:
    """Turn an internal writer label (e.g. `agy:gemini-helium`) into a clean user-facing name."""
    s = (label or "").strip()
    if not s:
        return ""
    if s == "deterministic":
        return "deterministic"
    if s.startswith("glimmer:"):
        rest = s[len("glimmer:"):]
        if rest.endswith(")") and "(" in rest:
            effort = rest[rest.rfind("(") + 1 : -1].strip()
            if effort:
                return f"Glimmer ({effort})"
        return "Glimmer"
    if s.startswith("opencode:"):
        model = s[len("opencode:"):].rsplit("/", 1)[-1].strip()
        return f"{model} (OpenCode)" if model else "OpenCode"
    if s.startswith("stencil:"):
        model = s[len("stencil:"):].rsplit("/", 1)[-1].strip()
        return f"{model} (omp pass)" if model else "omp pass"
    if ":" in s:
        _, model = s.split(":", 1)
        return model.strip()
    return s


def write_status_file(
    path: Path | None,
    text: str,
    *,
    stage: str = "",
    writer: str | None = None,
) -> None:
    """Atomically write live operation status JSON; swallow OSError/ValueError so reporting never breaks ops."""
    if path is None:
        return
    tmp: Path | None = None
    payload = {
        "text": text,
        "stage": stage,
        "writer": writer,
        "at": int(time.time()),
    }
    try:
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError):
        if tmp is not None:
            with contextlib.suppress(OSError, ValueError):
                tmp.unlink()


def summarize_quota(windows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not windows:
        return None
    parts: list[str] = []
    exhausted_reasons: list[str] = []
    for w in windows:
        if w.get("expired"):
            parts.append(f"{w['label']} reset")
            continue
        piece = f"{w['label']} {_fmt_pct(w['used_percent'])} used"
        if w.get("exhausted") and w.get("resets"):
            piece += f" (resets {w['resets']})"
        parts.append(piece)
        if w.get("exhausted") and w.get("blocks_provider", True):
            exhausted_reasons.append(piece)
    return {
        "exhausted": bool(exhausted_reasons),
        "summary": ", ".join(parts),
        "exhausted_reason": "; ".join(exhausted_reasons) if exhausted_reasons else None,
        "windows": [{k: v for k, v in w.items() if k != "blocks_provider"} for w in windows],
    }


def parse_stencil_quota(raw: str | None, *, now: float | None = None) -> dict[str, Any] | None:
    """Parse `omp usage --provider stencil --json` into the standard quota summary shape."""
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    rep = next(
        (r for r in (doc.get("reports") or ()) if isinstance(r, dict) and r.get("provider") == "stencil"),
        None,
    )
    if rep is None:
        return None
    now_ts = time.time() if now is None else now
    windows: list[dict[str, Any]] = []
    for lim in rep.get("limits") or ():
        if not isinstance(lim, dict):
            continue
        wid = (lim.get("window") or {}).get("id") or (lim.get("scope") or {}).get("windowId") or lim.get("id")
        label = "5h" if wid == "5h" else "7d" if wid == "7d" else str(wid)
        amount = lim.get("amount") or {}
        if isinstance(amount.get("usedFraction"), (int, float)):
            used = max(0.0, min(100.0, float(amount["usedFraction"]) * 100.0))
        elif isinstance(amount.get("used"), (int, float)):
            used = max(0.0, min(100.0, float(amount["used"])))
        else:
            continue
        resets_ms = (lim.get("window") or {}).get("resetsAt")
        resets_s = float(resets_ms) / 1000.0 if isinstance(resets_ms, (int, float)) else None
        expired = resets_s is not None and now_ts >= resets_s
        resets_str = (
            datetime.fromtimestamp(resets_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if resets_s is not None
            else None
        )
        windows.append(
            {
                "label": label,
                "used_percent": round(used, 1),
                "remaining_percent": round(max(0.0, 100.0 - used), 1),
                "resets": resets_str,
                "expired": expired,
                "exhausted": (not expired) and used >= 100.0,
                "blocks_provider": True,
            }
        )
    return summarize_quota(windows)


def opencode_budget_path() -> Path:
    """Where the Tern quota plugin stores the owner's OpenCode spend budget."""
    if override := os.environ.get("TERN_OPENCODE_BUDGET"):
        return Path(override).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "Tern" / "plugin-data" / "quota" / "opencode.json"
    xdg = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return xdg / "tern" / "plugin-data" / "quota" / "opencode.json"


def _omp_stats_db() -> Path:
    if override := os.environ.get("OMP_STATS_DB"):
        return Path(override).expanduser()
    return Path.home() / ".omp" / "stats.db"


def read_opencode_spend(
    *,
    budget_path: Path | None = None,
    stats_db: Path | None = None,
    sync_exe: list[str] | None = None,
) -> dict[str, Any] | None:
    """OpenCode prepaid spend vs the plugin's `opencode.json` budget, or None when unconfigured."""
    bpath = budget_path or opencode_budget_path()
    if not bpath.is_file():
        return None
    try:
        doc = json.loads(bpath.read_text(encoding="utf-8"))
        budget = float(doc["budget"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if budget <= 0:
        return None
    db_path = stats_db or _omp_stats_db()
    if sync_exe and not db_path.is_file():
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                [*sync_exe, "stats", "--json"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
    spent = 0.0
    if db_path.is_file():
        try:
            with contextlib.closing(
                sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
            ) as conn:
                row = conn.execute(
                    "SELECT TOTAL(cost_total) FROM messages WHERE provider = 'opencode-zen'"
                ).fetchone()
                if row and isinstance(row[0], (int, float)):
                    spent = max(0.0, float(row[0]))
        except sqlite3.Error:
            spent = 0.0
    remaining = max(0.0, budget - spent)
    exhausted = spent >= budget
    summary = f"${spent:.2f} / ${budget:g} spent (${remaining:.2f} left)"
    return {
        "available": not exhausted,
        "quota_exhausted": exhausted,
        "budget": round(budget, 2),
        "spent": round(spent, 2),
        "remaining": round(remaining, 2),
        "reason": "exhausted" if exhausted else "ok",
        "problem": f"budget exhausted ({summary})" if exhausted else None,
        "quota": {
            "exhausted": exhausted,
            "summary": summary,
            "exhausted_reason": f"budget exhausted ({summary})" if exhausted else None,
            "windows": [],
        },
    }


def omp_subscriptions(
    exe: list[str] | None = None,
    *,
    stencil_raw: str | None = None,
    budget_path: Path | None = None,
    stats_db: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Live availability for `stencil` (omp pass) and, unless it is switched off, `opencode` (OpenCode Console)."""
    if exe is None:
        try:
            exe = providers.find_exe(providers.get("omp"))
        except DelegateError:
            return {}
    if stencil_raw is None:
        try:
            done = subprocess.run(
                [*exe, "usage", "--provider", "stencil", "--json"],
                env=providers.strip_env("omp"),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            stencil_raw = done.stdout.strip() if done.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            stencil_raw = None

    subs: dict[str, dict[str, Any]] = {}
    if (st_quota := parse_stencil_quota(stencil_raw)) is not None:
        cap = float(panel.OVERFLOW["stencil_week_max"])
        week = next((w for w in st_quota["windows"] if w["label"] == "7d"), None)
        reason, problem = "ok", None
        if st_quota["exhausted"]:
            reason, problem = "exhausted", f"quota exhausted: {st_quota['exhausted_reason']}"
        elif week is None:
            # It may be past the cap already, so nothing is moved there by itself.
            reason = "unknown"
            problem = f"7d usage unknown, so left to the owner (helpers stop at {cap:g}%)"
        elif not week["expired"] and week["used_percent"] >= cap:
            # Not empty: the rest of the week is kept for the owner's own chats.
            reason = "reserved"
            problem = (
                f"helper reserve: 7d {week['used_percent']:g}% used, helpers stop at {cap:g}% "
                "and the rest is the owner's"
            )
            st_quota = {**st_quota, "reserved_reason": problem}
        subs["stencil"] = {
            "available": reason == "ok",
            "quota_exhausted": reason == "exhausted",
            "quota": st_quota,
            "reason": reason,
            "problem": problem,
        }
    if not panel.is_off("opencode") and (oc := read_opencode_spend(budget_path=budget_path, stats_db=stats_db, sync_exe=exe)) is not None:
        subs["opencode"] = oc
    return subs


# -- context collection ------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2 - 40
    tail = limit - head - 60
    return f"{text[:head].rstrip()}\n[... {len(text) - head - tail:,} chars omitted ...]\n{text[-tail:].lstrip()}"


def _git_snapshot(cwd: str) -> str:
    parts: list[str] = []
    for label, args in (
        ("git status -s", ["git", "status", "-s"]),
        ("git diff --stat", ["git", "diff", "--stat"]),
        ("git diff", ["git", "diff"]),
    ):
        try:
            done = subprocess.run(
                args,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0 and done.stdout.strip():
            body = _clip(done.stdout.strip(), MAX_DIFF_CHARS if label == "git diff" else 4_000)
            parts.append(f"### {label}\n```\n{body}\n```")
    return "\n\n".join(parts)


def _extract_progress(provider: str, stdout_text: str) -> list[str]:
    lines: list[str] = []
    for raw in stdout_text.splitlines():
        if desc := providers.describe_event(provider, raw):
            lines.append(desc.strip())
    return lines[-40:]


def collect_turn_context(
    turn: Path,
    job: dict[str, Any],
    provider: str,
    parsed: dict[str, Any],
    stderr: str,
) -> str:
    """Gather the original brief, partial progress, error, and live worktree diff."""
    prompt_file = turn / "prompt.md"
    brief = prompt_file.read_text(encoding="utf-8", errors="replace").strip() if prompt_file.is_file() else ""
    brief = teamnotes.without_board(brief)  # whoever takes over has none
    logs: list[str] = []
    for log_path in sorted(turn.glob("stdout*.log")):
        text = log_path.read_text(encoding="utf-8", errors="replace")
        logs.extend(_extract_progress(provider, text))
    sections = [
        f"# Original brief\n\n{_clip(brief, 12_000)}",
        f"# Failure reason\n\nProvider `{provider}` (`{job.get('model')}`) stopped due to quota/rate limit:\n"
        f"- error: {parsed.get('error') or 'unknown'}\n"
        + (f"- stderr: {_clip(stderr.strip(), 1_500)}" if stderr.strip() else ""),
    ]
    if parsed.get("text"):
        sections.append(f"# Last assistant text before stop\n\n{_clip(str(parsed['text']), 4_000)}")
    if logs:
        sections.append("# Recent actions before stop\n\n" + _clip("\n".join(logs), 6_000))
    if diff_text := _git_snapshot(job["cwd"]):
        sections.append(f"# Current worktree state on disk\n\n{diff_text}")
    return _clip("\n\n".join(sections), MAX_CONTEXT_CHARS)


# -- local Glimmer bootstrap & lock ------------------------------------------------------


def _glimmer_up(url: str = GLIMMER_HEALTH_URL) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return resp.status == 200 and b"ok" in resp.read(256).lower()
    except (OSError, urllib.error.URLError, ValueError):
        return False


def _find_glimmer_launcher() -> Path | None:
    if override := os.environ.get("TERN_ORCH_GLIMMER_LAUNCHER"):
        p = Path(override)
        return p if p.is_file() else None
    if found := shutil.which("glimmer"):
        return Path(found)
    return None


def ensure_glimmer(*, timeout_s: float = GLIMMER_BOOT_TIMEOUT_S) -> bool:
    """Ensure local llama.cpp Glimmer server is up (starting it text-only if launcher exists)."""
    if _glimmer_up():
        return True
    launcher = _find_glimmer_launcher()
    if launcher is None or os.name != "nt":
        return False
    suffix = launcher.suffix.lower()
    if suffix == ".ps1":
        cmd = ["pwsh", "-NoProfile", "-File", str(launcher), "-ServerOnly", "-TextOnly"]
    elif suffix in (".cmd", ".bat"):
        cmd = ["cmd", "/c", str(launcher), "-ServerOnly", "-TextOnly"]
    else:
        cmd = [str(launcher), "-ServerOnly", "-TextOnly"]
    try:
        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return _glimmer_up()
    deadline = time.monotonic() + min(15.0, timeout_s)
    while time.monotonic() < deadline:
        if _glimmer_up():
            return True
        time.sleep(0.5)
    return _glimmer_up()


@contextlib.contextmanager
def _glimmer_lock():
    """Serialize local Glimmer handoff calls so concurrent quota hits don't thrash `-np 1`."""
    from .jobs import _state_lock

    with _state_lock("glimmer"):
        yield


# -- headless handoff generation ---------------------------------------------------------


def _run_omp_writer(
    exe: list[str],
    model: str,
    effort: str,
    prompt: str,
    cwd: str,
    *,
    timeout_s: float = HANDOFF_TIMEOUT_S,
    system_prompt: str = _WRITER_SYSTEM_PROMPT,
) -> str | None:
    argv = [
        *exe,
        "-p",
        "--mode",
        "json",
        "--no-tools",
        "--no-session",
        "--no-extensions",
        "--no-skills",
        "--no-rules",
        "--no-context-files",
        "--no-title",
        "--system-prompt",
        system_prompt,
        "--model",
        model,
        "--thinking",
        effort,
    ]
    try:
        providers.refuse_if_off("omp", model)  # any setting can name the model
    except DelegateError:
        return None
    try:
        done = subprocess.run(
            argv,
            cwd=cwd if Path(cwd).is_dir() else None,
            env=providers.strip_env("omp"),
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    parsed = providers.parse_output("omp", done.stdout, done.returncode)
    if parsed["ok"] and parsed["text"].strip():
        return parsed["text"].strip()
    return None


def subscription_writers(skip: set[str], *, slots: tuple[str, ...] | None = None) -> list[tuple[str, str]]:
    """`(provider, model)` for each subscription that can write a note, most quota left first."""
    from . import server  # server imports this module

    report = server.quota_report()
    found: list[tuple[float, str, str]] = []
    for name in slots or panel.HANDOFF.get("subscription_slots") or ():
        spec = panel.SLOTS.get(name)
        if not spec or spec["provider"] in skip:
            continue
        info = report.get(spec["provider"]) or {}
        used = max(info.get("session_used") or 0.0, info.get("week_used") or 0.0)
        if info.get("available") and used < SUBSCRIPTION_MAX_USED:
            found.append((used, spec["provider"], spec["model"]))
    return [(provider, model) for _, provider, model in sorted(found, key=lambda f: f[0])]


def _run_subscription_writer(
    provider: str, model: str, context: str, cwd: str, *, timeout_s: float = HANDOFF_TIMEOUT_S,
    system_prompt: str = _WRITER_SYSTEM_PROMPT, instructions: str = _HANDOFF_INSTRUCTIONS,
    effort: str = "medium",
) -> str | None:
    from .jobs import WORKER_FLAG

    if provider == "agy":
        context = _clip(context, AGY_CONTEXT_CHARS)
    # The first words also keep the note's own session out of `cent-orc chats`.
    prompt = f"You are a delegate. {system_prompt}\n\n{instructions}\n\n---\n\n{context}"
    where = cwd if Path(cwd).is_dir() else str(Path.cwd())
    try:
        exe = providers.find_exe(providers.get(provider))
        argv, stdin = providers.build_command(
            provider, exe, prompt, where, model=model, effort=effort, access="read", in_git=False
        )
        if provider == "claude":
            argv.append("--no-session-persistence")
        elif provider == "codex":
            argv.insert(argv.index("exec") + 1, "--ephemeral")
        done = subprocess.run(
            argv,
            cwd=where,
            env={**providers.strip_env(provider), WORKER_FLAG: "1", "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
            # Without input, an inherited stdin could keep the CLI waiting.
            **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (DelegateError, OSError, subprocess.TimeoutExpired):
        return None
    parsed = providers.parse_output(provider, done.stdout, done.returncode)
    return parsed["text"].strip() if parsed["ok"] else None


def _deterministic_handoff(context: str) -> str:
    return (
        "## Handoff (deterministic fallback — no LLM writer succeeded)\n\n"
        + _clip(context, 14_000)
    )


def write_handoff(
    context: str,
    *,
    slot: str | None = None,
    cwd: str = ".",
    subs: dict[str, dict[str, Any]] | None = None,
    exe: list[str] | None = None,
    skip_subscriptions: set[str] | tuple[str, ...] = (),
    timeout_s: float = HANDOFF_TIMEOUT_S,
    on_status: Callable[[str], None] | None = None,
) -> tuple[str, str]:
    """Generate a handoff note in the order `[handoff]` in routes.toml sets, then `deterministic`.

    Returns `(handoff_markdown, writer_label)`.
    """
    skip = {s.lower() for s in skip_subscriptions}
    handoff_cfg = panel.HANDOFF
    order = handoff_cfg.get("order") or panel.DEFAULT_HANDOFF["order"]
    glimmer_model = str(handoff_cfg.get("glimmer_model") or "llama.cpp/muse-glimmer-30b")
    glimmer_effort = str(handoff_cfg.get("glimmer_effort") or "medium")

    def emit(label: str) -> None:
        if on_status is not None:
            on_status(format_writer_label(label))

    for target in order:
        key = str(target).lower()
        if key in skip or panel.is_off(key):
            continue
        if key == "subscriptions":
            for provider, model in subscription_writers(skip):
                emit(f"{provider}:{model}")
                if text := _run_subscription_writer(provider, model, context, cwd, timeout_s=timeout_s):
                    return text, f"{provider}:{model}"
            continue
        if exe is None:  # the rest all go through omp
            try:
                exe = providers.find_exe(providers.get("omp"))
            except DelegateError:
                break
        if key in ("stencil", "opencode"):
            if subs is None:
                subs = omp_subscriptions(exe)
            info = subs.get(key)
            if not (isinstance(info, dict) and info.get("available")):
                continue
            model = panel.fallback_model_for(slot, key)
            if not model:
                continue
            emit(f"{key}:{model}")
            prompt = f"{_HANDOFF_INSTRUCTIONS}\n\n---\n\n{context}"
            if text := _run_omp_writer(exe, model, "medium", prompt, cwd, timeout_s=timeout_s):
                return text, f"{key}:{model}"
        elif key == "glimmer":
            with _glimmer_lock():
                if not ensure_glimmer():
                    continue
                emit(f"glimmer:{glimmer_model}({glimmer_effort})")
                clipped = _clip(context, GLIMMER_CONTEXT_CHARS)
                prompt = f"{_HANDOFF_INSTRUCTIONS}\n\n---\n\n{clipped}"
                if text := _run_omp_writer(
                    exe, glimmer_model, glimmer_effort, prompt, cwd, timeout_s=max(timeout_s, GLIMMER_TIMEOUT_S)
                ):
                    return text, f"glimmer:{glimmer_model}({glimmer_effort})"

    emit("deterministic")
    return _deterministic_handoff(context), "deterministic"


def build_continuation_prompt(
    original_prompt: str,
    handoff_text: str,
    *,
    from_sub: str,
    to_sub: str,
    writer: str,
) -> str:
    """Prompt sent to the next subscription continuing the job in the same folder/worktree."""
    return (
        f"[Quota failover: previous subscription `{from_sub}` hit its limit mid-turn. "
        f"You are continuing this exact job on `{to_sub}` in the SAME folder/worktree. "
        f"Handoff authored by `{writer}`. Inspect existing files/diff on disk first, do NOT redo "
        f"completed edits, finish the remaining requirements, and end with `NOTES:` as requested.]\n\n"
        f"# Handoff from interrupted attempt\n\n{handoff_text.strip()}\n\n"
        f"---\n\n# Original brief (for exact requirements)\n\n{_clip(original_prompt.strip(), 16_000)}"
    )
