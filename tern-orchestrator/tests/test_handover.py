"""chat_handoff: which chat is meant, what the next lead reads, and how its tab is opened."""

import json
import os
import time

import pytest
from test_server import call

from tern_orchestrator import DelegateError, cli, handover, jobs, panel, server, tern

SLOTS = {
    "neon": {"provider": "agy", "model": "gemini-9-neon"},
    "astra": {"provider": "codex", "model": "gpt-9-astra"},
    "opus": {"provider": "claude", "model": "claude-opus-9"},
    "sonnet": {"provider": "claude", "model": "claude-sonnet-9"},
}

NOTE = 'We "chose" the slower boss intro because the fast one hid the logo.'


def chat(name, app="Claude", ago=5, mine=False, folder="."):
    return {"id": name, "app": app, "title": f"About {name}", "model": "m", "folder": folder, "at": time.time() - ago, "mine": mine}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """Stand-ins for `centaur` and Tern. `desk.chats` is what is saved, `desk.wrote` who has the note in a tool call."""

    class Desk:
        chats = [chat("claude-1", folder=str(tmp_path))]
        wrote: list[str] = []
        asked: list[tuple] = []
        tabs: list[tuple] = []
        names: list[str] = []

    def centaur(*args, given=None):
        Desk.asked.append(args)
        if args[0] == "clean":
            assert "the record" not in given  # it is clean already, and could lose its end to half a key in the note
            return given.replace("sk-key", "[key removed]")
        if args[0] == "chat":
            return f"# Taking over: {args[1]}\nthe record ✓\n"
        return json.dumps([c for c in Desk.chats if "--calling" not in args or c["id"] in Desk.wrote])

    Desk.asked, Desk.tabs, Desk.names, Desk.wrote = [], [], [], ["claude-1"]
    monkeypatch.setenv("TERN_ORCH_HANDOFFS", str(tmp_path / "handoffs"))
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    for name in ("TERN_PANE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):  # the tests may run inside an agent's chat
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(panel, "SLOTS", SLOTS)
    monkeypatch.setattr(handover, "_centaur", centaur)
    monkeypatch.setattr(tern, "new_tab", lambda cwd, argv: Desk.tabs.append((cwd, argv)) or 7)
    monkeypatch.setattr(tern, "rename", lambda block, name: Desk.names.append(name))
    monkeypatch.setattr(tern, "tab_name", lambda block: None)
    return Desk


@pytest.fixture
def pair(desk, monkeypatch):
    old = chat("claude-11111111", ago=65)
    new = chat("claude-22222222")
    old["key"] = "12345678-1234-4321-abcd-111111111111"
    desk.chats = [new, old]
    desk.panes = {1: {"command": "claude", "cwd": "."}, 2: {"command": "claude", "cwd": "."}}
    monkeypatch.setattr(tern, "pane_info", desk.panes.get)
    monkeypatch.setattr(tern, "omp_chats", lambda: {})

    def listed(*args, given=None):
        desk.asked.append((*args, given) if given is not None else args)
        if "--containing-stdin" in args:
            needles = json.loads(given or "[]")
            assert args[:4] == ("--days", "30", "--app", "Claude") or args[:2] == ("--days", "30")
            return [c for c in desk.chats if all(t.lower() in c.get("text", "").lower() for t in needles)]
        if "--containing" not in args:
            return desk.chats
        assert args[:4] == ("--days", "30", "--app", "Claude")
        return [c for c in desk.chats if all(t in c.get("text", "") for t in args[5:])]

    monkeypatch.setattr(handover, "_listed", listed)
    return desk


def test_two_handoffs_in_one_folder(pair):
    for pane, saved, filename in (
        (1, pair.chats[1], "handoff-gemini-08dac931-b95f6f9f.md"),
        (2, pair.chats[0], "handoff-codex-abcdefab-cdefabcd.md"),
    ):
        saved["text"] = f"Take over chat as lead: read /handoffs/{filename} first"
        pair.panes[pane]["args"] = ["acp", "--typed=claude", saved["text"]]
    assert handover.find_chat_for_pane(1) == pair.chats[1]
    assert handover.find_chat_for_pane(2) == pair.chats[0]


def test_fresh_transcript_combined_then_individual(pair):
    hints = ["original request for a menu", "later answer about navigation"]
    pair.chats[1]["text"] = " ".join(hints)
    assert handover.find_chat_for_pane(1, hints=hints) == pair.chats[1]
    assert len(pair.asked) == 2
    assert handover.find_chat_for_pane(1, hints=[hints[0], "different formatting"]) == pair.chats[1]


@pytest.mark.parametrize("flag", ["--resume", "-r", "--session-id", "--conversation-id", "codex resume"])
def test_resume_key(pair, flag):
    old = pair.chats[1]
    if flag == "codex resume":
        pair.panes[1]["command"] = "codex"
        for c in pair.chats:
            c["app"] = "Codex"
    for token in (old["key"], old["key"][:8], old["id"]):
        assert handover.find_chat_for_pane(1, command=f'{flag} "{token}"') == old


def test_live_title_and_unique_truncation(pair):
    pair.panes[1]["title"] = " ABOUT   Claude-11111111 "
    assert handover.find_chat_for_pane(1) == pair.chats[1]
    pair.chats[1]["title"] = "a" * 79 + "…"
    pair.panes[1]["title"] = "a" * 90
    assert handover.find_chat_for_pane(1) == pair.chats[1]


def test_ambiguity_and_no_cross_app(pair):
    with pytest.raises(DelegateError, match="ambiguous.*claude-22222222.*claude-11111111.*--chat"):
        handover.find_chat_for_pane(1, title="Claude", command="--resume -r", hints=[
            "short", "usage limit reached", "out of extra usage", "resets tomorrow", "rate limit reached",
        ])
    assert pair.asked == [("--days", "30", "--app", "Claude")]
    pair.panes[1]["command"] = "codex"
    with pytest.raises(DelegateError, match="no saved chat"):
        handover.find_chat_for_pane(1)


def test_omp_file_precedes_other_signals(pair):
    pair.panes[1]["omp_session_file"] = "/sessions/key-dead-beef.jsonl"
    pair.chats.append(chat("omp-deadbeef", app="OMP"))
    assert handover.find_chat_for_pane(1) == pair.chats[-1]
    assert pair.asked == [("--days", "30", "--app", "OMP")]


def test_recent_move_and_explicit_override(pair, monkeypatch, capsys):
    old = pair.chats[1]
    pair.panes[1]["title"] = old["title"]
    pair.panes[9] = {"pane": 9}
    assert handover._leave_a_card(old["id"], 9, pane_override=2)
    args = ["reroute", "--pane", "1", "--to", "codex", "--json"]
    assert cli.main(args) != 0
    assert "just routed from pane 2 to pane 9" in capsys.readouterr().out
    assert not pair.tabs
    monkeypatch.setattr(handover, "find_chat_for_pane", lambda *a, **kw: pytest.fail("auto lookup"))
    monkeypatch.setattr(handover.handoff_writer, "write_handoff", lambda *a, **kw: ("note", "test"))
    assert cli.main(args + ["--chat", old["id"]]) == 0
    assert json.loads(capsys.readouterr().out)["moved"] == old["id"]
    assert jobs.read_record(jobs.state_home() / "moved" / "1.json")["to"] == 7
    assert ("--days", "36500") in pair.asked


def test_concurrent_auto_routes_publish_only_one_move(pair, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    pair.chats = pair.chats[:1]
    pair.panes[7] = {"pane": 7}
    ready = Barrier(2, timeout=5)

    def write(*args, **kwargs):
        time.sleep(0.05)  # let the competing route reach the guard during the write
        return "note", "test"

    def route(pane):
        ready.wait()
        try:
            return cli._reroute_chat_pane(pane, "codex")["moved"]
        except DelegateError as exc:
            assert "just routed" in str(exc)
            return None

    monkeypatch.setattr(handover.handoff_writer, "write_handoff", write)
    with ThreadPoolExecutor(max_workers=2) as threads:
        results = list(threads.map(route, (1, 2)))
    assert results.count(pair.chats[0]["id"]) == 1
    assert len(pair.tabs) == 1


def test_stale_closed_or_same_pane_moves(pair, monkeypatch):
    assert handover._leave_a_card("claude-1", 9, pane_override=2)
    assert handover._recent_moved_conflict("claude-1", 1) is None
    pair.panes[9] = {"pane": 9}
    assert handover._recent_moved_conflict("claude-1", 2) is None
    assert handover._recent_moved_conflict("claude-2", 1) is None
    future = time.time() + 301
    monkeypatch.setattr(handover.time, "time", lambda: future)
    assert handover._recent_moved_conflict("claude-1", 1) is None


@pytest.mark.parametrize("content", [None, "{", '["saved hint"]', "[42]"])
def test_reroute_hints_file(pair, tmp_path, monkeypatch, content):
    path = tmp_path / "hints.json"
    if content:
        path.write_text(content, encoding="utf-8")
    seen = {}
    monkeypatch.setattr(cli, "_reroute_chat_pane", lambda *a, **kw: seen.update(kw) or {"ok": True})
    assert cli.main(["reroute", "--pane", "1", "--to", "codex", "--json", "--hint", "a",
                     "--hint", "b", "--title", "live", "--hints-file", str(path)]) == 0
    assert seen["title"] == "live"
    assert seen["hints"] == (["a", "b", "saved hint"] if content == '["saved hint"]' else ["a", "b"])


def test_pane_info_merges_layout_parked_and_process(monkeypatch):
    doc = {"sessions": [{"tabs": [
        {"name": "solo", "blocks": [{"id": 1, "cwd": "work", "title": "title"}]},
        {"name": "split", "blocks": [{"id": 2}, {"id": 3}]},
    ], "parked": [{"id": 4, "command": ["codex", "resume"], "exited": "0", "live": False}]}],
        "panes": [{"pane": 1, "args": ["omp"], "omp_session_file": "key.jsonl", "live": True}]}
    monkeypatch.setattr(tern, "_tern", lambda *args: json.dumps(doc))
    assert tern.pane_info(1) == dict(
        pane=1, cwd="work", title="title", tab_name="solo", command="omp",
        args=["omp"], omp_session_file="key.jsonl", exited=False, live=True, alive=True,
    )
    assert tern.pane_info(2)["tab_name"] is None
    assert tern.pane_info(4)["command"] == "codex resume"
    assert tern.pane_info(4)["exited"] is True and tern.pane_info(4)["alive"] is False
    assert tern.pane_info(5) is None
    monkeypatch.setattr(tern, "_tern", lambda *args: "invalid")
    assert tern.pane_info(1) is None


def test_strong_evidence_is_never_discarded_even_with_one_candidate(pair):
    old, new = pair.chats[1], pair.chats[0]
    old["folder"] = "/repo"
    new["folder"] = "/repo/sub"
    pair.panes[1]["cwd"] = "/repo/sub"
    # --resume A still finds A even when cwd moved to subfolder containing only B.
    assert handover.find_chat_for_pane(1, command=f'--resume "{old["key"]}"') == old
    # Tern ACP wraps resumed sessions as '--resume' '<provider>:<uuid>' in pane args.
    pair.panes[1]["args"] = ["-c", f"& 'tern.com' 'acp' '--resume' 'claude:{old['key']}'"]
    assert handover.find_chat_for_pane(1) == old
    pair.panes[1]["args"] = []
    # Bare --resume at the end of args must not swallow the next command string as a session ID.
    pair.panes[1]["args"] = ["claude", "--resume"]
    assert handover.find_chat_for_pane(1, command="claude", title=new["title"]) == new
    pair.panes[1]["args"] = []
    # Missing --resume ID refuses instead of silently picking the only other chat.
    with pytest.raises(DelegateError, match="not found in saved chats"):
        handover.find_chat_for_pane(1, command='--resume "deadbeef-dead-beef-dead-beefdeadbeef"')
    # Missing handoff filename refuses instead of silently picking B.
    with pytest.raises(DelegateError, match="not found in saved chats"):
        handover.find_chat_for_pane(1, command="read /handoffs/handoff-gemini-00000000-11111111.md")
    # Missing OMP session file refuses instead of picking another OMP chat.
    pair.panes[1]["omp_session_file"] = "/sessions/missing-cafe1234.jsonl"
    pair.chats.append(chat("omp-99999999", app="OMP", folder="/repo/sub"))
    with pytest.raises(DelegateError, match="OMP session file.*not found"):
        handover.find_chat_for_pane(1)
    pair.panes[1].pop("omp_session_file")
    # Only same-app chat in a DIFFERENT folder with no positive evidence refuses.
    pair.chats = [old]
    with pytest.raises(DelegateError, match="no saved Claude chat found in"):
        handover.find_chat_for_pane(1)


def test_conflicting_hints_clear_contradiction_unknown_app_and_path_words(pair):
    old, new = pair.chats[1], pair.chats[0]
    old["text"] = "handoff-gemini-08dac931-b95f6f9f.md login page layout work"
    new["text"] = "parser cache rewrite details work"
    # Conflicting hints (one matches old, one matches new) must refuse.
    with pytest.raises(DelegateError, match="conflicting transcript hints"):
        handover.find_chat_for_pane(1, hints=["parser cache rewrite details work", "login page layout work"])
    # /clear contradiction: pane launched from old's handoff, but live hints/title match new.
    pair.panes[1]["args"] = ["acp", "--typed=claude", "read /handoffs/handoff-gemini-08dac931-b95f6f9f.md"]
    with pytest.raises(DelegateError, match="contradicts launch"):
        handover.find_chat_for_pane(1, hints=["parser cache rewrite details work"])
    with pytest.raises(DelegateError, match="contradicts launch"):
        handover.find_chat_for_pane(1, title=new["title"])
    # Unknown app (bare shell) with one chat in folder refuses without positive hint/title.
    pair.chats = [old]
    pair.panes[1] = {"command": "pwsh -NoLogo", "cwd": "."}
    with pytest.raises(DelegateError, match="cannot determine app"):
        handover.find_chat_for_pane(1)
    # Path words like \Users\pi\ or worktree-omp-... must not misclassify executable.
    assert handover._guess_app(r"C:\Users\pi\bin\codex.exe --model gpt", "") == "Codex"
    assert handover._guess_app("cd /tmp/centaur_style-omp-2ae42c; claude --model opus", "") == "Claude"
    assert handover._guess_app("pwsh -NoLogo", "") is None


FILE = "handoff-claude-12345678-0a1b2c3d.md"
EARLY, LATE = "make the figure look cooler please", "now the same thing but in dark blue"


@pytest.fixture
def split(pair):
    """`split(app, child=parent, ...)` saves chats that split from each other. Pane 1 was opened from FILE, which `a` read."""

    def make(app, **links):
        pair.chats = [chat(f"{app.lower()}-{n}", app, ago=ago) for ago, n in enumerate(reversed(["a", *links]))]
        by = {c["id"][-1]: c for c in pair.chats}
        for n, c in by.items():
            c["key"], c["parent"], c["text"] = f"key-{n}", f"key-{links[n]}" if links.get(n) else "", f"only {n} says this line"
        by["a"]["text"] += f" read /handoffs/{FILE} first {EARLY}"
        for n in links:
            if app == "Claude" and links[n]:  # a Claude child is a copy
                by[n]["text"] += " " + by[links[n]]["text"]
        pair.panes[1] = {"cwd": ".", "args": ["acp", f"--typed={dict(Gemini='agy').get(app, app.lower())}", f"read /handoffs/{FILE} first"]}
        return by

    return make


def only(n):
    return f"only {n} says this line"


@pytest.mark.parametrize("app", ["Gemini", "Claude"])
def test_a_route_follows_a_split_to_the_chat_on_screen(split, app):
    by = split(app, b="a", c="b")
    by["b"]["text"] += LATE
    assert handover.find_chat_for_pane(1, hints=[only("c")]) == by["c"]  # through both splits
    # The tab keeps the title it had before the split, and that names the parent.
    assert handover.find_chat_for_pane(1, hints=[only("c")], title=by["a"]["title"]) == by["c"]
    assert handover.find_chat_for_pane(1, title=by["c"]["title"]) == by["c"]
    by["c"]["parent"] = "key-gone"
    assert handover.find_chat_for_pane(1, hints=[only("b"), LATE]) == by["b"]


def test_words_from_both_sides_of_a_gemini_split_are_one_chat(split, pair):
    by = split("Gemini", b="a")
    # The panel sends the first and the latest message it sees. Only the parent's file has the first.
    assert handover.find_chat_for_pane(1, hints=[EARLY, only("b")]) == by["b"]
    assert handover.find_chat_for_pane(1, hints=[EARLY]) == by["b"]  # the parent stopped there for good
    assert handover.find_chat_for_pane(1, title=by["a"]["title"]) == by["b"]
    pair.panes[1]["args"] = ["acp", "--typed=agy"]  # nor without a launch to go by
    assert handover.find_chat_for_pane(1, hints=[EARLY, only("b")], title=by["a"]["title"]) == by["b"]


def test_the_opening_two_claude_branches_share_picks_neither(split, pair):
    split("Claude", b="a")
    pair.panes[1]["args"] = ["acp", "--typed=claude"]  # no launch to go by, only what is on screen
    with pytest.raises(DelegateError, match="ambiguous: 2"):
        handover.find_chat_for_pane(1, hints=[EARLY])


def test_a_title_from_before_a_claude_split_does_not_pick_the_parent(split, pair):
    by = split("Claude", b="a")
    pair.panes[1]["args"] = ["acp", "--typed=claude"]
    for hints in ([EARLY], []):
        with pytest.raises(DelegateError, match="ambiguous: 2"):
            handover.find_chat_for_pane(1, hints=hints, title=by["a"]["title"])
    assert handover.find_chat_for_pane(1, hints=[EARLY], title=by["b"]["title"]) == by["b"]
    by["a"]["text"] += LATE
    assert handover.find_chat_for_pane(1, hints=[LATE], title=by["a"]["title"]) == by["a"]


def test_a_claude_parent_that_went_on_is_not_its_copy(split):
    by = split("Claude", b="a")
    by["a"]["text"] += LATE  # after the copy was made, so on this screen is the parent
    with pytest.raises(DelegateError, match="ambiguous: 2"):
        handover.find_chat_for_pane(1, hints=[EARLY])  # shared opening cannot pick between independent branches
    assert handover.find_chat_for_pane(1, hints=[LATE]) == by["a"]
    assert handover.find_chat_for_pane(1, hints=[only("b")]) == by["b"]
    with pytest.raises(DelegateError, match="conflicting transcript hints"):
        by["b"]["text"] += "a line of its own, after the split"
        handover.find_chat_for_pane(1, hints=[LATE, "a line of its own, after the split"])


@pytest.mark.parametrize("app", ["Gemini", "Claude"])
def test_two_splits_side_by_side_are_not_chosen_between(split, app):
    by = split(app, b="a", c="a")
    with pytest.raises(DelegateError, match="ambiguous"):
        handover.find_chat_for_pane(1, hints=[EARLY])
    for n in "bc":
        by[n]["text"] += " " + LATE
    with pytest.raises(DelegateError, match="ambiguous: 2"):
        handover.find_chat_for_pane(1, hints=[LATE])
    assert handover.find_chat_for_pane(1, hints=[LATE, only("b")]) == by["b"]


@pytest.mark.parametrize("app", ["Gemini", "Claude"])
def test_a_chat_that_did_not_split_from_the_launch_is_still_refused(split, pair, app):
    by = split(app, b="a", c="")  # c: after /clear
    for live in ({"hints": [only("c")]}, {"title": by["c"]["title"]}):
        with pytest.raises(DelegateError, match="contradicts launch"):
            handover.find_chat_for_pane(1, **live)
    with pytest.raises(DelegateError, match="conflicting transcript hints"):
        handover.find_chat_for_pane(1, hints=[only("b"), only("c")])
    with pytest.raises(DelegateError, match="contradicts launch"):
        handover.find_chat_for_pane(1, hints=[only("b")], title=by["c"]["title"])
    with pytest.raises(DelegateError, match="launch flags conflict"):
        handover.find_chat_for_pane(1, command="--resume key-c")
    by["a"]["parent"] = "key-b"  # each says it came from the other, so neither is proof
    by["b"]["text"] = only("b")
    with pytest.raises(DelegateError, match="contradicts launch"):
        handover.find_chat_for_pane(1, hints=[only("b")])


def test_opened_from_the_child_with_words_only_the_parent_has(split, pair):
    for app, flag in (("Claude", "--resume"), ("Gemini", "--conversation-id")):
        by = split(app, b="a")
        by["a"]["text"] += LATE
        pair.panes[1]["args"] = pair.panes[1]["args"][:2] + [flag, "key-b"]
        if app == "Gemini":  # said before the split, which this file doesn't have
            assert handover.find_chat_for_pane(1, hints=[LATE]) == by["b"]
        else:  # its copy would have them, had they been said before
            with pytest.raises(DelegateError, match="contradicts launch"):
                handover.find_chat_for_pane(1, hints=[LATE])


@pytest.mark.parametrize("app", ["Gemini", "Claude"])
def test_two_launch_ids_must_be_one_line(split, pair, app):
    by = split(app, b="a", d=None)
    for n, c in by.items():
        c["key"] = f"key-{n * 4}"
    by["b"]["parent"] = by["a"]["key"]
    for flags in ([by["a"], by["d"]], [by["d"], by["a"]]):
        pair.panes[1]["args"] = ["acp", "--resume", flags[0]["key"], "--session-id", flags[1]["key"]]
        with pytest.raises(DelegateError, match="launch flags conflict"):
            handover.find_chat_for_pane(1, hints=[only("b")])
    for flags in ([by["a"], by["b"]], [by["b"], by["a"]]):
        pair.panes[1]["args"] = ["acp", "--resume", flags[0]["key"], "--session-id", flags[1]["key"]]
        assert handover.find_chat_for_pane(1, hints=[only("b")]) == by["b"]


@pytest.mark.parametrize("panes, chosen", [((1, 2), ("a", "b")), ((1, 1), ("a", "b")), ((1, 1), ("b", "b"))])
def test_one_line_is_moved_once_however_the_clicks_fall(split, pair, monkeypatch, panes, chosen):
    """From two tabs, or twice from one: whoever waited for the lock finds that the move it asked for is done."""
    from concurrent.futures import ThreadPoolExecutor

    by = split("Gemini", b="a")
    pair.panes[7] = {"alive": True}  # the tab a move opens
    picks = iter([by[n] for n in chosen])
    monkeypatch.setattr(handover, "find_chat_for_pane", lambda *a, **kw: next(picks))
    monkeypatch.setattr(handover.handoff_writer, "write_handoff", lambda *a, **kw: time.sleep(0.5) or ("note", "test"))

    def route(pane):
        try:
            return cli._reroute_chat_pane(pane, "claude")["moved"]
        except DelegateError as exc:
            assert "just routed" in str(exc)

    with ThreadPoolExecutor(max_workers=2) as threads:
        done = list(threads.map(route, panes))
    assert len(pair.tabs) == 1 and done.count(None) == 1


def test_a_chat_and_its_split_share_one_lock(split):
    by = split("Gemini", b="a", c="b", d="a")
    assert {handover.first_of(by[n]) for n in "abcd"} == {by["a"]["id"]}
    by["c"]["parent"] = "key-gone"
    assert handover.first_of(by["c"]) == by["c"]["id"]



def test_a_launch_alone_never_picks_a_parent_over_its_child(split, pair):
    """A launch says where a pane began. A Gemini parent ended where its child begins, so the chat is the child. A Claude
    parent may be the one on this screen and its copy in another tab, and only the owner can tell."""
    by = split("Gemini", b="a", c="b")
    assert handover.find_chat_for_pane(1) == by["c"]
    split("Gemini", b="a", c="a")
    with pytest.raises(DelegateError, match="ambiguous: 2"):
        handover.find_chat_for_pane(1)
    by = split("Claude", b="a")
    pair.panes[1]["args"] = ["acp", "--resume", "claude:key-aaaa"]
    by["a"]["key"] = by["b"]["parent"] = "key-aaaa"
    for folder in (".", "elsewhere"):
        by["b"]["folder"] = folder
        with pytest.raises(DelegateError, match="ambiguous: 2.*claude-b.*--chat"):
            handover.find_chat_for_pane(1)


def test_a_parent_and_its_child_are_moved_once(split, pair):
    split("Gemini", b="a", c="b", d="a")
    pair.panes[9] = {"pane": 9}
    assert handover._leave_a_card("gemini-c", 9, pane_override=2)
    assert handover._recent_moved_conflict("gemini-a", 1)["to"] == 9
    assert handover._recent_moved_conflict("gemini-b", 1)["to"] == 9
    assert handover._recent_moved_conflict("gemini-d", 1) is None  # another branch, so another chat
    assert handover._recent_moved_conflict("gemini-a", 2) is None
    assert handover._leave_a_card("gemini-a", 9, pane_override=2)
    assert handover._recent_moved_conflict("gemini-c", 1)["to"] == 9


def test_independent_claude_branches_route_independently(split, pair, monkeypatch):
    by = split("Claude", b="a")
    by["a"]["text"] += " unique parent line"
    by["b"]["text"] += " unique child line"
    pair.panes[7] = {"pane": 7, "alive": True}
    monkeypatch.setattr(handover.handoff_writer, "write_handoff", lambda *a, **kw: ("note", "test"))
    moved_b = cli._reroute_chat_pane(1, "codex", hints=["unique child line"])["moved"]
    moved_a = cli._reroute_chat_pane(2, "codex", hints=["unique parent line"])["moved"]
    assert {moved_a, moved_b} == {by["a"]["id"], by["b"]["id"]}
    assert len(pair.tabs) == 2
    with pytest.raises(DelegateError, match="just routed"):
        cli._reroute_chat_pane(2, "codex", hints=["unique child line"])


def test_overlapping_clicks_delayed_in_lookup_open_one_tab(split, pair, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    by = split("Gemini", b="a")
    pair.panes[7] = {"pane": 7, "alive": True}
    first_entered = Event()
    second_done = Event()
    calls = 0

    def slow_lookup(pane, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_entered.set()
            assert second_done.wait(timeout=5)
            time.sleep(1.1)
        return by["b"]

    monkeypatch.setattr(handover, "find_chat_for_pane", slow_lookup)
    monkeypatch.setattr(handover.handoff_writer, "write_handoff", lambda *a, **kw: ("note", "test"))

    def click(is_first):
        if not is_first:
            assert first_entered.wait(timeout=5)
        try:
            return cli._reroute_chat_pane(1, "claude")["moved"]
        except DelegateError as exc:
            assert "just routed" in str(exc)
            return None
        finally:
            if not is_first:
                second_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(click, True)
        f2 = pool.submit(click, False)
        results = [f1.result(), f2.result()]
    assert results == [None, by["b"]["id"]]
    assert len(pair.tabs) == 1


def test_a_late_click_is_a_duplicate_also_after_another_chat_left_the_pane(pair):
    pair.panes[7] = {"pane": 7, "alive": True}
    asked = time.time() - 1
    assert handover._leave_a_card("claude-22222222", 7, pane_override=1)
    assert handover._leave_a_card("claude-11111111", 7, pane_override=1)
    for chat_id in ("claude-22222222", "claude-11111111"):
        assert handover._recent_moved_conflict(chat_id, 1, asked)["chat"] == chat_id
        assert handover._recent_moved_conflict(chat_id, 1, time.time() + 1) is None  # asked for again since


def test_exited_destination_pane_does_not_block_reroute(pair):
    assert handover._leave_a_card("claude-1", 9, pane_override=2)
    pair.panes[9] = {"pane": 9, "exited": True, "live": False, "alive": False}
    assert handover._recent_moved_conflict("claude-1", 1) is None


@pytest.mark.parametrize("command", ["cent-orc", "centaur"])
def test_cmd_shim_does_not_execute_injected_hint(tmp_path, monkeypatch, command):
    import sys

    if os.name != "nt":
        pytest.skip("Windows .cmd shim test")
    marker = tmp_path / "pwned.txt"
    payload = f'see "x&echo INJECTED>{marker}&rem " please'
    # Real .cmd shim delegating to a tiny Python script that reads stdin JSON (just like cent-orc.cmd).
    script = tmp_path / "fake_centaur.py"
    script.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "chats = [{'id': 'claude-11111111', 'app': 'Claude', 'title': 'Safe', 'folder': '.', 'at': 1, 'text': "
        + repr(payload)
        + "}]\n"
        "if '--containing-stdin' in args:\n"
        "    needles = json.loads(sys.stdin.read())\n"
        "    chats = [c for c in chats if all(n in c['text'] for n in needles)]\n"
        "print(json.dumps(chats))\n",
        encoding="utf-8",
    )
    shim = tmp_path / f"{command}.cmd"
    shim.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    monkeypatch.setattr(handover.shutil, "which", lambda name: str(shim) if name == command else None)
    monkeypatch.setattr(tern, "pane_info", lambda p: {"command": "claude", "cwd": "."})
    monkeypatch.setattr(tern, "omp_chats", lambda: {})
    matched = handover.find_chat_for_pane(1, hints=[payload])
    assert matched["id"] == "claude-11111111"
    assert not marker.exists()


def test_the_new_lead_gets_the_note_the_record_and_the_owners_message(desk, tmp_path):
    done = handover.start("astra", message="make it $5 `now`", note=NOTE + " we chose blue with sk-key", client="claude-code")
    [(cwd, argv)] = desk.tabs
    assert (str(cwd), done["moved"], done["block"]) == (str(tmp_path), "claude-1", 7)
    assert argv[:-1] == ["tern", "acp", "--typed=codex", *handover.AUTO["codex"], "--model", "gpt-9-astra", "-c", "model_reasoning_effort=high"]
    assert argv[-1] == f"Take over chat claude-1 as the lead: read {(tmp_path / 'handoffs').as_posix()}/{os.path.basename(done['file'])} first, it says what to do. This tab already has its name, so do not rename it."
    text = open(done["file"], encoding="utf-8").read()
    order = [text.index(part) for part in (handover.CARRY_ON, "we chose blue with [key removed]", "the record ✓", "make it $5 `now`")]
    assert order == sorted(order)
    assert desk.names == ["About claude-1 · astra"] == [done["tab"]]


def test_the_old_tab_is_left_as_a_card_only_when_it_is_the_one_moved(desk, monkeypatch):
    moved = jobs.state_home() / "moved" / "55.json"
    monkeypatch.setenv("TERN_PANE", "55")
    desk.chats.append(chat("t3-8", "T3", ago=9000))
    assert handover.start("neon", chat="t3-8", note=NOTE)["this_tab"] == "stays open" and not moved.exists()
    assert "card" in handover.start("neon", chat="claude-1", note=NOTE)["this_tab"]  # its own, named because it was asked
    moved.unlink()
    assert "card" in handover.start("neon", note=NOTE, client="claude-code")["this_tab"]
    told = json.loads(moved.read_text(encoding="utf-8"))
    assert (told["pane"], told["to"], told["chat"]) == (55, 7, "claude-1")
    monkeypatch.delenv("TERN_PANE")
    assert handover.start("neon", note=NOTE, client="claude-code")["this_tab"] == "stays open"  # not in Tern


def test_an_omp_chat_is_found_by_its_file_as_all_of_them_share_one_server(desk, monkeypatch, tmp_path):
    monkeypatch.setenv("TERN_PANE", "55")  # the first OMP chat's, not this one's
    files = {55: tmp_path / "a_01a2-c0ef456a6999.jsonl", 66: tmp_path / "b_01a2-a1e42cc2a430.jsonl"}
    monkeypatch.setattr(tern, "omp_chats", lambda: files)
    desk.chats, desk.wrote = [chat("omp-2cc2a430", "OMP")], ["omp-2cc2a430"]
    assert "card" in handover.start("neon", note=NOTE, client="omp")["this_tab"]
    assert [p.name for p in (jobs.state_home() / "moved").iterdir()] == ["66.json"]
    del files[66]
    assert handover.start("neon", note=NOTE, client="omp")["this_tab"] == "stays open"


def test_a_delegate_belongs_to_the_omp_chat_that_wrote_last(monkeypatch, tmp_path):
    files = {55: tmp_path / "a.jsonl", 66: tmp_path / "b.jsonl"}
    for at, file in enumerate(files.values()):
        file.write_text("{}")
        os.utime(file, (1000 + at, 1000 + at))
    monkeypatch.setattr(tern, "omp_chats", lambda: files)
    monkeypatch.delenv("TERN_PANE", raising=False)
    assert jobs.lead_pane() is None
    monkeypatch.setenv("TERN_PANE", "55")
    assert jobs.lead_pane() == 66
    os.utime(files[55], (2000, 2000))
    assert jobs.lead_pane() == 55
    monkeypatch.setenv("TERN_PANE", "77")  # a Claude tab beside them
    assert jobs.lead_pane() == 77


def test_a_chat_moved_twice_keeps_its_first_name(desk):
    first, second = chat("omp-11aa22bb", "OMP", ago=9000), chat("gemini-33cc44dd", "Gemini", ago=9000)
    first["title"], second["title"] = "DEMO: bells", "Take over chat Omp-11aa22bb"
    desk.chats += [first, second]
    assert handover.start("neon", chat="gemini-33cc44dd")["tab"] == "DEMO: bells · neon"
    second["title"] = "Take over chat omp-00000000"  # gone since
    assert handover.start("neon", chat="gemini-33cc44dd")["tab"].startswith("Take over chat omp-0")


def test_without_a_message_it_catches_up_and_waits(desk):
    text = open(handover.start("neon", note=NOTE, client="claude-code")["file"], encoding="utf-8").read()
    assert handover.CATCH_UP in text and "next message\n" not in text


def test_each_app_is_opened_as_a_chat_with_the_panels_model(desk):
    neon = handover.command("neon", "low", "go")
    assert neon == ["tern", "acp", "--typed=agy", "--mode", "auto", "--model", "gemini-9-neon", "--effort", "low", "--prompt-interactive", "go"]
    handover.folder().mkdir()
    opus = handover.command("opus", "high", "go")
    assert opus[:9] == ["tern", "acp", "--typed=claude", "--permission-mode", "auto", "--model", "opus", "--effort", "high"] and opus[-1] == "go"
    env = json.loads(open(opus[10], encoding="utf-8").read())["env"]
    assert env == {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-9", "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-9"}


@pytest.mark.parametrize("slot", ["neon", "astra", "opus"])
def test_a_moved_chat_never_starts_in_an_apps_asking_mode(desk, slot):
    handover.folder().mkdir()
    argv = " ".join(handover.command(slot, "high", "go"))
    assert "--mode auto" in argv or "--permission-mode auto" in argv or "approvals_reviewer=auto_review" in argv
    assert "dangerously" not in argv and "bypass" not in argv and "danger-full-access" not in argv


def test_it_knows_its_own_chat_or_asks(desk):
    desk.chats = [chat("claude-1"), chat("claude-2", ago=100), chat("codex-3", "Codex"), chat("claude-4", ago=400)]
    desk.wrote = ["claude-2", "claude-4"]
    assert handover.own_chat("claude-code", NOTE)["id"] == "claude-2"  # not the latest, nor one that once said the same
    assert desk.asked[-1][-2] == "chat_handoff"
    assert desk.asked[-1][-1] in NOTE and '"' not in desk.asked[-1][-1]  # found whatever the app escapes
    desk.wrote = []
    with pytest.raises(DelegateError, match="Call again with its id.*codex-3"):
        handover.own_chat("codex-mcp-client", NOTE)  # the only active one, but nothing shows it is this one
    desk.wrote = ["claude-1", "claude-2"]  # two said the same
    for client, note in (("claude-code", NOTE), ("claude-code", "?!"), ("someone-else", NOTE)):
        with pytest.raises(DelegateError, match="can't tell"):
            handover.own_chat(client, note)


def test_what_the_app_says_counts_only_for_that_app_and_while_active(desk):
    desk.wrote = []
    desk.chats = [chat("claude-5", mine=True), chat("claude-1", ago=400), chat("gemini-6", "Gemini")]
    assert handover.own_chat("claude-code", NOTE)["id"] == "claude-5"
    with pytest.raises(DelegateError, match="can't tell"):
        handover.own_chat("antigravity", NOTE)  # started from a Claude chat, which left its id behind
    desk.chats = [chat("claude-1"), chat("claude-5", ago=9000, mine=True)]  # after /clear
    with pytest.raises(DelegateError, match="can't tell"):
        handover.own_chat("claude-code", NOTE)
    desk.wrote = ["claude-1"]
    assert handover.own_chat("claude-code", NOTE)["id"] == "claude-1"
    desk.chats = [chat("claude-1"), chat("claude-5", mine=True)]  # right after it: the two disagree
    with pytest.raises(DelegateError, match="claude-1 .*claude-5"):
        handover.own_chat("claude-code", NOTE)
    desk.wrote = []
    with pytest.raises(DelegateError, match="claude-5 .*claude-1"):  # and with nothing found, there are two it could be
        handover.own_chat("claude-code", NOTE)


@pytest.mark.parametrize("note", ["done, next: sound", "우리는 파란색을 골랐다", "ok"])
def test_a_short_or_foreign_note_is_looked_for_too(desk, note):
    desk.chats = [chat("claude-1"), chat("claude-5")]
    desk.wrote = ["claude-1"]
    assert handover.own_chat("claude-code", note)["id"] == "claude-1"
    assert desk.asked[-1][-1] and desk.asked[-1][-1] in note


def test_two_handoffs_at_once_keep_their_files(desk, monkeypatch):
    monkeypatch.setattr(time, "time_ns", lambda: 5)
    files = {handover.start("astra", note=NOTE, client="claude")["file"] for _ in range(2)}
    assert len(files) == 2


def test_another_chat_by_id_even_when_its_folder_is_gone(desk, tmp_path):
    desk.chats = [chat("t3-8", "T3", ago=90000, folder=str(tmp_path / "gone"))]
    assert handover.start("opus", chat="t3-8")["moved"] == "t3-8"
    assert desk.tabs[0][0].is_dir()
    with pytest.raises(DelegateError, match="no chat 't3-9'"):
        handover.start("opus", chat="t3-9")
    desk.chats *= 2
    with pytest.raises(DelegateError, match="2 chats have the id t3-8"):
        handover.start("opus", chat="t3-8")


def test_old_files_go_and_others_stay(desk):
    kept = handover.folder()
    kept.mkdir()
    for name, age in (("handoff-1.md", 8), ("handoff-2.md", 6), ("mine.md", 30)):
        (kept / name).write_text("x")
        os.utime(kept / name, (time.time() - age * 86400,) * 2)
    handover.start("astra", note=NOTE, client="claude")
    left = sorted(p.name for p in kept.iterdir())
    assert "handoff-1.md" not in left and {"handoff-2.md", "mine.md"} <= set(left)


def test_the_tool(desk, monkeypatch):
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)
    state = {"available": True}
    monkeypatch.setattr(server, "_describe", lambda p: state)
    ask = ("chat_handoff", {"to": "astra", "note": "we chose blue", "chat": "claude-1"})
    [(failed, done)] = call(ask)
    assert not failed and done["to"] == "astra (gpt-9-astra, high)"
    state = {"available": False, "problem": "quota exhausted: 5h 100% used"}
    [(failed, said)] = call(ask)
    assert failed and "astra can't take over now: quota exhausted" in said
    [(failed, said)] = call(("chat_handoff", {"to": "gpt", "note": "x"}))
    assert failed and "neon, astra, opus, sonnet" in said
    monkeypatch.setenv(jobs.WORKER_FLAG, "1")
    [(failed, said)] = call(ask)
    assert failed and "itself a delegate" in said
    assert len(desk.tabs) == 1


def test_delegates_sessions_are_named_so_they_can_be_left_out(fake, repo):
    from test_jobs import finish

    result = finish(jobs.spawn("claude", "x", str(repo)))
    assert jobs.board()["sessions"] == [result["session_id"]]
    running = jobs.state_home() / "jobs" / "agy-1a2b3c" / "turn-1"
    running.mkdir(parents=True)
    (running / "stdout.log").write_text('{"event":"init","conversation_id":"at-work"}\n{"conversation_id":"later"}\n')
    assert "at-work" in jobs.board()["sessions"] and "later" not in jobs.board()["sessions"]


def test_handoff_preserves_live_tern_tab_name_and_replaces_model_suffix(desk, monkeypatch):
    monkeypatch.setenv("TERN_PANE", "55")
    monkeypatch.setattr(tern, "tab_name", lambda block: "●1  🔀 centaur quota routing · opus" if block == 55 else None)
    done = handover.start("astra", note=NOTE, client="claude-code")
    assert done["tab"] == "🔀 centaur quota routing · astra"
    assert desk.names == ["🔀 centaur quota routing · astra"]

    # Explicit source_pane (from Sessions UI reroute) also uses live tab name
    monkeypatch.delenv("TERN_PANE")
    monkeypatch.setattr(tern, "tab_name", lambda block: "🤖 bot dev" if block == 88 else None)
    done2 = handover.start("neon", chat="claude-1", note=NOTE, source_pane=88)
    assert done2["tab"] == "🤖 bot dev · neon"
