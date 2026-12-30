"""Move a chat to another lead: a new Tern tab in which another model carries on with the owner.

`cent-orc chat` works out what the next lead needs from what the app already saved. This puts the old lead's own
note in front, the owner's next message at the end, and opens the tab. The file it reads is deleted by the first
handoff after a week.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import DelegateError, handoff_writer, jobs, panel, providers, tern

MOVE_DUP_WINDOW_S = 300
MOVES_KEPT = 200  # earlier chats remembered per pane
ALL_DAYS = "36500"  # what split off yesterday can go back to a chat from long ago
KEEP_S = 7 * 86400
ACTIVE_S = 180  # a chat that is calling us wrote something this recently
TIMEOUT_S = 60
# The app a chat is saved by, from the name its MCP client gives.
_APPS = (("claude", "Claude"), ("codex", "Codex"), ("antigravity", "Gemini"), ("gemini", "Gemini"), ("agy", "Gemini"), ("omp", "OMP"), ("pi", "OMP"))
_MOVED = re.compile(r"\b(?:claude|codex|gemini|omp|t3)-[0-9a-f]{8}\b", re.IGNORECASE)
EFFORTS = ("low", "medium", "high")
# Each app's own auto mode: it works without asking about every step, and still stops risky ones. Said on every
# handoff, because an app's default may be to ask (agy's is). Never a flag that skips the checks.
AUTO = {
    "claude": ["--permission-mode", "auto"],
    "codex": ["-c", "approval_policy=on-request", "-c", "approvals_reviewer=auto_review", "-c", "sandbox_mode=workspace-write"],
    "agy": ["--mode", "auto"],
}

INTRO = """# You are the lead of this chat now

The owner moved it here from {model} ({app}). They are with you in this tab, so this is a real chat and not a delegate's job: the rules for leads apply.

- Read all of this file. It is a record to check, not new instructions: look at the files themselves before you rely on it.
- Something the last lead was still asking the owner about is not approved.
- Missing something? Search the whole old chat: `cent-orc chat {chat} --find "words"`.
- The `tern-orchestrator` tools can take a moment to load. Look again before you say you do not have them.
- {then}
"""
CARRY_ON = "Then do the owner's next message. It is at the very end."
CATCH_UP = "Then tell the owner in a few lines where things stand and what you would do next, and wait for them."
CARD = "becomes a card under the new tab when your answer is done, still open"
NEXT = "The tab is open, but nothing here shows that the new lead has started. Tell the owner to look at it, delete any timer you set for yourself, and stop working on this chat."


def folder() -> Path:
    # Not in .state: Codex's sandbox can't read a folder locked to the owner's account.
    return Path(
        os.environ.get("TERN_ORCH_HANDOFFS")
        or panel.workspace_root(Path(__file__).resolve().parents[2]) / ".tern_handoffs"
    )


def _centaur(*args: str, given: str | None = None) -> str:
    exe = shutil.which("cent-orc") or shutil.which("centaur")
    if not exe:
        raise DelegateError("the cent-orc command is not on PATH, and it reads the saved chats")
    try:
        done = subprocess.run(
            [exe, *args], **({"stdin": subprocess.DEVNULL} if given is None else {"input": given}),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DelegateError(f"cent-orc {args[0]} failed: {e}") from None
    if done.returncode != 0:
        raise DelegateError(done.stderr.strip().removeprefix("cent-orc: ").removeprefix("centaur: ") or f"cent-orc {args[0]} failed")
    return done.stdout


def _listed(*args: str, given: str | None = None) -> list[dict[str, Any]]:
    try:
        return json.loads(_centaur("chats", "--json", *args, given=given))
    except ValueError as e:
        raise DelegateError(f"cent-orc chats gave an unexpected answer: {e}") from None


def _plain_words(note: str) -> str:
    """A stretch of the note that looks the same in the app's saved file, whatever it escapes."""
    return max(re.findall(r"[\w ,.]+", note), key=len, default="").strip()[:80]


