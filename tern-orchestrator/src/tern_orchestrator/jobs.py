"""Delegates on disk. The MCP server and the worker in the tab share only these files.

    .state/jobs/<delegate id>/
        job.json              fixed at spawn: provider, options, folders, git baseline
        turn-1/               one folder per prompt
            prompt.md (with team notes)  spec.json  stdout.log  stderr.log  (stdout-2.log for a second attempt)
            heartbeat         touched every second while the worker lives
            stop              created to ask the worker to stop
            result.json       written once, when the turn ends
            board/            how the CLI is told about the live board, new for each turn
    .state/boards/<run>/      the live board of delegates at work together (runboard.py)

Files rather than memory, so a delegate outlives the chat that started it and any chat
can pick it up.
"""

from __future__ import annotations

import ctypes
import functools
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any

from . import DelegateError, gitinfo, panel, providers, recall, runboard, teamnotes, tern

_PROJECT = Path(__file__).resolve().parents[2]
_ID = re.compile(r"[a-z]+-[0-9a-f]{6}")

STARTING_FOR = 60.0  # a tab opens PowerShell and its profile before the worker
STALE_AFTER = 15.0
MAX_TEXT = 12_000
LOCK_WAIT_S = 30.0
WORKER_FLAG = "TERN_ORCH_WORKER"
NOTES_FLAG = "TERN_ORCH_NOTES"  # the delegate's notes mode, for the commands it runs
ACTIVE = ("starting", "running")
_DAMAGED = (OSError, ValueError, LookupError, TypeError, AttributeError, ArithmeticError)  # what a broken record can raise


def state_home() -> Path:
    return Path(os.environ.get("TERN_ORCH_HOME") or _PROJECT / ".state")


@functools.lru_cache(maxsize=32)
def _restrict_acl(path: Path) -> None:
    """Replace inherited AND explicit grants with a protected, inheritable DACL."""
    if os.name != "nt":
        return
    kernel, security = ctypes.windll.kernel32, ctypes.windll.advapi32
    token, sid, descriptor = ctypes.c_void_p(), ctypes.c_wchar_p(), ctypes.c_void_p()
    try:
        if not security.OpenProcessToken(ctypes.c_void_p(-1), 8, ctypes.byref(token)):
            return
        # A restricted token also needs a sandbox capability ACE. Removing it locks
        # the harness out of its own temp directory. Only the host should set the ACL.
        if security.IsTokenRestricted(token):
            return
        size = ctypes.c_ulong()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        user = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, user, size, ctypes.byref(size)):
            return
        if not security.ConvertSidToStringSidW(
            ctypes.c_void_p.from_buffer(user), ctypes.byref(sid)
        ):
            return
        sddl = f"D:P(A;OICI;FA;;;{sid.value})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        if security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None
        ):
            # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
            security.SetFileSecurityW(str(path), 0x80000004, descriptor)
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
        if sid:
            kernel.LocalFree(sid)
        if token:
            kernel.CloseHandle(token)


def _state_dir(name: str) -> Path:
    home = state_home()
    for folder in (home, home / name):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or folder.is_junction():
            raise DelegateError(f"refusing redirected state directory: {folder}")
        _restrict_acl(folder)
    return home / name


