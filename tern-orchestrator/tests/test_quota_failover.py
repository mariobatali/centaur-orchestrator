"""Quota failover: stencil/opencode probes, handoff writer order, spawn/chat_handoff/worker rerouting."""

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from test_server import call

from tern_orchestrator import DelegateError, handoff_writer, handover, jobs, panel, providers, runboard, server, tern, worker


@pytest.fixture(autouse=True)
def opencode_on(monkeypatch):
    """OpenCode ships switched off (see test_off_switch.py). These tests cover it for someone who turned it on."""
    monkeypatch.setattr(panel, "switched_off", frozenset)
    monkeypatch.setitem(panel.HANDOFF, "order", ("subscriptions", "glimmer", "opencode", "stencil"))


def test_parse_stencil_quota_and_read_opencode_spend(tmp_path):
    raw = json.dumps({
        "reports": [{
            "provider": "stencil",
            "limits": [
                {"id": "stencil:5h", "window": {"id": "5h", "resetsAt": 2_000_000_000_000}, "amount": {"usedFraction": 0.12}},
                {"id": "stencil:7d", "window": {"id": "7d", "resetsAt": 2_000_000_000_000}, "amount": {"usedFraction": 1.0}},
            ],
        }]
    })
    parsed = handoff_writer.parse_stencil_quota(raw, now=1_900_000_000)
    assert parsed is not None and parsed["exhausted"] is True
    assert [w["label"] for w in parsed["windows"]] == ["5h", "7d"]
    assert parsed["windows"][0]["used_percent"] == 12.0
    assert parsed["windows"][1]["exhausted"] is True

    # OpenCode spend vs plugin budget
    budget_file = tmp_path / "opencode.json"
    budget_file.write_text(json.dumps({"budget": 50}), encoding="utf-8")
    stats_db = tmp_path / "stats.db"
    conn = sqlite3.connect(stats_db)
    conn.execute("CREATE TABLE messages (provider TEXT, cost_total REAL)")
    conn.execute("INSERT INTO messages VALUES ('opencode-zen', 12.5), ('stencil', 99.0)")
    conn.commit()
    conn.close()

    ok = handoff_writer.read_opencode_spend(budget_path=budget_file, stats_db=stats_db)
    assert ok["available"] is True and ok["spent"] == 12.5 and ok["remaining"] == 37.5

    conn = sqlite3.connect(stats_db)
    conn.execute("INSERT INTO messages VALUES ('opencode-zen', 40.0)")
    conn.commit()
    conn.close()
    spent = handoff_writer.read_opencode_spend(budget_path=budget_file, stats_db=stats_db)
    assert spent["available"] is False and spent["quota_exhausted"] is True


def test_handoff_writer_order_glimmer_then_opencode_then_stencil(monkeypatch, tmp_path):
    monkeypatch.setattr(handoff_writer, "subscription_writers", lambda skip: [])
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    calls, down = [], set()

    def fake_writer(exe, model, effort, prompt, cwd, *, timeout_s=120):
        calls.append((model, effort, timeout_s))
        return None if model.split("/")[0] in down else f"## Goal\nhandoff by {model}"

    monkeypatch.setattr(handoff_writer, "_run_omp_writer", fake_writer)
    monkeypatch.setattr(handoff_writer, "ensure_glimmer", lambda: "server" not in down)

    def note(stencil=True, opencode=True):
        calls.clear()
        subs = {"stencil": {"available": stencil}, "opencode": {"available": opencode}}
        return handoff_writer.write_handoff("ctx", slot="neon", subs=subs, exe=["omp"])

    # 1. Glimmer is free, so it comes before anything paid, with longer to finish.
    assert note()[1] == "glimmer:llama.cpp/muse-glimmer-30b(medium)"
    assert calls == [("llama.cpp/muse-glimmer-30b", "medium", 180.0)]
    # 2. It fails, or its server won't start -> OpenCode.
    down.add("llama.cpp")
    assert note()[1] == "opencode:opencode-zen/gemini-4-neon"
    assert calls[1:] == [("opencode-zen/gemini-4-neon", "medium", 120.0)]
    down.add("server")
    assert note()[1].startswith("opencode:") and len(calls) == 1
    # 3. OpenCode's budget is spent -> the pass.
    assert note(opencode=False)[1] == "stencil:stencil/google/gemini-4-neon"
    # 4. Nothing left -> a plain copy of the record.
    text, writer = note(stencil=False, opencode=False)
    assert writer == "deterministic" and "deterministic fallback" in text and not calls