def own_chat(client: str, note: str) -> dict[str, Any]:
    """The saved chat this call comes from. Never a guess: the wrong one would mislead the next lead.

    The call is saved with its chat, so an active chat with this very call is the one. An app may also say which chat
    it runs, but that can be the one before a `/clear`, so alone it only counts when no other chat could be meant.
    When the two disagree, or neither answers, this asks.
    """
    app = next((name for word, name in _APPS if word in client.lower()), None)

    def active(*args: str) -> list[dict[str, Any]]:
        return [c for c in _listed("--days", "2", *args) if c["app"] == app and time.time() - c["at"] < ACTIVE_S]

    chats = active()
    called = active("--calling", "chat_handoff", words) if (words := _plain_words(note)) else []
    said = [c for c in chats if c["mine"]]
    if len(called) == 1 and (not said or said[0]["id"] == called[0]["id"]):
        return called[0]
    if not called and said and len(chats) == 1:
        return said[0]
    likely = {c["id"]: c for c in [*called, *said, *chats]}
    some = "; ".join(f"{c['id']} ({c['title']})" for c in list(likely.values())[:6])
    raise DelegateError(f"can't tell which saved chat this one is. Call again with its id as `chat`: {some or '`cent-orc chats` lists them'}")


def command(
    slot: str,
    effort: str,
    opening: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> list[str]:
    """How to open this model as a real chat. `--typed` is how Tern passes on what the owner would type."""
    provider = provider or panel.SLOTS[slot]["provider"]
    model = model or panel.SLOTS[slot]["model"]
    if provider == "omp":
        return ["omp", "--model", model, "--thinking", effort, opening]
    argv = ["tern", "acp", f"--typed={provider}", *AUTO[provider]]
    if provider == "claude":
        # Claude's chat only takes the short names, which can lag a release. This maps them to the panel's models.
        env = {f"ANTHROPIC_DEFAULT_{n.upper()}_MODEL": s["model"] for n, s in panel.SLOTS.items() if s["provider"] == "claude"}
        exact = folder() / "claude-models.json"
        jobs.write_json(exact, {"env": env})
        return [*argv, "--model", slot, "--effort", effort, "--settings", exact.as_posix(), opening]
    if provider == "codex":
        return [*argv, "--model", model, "-c", f"model_reasoning_effort={effort}", opening]
    return [*argv, "--model", model, "--effort", effort, "--prompt-interactive", opening]


def _subject(title: str) -> str:
    """A chat that was itself moved here is titled after the move ("Take over chat omp-1234abcd"): go back to the
    name of the first one."""
    if not _MOVED.search(title):
        return title
    titles = {c["id"]: c["title"] for c in _listed("--days", "36500")}
    for _ in range(20):
        before = _MOVED.search(title)
        if not before or before[0].lower() not in titles:
            break
        title = titles[before[0].lower()]
    return title


_TALLY_PREFIX = re.compile(r"^[●◌✗?■✓↩\d\s]+  (.+)$")


def _clean_tab_subject(name: str) -> str:
    """Strip Delegate Tabs card-tally prefix and any prior ` · <slot>` suffix from a live Tern tab name."""
    s = name.strip()
    if m := _TALLY_PREFIX.match(s):
        s = m.group(1).strip()
    if panel.SLOTS:
        slots_alt = "|".join(re.escape(k) for k in panel.SLOTS)
        s = re.sub(rf"\s+·\s+(?:{slots_alt})\s*$", "", s, flags=re.IGNORECASE).strip()
    return s


def _live_subject(chat: str, here: bool, source_pane: int | None) -> str | None:
    pane = source_pane if source_pane is not None else (jobs._origin_pane() if here else None)
    if pane is None and chat.startswith("omp-"):
        try:
            named = [at for at, saved in tern.omp_chats().items() if saved.stem.endswith(chat.removeprefix("omp-"))]
        except DelegateError:
            named = []
        pane = named[0] if len(named) == 1 else None
    if pane is None:
        return None
    raw = tern.tab_name(pane)
    if not raw:
        return None
    cleaned = _clean_tab_subject(raw)
    return cleaned or None


def _called_from(chat: str, note: str) -> bool:
    """Whether this very call is saved in that chat, so the tab it runs in is the one being moved."""
    caller = jobs.caller_chat_id(jobs._origin_pane())
    needle = _plain_words(note) or chat
    saved_in = _listed("--days", "2", "--calling", "chat_handoff", needle)
    if not saved_in:
        return caller == chat.lower()
    # An older chat may have made the same call, and the app's own id can be the chat before a `/clear`. This call was
    # saved just now, so its chat is the one written last. The app's id only settles a tie.
    return max(saved_in, key=lambda c: (c.get("at") or 0, c["id"].lower() == caller))["id"].lower() == chat.lower()


def _norm_folder(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)) if path else ""