@contextmanager
def _state_lock(name: str = "jobs"):
    """Short interprocess lock for publishing state vs pruning. OS releases on crash.

    Keep lock files outside prunable folders. Only nest in jobs -> panes order.
    """
    _state_dir(name)
    with (state_home() / f".{name}.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            # LK_LOCK looks only once a second and gives up after ten, which a busy moment can outlast.
            give_up = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= give_up:
                        raise
                    time.sleep(0.02)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # closing the file drops the lock


def worktree_home() -> Path:
    # Beside the projects, not inside this one: uv, cargo and agents all read config from
    # parent folders, and a worktree under here would pick up ours.
    return Path(os.environ.get("TERN_ORCH_WORKTREES") or panel.workspace_root(_PROJECT) / ".tern_worktrees")


def write_json(path: Path, value: Any) -> None:
    """Whole or not at all, so a reader never sees half a file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        for attempt in range(20):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:  # Windows: someone has it open right now
                if attempt == 19:
                    raise
                time.sleep(0.05)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def read_json(path: Path) -> Any | None:
    for attempt in range(20):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def read_record(path: Path) -> dict[str, Any]:
    """For what is nice to know but must not stop the work: a file that can't be read is empty."""
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _job_dir(delegate_id: str) -> Path:
    path = state_home() / "jobs" / delegate_id
    if not _ID.fullmatch(delegate_id) or not (path / "job.json").is_file():
        raise DelegateError(f"no delegate called {delegate_id!r}")
    return path


def _turns(job_dir: Path) -> list[Path]:
    return sorted(job_dir.glob("turn-*"), key=lambda p: int(p.name.removeprefix("turn-")))


def all_ids() -> list[str]:
    """Newest first."""
    dirs = [p.parent for p in (state_home() / "jobs").glob("*/job.json")]
    return [p.name for p in sorted(dirs, key=lambda p: p.stat().st_ctime, reverse=True)]


def _job_activity_time(job_dir: Path) -> float:
    """Most recent modification time across a job directory and its turns."""
    latest = 0.0
    for candidate in (job_dir, job_dir / "job.json", job_dir / "worker.heartbeat"):
        try:
            latest = max(latest, candidate.stat().st_mtime)
        except OSError:
            pass
    for turn in _turns(job_dir):
        for name in ("result.json", "heartbeat", "spec.json"):
            try:
                latest = max(latest, (turn / name).stat().st_mtime)
            except OSError:
                pass
        try:
            latest = max(latest, turn.stat().st_mtime)
        except OSError:
            pass
    return latest


def _active_job(job_dir: Path, turns: list[Path]) -> bool:
    if _worker_process_alive(job_dir):
        return True
    if turns and _turn_status(turns[-1])[0] in ACTIVE:
        return True
    return any(_live_child(turn) is not None for turn in turns)


def prune_old_state(max_age_days: int = 14, *, dry_run: bool = False) -> dict[str, Any]:
    """Remove expired inactive job directories and stale pane records under `.state/`.

    Never deletes jobs that are currently starting/running or have a live worker process.
    """
    if max_age_days < 0:
        raise ValueError("max_age_days must be >= 0")

    cutoff = time.time() - max_age_days * 86400.0
    removed_jobs: list[str] = []
    skipped_active: list[str] = []
    removed_panes: list[int] = []
    errors: list[str] = []

    jobs_root = state_home() / "jobs"
    old_panes: set[int] = set()
    if jobs_root.is_dir():
        for job_dir in sorted(jobs_root.iterdir()):
            if (
                not job_dir.is_dir()
                or not _ID.fullmatch(job_dir.name)
                or job_dir.is_symlink()
                or job_dir.is_junction()
            ):
                continue
            delegate_id = job_dir.name
            try:
                turns = _turns(job_dir)
                if _active_job(job_dir, turns):
                    skipped_active.append(delegate_id)
                    continue
                if _job_activity_time(job_dir) > cutoff:
                    continue
                with nullcontext() if dry_run else _state_lock():
                    if not job_dir.is_dir():
                        continue
                    job_meta = read_json(job_dir / "job.json") or {}
                    current = _turns(job_dir)
                    if current != turns or _active_job(job_dir, current):
                        skipped_active.append(delegate_id)
                        continue
                    if _job_activity_time(job_dir) > cutoff:
                        continue
                    if not dry_run:
                        shutil.rmtree(job_dir)
                    removed_jobs.append(delegate_id)
                    if isinstance(job_meta.get("pane"), int):
                        old_panes.add(job_meta["pane"])
            except (OSError, ValueError) as exc:
                errors.append(f"jobs/{delegate_id}: {exc}")

    panes_root = state_home() / "panes"
    if panes_root.is_dir():
        for pane_file in sorted(panes_root.glob("*.json")):
            if not pane_file.stem.isdigit():
                continue
            pane_num = int(pane_file.stem)
            try:
                with nullcontext() if dry_run else _state_lock("panes"):
                    rec = read_json(pane_file)
                    rec_id = rec.get("delegate_id") if isinstance(rec, dict) else None
                    if not isinstance(rec_id, str) or not _ID.fullmatch(rec_id):
                        continue
                    if rec_id not in removed_jobs:
                        if pane_num in old_panes or (jobs_root / rec_id).exists():
                            continue  # reused pane or a job that survived the sweep
                        if pane_file.stat().st_mtime > cutoff:
                            continue
                    if not dry_run:
                        pane_file.unlink()
                    removed_panes.append(pane_num)
            except (OSError, ValueError) as exc:
                errors.append(f"panes/{pane_file.name}: {exc}")

    return {
        "max_age_days": max_age_days,
        "dry_run": dry_run,
        "removed_jobs": removed_jobs,
        "removed_panes": removed_panes,
        "skipped_active": skipped_active,
        "errors": errors,
    }


def _one_line(text: str) -> str:
    """Safe inside a terminal title: no newlines, no escape codes."""
    return "".join(c for c in " ".join(text.split()) if c.isprintable())[:60]


def tab_label(job: dict[str, Any]) -> str:
    label = job["label"]
    if not job.get("compact"):
        return label
    # The existing Luau plugin cuts titles at 34 bytes. Stay inside that
    # boundary even for multibyte labels, without splitting a UTF-8 character.
    if len(label) <= 24 and len(label.encode()) <= 34:
        return label
    return label[:23].encode()[:31].decode(errors="ignore").rstrip() + "\u2026"


def _origin_pane() -> int | None:
    raw = os.environ.get("TERN_PANE")
    if raw and raw.strip().isdigit():
        return int(raw.strip())
    return None


def lead_pane() -> int | None:
    """The pane of the chat that is calling. All OMP chats share one MCP server, whose TERN_PANE is the first
    one's, so for OMP it is the chat that wrote to its file last: the one that just saved this very call."""
    pane = _origin_pane()
    if pane is None:
        return None
    try:
        chats = tern.omp_chats()
    except DelegateError:
        return pane
    if pane not in chats:
        return pane

    def written(at: int) -> float:
        try:
            return chats[at].stat().st_mtime
        except OSError:
            return 0.0

    return max(chats, key=lambda at: (written(at), at == pane))


_CHAT = uuid.uuid4().hex  # each chat runs its own MCP server
_BEGAN = time.time()  # when this one started


def _short_chat_id(prefix: str, raw: str) -> str | None:
    text = raw.strip().lower()
    if not text:
        return None
    if text.startswith(f"{prefix}-") and len(text.removeprefix(f"{prefix}-")) == 8:
        return text
    compact = re.sub(r"[^a-z0-9]", "", text)
    return f"{prefix}-{compact[-8:]}" if len(compact) >= 8 else None


def caller_chat_id(pane: int | None = None) -> str | None:
    """The saved chat id of the session making this call, when the app exposes it."""
    if raw := os.environ.get("CLAUDE_CODE_SESSION_ID"):
        if cid := _short_chat_id("claude", raw):
            return cid
    if raw := os.environ.get("CODEX_THREAD_ID"):
        if cid := _short_chat_id("codex", raw):
            return cid
    if pane is not None:
        try:
            saved = tern.omp_chats().get(pane)
        except DelegateError:
            saved = None
        if saved is not None:
            return _short_chat_id("omp", saved.stem)
    return None


def _claude_saved(session: str) -> bool:
    """Whether Claude has a transcript under this session id. After `--continue` it may pass on one that has none."""
    if not re.fullmatch(r"[0-9A-Za-z-]+", session):
        return False
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return any((root / "projects").glob(f"*/{session}.jsonl"))


def sure_chat_id(pane: int | None) -> str | None:
    """`caller_chat_id`, but only when it can prove that this isn't the chat that was moved out of the pane.

    Claude and Codex give the id their MCP server was started with, which is the chat before a `/clear`. So it says
    nothing about a move made while this server was already running, whatever chat was on screen then.
    """
    cid = caller_chat_id(pane)
    if cid is None or pane is None or cid.startswith("omp-"):
        return cid  # OMP's is read from its files on each call
    if _BEGAN <= move_time(read_record(state_home() / "moved" / f"{pane}.json"))[0]:
        return None
    if cid.startswith("claude-") and not _claude_saved(os.environ.get("CLAUDE_CODE_SESSION_ID", "").strip()):
        return None
    return cid


def move_time(rec: dict[str, Any]) -> tuple[float, int]:
    """Comparable timestamp for a moved-chat record: `(float_seconds, seq)`."""
    exact = rec.get("at_exact")
    at = rec.get("at")
    ts = float(exact) if isinstance(exact, (int, float)) and not isinstance(exact, bool) else (
        float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0
    )
    seq = rec.get("seq")
    return (ts, seq if isinstance(seq, int) and not isinstance(seq, bool) else 0)


def _same_chat_id(moved_chat: Any, current_chat: str | None) -> bool:
    """Whether a move record applies to `current_chat`. Unknown identity stays conservative."""
    if not current_chat or not isinstance(moved_chat, str) or not moved_chat.strip():
        return True
    return moved_chat.strip().lower() == current_chat.strip().lower()


def moves(path: Path) -> list[dict[str, Any]]:
    """Every chat known to have been moved out of one pane, from its record. The latest comes first."""
    latest = read_record(path)
    before = latest.get("earlier")
    return [m for m in (latest, *(before if isinstance(before, list) else ())) if m and isinstance(m, dict)]


def moved_to(pane: int | None, *, chat: str | None = None) -> int | None:
    """The tab that leads this pane's chat now, if the chat was moved there and that tab is still open.

    Follows only moves at or after the previous hop so `A -> B -> A` leaves `A` as the lead and marks
    `B` as moved away. When `chat` is known, only a move of that chat counts, also one from before another
    chat was moved out of the same pane.
    """
    if pane is None:
        return None
    kept = state_home() / "moved"
    first = next((m for m in moves(kept / f"{pane}.json") if _same_chat_id(m.get("chat"), chat)), {})
    to = first.get("to")
    if not isinstance(to, int) or to == pane:
        return None
    prev_time = move_time(first)
    seen, at = {pane}, pane
    while True:
        # Later on, other chats may have been moved out of that tab too. The first to leave after this one came is this one.
        after = [first] if at == pane else [m for m in moves(kept / f"{at}.json") if move_time(m) >= prev_time]
        rec = min(after, key=move_time, default={})
        to = rec.get("to")
        if not isinstance(to, int):
            break
        if to == pane:
            return None  # it came back at or after leaving
        if to in seen:
            break
        seen.add(to)
        prev_time = move_time(rec)
        at = to
    if at == pane:
        return None
    info = tern.pane_info(at)
    return at if info and info.get("alive", True) else None


def _team(pane: int | None) -> str:
    """The lead chat. Its pane outlives a restarted MCP server, so that comes first."""
    return f"{_origin_window() or ''}/{pane}" if pane is not None else _CHAT


def _lead() -> dict[str, Any]:
    """Who is calling. Saved with each turn it starts. `lead_server` only for a server that has one chat."""
    global _SHARED
    pane = lead_pane()
    chat = sure_chat_id(pane)
    _SHARED = _SHARED or (chat or "").startswith("omp-")
    return {"lead_pane": pane, "lead_chat": chat, "lead_server": None if _SHARED else _CHAT}


def _lead_of(job_dir: Path) -> dict[str, Any]:
    """Who leads that delegate: whoever started its last turn, unless that never got as far as a tab."""
    for turn in reversed(_turns(job_dir)):
        spec = read_record(turn / "spec.json")
        if spec and not read_record(turn / "result.json").get("never_opened"):
            return spec
    return {}


_SHARED = False  # OMP's chats all use one server: then an unknown id says nothing about who is calling


def _same_lead(a: dict[str, Any], b: dict[str, Any], homes: dict[Any, int | None]) -> bool:
    """Whether one chat leads both jobs. The only place that decides it for the board.

    The app's own id for the chat settles it. An app that gives none is known by its tab and the tool server it
    started, which is one per chat. A chat that was moved to another tab is still the same lead. When neither says
    who it was, it is not the same. `homes` saves asking Tern twice.
    """
    ids = a.get("lead_chat"), b.get("lead_chat")
    if all(ids):
        if ids[0] == ids[1]:
            return True
    elif a.get("lead_server") and (a["lead_server"], a.get("lead_pane")) == (b.get("lead_server"), b.get("lead_pane")):
        return True

    def home(job: dict[str, Any]) -> int | None:
        """The tab its lead was moved to, if it was."""
        pane, chat, server = job.get("lead_pane"), job.get("lead_chat"), job.get("lead_server")
        if not isinstance(pane, int):
            return None
        if (pane, chat, server) not in homes:
            if not chat and server:  # the move names the chat by an id that its app never told us
                left = moves(state_home() / "moved" / f"{pane}.json")
                chat = next((m.get("chat") for m in left if m.get("server") == server), None)
            homes[pane, job.get("lead_chat"), server] = moved_to(pane, chat=chat) if chat else None
        return homes[pane, job.get("lead_chat"), server]

    at = home(a), home(b)
    return (at[0] is not None and at[0] in (b.get("lead_pane"), at[1])) or (at[1] is not None and at[1] == a.get("lead_pane"))


def _siblings(job: dict[str, Any], lead: dict[str, Any]) -> list[tuple[Path, dict[str, Any], bool]]:
    """The other delegates on the same repo that leave notes for this one: those of the same lead tab, and those of
    the same chat, wherever it is now. The last value says whether it is surely the same chat."""
    found, homes = [], {}
    for job_dir in (state_home() / "jobs").glob("*-*"):
        other = read_record(job_dir / "job.json")
        if (
            other.get("id") not in (None, job["id"])
            and other.get("notes") in ("share", "blind")
            and other.get("repo") == job["repo"]
        ):
            same = False
            with suppress(DelegateError, *_DAMAGED):
                same = _same_lead(_lead_of(job_dir), lead, homes)
            if same or other.get("team") == job["team"]:
                found.append((job_dir, other, same))
    return found


def _team_notes(siblings: list[tuple[Path, dict[str, Any], bool]], lead: dict[str, Any], since: float = 0.0) -> list[teamnotes.Note]:
    """What this job's other delegates left behind after `since`. Never a reason not to start."""
    found: list[teamnotes.Note] = []
    oldest = max(since, time.time() - teamnotes.MAX_AGE_S)
    homes: dict[Any, int | None] = {}
    for job_dir, other, _ in siblings:
        with suppress(DelegateError, *_DAMAGED):
            found += _notes_left(job_dir, other["id"], oldest, posts=lambda spec: _same_lead(spec, lead, homes))
    return found


def _notes_left(job_dir: Path, author: str, oldest: float, live: bool = False, posts: Callable[[dict[str, Any]], bool] | None = None) -> list[teamnotes.Note]:
    """The notes that end its answers. A turn that died before it wrote any (or, with `live`, is still going)
    leaves what it had put on the board, if `posts` says so of the turn's spec."""
    found: list[teamnotes.Note] = []
    for turn in _turns(job_dir):
        result, left = turn / "result.json", []
        if done := result.is_file():
            if (at := result.stat().st_mtime) <= oldest:
                continue
            text = read_record(result).get("text")
            left = teamnotes.parse(text if isinstance(text, str) else "", author, at)
        spec = {} if left else read_record(turn / "spec.json")
        if (run := spec.get("board")) and (posts is None or posts(spec)):
            with suppress(DelegateError, *_DAMAGED):
                if not (done or live) and _turn_status(turn)[0] in ACTIVE:
                    continue  # its teammates read those on the board
                said = open_board(run).notes(author, int(turn.name.removeprefix("turn-")))
                left = [teamnotes.Note(e.at, author, e.kind, e.text) for e in said if e.at > oldest]
        found += left
    return found


# -- the live board ------------------------------------------------------------------------

_RUN = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")


def open_board(run: str) -> runboard.Board:
    if not isinstance(run, str) or not _RUN.fullmatch(run):
        raise DelegateError(f"no board called {run!r}")
    return runboard.Board(_state_dir("boards") / run, lambda: _state_lock("boards"), _at_work)


def _at_work(delegate_id: str, number: int) -> bool:
    with suppress(DelegateError, *_DAMAGED):
        last = _turns(_job_dir(delegate_id))[-1]
        return last.name == f"turn-{number}" and _turn_status(last)[0] in ACTIVE
    return False


def _live_run(job_dir: Path) -> str | None:
    """The board of a delegate that is at work."""
    with suppress(*_DAMAGED):
        last = _turns(job_dir)[-1]
        run = read_record(last / "spec.json").get("board")
        if isinstance(run, str) and _RUN.fullmatch(run) and _turn_status(last)[0] in ACTIVE:
            return run
    return None


def _run_for(job: dict[str, Any], siblings: list[tuple[Path, dict[str, Any], bool]]) -> tuple[str | None, list[str]]:
    """The board this turn belongs to, and who else is on it: that of the ones at work beside it, or a new one.
    Only for delegates that share, so a judge's or an isolated explorer's CLI is never even told that there is one.
    Never a reason not to start."""
    if job.get("notes") != "share" or job["provider"] not in providers.BOARD_PROVIDERS or os.environ.get("TERN_ORCH_BOARD") == "off":
        return None, []
    with suppress(DelegateError, *_DAMAGED):
        beside = [
            (run, d, other, same)
            for d, other, same in siblings
            if other.get("notes") == "share" and (run := _live_run(d))
        ]
        strange = {run for run, _, _, same in beside if not same}  # a doubt about one of them is a doubt about the board
        if run := next((run for run, *_ in beside if run not in strange), None):
            return run, [_mate(d, other) for its, d, other, _ in beside if its == run]
        runboard.prune(state_home() / "boards", live_runs)
        return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}", []
    return None, []