def test_delegate_spawn_auto_reroutes_exhausted_provider_to_omp(monkeypatch):
    started = []
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)
    monkeypatch.setattr(jobs, "spawn", lambda *a, **kw: started.append((a, kw)) or "omp-123456")
    monkeypatch.setattr(server, "_started", lambda jid, compact: {"delegate_id": jid, "status": "starting"})

    def fake_describe(p):
        if p.name == "agy":
            return {"available": False, "quota_exhausted": True, "problem": "quota exhausted: 7d 100% used"}
        if p.name == "omp":
            return {
                "available": True,
                "quota_exhausted": False,
                "subscriptions": {
                    "stencil": {"available": True, "quota_exhausted": False},
                    "opencode": {"available": True, "quota_exhausted": False},
                },
            }
        return {"available": True, "quota_exhausted": False}

    monkeypatch.setattr(server, "_describe", fake_describe)
    (is_err, body), = call(
        ("delegate_spawn", {"provider": "agy", "model": "gemini-4-neon", "prompt": "hi", "cwd": "C:/x"})
    )
    assert not is_err, body
    assert "agy -> stencil" in body["rerouted"]
    (args, kwargs) = started[0]
    assert args[0] == "omp" and args[3] == "stencil/google/gemini-4-neon"
    assert kwargs["rerouted_from"] == "agy"


def test_a_subscription_with_room_writes_the_note_before_any_omp_model(monkeypatch):
    def room(session, week, available=True):
        return {"available": available, "session_used": session, "week_used": week}

    report = {"claude": room(17.0, 70.0), "codex": room(15.0, 29.0), "agy": room(1.0, 16.0)}
    monkeypatch.setattr(server, "quota_report", lambda: report)
    monkeypatch.setitem(panel.HANDOFF, "order", ("subscriptions", "opencode", "stencil"))
    monkeypatch.setitem(panel.HANDOFF, "subscription_slots", ("helium", "astra", "sonnet"))
    asked, broken = [], set()

    def write(provider, model, context, cwd, *, timeout_s):
        asked.append(provider)
        return None if provider in broken else f"note by {model}"

    omp = []
    monkeypatch.setattr(handoff_writer, "_run_subscription_writer", write)
    monkeypatch.setattr(handoff_writer, "_run_omp_writer", lambda exe, model, *a, **kw: omp.append(model) or "paid note")
    subs = {"stencil": {"available": True}, "opencode": {"available": True}}

    def note(**kw):
        asked.clear()
        return handoff_writer.write_handoff("ctx", slot="neon", subs=subs, exe=["omp"], **kw)[1]

    assert note() == f"agy:{panel.SLOTS['helium']['model']}" and asked == ["agy"]
    # The one that just ran out is skipped, and one that fails hands over to the next.
    broken.add("codex")
    assert note(skip_subscriptions=("agy",)) == f"claude:{panel.SLOTS['sonnet']['model']}"
    assert asked == ["codex", "claude"] and not omp
    # Nearly full or out: only then does it cost anything.
    report.update(claude=room(95.0, 10.0), codex=room(0.0, 100.0, False), agy=room(3.0, 99.0))
    assert note().startswith("opencode:") and not asked and len(omp) == 1


@pytest.mark.parametrize("used, free", [(0.499, True), (0.5, False), (1.0, False)])
def test_helpers_leave_the_second_half_of_the_pass_to_the_owner(monkeypatch, used, free):
    monkeypatch.setitem(panel.OVERFLOW, "stencil_week_max", 50.0)
    monkeypatch.setattr(handoff_writer, "read_opencode_spend", lambda **kw: None)

    def usage(resets):
        return json.dumps({"reports": [{"provider": "stencil", "limits": [
            {"window": {"id": "5h", "resetsAt": resets}, "amount": {"usedFraction": 0.9}},
            {"window": {"id": "7d", "resetsAt": resets}, "amount": {"usedFraction": used}},
        ]}]})

    sub = handoff_writer.omp_subscriptions(["omp"], stencil_raw=usage(9_000_000_000_000))["stencil"]
    # Only a week that is really used up is exhausted; half of it is just closed to helpers.
    assert sub["available"] is free and sub["quota_exhausted"] is (used == 1.0)
    assert sub["quota"]["exhausted"] is (used == 1.0)
    if used == 0.5:
        assert "helpers stop at 50%" in sub["problem"] and "exhausted" not in sub["problem"]
        assert sub["reason"] == "reserved"
    # A week that has already ended no longer counts.
    assert handoff_writer.omp_subscriptions(["omp"], stencil_raw=usage(1_000))["stencil"]["available"]


@pytest.mark.parametrize("asked", [
    {"provider": "agy", "model": "gemini-4-neon"},  # overflow: agy and the pass are both out
    {"provider": "omp", "model": "opencode-zen/claude-opus-5-6"},  # named outright
])
def test_a_new_helper_on_opencode_needs_the_owners_yes(monkeypatch, asked):
    started = []
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)
    monkeypatch.setattr(jobs, "spawn", lambda *a, **kw: started.append(a) or "omp-123456")
    monkeypatch.setattr(server, "_started", lambda jid, compact: {"delegate_id": jid, "status": "starting"})
    states = {
        "agy": {"available": False, "quota_exhausted": True, "problem": "quota exhausted: 7d 100% used"},
        "omp": {"available": False, "quota_exhausted": True, "subscriptions": {
            "stencil": {"available": False, "quota_exhausted": True},
            "opencode": {"available": True, "quota_exhausted": False},
        }},
    }
    monkeypatch.setattr(server, "_describe", lambda p: states[p.name])
    ask = {**asked, "prompt": "hi", "cwd": "C:/x"}
    (is_err, body), = call(("delegate_spawn", ask))
    assert is_err and "costs the owner money" in str(body) and not started
    (is_err, body), = call(("delegate_spawn", {**ask, "confirm_spend": True}))
    assert not is_err, body
    assert started[0][0] == "omp" and started[0][3].startswith("opencode-zen/")


