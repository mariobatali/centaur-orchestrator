"""A CLI's new version is tried only when asked, and only a real failure sets it aside."""

import json

import pytest
from test_server import call

from tern_orchestrator import cli, jobs, livecheck, providers, server

GOOD = {"status": "completed", "text": "pebble1\nlantern1\n[board: 1 from the lead. See it with the board tool, op=read]"}
AGAIN = {"status": "completed", "text": "pebble1"}
INFO = {"version": "2.0", "logged_in": True, "quota_exhausted": False}


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)


@pytest.mark.parametrize(
    ("first", "second", "failed"),
    [
        (GOOD, AGAIN, ""),
        ({**GOOD, "text": "pebble1\nlantern1\nnone"}, AGAIN, "nudge"),
        ({**GOOD, "text": "pebble1\nnone\nnone"}, AGAIN, "board"),
        ({**GOOD, "text": ""}, None, "answer"),
        (GOOD, {**AGAIN, "text": "I don't know"}, "follow-up"),
        ({"status": "failed", "error": "unexpected argument '--settings'"}, None, "launch"),
        ({"status": "failed", "error": "unexpected argument --author on line 500"}, None, "launch"),
        ({"status": "failed", "error": "401 Unauthorized"}, None, "?"),
        ({"status": "failed", "error": "API Error: 529 overloaded"}, None, "?"),
        ({"status": "failed", "error": "HTTP 503"}, None, "?"),
        (GOOD, {"status": "failed", "error": "unknown flag --resume"}, "follow-up"),
        # None of these says anything about the version.
        ({"status": "failed", "error": "Connection error."}, None, "?"),
        ({"status": "failed", "error": "limit reached", "quota_stop": {"kind": "exhausted"}}, None, "?"),
        ({**GOOD, "rerouted": "claude -> stencil"}, None, "?"),
        ({"status": "running", "error": "no answer within 180 s"}, None, "?"),
        ({"status": "lost", "error": "the worker ended without a result"}, None, "?"),
    ],
)
def test_what_two_turns_say(first, second, failed):
    assert livecheck.judge(first, second, "pebble1", "lantern1", True)[0] == failed


def test_only_a_version_that_failed_is_set_aside(monkeypatch, tmp_path):
    monkeypatch.setitem(server._FACTS, "claude", lambda exe: {"login": "x", "quota": None})
    monkeypatch.setattr(providers, "find_exe", lambda p: ["claude"])
    version = ["1.0"]
    monkeypatch.setattr(server, "_ask", lambda exe, *a: version[0])
    look = lambda: server._describe(providers.get("claude"))  # noqa: E731
    assert look()["available"] and "is new here." in look()["untested"]
    livecheck.save("claude", "1.0")
    assert look()["available"] and "untested" not in look()
    livecheck.save("claude", "1.0", "launch", "unknown flag")
    assert (look()["available"], look()["reason"]) == (False, "failed_check") and "unknown flag" in look()["problem"]
    (error, message), = call(("delegate_spawn", {"provider": "claude", "prompt": "x", "cwd": str(tmp_path)}))
    assert error and "--trust" in message and not jobs.all_ids()
    version[0] = "1.1"  # an update may have mended it
    assert look()["available"] and "since 1.0" in look()["untested"]


def test_a_failed_board_only_takes_the_board_away(monkeypatch):
    version = ["2.0"]
    monkeypatch.setattr(providers, "find_exe", lambda p: ["claude"])
    monkeypatch.setattr(server, "_ask", lambda exe, *a: version[0])
    link = providers.BoardLink(server=("py",), badge=("py",), folder="x")
    livecheck.save("claude", "2.0", "nudge")
    assert providers.can_use_board("claude", link)
    livecheck.save("claude", "2.0", "board")
    assert not providers.can_use_board("claude", link)
    assert livecheck.verdict("claude", "2.0")["state"] == "passed"
    version[0] = "2.1"  # an update may have mended it
    assert providers.can_use_board("claude", link)


def test_what_a_check_keeps(monkeypatch):
    def outcome(*answer):
        monkeypatch.setattr(livecheck, "run", lambda name: (*answer, {"input_tokens": 1200}))
        return livecheck.check("codex", INFO)

    fine, line = outcome("", "")
    assert fine and "1,200 input tokens" in line
    fine, line = outcome("?", "offline")
    assert not fine and "Nothing changed" in line
    assert livecheck.verdict("codex", "2.0")["state"] == "passed"  # the last real answer stands
    assert "--trust" in outcome("launch", "bad flag")[1]
    assert livecheck.verdict("codex", "2.0")["state"] == "failed"
    monkeypatch.setattr(livecheck, "run", lambda name: pytest.fail("a call nobody asked for"))
    assert livecheck.check("codex", INFO, trust=True)[0]
    assert livecheck.verdict("codex", "2.0")["state"] == "passed"
    assert "not tried" in livecheck.check("codex", {**INFO, "quota_exhausted": True})[1]


def test_nothing_but_live_makes_a_call(monkeypatch, capsys):
    monkeypatch.setattr(livecheck, "run", lambda name: pytest.fail("a call nobody asked for"))
    monkeypatch.setattr(server, "_describe", lambda p: {**INFO, "available": True, "untested": "2.0 is new here."})
    cli.main(["doctor", "--json"])
    said = json.loads(capsys.readouterr().out)
    assert any("is new here" in c["detail"] for c in said["checks"])


def test_a_damaged_record_stops_nothing():
    jobs.state_home().mkdir(parents=True)
    jobs.write_json(livecheck._file(), ["not", "a", "record"])
    assert livecheck.verdict("agy", "1")["state"] == "untested" and livecheck.board_works("agy")
    livecheck.save("agy", "1")
    assert livecheck.verdict("agy", "1")["state"] == "passed"