def live_runs(lead: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """The boards in use, with one of the delegates on each. `lead`: only those where it leads everyone (`_lead`)."""
    homes: dict[Any, int | None] = {}
    found: dict[str, dict[str, Any]] = {}
    others: set[str] = set()
    for job_dir in (state_home() / "jobs").glob("*-*"):
        with suppress(DelegateError, *_DAMAGED):
            if run := _live_run(job_dir):
                job = read_record(job_dir / "job.json")
                if lead is not None and not _same_lead(_lead_of(job_dir), lead, homes):
                    others.add(run)
                found[run] = job
    return {run: job for run, job in found.items() if run not in others}


def from_repo_root(delegate_id: str, key: str) -> str:
    """The same name for a file in every worktree: delegates on one repo each see it under another folder."""
    path = Path(key.strip())
    if path.is_absolute():
        with suppress(DelegateError, *_DAMAGED):
            root = gitinfo.repo_root(Path(read_record(_job_dir(delegate_id) / "job.json")["cwd"]))
            if root and path.resolve().is_relative_to(root.resolve()):
                return path.resolve().relative_to(root.resolve()).as_posix()
    return key


def board_of(delegate_id: str | None) -> str:
    """For the lead: the board that delegate is or was last on, or the only one its delegates are using now."""
    if delegate_id:
        last, me = _lead_of(_job_dir(delegate_id)), _lead()
        run = last.get("board")  # of the same turn as the lead
        if not _same_lead(last, me, {}) or (run in live_runs() and run not in live_runs(me)):
            raise DelegateError(f"{delegate_id} works for another chat, and a board is only for the chat that leads it")
        if run:
            return run
        raise DelegateError(f"{delegate_id} has no board: judges, blind explorers and omp delegates work without one")
    runs = live_runs(_lead())
    if len(runs) == 1:
        return next(iter(runs))
    if not runs:
        raise DelegateError("no delegate of this chat is at work with a board; name one with delegate_id to read an older board")
    raise DelegateError("delegates are at work in several repos, so say whose board: " + ", ".join(j["id"] for j in runs.values()))


def mates(run: str, but: str = "") -> list[str]:
    """Who else is at work on that board, for a delegate or the lead to read."""
    found = []
    for job_dir in sorted((state_home() / "jobs").glob("*-*")):
        if job_dir.name != but and _live_run(job_dir) == run:
            found.append(_mate(job_dir, read_record(job_dir / "job.json")))
    return found


def _mate(job_dir: Path, job: dict[str, Any]) -> str:
    tree = job.get("worktree")
    branch = tree.get("branch") if isinstance(tree, dict) else None
    where = f", branch {branch}" if branch else ", read-only" if job.get("access") == "read" else ""
    return f"{job_dir.name} ({runboard.clean(job.get('label'))}{where})"


def board_link(job: dict[str, Any], run: str | None, number: int) -> providers.BoardLink | None:
    if not run:
        return None
    python, home = Path(sys.executable).as_posix(), state_home().resolve().as_posix()
    link = providers.BoardLink(
        server=(python, "-I", "-m", "tern_orchestrator.board_server", home, run, job["id"], str(number)),
        badge=(python, "-I", "-S", Path(__file__).with_name("badge.py").as_posix(), job["provider"], f"{home}/boards/{run}", job["id"]),
        folder=str(state_home().resolve() / "jobs" / job["id"] / f"turn-{number}" / "board"),
    )
    return link if providers.can_use_board(job["provider"], link) else None


def board() -> dict[str, list[Any]]:
    """Who works where, and what they noted, for `cent-orc status` and `cent-orc brief`. A delegate that must not
    be influenced gets no notes this way either, and one that shares has those meant for it in its brief."""
    delegate = NOTES_FLAG in os.environ
    agents, notes, oldest = [], [], time.time() - teamnotes.MAX_AGE_S
    for job_dir in (state_home() / "jobs").glob("*-*"):
        try:
            job, turns = read_record(job_dir / "job.json"), _turns(job_dir)
            if not (job.get("id") and turns):
                continue
            state, _ = _turn_status(turns[-1])
            signs = [p for p in (turns[-1], turns[-1] / "heartbeat", turns[-1] / "result.json") if p.exists()]
            at = max(p.stat().st_mtime for p in signs)
            if state not in ACTIVE and at < oldest:
                continue
            agents.append({
                "app": "Tern",
                "name": job["label"],
                "model": f"{job['model']} {job['effort']}",
                "folder": job["cwd"],
                "state": "working" if state in ACTIVE else {"completed": "done", "stopped": "stopped"}.get(state, "failed"),
                "at": at,
            })
            if job.get("notes") in ("share", "blind") and not delegate:
                notes += [
                    {"app": "Tern", "author": n.author, "kind": n.kind, "text": n.text, "folder": job["cwd"], "at": n.at}
                    for n in _notes_left(job_dir, job["id"], oldest, live=True)
                ]
        except (OSError, ValueError, LookupError, TypeError, AttributeError):  # one damaged record
            continue
    return {"agents": agents, "notes": notes, "sessions": _sessions()}


def _sessions() -> list[str]:
    """The apps' own ids of delegates' chats, so `cent-orc chats` can leave them out."""
    found = set()
    for path in (state_home() / "jobs").glob("*-*/turn-*/*.json"):
        if path.name in ("spec.json", "result.json") and (session := read_record(path).get("session_id")):
            found.add(str(session))
    for path in (state_home() / "jobs").glob("agy-*/turn-*/stdout.log"):  # agy names its chat itself, in its first line
        if not (path.parent / "result.json").exists():
            with suppress(OSError), path.open(encoding="utf-8", errors="replace") as file:
                found.update(re.findall(r'"conversation_id":\s*"([^"]+)"', file.readline(4096)))
    return sorted(found)


def _origin_window() -> str | None:
    if "TERN_WINDOW_KEY" in os.environ:
        return os.environ["TERN_WINDOW_KEY"]
    return None


def pane_record_path(pane: int) -> Path:
    return state_home() / "panes" / f"{pane}.json"


def write_pane_record(
    job: dict[str, Any],
    pane: int,
    *,
    status: str,
    turn: int,
    worker_pid: int | None = None,
    worker_gen: str | None = None,
) -> None:
    """Small per-pane index read by the Tern window plugin to attach & label delegate tabs."""
    path = pane_record_path(pane)
    with _state_lock("panes"):
        previous = read_json(path)
        if isinstance(previous, dict) and previous.get("delegate_id") == job["id"]:
            old_turn = previous.get("turn", 0)
            if old_turn > turn or (
                old_turn == turn and (status == "starting" or previous.get("status") not in ACTIVE)
            ):
                return
        write_json(
            path,
            {
                "delegate_id": job["id"],
                "pane": pane,
                "parent_pane": job.get("parent_pane"),
                "parent_window": job.get("parent_window"),
                "provider": job["provider"],
                "model": job.get("model"),
                "effort": job.get("effort"),
                "label": tab_label(job),
                "status": status,
                "turn": turn,
                "worker_pid": worker_pid,
                "worker_gen": worker_gen,
                "created_at": job.get("created_at", time.time()),
            },
        )


def remove_pane_record(pane: int, delegate_id: str | None = None) -> None:
    try:
        with _state_lock("panes"):
            path = pane_record_path(pane)
            rec = read_json(path)
            if delegate_id is None or (
                isinstance(rec, dict) and rec.get("delegate_id") == delegate_id
            ):
                path.unlink(missing_ok=True)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        open_process = ctypes.windll.kernel32.OpenProcess
        open_process.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _process_birth(pid: int) -> int | None:
    """Pair PIDs with creation times so a stale child record cannot kill a reused PID."""
    if os.name != "nt":
        try:
            return Path(f"/proc/{pid}").stat().st_ctime_ns
        except OSError:
            return None
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, pid))
    if not handle:
        return None
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return times[0].value
        return None
    finally:
        kernel.CloseHandle(handle)


