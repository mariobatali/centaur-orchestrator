"""One tiny real job per CLI, to see that a new version still does what the orchestrator needs.

    tern-orch doctor --live codex

It goes through the real launcher, worker and board, in a folder of its own, and costs two short turns. So it
only runs when someone asks for it. The outcome is kept per version in `.state/livecheck.json`:

    launch, answer or follow-up failed   the CLI is set aside until it changes version, passes, or `--trust` is given
    board tool failed                    that version's helpers start without the board
    nudge not shown                      only said: helpers still find the board by themselves

Whatever says nothing about the version (offline, no quota, a timeout) is reported and not kept.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from . import DelegateError, jobs, providers, tern

NAMES = ("claude", "codex", "agy")
COST = "two short real turns, about 30,000 to 200,000 tokens, most of them cached"
_TURN_S = 180
_ELSEWHERE = re.compile(
    r"(?i)\b(network|connect(?:ion|ed)?|offline|resolve|ENOTFOUND|ECONN\w+|timed? ?out|overloaded|unavailable|log ?in"
    r"|(?:un)?auth(?:enticat|oriz)\w*|rate limit|(?:HTTP|error|status|code)\W{0,3}(?:429|50[0-4]|529))\b"
)
_ASK = """Do these steps one after the other, each in a call of its own. Change nothing.
1. Read the file note.txt in this folder.
2. Use your `board` tool with op=read. A line from `lead` there holds a code word.
Then answer in exactly three lines, with nothing else:
the word in note.txt
the code word, or `none`
if a line in square brackets that starts with `[board:` was shown to you after a call, that whole line, or `none`"""


def _file() -> Path:
    return jobs.state_home() / "livecheck.json"


def verdict(name: str, version: str | None) -> dict[str, Any]:
    """`state` (passed, failed, untested) of that version, with what failed. No model call."""
    saved = jobs.read_record(_file()).get(name)
    if name not in NAMES or not version:
        return {"state": "passed"}  # nothing that could be tried
    if not isinstance(saved, dict) or saved.get("version") != version:
        return {"state": "untested", "before": saved.get("version") if isinstance(saved, dict) else None}
    return {**saved, "state": "failed" if saved.get("failed") in ("launch", "answer", "follow-up") else "passed"}


def board_works(name: str) -> bool:
    """False only while the version whose board tool failed is still the one here."""
    saved = jobs.read_record(_file()).get(name)
    if not isinstance(saved, dict) or saved.get("failed") != "board":
        return True
    from . import server  # asked only in this rare case: it starts the CLI

    return server._ask(providers.find_exe(providers.get(name)), "--version") != saved.get("version")


def save(name: str, version: str, failed: str = "", detail: str = "") -> None:
    with jobs._state_lock():
        saved = jobs.read_record(_file())
        saved[name] = {"version": version, "failed": failed, "detail": detail, "at": time.time()}
        jobs.write_json(_file(), saved)


def judge(first: dict[str, Any], second: dict[str, Any] | None, note: str, code: str, hinted: bool) -> tuple[str, str]:
    """(what failed, why) from the two turns. An empty first value: all of it worked. `?`: it can't be told."""
    for step, turn in (("launch", first), ("follow-up", second)):
        if turn is None:
            continue
        if turn.get("rerouted") or turn.get("quota_stop"):
            return "?", "it ran out of quota"
        if turn.get("status") != "completed":
            why = str(turn.get("error") or turn.get("stderr") or turn.get("status"))[:300]
            return ("?" if turn.get("status") != "failed" or _ELSEWHERE.search(why) else step), why
    text = str(first.get("text") or "")
    if note not in text:
        return "answer", f"it did not give back the word in a file: {text[:200]!r}"
    if second is not None and note not in str(second.get("text") or ""):
        return "follow-up", "it no longer knew what it had read the turn before"
    if code not in text:
        return "board", "it could not read the board"
    if "from the lead" not in text:
        return "nudge", "the hook ran, but its line was not shown to the model" if hinted else "the hook did not run"
    return "", ""