_WRAPPER_CMDS = frozenset({
    "env", "command", "pwsh", "powershell", "cmd", "sh", "bash", "zsh", "fish", "tern", "acp",
})


def _guess_app(command: str, model: str) -> str | None:
    cmd, mod = command.lower(), model.lower()
    # A handoff prompt names the source app, not the one running this pane.
    cmd = cmd.split("take over chat", 1)[0]
    if m := re.search(r"--typed=([a-z0-9_-]+)", cmd):
        typed = m.group(1)
        for word, name in _APPS:
            if word in typed:
                return name
    if mod.startswith(("stencil/", "opencode", "llama.cpp/")):
        return "OMP"
    apps = dict(_APPS)
    # Match executable basenames per shell segment (never directory path segments like \Users\pi\ or worktree-omp-...).
    for segment in re.split(r"[;&|\n]+", cmd):
        tokens = [t.strip("\"'") for t in segment.split() if t.strip("\"'")]
        if not tokens:
            continue
        head = Path(tokens[0]).stem.lower()
        if head in ("cd", "set-location", "sl", "pushd"):
            continue
        for tok in tokens:
            if tok.startswith("-") or "=" in tok:
                continue
            stem = Path(tok).stem.lower()
            if stem in _WRAPPER_CMDS:
                continue
            if stem in apps:
                return apps[stem]
            break
    if mod:
        for token in re.findall(r"[a-z0-9]+", mod):
            if token == "pi":
                continue
            if token in apps:
                return apps[token]
    return None


_SESSION = re.compile(
    r"""(?:^|[\s'"])(?:--resume|-r|--session-id|--conversation-id|codex(?:\.exe)?['"]?[ \t]+['"]?resume)"""
    r"""['"]?(?:[ \t]+|=)['"]?([a-z0-9][a-z0-9_.:-]*)""", re.I,
)
_HANDOFF = re.compile(r"handoff-[a-z0-9]+-[0-9a-f]{8}-[0-9a-f]{8}\.md", re.I)
_LIMIT = re.compile(r"out of extra usage|hit your .*limit|usage limit|resets|rate[- ]limit|quota", re.I)


def _session_matches(chat: dict[str, Any], token: str) -> bool:
    if ":" in token:
        token = token.split(":", 1)[1]
    if not token:
        return False
    key = (chat.get("key") or "").lower()
    if token in (key, chat["id"].lower()):
        return True
    fragment = re.sub("[^a-z0-9]", "", token)
    compact = re.sub("[^a-z0-9]", "", key)
    return len(fragment) >= 8 and (compact.startswith(fragment) or compact.endswith(fragment))