def _live_child(turn: Path) -> int | None:
    record = read_json(turn / "child.json")
    if not isinstance(record, dict):
        return None
    pid = record.get("pid")
    if type(pid) is not int or pid <= 1 or pid == os.getpid() or not _pid_alive(pid):
        return None
    if record.get("birth") is not None and record["birth"] == _process_birth(pid):
        return pid
    return None


def _stop_orphan(turn: Path) -> None:
    if (pid := _live_child(turn)) is not None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    check=False,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            if _live_child(turn) == pid:
                # taskkill needs WMI in environments where TerminateProcess still works.
                os.kill(pid, signal.SIGTERM)
                for _ in range(20):
                    if not _pid_alive(pid):
                        break
                    time.sleep(0.05)
        else:
            os.kill(pid, signal.SIGKILL)
        if _live_child(turn) is not None:
            raise DelegateError(f"could not stop surviving provider process {pid}")
    (turn / "child.json").unlink(missing_ok=True)


def _worker_alive(job_dir: Path) -> bool:
    return not (job_dir / "shutdown").exists() and _worker_process_alive(job_dir)


def _worker_process_alive(job_dir: Path) -> bool:
    info = read_json(job_dir / "worker.json")
    if not isinstance(info, dict) or not isinstance(info.get("pid"), int):
        return False
    if not _pid_alive(info["pid"]):
        return False
    try:
        age = time.time() - (job_dir / "worker.heartbeat").stat().st_mtime
    except FileNotFoundError:
        return False
    return age <= STALE_AFTER