def run(name: str) -> tuple[str, str, dict[str, int]]:
    """Two real turns. (what failed, why, tokens used)"""
    p = providers.get(name)
    note, code = (f"{w}{secrets.token_hex(3)}" for w in ("pebble", "lantern"))
    before = {k: os.environ.get(k) for k in ("TERN_ORCH_HOME", "TERN_PANE")}
    # Beside the real state, so the paths the CLIs get are of the same kind. The repo is elsewhere, away from any rules file.
    home = jobs.state_home().resolve() / f"live-{secrets.token_hex(3)}"
    repo = Path(tempfile.mkdtemp(prefix="cent-orc-live-"))
    seams = tern.new_tab, tern.find_blocks, tern.close
    delegate = ""
    try:
        home.mkdir(parents=True)
        (repo / "note.txt").write_text(note + "\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        os.environ["TERN_ORCH_HOME"] = str(home)
        os.environ.pop("TERN_PANE", None)
        with (home / "worker.log").open("ab") as log:

            def hidden(cwd: Path, argv: list[str]) -> None:
                flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=flags)

            tern.new_tab, tern.find_blocks, tern.close = hidden, lambda *_: [], lambda *_: None
            delegate = jobs.spawn(name, _ASK, str(repo), p.recommended_models[-1], "low", "read", label="live check", notes="share")
            run_id = jobs.read_record(home / "jobs" / delegate / "turn-1" / "spec.json").get("board")
            if run_id:
                jobs.open_board(run_id).post("lead", 0, "fact", f"The code word is {code}")
            first, second = _wait(delegate, 1), None
            if first["status"] == "completed" and note in str(first.get("text") or ""):
                jobs.send(delegate, "Which word was in note.txt? Answer with that word only and use no tools.")
                second = _wait(delegate, 2)
            hinted = bool(run_id) and (home / "boards" / run_id / "cursors" / f"{delegate}.hint").is_file()
        failed, why = judge(first, second, note, code, hinted)
        used: dict[str, int] = {}
        for turn in filter(None, (first, second)):
            for key, value in (turn.get("usage") or {}).items():
                if type(value) is int:
                    used[key] = used.get(key, 0) + value
        return failed, why, used
    finally:
        try:
            if delegate:
                jobs.stop(delegate, close_tab=True)
        finally:
            tern.new_tab, tern.find_blocks, tern.close = seams
            for key, value in before.items():
                os.environ.pop(key, None) if value is None else os.environ.update({key: value})
            for folder in (home, repo):
                shutil.rmtree(folder, ignore_errors=True)


def _wait(delegate: str, turn: int) -> dict[str, Any]:
    end = time.time() + _TURN_S
    while time.time() < end:
        if (state := jobs.turn_outcome(delegate, turn))["status"] not in jobs.ACTIVE:
            return {**jobs.read_record(jobs.state_home() / "jobs" / delegate / f"turn-{turn}" / "result.json"), **state}
        time.sleep(0.5)
    return {"status": "running", "error": f"no answer within {_TURN_S} s"}


def check(name: str, info: dict[str, Any], trust: bool = False) -> tuple[bool, str]:
    """Try that CLI, or with `trust` take its version as good unseen. (fine, one line to print)"""
    version = info.get("version")
    if not version:
        return False, f"{name}: not tried, {info.get('problem') or 'its version is unknown'}"
    if trust:
        save(name, version, detail="trusted without a check")
        return True, f"{name}: {version} is taken as good without a check"
    if not info.get("logged_in") or info.get("quota_exhausted"):
        return False, f"{name}: not tried, {info.get('problem') or 'it is not available'}"
    try:
        failed, why, used = run(name)
    except (DelegateError, OSError, subprocess.SubprocessError) as e:
        failed, why, used = "?", str(e), {}
    cost = ", ".join(f"{v:,} {k.replace('_', ' ')}" for k, v in used.items() if v and k != "total_tokens")
    cost = f" ({cost})" if cost else ""
    if failed == "?":
        return False, f"{name}: {version} could not be tried: {why}{cost}. Nothing changed"
    save(name, version, failed, why)
    if not failed:
        return True, f"{name}: {version} works: launch, board, nudge and follow-up{cost}"
    then = {"board": "Its helpers start without the board", "nudge": "Its helpers still work and find the board themselves"}
    after = then.get(failed, f"No new helper starts on it until this passes, or you run: tern-orch doctor --live {name} --trust")
    return False, f"{name}: {version} failed at {failed}: {why}{cost}. {after}"