def test_chat_handoff_auto_reroutes_exhausted_slot_to_omp(monkeypatch, tmp_path):
    tabs = []
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)
    monkeypatch.setenv("TERN_ORCH_HANDOFFS", str(tmp_path / "handoffs"))
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(
        handover,
        "_centaur",
        lambda *args, given=None: (
            given if args[0] == "clean"
            else "# Taking over\nrecord\n" if args[0] == "chat"
            else json.dumps([{"id": "claude-1", "app": "Claude", "title": "Fix bug", "model": "m", "folder": str(tmp_path), "at": 9e9, "mine": True}])
        ),
    )
    monkeypatch.setattr(tern, "new_tab", lambda cwd, argv: tabs.append(argv) or 42)
    monkeypatch.setattr(tern, "rename", lambda block, name: None)

    def fake_describe(p):
        if p.name == "agy":
            return {"available": False, "quota_exhausted": True, "problem": "7d 100% used"}
        if p.name == "omp":
            return {"available": True, "subscriptions": {"stencil": {"available": True}}}
        return {"available": True}

    monkeypatch.setattr(server, "_describe", fake_describe)
    (is_err, body), = call(("chat_handoff", {"to": "neon", "note": "we did X", "chat": "claude-1", "effort": "high"}))
    assert not is_err, body
    assert tabs[0][:5] == ["omp", "--model", "stencil/google/gemini-4-neon", "--thinking", "high"]
    assert "agy -> stencil" in body["rerouted"]