# -- starting ----------------------------------------------------------------------------


class ReviewLimit(DelegateError):
    """The server adds live quota after dropping the state lock."""

    def __init__(self, provider: str, model: str | None, message: str):
        super().__init__(message)
        self.provider, self.model = provider, model


def judge_authors(notes: str, judge_of: str | None) -> list[str]:
    if judge_of is None:
        if notes == "blind":
            raise DelegateError('pass judge_of with the author families, or judge_of="none" for an isolated explorer')
        return []
    if judge_of.strip().lower() == "none":
        return []
    known = sorted({slot["family"] for slot in panel.SLOTS.values() if slot.get("family")})
    authors = list(dict.fromkeys(a.strip().lower() for a in judge_of.split(",")))
    for author in authors:
        if author not in known:
            raise DelegateError(f"unknown judge_of family {author!r}; choose from {', '.join(known)}")
    return authors


def _is_judge(job: dict[str, Any]) -> bool:
    authors = job.get("judge_of")
    if not isinstance(authors, list) or not authors:
        return False
    families = {s.get("family") for s in panel.SLOTS.values()}
    return all(isinstance(a, str) and a and a in families for a in authors)


ASK_SAME_FAMILY = "ask the owner, then pass confirm_same_family=true, or use another family"


def judge_family(provider: str, model: str | None, authors: list[str], same_family_ok: bool) -> str:
    family = panel.family_for(provider, model)
    if not family:
        raise DelegateError(f"unknown judge model {provider}/{model}; use an exact panel model")
    if family in authors and not same_family_ok:
        raise DelegateError(f"{family} wrote this change, and models of one family miss the same things: {ASK_SAME_FAMILY}")
    return family


