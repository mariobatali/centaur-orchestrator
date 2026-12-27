"""The few `tern` commands used: open a tab, find it again, close it."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import DelegateError

WORKER_MODULE = "tern_orchestrator.worker"


def _exe() -> str:
    path = shutil.which("tern") or os.environ.get("TERN_EXE")
    if not path:
        raise DelegateError("the tern command is not on PATH")
    return path


def _tern(*args: str) -> str:
    try:
        done = subprocess.run(
            [_exe(), *args],
            stdin=subprocess.DEVNULL,  # never the MCP server's own stdin
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise DelegateError(f"tern {args[0]} did not answer within 30s") from None
    except OSError as e:
        raise DelegateError(f"tern {args[0]} could not be started: {e}") from None
    if done.returncode != 0:
        raise DelegateError(f"tern {args[0]} failed: {(done.stderr or done.stdout).strip()}")
    return done.stdout


def new_tab(cwd: Path, argv: list[str]) -> int:
    """Open a background tab running argv, kept open after it exits. Returns its block id."""
    if " " in argv[0]:
        # Tern hands the line to PowerShell, which reads a quoted first word as a string.
        raise DelegateError(f"Tern can't start a program with a space in its path: {argv[0]}")
    out = _tern("new", "tab", "--json", "--keep-open", "--cwd", str(cwd), "--", *argv)
    try:
        block = json.loads(out)["block"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise DelegateError(f"tern new tab gave an unexpected answer ({e}): {out.strip()[:200]}") from None
    if isinstance(block, bool) or not isinstance(block, int):
        raise DelegateError(f"tern new tab gave a non-integer block id: {block!r}")
    return block


def _path_parts(arg: str) -> list[str]:
    return [p for p in re.split(r"[\\/]+", arg) if p]


def _is_turn_path(arg: str, marker: str) -> bool:
    parts = _path_parts(arg.strip("\"'"))
    return len(parts) >= 2 and parts[-2] == marker and bool(re.fullmatch(r"turn-\d+", parts[-1]))


def _tokens_match(tokens: list[str], marker: str, *, strip_semi: bool = False) -> bool:
    cleaned = [t.rstrip(";") if strip_semi else t for t in (x.strip("\"'") for x in tokens)]
    cleaned = [t.strip("\"'") for t in cleaned]
    for i in range(len(cleaned) - 2):
        if cleaned[i] == "-m" and cleaned[i + 1] == WORKER_MODULE and _is_turn_path(cleaned[i + 2], marker):
            return True
    return False


def owns_args(args: list[Any], marker: str) -> bool:
    """Whether a pane's argv is the tern_orchestrator worker for delegate `marker`.

    The worker is started as `python -I -m tern_orchestrator.worker <state>/jobs/<id>/turn-N`,
    either directly or inside a shell `-Command` / `-c` wrapper (e.g. Tern `--keep-open`).
    Require the exact `-m tern_orchestrator.worker <...>/<marker>/turn-<N>` token sequence so
    a shell or editor merely viewing that delegate's logs does not qualify.
    """
    strs = [str(a) for a in args]
    if _tokens_match(strs, marker):
        return True
    for arg in strs:
        if WORKER_MODULE in arg and marker in arg:
            try:
                split = shlex.split(arg, posix=False)
            except ValueError:
                split = arg.split()
            if _tokens_match(split, marker, strip_semi=True):
                return True
    return False


def find_blocks(marker: str) -> list[int]:
    """Ids of panes running the worker for delegate `marker`; "" lists every pane with args.

    Looked up fresh each time because ids could be reused after Tern restarts, and a stale
    one might then name somebody else's tab. Calling with "" doubles as a liveness ping.
    """
    found: list[int] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            args = node.get("args")
            # A block in a tab has an `id`. A parked one is only in the `panes` list, as `pane`.
            block = node.get("id", node.get("pane"))
            if isinstance(args, list) and block is not None:
                hit = True if marker == "" else owns_args(args, marker)
                if hit and block not in found:
                    found.append(block)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    raw = _tern("inspect", "--json")
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as e:
        raise DelegateError(f"tern inspect gave invalid JSON: {e}") from None
    walk(doc)
    return found


def inspect() -> dict[str, Any]:
    doc = json.loads(_tern("inspect", "--json"))
    if not isinstance(doc, dict):
        raise ValueError("Invalid Tern snapshot")
    return doc


def pane_info(block: int) -> dict[str, Any] | None:
    """Combine layout metadata with the process details of a live or parked pane."""
    try:
        doc = json.loads(_tern("inspect", "--json"))
    except (DelegateError, ValueError, TypeError, OSError):
        return None

    def rows(parent, field):
        values = parent.get(field) if isinstance(parent, dict) else None
        return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []

    matches = []
    tab_name = None
    for session in rows(doc, "sessions"):
        for tab in rows(session, "tabs"):
            blocks = rows(tab, "blocks")
            for item in blocks:
                if item.get("id") == block:
                    matches.append(item)
                    if len(blocks) == 1:
                        tab_name = tab.get("name")
        matches.extend(p for p in rows(session, "parked") if p.get("id") == block)
    matches.extend(p for p in rows(doc, "panes") if p.get("pane") == block)
    if not matches:
        return None

    info: dict[str, Any] = {
        "pane": block, "title": None, "cwd": None, "args": [], "command": None,
        "omp_session_file": None, "tab_name": tab_name if isinstance(tab_name, str) else None,
        "exited": False, "live": None, "alive": True,
    }
    for item in matches:
        for field in ("title", "cwd", "command", "omp_session_file"):
            value = item.get(field)
            if field == "command" and isinstance(value, list):
                value = " ".join(v for v in value if isinstance(v, str))
            if isinstance(value, str) and value.strip():
                info[field] = value
        args = item.get("args")
        if isinstance(args, list) and args and all(isinstance(v, str) for v in args):
            info["args"] = args
        if "exited" in item:
            ex = item.get("exited")
            if ex is not None and ex != "" and ex is not False:
                info["exited"] = True
        if isinstance(item.get("live"), bool):
            info["live"] = item["live"]
    info["alive"] = (info["live"] is not False) and not info["exited"]
    if not info["command"] and info["args"]:
        info["command"] = " ".join(info["args"])
    return info


def omp_chats() -> dict[int, Path]:
    """The panes OMP runs in, each with the file its chat is saved in."""
    try:
        doc = json.loads(_tern("inspect", "--json"))
    except json.JSONDecodeError as e:
        raise DelegateError(f"tern inspect gave invalid JSON: {e}") from None
    panes = doc.get("panes") if isinstance(doc, dict) else None
    return {
        p["pane"]: Path(p["omp_session_file"])
        for p in panes or []
        if isinstance(p, dict) and isinstance(p.get("pane"), int) and isinstance(p.get("omp_session_file"), str)
    }


def has_own_tab(block: int) -> bool:
    """False for a parked block, and for one that shares a tab, whose name isn't its own to change."""
    try:
        sessions = json.loads(_tern("inspect", "--json"))["sessions"]
        blocks = [[b["id"] for b in tab["blocks"]] for s in sessions for tab in s["tabs"]]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise DelegateError(f"tern inspect gave an unexpected answer ({e})") from None
    return [block] in blocks


def tab_name(block: int) -> str | None:
    """Live Tern tab name for a single-pane tab holding `block`, or None if unnamed/parked."""
    try:
        sessions = json.loads(_tern("inspect", "--json")).get("sessions") or []
    except (DelegateError, json.JSONDecodeError, TypeError, AttributeError):
        return None
    for s in sessions:
        if not isinstance(s, dict):
            continue
        for tab in s.get("tabs") or ():
            if not isinstance(tab, dict):
                continue
            blocks = [b.get("id") for b in tab.get("blocks") or () if isinstance(b, dict)]
            if blocks == [block]:
                name = tab.get("name")
                return name.strip() if isinstance(name, str) and name.strip() else None
    return None


def close(block: int) -> None:
    _tern("close", str(block))


def rename(block: str | int, name: str) -> None:
    _tern("rename", str(block), name)


def version() -> str:
    return _tern("--version").strip()