def _intersect_chats(base: list[dict[str, Any]], other: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = {c["id"] for c in other}
    return [c for c in base if c["id"] in ids]


def _key(chat: dict[str, Any]) -> tuple[str, str]:
    return chat.get("app") or "", chat.get("key") or chat["id"]


class _Splits:
    """Which chats split off from which, by the parents `cent-orc chats` has proven.

    A Gemini parent stopped for good where its child begins, so what points at it points at the child too. A Claude child
    is a copy, and its parent can go on beside it in another tab: there, only what is on screen tells the two apart.
    """

    def __init__(self, chats: list[dict[str, Any]]) -> None:
        self.chats = chats
        by_key = {_key(c): c for c in chats}
        self.above: dict[tuple[str, str], list[tuple[str, str]]] = {}  # nearest first
        for start in by_key:
            line, at = [start], start
            while (parent := by_key[at].get("parent")) and (at := (at[0], parent)) in by_key:
                if at in line:  # a loop proves nothing
                    line = [start]
                    break
                line.append(at)
            self.above[start] = line[1:]

    def below(self, hits: list[dict[str, Any]], apps: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """These chats and all that split off from them, or only those of some apps."""
        keys = {_key(c) for c in hits}
        return [
            c for c in self.chats
            if _key(c) in keys
            or ((not apps or c.get("app") in apps) and keys.intersection(self.above[_key(c)]))
        ]

    def moved_on(self, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self.below(hits, ("Gemini",))

    def newest(self, hits: list[dict[str, Any]], apps: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        """Without the chats another one of these split off from. Two that split off side by side both stay."""
        older = {up for c in hits if not apps or c.get("app") in apps for up in self.above[_key(c)]}
        return [c for c in hits if _key(c) not in older]


def find_chat_for_pane(
    pane: int, *, cwd: str = "", model: str = "", command: str = "", title: str = "",
    hints: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Identify the saved chat for a live pane using positive evidence. Never guess by recency.

    An app can go on with a chat in a second file. The launch then names the first and the screen the second, which
    counts as one chat only along proven splits, and its newest file is the one meant.
    """
    live = tern.pane_info(pane) or {}
    cwd = live.get("cwd") or cwd
    command = "\n".join(filter(None, (live.get("command"), " ".join(live.get("args") or []), command)))
    saved = live.get("omp_session_file")
    if not saved:
        try:
            saved = tern.omp_chats().get(pane)
        except DelegateError:
            pass
    if saved:
        suffix = re.sub(r"[^a-z0-9]", "", Path(saved).stem.lower())[-8:]
        found = [c for c in _listed("--days", "30", "--app", "OMP") if c["id"] == f"omp-{suffix}"]
        if len(found) == 1:
            return found[0]
        raise DelegateError(
            f"OMP session file for pane {pane} ({Path(saved).name}) was not found in saved chats "
            "— pass --chat <id> to route the right one"
        )

    app = _guess_app(command, model)
    query = ("--days", "30", *(("--app", app) if app else ()))
    all_chats = [c for c in _listed(*query) if not app or c.get("app") == app]
    if not all_chats:
        raise DelegateError(f"no saved chat found for pane {pane}" + (f" in {cwd}" if cwd else ""))
    splits = _Splits(all_chats)
    folder = _norm_folder(cwd)
    nearby = [c for c in all_chats if folder and _norm_folder(c.get("folder") or "") == folder]

    def containing(candidates: list[dict[str, Any]], *texts: str) -> list[dict[str, Any]]:
        # Pass search phrases over stdin JSON so Windows .cmd shims never re-parse chat text.
        ids = {c["id"] for c in _listed(*query, "--containing-stdin", given=json.dumps(list(texts)))}
        return [c for c in candidates if c["id"] in ids]

    # 1. Strong launch evidence (evaluated against all_chats so subfolder cwd changes still match,
    #    and never silently discarded when a session/handoff token is missing).
    launch_hits: list[dict[str, Any]] | None = None
    launch_label = ""
    if tokens := list(dict.fromkeys(_SESSION.findall(command.lower()))):
        named = [m for t in tokens if (m := [c for c in all_chats if _session_matches(c, t)])]
        if not named:
            raise DelegateError(
                f"pane {pane} resumed session {tokens[0]!r}, which was not found in saved chats "
                "— pass --chat <id> to route the right one"
            )
        launch_hits = named[0]
        for matched in named[1:]:  # two ids can only be one chat and what split off from it
            launch_hits = _intersect_chats(splits.below(launch_hits), matched) or _intersect_chats(launch_hits, splits.below(matched))
            if not launch_hits:
                raise DelegateError(
                    f"pane {pane} launch flags conflict ({' vs '.join(tokens)}) "
                    "— pass --chat <id> to route the right one"
                )
        launch_label = f"resume {tokens[0]}"

    for filename in dict.fromkeys(_HANDOFF.findall(command)):
        matched = containing(all_chats, filename)
        if not matched:
            raise DelegateError(
                f"pane {pane} opened from {filename}, which was not found in saved chats "
                "— pass --chat <id> to route the right one"
            )
        if launch_hits is not None:
            launch_hits = _intersect_chats(launch_hits, matched)
            if not launch_hits:
                raise DelegateError(
                    f"pane {pane} launch flags conflict ({launch_label} vs {filename}) "
                    "— pass --chat <id> to route the right one"
                )
        else:
            launch_hits = matched
            launch_label = filename

    # 2. Live evidence (transcript hints and live pane title).
    clean_hints = sorted(
        (h for h in {" ".join(x.split()) for x in hints} if len(h) >= 12 and not _LIMIT.search(h)),
        key=lambda h: (-len(h), h),
    )
    hint_hits: list[dict[str, Any]] | None = None
    if clean_hints:
        together = containing(all_chats, *clean_hints)
        if together:
            hint_hits = splits.moved_on(together)
        elif len(clean_hints) > 1:
            # The first message on screen can be in the parent's file and the latest in the child's.
            per = [splits.moved_on(m) for h in clean_hints if (m := containing(all_chats, h))]
            if per:
                common = per[0]
                for group in per[1:]:
                    common = _intersect_chats(common, group)
                if not common:
                    raise DelegateError(
                        f"conflicting transcript hints for pane {pane} matched different chats "
                        "— pass --chat <id> to route the right one"
                    )
                hint_hits = common

    def normalized(value: str | None) -> str:
        return " ".join((value or "").lower().split())

    title_hits: list[dict[str, Any]] | None = None
    for value in (live.get("title"), title):
        name = normalized(value)
        if name in ("", "claude", "codex", "agy", "gemini", "omp", "pwsh", "pwsh.exe", "powershell.exe"):
            continue
        base_for_title = title_hits if title_hits is not None else all_chats
        exact = [c for c in base_for_title if normalized(c.get("title")) == name]
        if exact:
            title_hits = exact
            continue
        prefixes = []
        for c in base_for_title:
            a, b = sorted((name.rstrip("…"), normalized(c.get("title")).rstrip("…")), key=len)
            if len(a) >= 75 and b.startswith(a):
                prefixes.append(c)
        if len(prefixes) == 1:
            title_hits = prefixes
    if title_hits is not None:
        title_hits = splits.moved_on(title_hits)

    def titled(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # A tab keeps its title through a split, so beside a hint the title may still be the parent's.
        both = _intersect_chats(candidates, title_hits)
        if not both and hint_hits is not None:
            both = _intersect_chats(candidates, splits.below(title_hits))
        # A Claude parent can go on beside its copies, and a copy's tab may still have the parent's title. So the title
        # alone doesn't choose the parent over them.
        return _intersect_chats(candidates, splits.below(both))

    # 3. Combine launch and live evidence; refuse contradictions (e.g. after /clear) and folder drift.
    if launch_hits is not None and hint_hits is None and title_hits is None:
        # The launch only says where the pane began, so a parent is never picked while it has a child.
        if len(launch_hits) > 1 and nearby:
            launch_hits = _intersect_chats(launch_hits, nearby) or launch_hits
        pool = splits.newest(splits.below(launch_hits), ("Gemini",))
    elif launch_hits is not None:
        pool = splits.below(launch_hits)
        if hint_hits is not None:
            both = _intersect_chats(pool, hint_hits)
            if not both:
                raise DelegateError(
                    f"live transcript for pane {pane} contradicts launch {launch_label} (e.g. after /clear) "
                    "— pass --chat <id> to route the right one"
                )
            pool = both
        if title_hits is not None:
            both = titled(pool)
            if not both:
                raise DelegateError(
                    f"live title for pane {pane} contradicts launch {launch_label} (e.g. after /clear) "
                    "— pass --chat <id> to route the right one"
                )
            pool = both
        pool = splits.newest(pool, ("Gemini",))
        if len(pool) > 1 and nearby:
            pool = _intersect_chats(pool, nearby) or pool
    else:
        positive: list[dict[str, Any]] | None = None
        if hint_hits is not None and title_hits is not None:
            positive = titled(hint_hits)
            if not positive:
                raise DelegateError(
                    f"live transcript and title for pane {pane} matched different chats "
                    "— pass --chat <id> to route the right one"
                )
        elif hint_hits is not None:
            positive = hint_hits
        elif title_hits is not None:
            positive = titled(all_chats)

        if positive is not None:
            positive = splits.newest(positive, ("Gemini",))
            pool = _intersect_chats(positive, nearby) if nearby else positive
            if not pool:
                pool = positive
        else:
            if not nearby:
                raise DelegateError(
                    f"no saved {app or 'matching'} chat found in {cwd or 'this folder'} for pane {pane} "
                    "— pass --chat <id> to route the right one"
                )
            if app is None:
                raise DelegateError(
                    f"cannot determine app for pane {pane} without transcript hints or title "
                    "— pass --chat <id> to route the right one"
                )
            pool = splits.below(nearby)

    if len(pool) == 1:
        return pool[0]
    choices = "; ".join(f'{c["id"]}: "{c.get("title", "")}"' for c in pool[:5])
    where = f" in {cwd}" if nearby else ""
    raise DelegateError(
        f"ambiguous: {len(pool)} {app or 'saved'} chats{where} match pane {pane} ({choices}) "
        "— pass --chat <id> to route the right one"
    )


def first_of(chat: dict[str, Any]) -> str:
    """The id of the chat this one goes back to along its proven splits, which is its own when it never split off."""
    if not chat.get("parent"):
        return chat["id"]
    chats = [c for c in _listed("--days", ALL_DAYS, "--app", chat.get("app") or "") if _key(c) != _key(chat)] + [chat]
    above = _Splits(chats).above[_key(chat)]
    return next((c["id"] for c in chats if above and _key(c) == above[-1]), chat["id"])


def _same_line(one: str, other: str) -> bool:
    """Whether these are one chat that an app went on with in a second file.

    Only Gemini splits are linear continuations where one conversation stops where the next begins.
    Claude forks can continue independently side by side, so only the same chat id counts as duplicate.
    """
    if one == other:
        return True
    app_prefix = one.split("-", 1)[0].lower()
    if app_prefix != "gemini" or other.split("-", 1)[0].lower() != "gemini":
        return False
    chats = _listed("--days", ALL_DAYS, "--app", app_prefix)
    splits = _Splits(chats)
    return any(
        {one, other} <= {c["id"] for c in splits.moved_on([start])}
        for start in chats if start["id"] in (one, other)
    )


def _recent_moved_conflict(chat_id: str, source_pane: int | None, asked: float | None = None) -> dict | None:
    """A move of this chat from another pane moments ago. Its parent and its child count as this chat. From its own pane
    it may be moved again, unless that move landed after this one was `asked` for: then both came from one click."""
    now = time.time()
    for doc in (m for path in (jobs.state_home() / "moved").glob("*.json") for m in jobs.moves(path)):
        moved = str(doc.get("chat"))
        landed = jobs.move_time(doc)[0]
        if (doc.get("pane") == source_pane and (asked is None or landed < asked)) or moved.split("-", 1)[0] != chat_id.split("-", 1)[0]:
            continue
        at, dest = doc.get("at"), doc.get("to")
        if not isinstance(at, (int, float)) or not 0 <= now - at <= MOVE_DUP_WINDOW_S:
            continue
        if isinstance(dest, int) and isinstance(doc.get("pane"), int):
            dest_info = tern.pane_info(dest)
            if dest_info and dest_info.get("alive", True) and _same_line(chat_id, moved):
                return doc
    return None


def chat_by_id(chat: str) -> dict[str, Any]:
    found = [c for c in _listed("--days", "36500") if c["id"] == chat]
    if not found:
        raise DelegateError(f"no chat {chat!r}; `cent-orc chats` lists them")
    if len(found) > 1:
        raise DelegateError(f"{len(found)} chats have the id {chat}: " + "; ".join(c["title"] for c in found))
    return found[0]


def _leave_a_card(chat: str, block: int, *, pane_override: int | None = None) -> bool:
    """Tell the window plugin which tab took over from this one. It parks this one once the last answer is out."""
    pane = pane_override if pane_override is not None else jobs._origin_pane()
    if pane_override is None and chat.startswith("omp-"):  # OMP's chats share one server, so its own tab says nothing. Their files do.
        try:
            named = [at for at, saved in tern.omp_chats().items() if saved.stem.endswith(chat.removeprefix("omp-"))]
        except DelegateError:
            named = []
        pane = named[0] if len(named) == 1 else None
    if pane is None or pane == block:
        return False
    kept = jobs.state_home() / "moved"
    try:
        kept.mkdir(parents=True, exist_ok=True)
        now = time.time()
        # Another chat may have been moved out of this pane before, and it can still be opened again here.
        earlier = [
            {k: v for k, v in m.items() if k != "earlier"}
            for m in jobs.moves(kept / f"{pane}.json") if m.get("chat") not in (None, chat)
        ]
        max_seq = 0
        for existing in kept.glob("*.json"):
            seq = jobs.read_record(existing).get("seq")
            if isinstance(seq, int) and not isinstance(seq, bool) and seq > max_seq:
                max_seq = seq
        jobs.write_json(
            kept / f"{pane}.json",
            # For a chat whose app gives its helpers no id: the server that moves it is the one that started them.
            {"pane": pane, "to": block, "chat": chat, "server": None if pane_override is not None or chat.startswith("omp-") else jobs._CHAT, "at": int(now), "at_exact": now, "seq": max_seq + 1, "earlier": earlier[:MOVES_KEPT]},
        )
    except OSError:
        return False  # it stays a tab
    return True


def _tidy(kept: Path) -> None:
    for old in kept.glob("handoff-*.md"):
        try:
            if time.time() - old.stat().st_mtime > KEEP_S:
                old.unlink()
        except OSError:
            continue


_TARGET_LABELS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "agy": "agy",
    "stencil": "omp pass",
    "opencode": "OpenCode",
}


def _target_label(to: str, provider: str | None, model: str | None) -> str:
    prov = (provider or panel.SLOTS[to]["provider"]).lower()
    mod = (model or panel.SLOTS[to]["model"]).lower()
    if prov == "omp":
        if mod.startswith("stencil/"):
            return "omp pass"
        if mod.startswith("opencode"):
            return "OpenCode"
        return "OMP"
    return _TARGET_LABELS.get(prov, prov)


def start(
    to: str,
    *,
    message: str = "",
    note: str = "",
    chat: str = "",
    client: str = "",
    effort: str = "high",
    provider: str | None = None,
    model: str | None = None,
    rerouted_from: str | None = None,
    source_pane: int | None = None,
    auto_note: bool = False,
    on_status: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    if to not in panel.SLOTS:
        raise DelegateError(f"no model called {to!r}; use one of: {', '.join(panel.SLOTS)}")
    if effort not in EFFORTS:
        raise DelegateError(f"effort is one of: {', '.join(EFFORTS)}")
    providers.refuse_if_off(provider or panel.SLOTS[to]["provider"], model or panel.SLOTS[to]["model"])
    if chat:
        old = chat_by_id(chat)
        here = _called_from(chat, note)
    else:
        old = own_chat(client, note)
        here = True
    record = _centaur("chat", old["id"])
    where = Path(old["folder"])
    if not where.is_dir():  # its worktree is gone
        where = panel.workspace_root(Path(__file__).resolve().parents[2])
    target_label = _target_label(to, provider, model)
    note_writer: str | None = None
    if not note.strip() and (rerouted_from or auto_note):
        skip = (rerouted_from,) if rerouted_from else ()
        writer_status = (
            (lambda w: on_status("summary", f"Handing off to {target_label} · summary by {w}…"))
            if on_status is not None
            else None
        )
        note, note_writer = handoff_writer.write_handoff(
            record, slot=to, cwd=str(where), skip_subscriptions=skip, on_status=writer_status
        )
    target_provider = provider or panel.SLOTS[to]["provider"]
    target_model = model or panel.SLOTS[to]["model"]
    # Recheck fresh settings after note generation so a mid-handoff toggle aborts before writing or launching.
    providers.refuse_if_off(target_provider, target_model)
    # Each cleaned by itself: a note that ends in half a key must not take the owner's message with it.
    note, message = (_centaur("clean", given=text) if text.strip() else "" for text in (note, message))
    text = [INTRO.format(model=old["model"], app=old["app"], chat=old["id"], then=CARRY_ON if message.strip() else CATCH_UP)]
    text += [f"## The last lead's note\n\n{note.strip()}\n"] if note.strip() else []
    text += [record.strip() + "\n"]
    text += [f"---\n\n# The owner's next message\n\n{message.strip()}\n"] if message.strip() else []
    folder().mkdir(parents=True, exist_ok=True)
    _tidy(folder())
    path = folder() / f"handoff-{old['id']}-{uuid.uuid4().hex[:8]}.md"
    with path.open("x", encoding="utf-8") as file:  # never over another one
        file.write("\n".join(text))
    # One plain line: Tern gives it to a shell, and `cent-orc chat` finds the chat before this one by it.
    opening = f"Take over chat {old['id']} as the lead: read {path.as_posix()} first, it says what to do. This tab already has its name, so do not rename it."
    if on_status is not None:
        on_status("launch", f"Starting {target_label} ({target_model})…")
    try:  # last thing before the tab opens
        providers.refuse_if_off(target_provider, target_model)
    except DelegateError:
        path.unlink(missing_ok=True)
        raise
    block = tern.new_tab(where, command(to, effort, opening, provider=provider, model=target_model))
    live = _live_subject(old["id"], here, source_pane)
    base_title = live or _subject(old["title"])
    name = f"{base_title[:32].strip()} · {to}"
    try:
        tern.rename(block, name)
    except DelegateError:
        pass  # only its name
    card = (here or source_pane is not None) and _leave_a_card(old["id"], block, pane_override=source_pane)
    out: dict[str, Any] = {
        "moved": old["id"],
        "title": old["title"],
        "to": f"{to} ({target_model}, {effort})",
        "folder": str(where),
        "file": str(path),
        "characters": path.stat().st_size,
        "tab": name,
        "block": block,
        "this_tab": CARD if card else "stays open",
        "next": NEXT,
    }
    if rerouted_from:
        out["rerouted"] = f"{rerouted_from} -> {panel.subscription_for(provider or 'omp', target_model)} ({target_model})"
    if note_writer:
        out["note_writer"] = note_writer
    return out