def _review(job: dict[str, Any], lead: dict[str, Any], confirmed: bool, manual: bool = False) -> tuple[str, bool]:
    """Which review this is, and whether the judge's family wrote part of the change.

    Walks back by turn, since a follow-up can have a different lead.
    """
    limit = panel.REVIEW["before_asking"]
    quiet = panel.REVIEW["quiet_hours"] * 3600
    same_family_ok = manual or bool(job.get("same_family_ok"))
    family = judge_family(job["provider"], job["model"], job["judge_of"], same_family_ok)
    reviews, writers, homes = [], [], {}
    now = time.time()
    for folder in (state_home() / "jobs").glob("*-*"):
        other = read_record(folder / "job.json")
        if other.get("repo") != job["repo"] or other.get("id") != folder.name:
            continue
        judge = _is_judge(other)
        # What a blind helper leaves behind is a throwaway check, not part of the change.
        writer = other.get("access") == "write" and other.get("notes") != "blind"
        if not judge and not writer:
            continue
        for turn in folder.glob("turn-*"):
            with suppress(DelegateError, *_DAMAGED):
                spec = read_record(turn / "spec.json")
                at = spec["started_at"]
                if type(at) not in (float, int) or not 0 < at <= now or not _same_lead(spec, lead, homes):
                    continue
                result = read_json(turn / "result.json")
                if result is None and not (turn / "result.json").exists():
                    result = {}  # still running
                if not isinstance(result, dict) or result.get("never_opened"):
                    continue
                if judge and isinstance(spec.get("confirm_review"), bool):
                    reviews.append((at, folder.name, spec["confirm_review"], result.get("verdict")))
                if writer and family in (
                    panel.family_for(other["provider"], other.get("model")),
                    panel.family_for(other.get("original_provider"), other.get("original_model")),  # before it was moved
                ):
                    changes = result.get("changes") or {}
                    if any(changes.get(k) for k in ("diff_stat", "new_files", "modified_untracked")):
                        writers.append((at, folder.name))

    reviews.sort(key=lambda r: r[0], reverse=True)
    used, last, since, counting = 0, "", now, True
    for at, name, reset, verdict in reviews:
        if since - at >= quiet:
            break
        since = at
        if counting:
            used += 1
            counting = not reset
        if verdict and not last:
            last = f"{name}: {verdict}"
    if confirmed:
        used = 0
    if used >= limit and not manual:
        last = last or f"{reviews[0][1]}: no verdict"
        raise ReviewLimit(
            job["provider"], job["model"],
            f"{used} of {limit} reviews used; last verdict from {last}. "
            f"Ask the owner first. After they say yes, confirm_review=true opens {limit} more.",
        )
    wrote = [name for at, name in writers if at > since - quiet]
    if wrote and not same_family_ok:
        raise DelegateError(f"{wrote[0]} ({family}) changed files too: {ASK_SAME_FAMILY}")
    return f"{used + 1} of {limit}", bool(wrote) or family in job["judge_of"]


def spawn(
    provider: str,
    prompt: str,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    access: str = "write",
    worktree: bool = False,
    label: str | None = None,
    compact: bool = False,
    notes: str = "off",
    rerouted_from: str | None = None,
    judge_of: str | None = None,
    confirm_review: bool = False,
    confirm_same_family: bool = False,
) -> str:
    p = providers.get(provider)
    if notes not in teamnotes.MODES:
        raise DelegateError(f"notes must be one of {', '.join(teamnotes.MODES)}")
    model, effort = model or p.default_model, effort or p.default_effort
    authors = judge_authors(notes, judge_of)
    if judge_of is not None:
        notes = "blind"
    providers.check_options(p, model, effort, access)
    if worktree and access == "read":
        raise DelegateError(
            "worktree=True requires write access; read delegates cannot create worktrees"
        )
    folder = Path(cwd)
    if not folder.is_absolute() or not folder.is_dir():
        raise DelegateError(f"cwd must be an existing absolute folder: {cwd}")
    folder = folder.resolve()
    exe = providers.find_exe(p)
    caller = _lead()
    lead = caller["lead_pane"]

    delegate_id = f"{provider}-{secrets.token_hex(3)}"
    repo = gitinfo.repo_key(folder)
    judge = {"judge_of": authors, "same_family_ok": confirm_same_family} if authors else {}
    if judge:
        _review(dict(provider=provider, model=model, repo=repo, **judge), caller, confirm_review)
    tree = gitinfo.add_worktree(folder, worktree_home(), delegate_id) if worktree else None
    try:
        run_in = Path(tree["cwd"]) if tree else folder
        job = {
            "id": delegate_id,
            "provider": provider,
            "label": _one_line(label or prompt),
            "compact": compact,
            "model": model,
            "effort": effort,
            "access": access,
            "cwd": str(run_in),
            "worktree": tree,
            "git": gitinfo.snapshot(run_in, read_only=access == "read"),
            "parent_pane": lead,
            "parent_window": _origin_window(),
            "notes": notes,
            "team": _team(lead),
            "repo": repo,
            **judge,
            "pane": None,
            "created_at": time.time(),
            **({"rerouted_from": rerouted_from} if rerouted_from else {}),
        }
        known = recall.lines(prompt, folder) if notes == "share" else ""  # may take seconds: not under the lock
        with _state_lock():
            turn = _start_turn(job, caller, exe, prompt, number=1, resume=None, known=known, confirm_review=confirm_review)
    except Exception:
        if tree:
            gitinfo.drop_unused_worktree(tree)
        raise
    # After new_tab is invoked even an exception may mean the worker is using the tree.
    _launch_worker(job, turn)
    return delegate_id


def send(delegate_id: str, prompt: str, confirm_review: bool = False, confirm_same_family: bool = False) -> None:
    caller = _lead()  # asks Tern: not under the lock
    prior = read_record(_job_dir(delegate_id) / "job.json")
    if _is_judge(prior):
        _review(prior | ({"same_family_ok": True} if confirm_same_family else {}), caller, confirm_review)
    with _state_lock():
        job_dir = _job_dir(delegate_id)
        job = read_json(job_dir / "job.json")
        state = status(delegate_id)
        if state["status"] in ACTIVE:
            raise DelegateError(
                f"{delegate_id} is still {state['status']}; wait for it or stop it first"
            )
        if not state["session_id"]:
            raise DelegateError(
                f"{delegate_id} never got a session to resume; spawn a new delegate"
            )
        providers.refuse_if_off(job["provider"], job.get("model"))
        exe = providers.find_exe(providers.get(job["provider"]))
        if confirm_same_family and _is_judge(job):  # a yes holds for this judge's later turns too
            job["same_family_ok"] = True
            write_json(job_dir / "job.json", job)
        # Unknown means now: better to miss a note than to repeat them all.
        last = read_record(_turns(job_dir)[-1] / "spec.json").get("started_at", time.time())
        turn = _start_turn(
            job, caller, exe, prompt, number=state["turn"] + 1, resume=state["session_id"], since=last,
            confirm_review=confirm_review,
        )
    if turn is not None:
        _launch_worker(job, turn)