def test_worker_mid_job_quota_failover_continues_in_same_worktree(monkeypatch, tmp_path, repo):
    """Attempt 1 (codex) edits a file and hits quota; worker writes handoff and resumes on omp/stencil in-place."""
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    script = tmp_path / "quota_cli.py"
    script.write_text(
        r"""import json, sys
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")
if "exec" in args:  # attempt 1: codex edits a file then hits quota limit
    Path("tracked.txt").write_text("partial from codex\n")
    print(json.dumps({"type": "thread.started", "thread_id": "t-1"}))
    print(json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}))
    sys.exit(1)
# attempt 2: omp continuation sees partial edit on disk and finishes it
assert "partial from codex" in Path("tracked.txt").read_text()
assert "Handoff from interrupted attempt" in prompt
Path("tracked.txt").write_text("finished by stencil\n")
print(json.dumps({"type": "session", "id": "omp-sess-99"}))
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "Finished remaining work."}],
        "usage": {"input": 50, "output": 10, "totalTokens": 60},
        "stopReason": "stop",
    },
}))
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(providers, "find_exe", lambda p: [sys.executable, str(script)])
    monkeypatch.setattr(worker, "_validate_argv", lambda provider, argv: None)
    monkeypatch.setattr(
        handoff_writer,
        "omp_subscriptions",
        lambda exe=None: {"stencil": {"available": True}, "opencode": {"available": True}},
    )
    monkeypatch.setattr(
        handoff_writer,
        "write_handoff",
        lambda ctx, **kw: ("## Goal\nFinish tracked.txt\n## Already done on disk\npartial edit", "stencil:stencil/openai/gpt-6.3-astra"),
    )

    job_dir = tmp_path / "state" / "jobs" / "codex-abc123"
    turn = job_dir / "turn-1"
    turn.mkdir(parents=True)
    job = {
        "id": "codex-abc123",
        "provider": "codex",
        "model": "gpt-6.3-astra",
        "effort": "medium",
        "access": "write",
        "label": "fix",
        "cwd": str(repo),
        "worktree": None,
        "git": None,
        "parent_pane": None,
    }
    (job_dir / "job.json").write_text(json.dumps(job), encoding="utf-8")
    (turn / "prompt.md").write_text("Update tracked.txt", encoding="utf-8")
    argv, stdin = providers.build_command("codex", [sys.executable, str(script)], "Update tracked.txt", str(repo), model="gpt-6.3-astra", effort="medium")
    (turn / "spec.json").write_text(json.dumps({"argv": argv, "exe": 2, "stdin": stdin, "session_id": None, "board": "20261229-120000-abcd"}), encoding="utf-8")
    board = jobs.open_board("20261229-120000-abcd")
    board.claim("codex-abc123", 1, "tracked.txt")

    def handoff(ctx, **kw):  # between the two models, a teammate reaches for the same file
        with pytest.raises(DelegateError, match="codex-abc123 has"):
            board.claim("claude-aaaaaa", 1, "tracked.txt")
        return "## Goal\nFinish tracked.txt", "stencil:stencil/openai/gpt-6.3-astra"

    monkeypatch.setattr(handoff_writer, "write_handoff", handoff)
    result = worker.run(turn, 1, None, None)
    assert result["status"] == "completed", result
    assert result["text"] == "Finished remaining work."
    assert runboard.LEFT in board.read("claude-aaaaaa")  # omp has no board, so its teammates are told
    assert result["session_id"] == "omp-sess-99"
    assert "codex -> stencil" in result["rerouted"]
    assert Path(result["handoff_file"]).is_file()
    assert (repo / "tracked.txt").read_text() == "finished by stencil\n"
    updated_job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    assert updated_job["provider"] == "omp"
    assert updated_job["model"] == "stencil/openai/gpt-6.3-astra"
    assert updated_job["original_provider"] == "codex"


def test_cli_reroute_delegate_and_chat(monkeypatch, tmp_path, repo, capsys):
    from tern_orchestrator import cli

    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TERN_ORCH_HANDOFFS", str(tmp_path / "handoffs"))
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)

    # 1. Delegate pane reroute -> writes handoff-manual.md and launches turn 2 on omp/stencil in same worktree
    job_dir = tmp_path / "state" / "jobs" / "agy-9862f9"
    turn1 = job_dir / "turn-1"
    turn1.mkdir(parents=True)
    job = {
        "id": "agy-9862f9",
        "provider": "agy",
        "model": "gemini-4-neon",
        "effort": "high",
        "access": "write",
        "label": "Judge parser",
        "cwd": str(repo),
        "worktree": None,
        "git": None,
        "parent_pane": 9049,
        "notes": "off",
        "team": "solo",
        "repo": "repo",
        "pane": 77,
    }
    (job_dir / "job.json").write_text(json.dumps(job), encoding="utf-8")
    (turn1 / "prompt.md").write_text("Review the parser", encoding="utf-8")
    (turn1 / "spec.json").write_text(json.dumps({"started_at": 100.0}), encoding="utf-8")
    (turn1 / "result.json").write_text(
        json.dumps({"status": "failed", "error": "Individual quota reached", "stderr": ""}),
        encoding="utf-8",
    )
    panes_dir = tmp_path / "state" / "panes"
    panes_dir.mkdir(parents=True)
    (panes_dir / "77.json").write_text(json.dumps({"delegate_id": "agy-9862f9", "pane": 77}), encoding="utf-8")

    launched = []
    monkeypatch.setattr(providers, "find_exe", lambda p: [sys.executable, "-c", "pass"])
    monkeypatch.setattr(jobs, "_launch_worker", lambda j, t: launched.append((j["provider"], j["model"], t.name)))
    monkeypatch.setattr(
        handoff_writer,
        "write_handoff",
        lambda ctx, **kw: ("## Goal\nFinish review", "glimmer:llama.cpp/muse-glimmer-30b(high)"),
    )

    rc = cli.main(["reroute", "--pane", "77", "--to", "stencil", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["kind"] == "delegate" and out["turn"] == 2 and out["parent_pane"] == 9049
    assert out["model"] == "stencil/google/gemini-4-neon"
    assert (turn1 / "handoff-manual.md").is_file()
    assert launched == [("omp", "stencil/google/gemini-4-neon", "turn-2")]

    # 2. Lead chat pane reroute -> finds saved chat, auto-writes note, opens Claude tab, parks pane 88
    tabs = []
    monkeypatch.setattr(tern, "omp_chats", lambda: {})
    monkeypatch.setattr(
        handover,
        "_centaur",
        lambda *args, given=None: (
            given if args[0] == "clean"
            else "# Taking over\nchat transcript\n" if args[0] == "chat"
            else json.dumps([{
                "id": "gemini-11223344",
                "app": "Gemini",
                "title": "Fix shader",
                "model": "gemini-4-neon",
                "folder": str(repo),
                "at": 9e9,
                "mine": False,
            }])
        ),
    )
    monkeypatch.setattr(tern, "new_tab", lambda cwd, argv: tabs.append(argv) or 99)
    monkeypatch.setattr(tern, "rename", lambda block, name: None)

    rc2 = cli.main([
        "reroute", "--pane", "88", "--to", "claude",
        "--cwd", str(repo), "--model", "gemini-4-neon", "--command", "agy", "--json",
    ])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is True and out2["kind"] == "chat" and out2["moved"] == "gemini-11223344"
    assert out2["provider"] == "claude" and out2["block"] == 99
    assert tabs[0][:3] == ["tern", "acp", "--typed=claude"]
    moved_card = json.loads((tmp_path / "state" / "moved" / "88.json").read_text(encoding="utf-8"))
    assert moved_card["pane"] == 88 and moved_card["to"] == 99


def test_run_omp_writer_sets_no_tools_system_prompt(monkeypatch):
    seen = {}

    class Done:
        returncode = 0
        stdout = json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "## Goal\nOK"}], "stopReason": "stop"},
        })

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return Done()

    monkeypatch.setattr(handoff_writer.subprocess, "run", fake_run)
    text = handoff_writer._run_omp_writer(["omp"], "stencil/google/gemini-4-helium", "medium", "hi", ".")
    assert text == "## Goal\nOK"
    assert "--system-prompt" in seen["argv"] and "--no-tools" in seen["argv"]
    sp = seen["argv"][seen["argv"].index("--system-prompt") + 1]
    assert "no tools" in sp.lower()


CODEX_OUT = "You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage or try again at 11:14 AM."
CLAUDE_OUT = {
    "type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "session_id": "s-1",
    "api_error": "usage_limit_reached", "result": "You've hit your 5-hour limit \u00b7 resets 9pm (America/Los_Angeles)",
}
OMP_OUT = "429 Your omp pass usage limit has been reached until the current window resets. (type=plan_limit)"


def omp_message(reply, error=None, status=None):
    stop = {"stopReason": "error", "errorMessage": error, "errorStatus": status} if error else {"stopReason": "stop"}
    return {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}], **stop}}


def codex_failure(message, reply="on it"):
    return [{"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
            {"type": "turn.failed", "error": {"message": message}}]


def agy_failure(message, reply=""):
    return [{"event": "result", "result": {"conversation_id": "c-1", "status": "ERROR", "response": reply, "error": message}}]


@pytest.fixture
def failing_turn(monkeypatch, tmp_path, repo):
    """Runs one turn whose CLI prints `events` and fails; whatever it is moved to answers. Returns (result, job)."""

    def go(provider, model, events, *, stderr="", subs=None, effort="medium"):
        (tmp_path / "first.json").write_text(json.dumps([events, stderr]), encoding="utf-8")
        script = tmp_path / "cli.py"
        script.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "here = Path(__file__).parent\nfirst = here / 'first.json'\n"
            "if first.exists():\n"
            "    events, err = json.loads(first.read_text('utf-8'))\n    first.unlink()\n"
            "    print('\\n'.join(map(json.dumps, events)))\n    print(err, file=sys.stderr)\n    sys.exit(1)\n"
            f"print({json.dumps(omp_message('finished elsewhere'))!r})\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(providers, "find_exe", lambda p: [sys.executable, str(script)])
        monkeypatch.setattr(worker, "_validate_argv", lambda provider, argv: None)
        known = {"stencil": {"available": True}, "opencode": {"available": True}} if subs is None else subs
        monkeypatch.setattr(handoff_writer, "omp_subscriptions", lambda exe=None: known)
        monkeypatch.setattr(handoff_writer, "write_handoff", lambda ctx, **kw: ("## Goal\nGo on", "deterministic"))
        job_dir = tmp_path / "state" / "jobs" / f"{provider}-abc123"
        turn = job_dir / "turn-1"
        turn.mkdir(parents=True)
        job = {"id": f"{provider}-abc123", "provider": provider, "model": model, "effort": effort, "access": "write",
               "label": "fix", "cwd": str(repo), "worktree": None, "git": None, "parent_pane": None}
        (job_dir / "job.json").write_text(json.dumps(job), encoding="utf-8")
        argv, stdin = providers.build_command(provider, [sys.executable, str(script)], "go", str(repo), model=model)
        spec = {"argv": argv, "exe": 2, "stdin": stdin, "session_id": None}
        (turn / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        return worker.run(turn, 1, None, None), json.loads((job_dir / "job.json").read_text(encoding="utf-8"))

    return go


@pytest.mark.parametrize("provider, model, events, old", [
    ("claude", "claude-opus-5-6", [CLAUDE_OUT], "claude"),
    ("codex", "gpt-6.3-astra", codex_failure(CODEX_OUT), "codex"),
    ("agy", "gemini-4-neon", agy_failure("Individual quota reached. Resets in 4h24m58s."), "agy"),
    ("omp", "stencil/openai/gpt-6.3-astra", [omp_message("", OMP_OUT, 429)], "stencil"),
])
def test_a_real_stop_moves_the_job_and_says_why(failing_turn, provider, model, events, old):
    result, job = failing_turn(provider, model, events)
    assert result["status"] == "completed" and result["text"] == "finished elsewhere"
    (move,) = result["transfers"]
    paid = old == "stencil"  # its only other home is OpenCode
    assert (move["from"], move["to"], move["costs_money"]) == (old, "opencode" if paid else "stencil", paid)
    assert move["reason"] == "exhausted" and "limit" in move["evidence"] or "quota" in move["evidence"]
    assert ("costs money" in result["rerouted"]) is paid
    assert job["provider"] == "omp" and "quota_stop" not in result


@pytest.mark.parametrize("provider, model, events, kind", [
    ("claude", "claude-opus-5-6", [{**CLAUDE_OUT, "api_error": None, "api_error_status": None, "subtype": "error_max_turns",
                                     "terminal_reason": "max_turns", "result": "Usage limit reached"}], "unclear"),
    ("agy", "gemini-4-neon", agy_failure("Quota exceeded for requests per minute. Retry-After: 15"), "throttled"),
    ("codex", "gpt-6.3-astra", codex_failure('sandbox failed, command output: {"code":"insufficient_quota"}'), "unclear"),
    ("codex", "gpt-6.3-astra", [{"type": "error", "message": CODEX_OUT}, *codex_failure("x")[:1]], "unclear"),
    ("codex", "gpt-6.3-astra", codex_failure("connection reset", "added rate limit middleware"), "unclear"),
    ("agy", "gemini-4-neon", agy_failure("connection lost", "added rate limit middleware"), "unclear"),
    ("claude", "claude-opus-5-6", [{**CLAUDE_OUT, "api_error": None, "api_error_status": None, "result": "I added rate limit middleware"}], "unclear"),
    ("omp", "stencil/openai/gpt-6.3-astra", [omp_message("added rate limit middleware", "fetch failed")], "unclear"),
    ("codex", "gpt-6.3-astra", codex_failure("exceeded retry limit, last status: 429 Too Many Requests"), "throttled"),
    ("omp", "stencil/openai/gpt-6.3-astra", [omp_message("", "HTTP 429 rate limit exceeded", 429)], "throttled"),
])
def test_anything_else_stays_where_it_is_with_a_note(failing_turn, provider, model, events, kind):
    result, job = failing_turn(provider, model, events, stderr="WARN usage limit reached, too many requests")
    assert result["status"] == "failed" and "transfers" not in result and "rerouted" not in result
    assert result["quota_stop"]["kind"] == kind and result["quota_stop"]["evidence"]
    assert "not moved" in result["quota_stop"]["note"]
    assert job["provider"] == provider


def test_an_unreadable_quota_probe_moves_nothing(failing_turn, monkeypatch):
    result, job = failing_turn("codex", "gpt-6.3-astra", codex_failure("connection reset"), subs={})
    assert result["status"] == "failed" and "quota_stop" not in result and job["provider"] == "codex"


def test_a_real_stop_with_nowhere_to_go_is_reported(failing_turn):
    result, job = failing_turn("codex", "gpt-6.3-astra", codex_failure(CODEX_OUT), subs={})
    assert result["status"] == "failed" and result["quota_stop"]["kind"] == "exhausted" and job["provider"] == "codex"


def test_leads_see_the_move_and_the_note():
    state = {"status": "failed", "rerouted": "codex -> opencode (m; costs money)", "quota_stop": {"kind": "unclear", "note": "n"},
             "transfers": [{"from": "codex", "to": "opencode", "costs_money": True}]}
    short = server._view(state, True)
    assert "costs money" in short["rerouted"] and "unclear" in short["quota_stop"]
    assert short["transfers"] == state["transfers"]


def test_spawn_does_not_move_a_job_when_the_probe_fails(monkeypatch):
    started = []
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)
    monkeypatch.setattr(jobs, "spawn", lambda *a, **kw: started.append((a, kw)) or "codex-123456")
    monkeypatch.setattr(server, "_started", lambda jid, compact: {"delegate_id": jid, "status": "starting"})
    monkeypatch.setattr(server, "_describe", lambda p: {"available": False, "quota_exhausted": False, "reason": "probe_failed"})
    (is_err, body), = call(("delegate_spawn", {"provider": "codex", "prompt": "hi", "cwd": "C:/x"}))
    assert not is_err and started[0][0][0] == "codex" and not started[0][1]


def test_a_pass_whose_week_is_unknown_is_left_alone_but_not_called_exhausted(monkeypatch):
    monkeypatch.setattr(handoff_writer, "read_opencode_spend", lambda **kw: None)
    raw = json.dumps({"reports": [{"provider": "stencil", "limits": [
        {"window": {"id": "5h", "resetsAt": 9_000_000_000_000}, "amount": {"usedFraction": 0.1}}]}]})
    sub = handoff_writer.omp_subscriptions(["omp"], stencil_raw=raw)["stencil"]
    assert (sub["available"], sub["quota_exhausted"], sub["reason"]) == (False, False, "unknown")
    assert "unknown" in sub["problem"] and "exhausted" not in sub["problem"]


RESERVED = {"available": False, "quota_exhausted": False, "reason": "reserved",
            "problem": "helper reserve: 7d 50% used, helpers stop at 50% and the rest is the owner's"}
UNKNOWN = {"available": False, "quota_exhausted": False, "reason": "unknown", "problem": "7d usage unknown"}
ROOMY = {"available": True, "quota_exhausted": False}
SPENT = {"available": False, "quota_exhausted": True, "problem": "quota exhausted: 7d 100% used"}


@pytest.fixture
def launcher(monkeypatch):
    """`delegate_spawn` with made-up quota. The CLI's options are really checked; nothing is launched.
    A subscription whose state is None is missing from the reading. Returns (ask, started, states)."""
    started, states = [], {}
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)

    def spawn(provider, prompt, cwd, model, effort, access, *rest, **kw):
        p = providers.get(provider)
        providers.check_options(p, model or p.default_model, effort or p.default_effort, access)
        started.append((provider, prompt, cwd, model, effort, access, *rest))
        return "x-123456"

    monkeypatch.setattr(jobs, "spawn", spawn)
    monkeypatch.setattr(server, "_started", lambda jid, compact: {"delegate_id": jid, "status": "starting"})

    def describe(p):
        if p.name != "omp":
            return states.get(p.name, ROOMY)
        subs = {name: states.get(name, ROOMY) for name in ("stencil", "opencode") if states.get(name, ROOMY)}
        return {"available": True, "quota_exhausted": False, "subscriptions": subs}

    monkeypatch.setattr(server, "_describe", describe)

    def ask(provider, model, effort, **flags):
        (refused, body), = call(("delegate_spawn", {
            "provider": provider, "model": model, "effort": effort, "prompt": "hi", "cwd": "C:/x", **flags}))
        return refused, str(body)

    return ask, started, states


HOMES = [
    (sid, provider, model)
    for sid, slot in panel.SLOTS.items()
    for provider, model in ((slot["provider"], slot["model"]), *((f["provider"], f["model"]) for f in panel.FALLBACKS[sid]))
]


@pytest.mark.parametrize("sid, provider, model", HOMES)
def test_an_effort_needs_the_same_approval_directly_and_wrapped(launcher, sid, provider, model):
    ask, started, _ = launcher
    paid = {"confirm_spend": True}  # so that only the effort decides
    assert not ask(provider, model, "high", **paid)[0]
    gated = sid in ("astra", "opus", "sonnet")
    for effort in ("xhigh", "max"):
        refused, said = ask(provider, model, effort, **paid)
        assert refused is gated, (model, effort, said)
        assert not gated or "confirm_effort=true" in said
        assert not ask(provider, model, effort, confirm_effort=True, **paid)[0]


@pytest.mark.parametrize("model", ["stencil/anthropic/claude-opus-9", "stencil/anthropic/claude-opus-5-6:max", "opus"])
def test_an_omp_model_nobody_listed_is_gated_like_the_strictest(launcher, model):
    ask, started, _ = launcher
    effort = "medium" if model.endswith(":max") else "max"
    assert ask("omp", model, effort)[0] and not started
    assert not ask("omp", model, effort, confirm_effort=True)[0]
    assert not ask("omp", "llama.cpp/muse-glimmer-30b", "xhigh")[0]  # local and free


def test_a_reroute_does_not_lose_either_approval(launcher):
    ask, started, states = launcher
    states.update(claude=SPENT, stencil=SPENT)
    assert "confirm_effort" in ask("claude", "claude-opus-5-6", "max", confirm_spend=True)[1]
    assert "confirm_spend" in ask("claude", "claude-opus-5-6", "max", confirm_effort=True)[1]
    assert not started
    assert not ask("claude", "claude-opus-5-6", "max", confirm_effort=True, confirm_spend=True)[0]
    assert started[0][0] == "omp" and started[0][3] == "opencode-zen/claude-opus-5-6"


@pytest.mark.parametrize("off", [[], ["opencode"]])
def test_what_the_planner_calls_ready_the_launcher_starts(launcher, monkeypatch, off):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    from open_centaur import routes, routing

    data = routes.load_routes()
    data["overflow"]["off"] = off
    monkeypatch.setattr(routing, "load_routes", lambda: data)
    monkeypatch.setattr(panel, "switched_off", lambda: frozenset(off))

    ask, started, states = launcher
    subs = ("claude", "codex", "agy", "stencil", "opencode")
    seen = set()
    for mask in range(2 ** len(subs)):
        out = {name for bit, name in enumerate(subs) if mask >> bit & 1}
        # The pass can also be out for helpers only, or unreadable.
        closed = [SPENT, RESERVED, UNKNOWN, None][mask % 4] if "stencil" in out else ROOMY
        states.clear()
        states.update({name: SPENT for name in out}, stencil=closed)
        reading = {name: {"available": name not in out, "problem": "out" if name in out else None,
                          "session_used": 1.0, "week_used": 1.0} for name in subs}
        if closed is None:
            del reading["stencil"]
        elif closed is not ROOMY:
            reading["stencil"].update(available=closed is not UNKNOWN, week_used={0: 100.0, 1: 50.0, 2: None}[mask % 4], problem=None)
        for task, effort, slices in (("build", None, 1), ("build", None, 3), ("complex", "max", 1), ("plan", "xhigh", 1),
                                     ("scan", None, 2), ("build", "ultra", 1), ("debate", "xhigh", 1), ("debate", None, 1)):
            res = routing.resolve_route(task, quota=reading, requested_effort=effort, slices=slices)
            seen.add(res["status"])
            if res["status"] == "blocked":
                # Not every model has every effort: only Codex itself has `ultra`, and Gemini has no `max`.
                able = {"ultra": {"codex"}, "max": set(subs) - {"agy"}}.get(effort, set(subs))
                able -= set(off)
                able = able - {"agy"} if task == "debate" else able  # neither explorer is a Gemini
                assert out >= able, (sorted(out), task, effort)
                continue
            rows = [*res.get("slices", [] if "delegates" in res else [res]), *res.get("queued", []), *res.get("delegates", [])]
            rows += [res["synthesizer"]] if res.get("synthesizer") else []
            assert (res["status"] == "confirm") is bool(res.get("needs"))
            for row in rows:
                args = (row["provider"], row["model"], row["effort"])
                needs = row.get("needs", [])
                assert effort is None or row is res.get("synthesizer") or row["effort"] == effort
                refused, said = ask(*args, **{flag: True for flag in needs})
                assert not refused, (sorted(out), row, said)
                for flag in needs:  # and each flag it names is really required
                    refused, said = ask(*args, **{f: True for f in needs if f != flag})
                    assert refused and flag in said
    assert seen == {"ok", "confirm", "blocked"}


@pytest.mark.parametrize("state", [UNKNOWN, None])
@pytest.mark.parametrize("model", ["stencil/openai/gpt-6.3-astra", None])
def test_spawn_leaves_a_pass_it_can_not_read_alone_as_the_planner_does(launcher, state, model):
    ask, started, states = launcher
    states["stencil"] = state
    refused, said = ask("omp", model, "medium")
    assert refused and not started
    assert "unknown" in said and "owner" in said and "cent-orc route" in said
    assert "exhausted" not in said and "run out" not in said
    # OpenCode, named outright, is another purse.
    assert not ask("omp", "opencode-zen/gpt-6.3-astra", "medium", confirm_spend=True)[0]


def test_spawn_calls_the_reserve_a_reserve(launcher):
    ask, started, states = launcher
    states["stencil"] = RESERVED
    said = ask("omp", "stencil/openai/gpt-6.3-astra", "medium")[1]  # it would go on to OpenCode
    assert "helper reserve" in said and "confirm_spend" in said
    assert "run out" not in said and "exhausted" not in said
    states["opencode"] = SPENT
    said = ask("omp", "stencil/openai/gpt-6.3-astra", "medium")[1]
    assert "helper reserve" in said and "exhausted" not in said and not started


def omp_usage(week, monkeypatch, opencode=None):
    limits = [{"window": {"id": "5h", "resetsAt": 9_000_000_000_000}, "amount": {"usedFraction": 0.1}}]
    if week is not None:
        limits.append({"window": {"id": "7d", "resetsAt": 9_000_000_000_000}, "amount": {"usedFraction": week}})
    raw = json.dumps({"reports": [{"provider": "stencil", "limits": limits}]})
    monkeypatch.setattr(providers, "find_exe", lambda p: ["omp"])
    monkeypatch.setattr(server, "_ask", lambda *a: "1.0")
    monkeypatch.setattr(server, "_ask_login", lambda *a: (raw, None))
    monkeypatch.setattr(handoff_writer, "read_opencode_spend", lambda **kw: opencode)
    return server._describe(providers.get("omp"))


@pytest.mark.parametrize("week, reason, word", [(0.5, "reserved", "helper reserve"), (None, "unknown", "unknown"), (1.0, "exhausted", "exhausted")])
def test_omp_as_a_whole_says_what_its_pass_says(monkeypatch, week, reason, word):
    gone = {"available": False, "quota_exhausted": True, "problem": "budget exhausted ($50 / $50)", "quota": None}
    for opencode in (None, gone):
        info = omp_usage(week, monkeypatch, opencode)
        assert info["available"] is False and info["reason"] == reason and word in info["problem"]
        assert info["quota_exhausted"] is (reason == "exhausted")
        assert bool((info["quota"] or {}).get("exhausted")) is (reason == "exhausted")
        if opencode is None and reason != "exhausted":
            assert "exhausted" not in info["problem"]
    info = omp_usage(week, monkeypatch, {"available": True, "quota_exhausted": False, "problem": None, "quota": None})
    assert info["available"] is True and info["reason"] == "ok"


def test_an_effort_omp_lacks_is_not_moved_there(launcher, failing_turn, monkeypatch):
    ask, started, states = launcher
    states["codex"] = SPENT
    refused, said = ask("codex", "gpt-6.3-astra", "ultra", confirm_effort=True, confirm_spend=True)
    assert refused and "100% used" in said and "cent-orc route" in said and not started
    result, job = failing_turn("codex", "gpt-6.3-astra", codex_failure(CODEX_OUT), effort="ultra")
    assert result["status"] == "failed" and result["quota_stop"]["kind"] == "exhausted"
    assert (job["provider"], job["effort"]) == ("codex", "ultra")


def test_omps_efforts_come_from_the_registry():
    assert providers.get("omp").efforts == panel.load_wrapper_efforts()["omp"]
    assert "max" in providers.get("omp").efforts and "ultra" not in providers.get("omp").efforts