def reroute_delegate(
    delegate_id: str,
    provider: str,
    model: str,
    prompt: str,
    *,
    rerouted_from: str | None = None,
) -> dict[str, Any]:
    """Start the next turn of an inactive delegate on a different provider/subscription in the same worktree."""
    p = providers.get(provider)
    with _state_lock():
        job_dir = _job_dir(delegate_id)
        job = read_json(job_dir / "job.json")
        state = status(delegate_id)
        if state["status"] in ACTIVE:
            raise DelegateError(
                f"{delegate_id} is still {state['status']}; wait for it or stop it before routing"
            )
        providers.check_options(p, model, job.get("effort"), job["access"])
        exe = providers.find_exe(p)
        old_provider, old_model, old_pane = job["provider"], job.get("model"), job.get("pane")
        if _is_judge(job) and panel.family_for(provider, model) != panel.family_for(old_provider, old_model):
            judge_family(provider, model, job["judge_of"], bool(job.get("same_family_ok")))
        old_sub = rerouted_from or panel.subscription_for(old_provider, old_model)
        # Tell any idle worker from the previous provider to exit so the new tab opens cleanly.
        if _worker_alive(job_dir):
            (job_dir / "shutdown").touch()
        job.setdefault("original_provider", old_provider)
        job.setdefault("original_model", old_model)
        job["provider"] = provider
        job["model"] = model
        job["rerouted_from"] = old_sub
        write_json(job_dir / "job.json", job)
        last = read_record(_turns(job_dir)[-1] / "spec.json").get("started_at", time.time())
        turn = _start_turn(
            job, _lead_of(job_dir), exe, prompt, number=state["turn"] + 1, resume=None, since=last, force_new_worker=True
        )
    if turn is not None:
        _launch_worker(job, turn)
        if isinstance(old_pane, int) and old_pane != job.get("pane"):
            with suppress(DelegateError):
                tern.close(old_pane)
            remove_pane_record(old_pane, delegate_id)
    return status(delegate_id)


def _start_turn(
    job: dict[str, Any],
    lead: dict[str, Any],
    exe: list[str],
    prompt: str,
    number: int,
    resume: str | None,
    since: float = 0.0,
    known: str = "",
    force_new_worker: bool = False,
    confirm_review: bool = False,
) -> Path | None:
    """Publish a turn under the state lock. Return its path if a new tab is needed."""
    if not prompt.strip():
        raise DelegateError("the prompt is empty")
    review, ask = {}, ""
    if _is_judge(job):
        reviews, same_family = _review(job, lead, confirm_review, manual=force_new_worker)
        review = {"reviews": reviews, "confirm_review": confirm_review, "same_family": same_family}
        ask = "\n\n".join(["", *([teamnotes.ONE_AT_A_TIME] if same_family else []), teamnotes.ASK_VERDICT])
    job_dir = state_home() / "jobs" / job["id"]
    session = resume
    if session is None and job["provider"] in ("claude", "omp"):
        # Chosen up front so a turn that is stopped halfway can still be resumed.
        session = str(uuid.uuid4())
    session_dir = str(job_dir / "omp-sessions") if job["provider"] == "omp" else None
    build = functools.partial(
        providers.build_command,
        job["provider"],
        exe,
        cwd=job["cwd"],
        model=job["model"],
        effort=job["effort"],
        access=job["access"],
        resume=resume,
        new_session_id=session,
        session_dir=session_dir,
        in_git=job["git"] is not None,
    )
    prompt = teamnotes.without_board(prompt)  # a handoff quotes the old brief; this turn's own words come below
    mode = job.get("notes", "off")  # jobs from before there were notes
    siblings = _siblings(job, lead) if mode == "share" else []
    notes = _team_notes(siblings, lead, since)
    run, beside = _run_for(job, siblings)
    link = board_link(job, run, number)

    def compose(link: providers.BoardLink | None) -> tuple[list[str], str | None, str, int, str]:
        full, count = teamnotes.brief(prompt, notes, mode, known, beside if link else ())
        full, required = full + ask, prompt + ask
        try:
            return (*build(prompt=full, board=link), full, count, known)
        except DelegateError:  # agy's brief has to fit on a command line: the lead's own words come first
            if link:
                raise
            return (*build(prompt=required), required, 0, "")

    try:
        made = compose(link)
    except DelegateError:
        if link is None:
            raise
        link, made = None, compose(None)
    if number == 1:
        job_dir.mkdir()
    turn = job_dir / f"turn-{number}"
    try:
        turn.mkdir()  # also the lock: two chats can't start the same turn
    except FileExistsError:
        raise DelegateError(f"another chat just sent {job['id']} a prompt") from None
    if link:
        try:
            providers.write_board_files(job["provider"], link)
        except OSError:
            link, made = None, compose(None)
    argv, stdin, prompt, shared, known = made
    run = run if link else None
    (turn / "prompt.md").write_text(prompt, encoding="utf-8", newline="")
    if run:
        with suppress(DelegateError, OSError):  # the others then don't hear that it started, no more
            open_board(run).join(job["id"], number)
    reuse = (not force_new_worker) and number > 1 and _worker_alive(job_dir)
    if not reuse:
        # Revoke the old generation before making the spec visible.
        (job_dir / "worker.json").unlink(missing_ok=True)
        (job_dir / "shutdown").unlink(missing_ok=True)
        job["pane"] = None
        write_json(job_dir / "job.json", job)
    # spec.json is written atomically last: a live worker polls for this file to start turn N.
    write_json(
        turn / "spec.json",
        {
            "argv": argv,
            "exe": len(exe),
            "stdin": stdin,
            "session_id": session,
            "started_at": time.time(),
            "team_notes": shared,
            **review,
            "board": run,
            **{k: lead.get(k) for k in ("lead_pane", "lead_chat", "lead_server")},
            "earlier_notes": known.count("\n- "),
        },
    )
    if reuse:
        if isinstance(job.get("pane"), int):
            owner = read_json(job_dir / "worker.json") or {}
            write_pane_record(
                job,
                job["pane"],
                status="starting",
                turn=number,
                worker_pid=owner.get("pid"),
                worker_gen=owner.get("worker_gen"),
            )
        return None
    return turn


def _launch_worker(job: dict[str, Any], turn: Path) -> None:
    job_dir = turn.parent
    number = int(turn.name.removeprefix("turn-"))
    try:
        # -I keeps the delegate's folder off sys.path, where its json.py could shadow ours.
        worker = [sys.executable, "-I", "-m", "tern_orchestrator.worker", str(turn)]
        block_id = tern.new_tab(Path(job["cwd"]), worker)
    except Exception as e:
        with _state_lock():
            if turn.is_dir() and not (turn / "claim.json").exists():
                write_json(
                    turn / "result.json",
                    {"status": "failed", "error": f"could not open a tab: {e}", "never_opened": True},
                )
        raise
    if isinstance(block_id, int):
        with _state_lock():
            if not turn.is_dir() or _turns(job_dir)[-1] != turn or (job_dir / "shutdown").exists():
                return
            job["pane"] = block_id
            saved = read_json(job_dir / "job.json") or job  # the worker may have moved to another provider by now
            saved["pane"] = block_id
            write_json(job_dir / "job.json", saved)
            owner = read_json(job_dir / "worker.json") or {}
            state, _ = _turn_status(turn)
            write_pane_record(
                saved,
                block_id,
                status=state,
                turn=number,
                worker_pid=owner.get("pid"),
                worker_gen=owner.get("worker_gen"),
            )


# -- watching ----------------------------------------------------------------------------


def _turn_status(turn: Path) -> tuple[str, dict[str, Any]]:
    for _ in range(2):  # a result can land between the two checks, so look again
        result = read_json(turn / "result.json")
        if result is not None:
            return result["status"], result
        try:
            age = time.time() - (turn / "heartbeat").stat().st_mtime
            alive, dead = "running", age > STALE_AFTER
        except FileNotFoundError:
            spec = read_json(turn / "spec.json")
            alive = "starting"
            started = (spec or {}).get("started_at")
            if started is None:
                started = turn.stat().st_mtime
            dead = time.time() - started > STARTING_FOR
        if not dead:
            return alive, {}
    return "lost", {"error": "the worker ended without a result; its tab was probably closed"}


def shared_notes(delegate_id: str, number: int, kind: str = "team_notes") -> int:
    """How many team notes (or `earlier_notes`, from the wiki and other apps) that turn's brief carried."""
    return read_record(_job_dir(delegate_id) / f"turn-{number}" / "spec.json").get(kind) or 0


def latest_turn(delegate_id: str) -> int:
    """The number of the turn a delegate is on, or was on last."""
    job_dir = _job_dir(delegate_id)
    return int(_turns(job_dir)[-1].name.removeprefix("turn-"))


def superseded(delegate_id: str, number: int) -> Path | None:
    """That turn's folder, if a newer turn has taken its place in `status`."""
    job_dir = state_home() / "jobs" / delegate_id
    try:  # Python 3.12 raises when it may not look
        newer = (job_dir / f"turn-{number + 1}").exists()
    except OSError:
        return None
    return job_dir / f"turn-{number}" if newer else None


def turn_outcome(delegate_id: str, number: int) -> dict[str, Any]:
    """How one turn stands, whatever came after it. Cheap enough to ask every second: no logs."""
    job_dir = _job_dir(delegate_id)
    turn = job_dir / f"turn-{number}"
    state, result = _turn_status(turn)
    out = {"delegate_id": delegate_id, "turn": number, "status": state, "error": result.get("error"),
           "seconds": result.get("seconds"), "label": read_record(job_dir / "job.json").get("label") or ""}
    if state == "completed" and result.get("verdict"):
        out["verdict"] = result["verdict"]
    return out


def status(delegate_id: str, full: bool = True) -> dict[str, Any]:
    job_dir = _job_dir(delegate_id)
    job = read_json(job_dir / "job.json")
    turns = _turns(job_dir)
    turn = turns[-1]
    state, result = _turn_status(turn)
    spec = read_json(turn / "spec.json") or {}
    out: dict[str, Any] = {
        "delegate_id": delegate_id,
        "status": state,
        "turn": len(turns),
        "label": job["label"],
        "provider": job["provider"],
        "model": job["model"],
        "effort": job["effort"],
        "cwd": job["cwd"],
        "seconds": result.get("seconds")
        or round(time.time() - spec.get("started_at", time.time())),
    }
    if spec.get("reviews"):
        out["reviews"] = spec["reviews"]
    if spec.get("same_family"):
        out["same_family"] = True
    if state == "completed" and result.get("verdict"):
        out["verdict"] = result["verdict"]
    if not full:
        return out
    out["access"] = job["access"]
    out["session_id"] = result.get("session_id") or spec.get("session_id")
    if state == "lost" and not out["session_id"]:  # Codex names its session in the first event
        for name in ("stdout-2.log", "stdout.log"):  # a second attempt first
            log = turn / name
            seen = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
            if found := providers.parse_output(job["provider"], seen, 1)["session_id"]:
                out["session_id"] = found
                break
    if job.get("rerouted_from"):
        out["rerouted_from"] = job["rerouted_from"]
    if job["worktree"]:
        out["worktree"] = {k: job["worktree"][k] for k in ("path", "branch")}
        if job["worktree"]["uncommitted_left_behind"]:
            out["worktree"]["note"] = "started from HEAD; uncommitted work in the repo is not in it"
    if state in ACTIVE:
        return out
    text = result.get("text") or ""
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + f"\n… cut at {MAX_TEXT} characters; the rest is in result.json"
    out["text"] = text
    for key in ("error", "rescued", "rerouted", "transfers", "quota_stop", "handoff_file", "denied", "changes", "usage", "stderr"):
        if result.get(key):
            out[key] = result[key]
    out["files"] = str(turn)
    return out


def stop(delegate_id: str, close_tab: bool = False, patience: float = 15.0) -> dict[str, Any]:
    job_dir = _job_dir(delegate_id)
    state = status(delegate_id)
    turn = job_dir / f"turn-{state['turn']}"
    if state["status"] in ACTIVE:
        (turn / "stop").touch()
        deadline = time.time() + patience
        while state["status"] in ACTIVE and time.time() < deadline:
            time.sleep(0.3)
            state = status(delegate_id)
    if state["status"] == "lost" or not _worker_process_alive(job_dir):
        _stop_orphan(turn)
    if close_tab:
        with _state_lock("jobs"):
            latest = _turns(job_dir)[-1]
            latest_state, _ = _turn_status(latest)
            if latest != turn or latest_state in ACTIVE:
                state = status(delegate_id)
                state["tabs_closed"] = 0
                state["note"] = "still stopping, so its tab was left open; try again in a moment"
                return state
            (job_dir / "shutdown").touch()
        wait_end = time.time() + 1.0
        while _worker_process_alive(job_dir) and time.time() < wait_end:
            time.sleep(0.1)
        blocks = tern.find_blocks(delegate_id)
        for block in blocks:
            tern.close(block)
            remove_pane_record(block, delegate_id)
        job = read_json(job_dir / "job.json") or {}
        if isinstance(job.get("pane"), int):
            remove_pane_record(job["pane"], delegate_id)
        state["tabs_closed"] = len(blocks)
    return state
