"""What the owner switched off is never reached, and a chat that was moved doesn't lead."""

import json
import time

import pytest
from test_server import call

from tern_orchestrator import DelegateError, cli, handoff_writer, handover, jobs, panel, providers, server, tern, worker

ZEN = "opencode-zen/claude-opus-5-6"
ROOMY = {"available": True, "quota_exhausted": False}


def test_it_is_off_as_shipped():
    assert panel.is_off("opencode") and panel.is_off("OpenCode") and not panel.is_off("stencil")
    assert "opencode" not in panel.HANDOFF["order"]
    assert not any("opencode" in m for m in panel.models("omp"))
    assert panel.default_model("omp").startswith("stencil/")


@pytest.mark.parametrize("sid", sorted(panel.SLOTS))
def test_no_slot_falls_back_to_it(sid):
    slot = panel.SLOTS[sid]
    assert [fb["subscription"] for fb in panel.fallbacks_for(slot["provider"], slot["model"])] == ["stencil"]
    assert panel.fallbacks_for(slot["provider"], slot["model"], tried={"stencil"}) == []
    assert panel.fallback_model_for(sid, "opencode") is None
    # A chat that already runs there is still recognised, so it can be moved away.
    zen = next(fb["model"] for fb in panel.FALLBACKS[sid] if fb["subscription"] == "opencode")
    assert panel.slot_for("omp", zen) == sid


@pytest.mark.parametrize("model", [ZEN, ZEN.upper(), "opencode/some-model", "opencode-go/some-model", "gpt-6.3-astra", None])
def test_no_command_is_ever_built_for_it(model):
    with pytest.raises(DelegateError):
        providers.build_command("omp", ["omp"], "hi", ".", model=model)
    with pytest.raises(DelegateError):
        providers.check_options(providers.get("omp"), model, "high", "write")


def test_the_pass_and_local_models_still_run():
    for model in ("stencil/openai/gpt-6.3-astra", "llama.cpp/muse-glimmer-30b"):
        assert model in providers.build_command("omp", ["omp"], "hi", ".", model=model)[0]
    assert providers.build_command("claude", ["claude"], "hi", ".", model=None)[0]


def test_its_key_stays_out_of_every_worker():
    base = {"OPENCODE_API_KEY": "x", "PATH": "p"}
    assert providers.strip_env("omp", base) == {"PATH": "p"}


@pytest.fixture
def desk(monkeypatch, tmp_path):
    """The real tools, with made-up quotas and no real tab or job."""
    monkeypatch.delenv(jobs.WORKER_FLAG, raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TERN_ORCH_HANDOFFS", str(tmp_path / "handoffs"))
    monkeypatch.setenv("TERN_PANE", "10")
    monkeypatch.setattr(tern, "omp_chats", dict)
    monkeypatch.setattr(tern, "tab_name", lambda block: "The new lead")
    open_tabs = {20}
    monkeypatch.setattr(tern, "pane_info", lambda block: {"alive": True} if block in open_tabs else None)
    started = []
    monkeypatch.setattr(jobs, "spawn", lambda *a, **kw: started.append(a) or "omp-123456")
    monkeypatch.setattr(server, "_started", lambda jid, compact: {"delegate_id": jid, "status": "starting"})
    states = {}
    monkeypatch.setattr(server, "_describe", lambda p: states.get(p.name, ROOMY))

    def moved(pane, to):
        folder = tmp_path / "state" / "moved"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{pane}.json").write_text(json.dumps({"pane": pane, "to": to, "chat": "claude-1", "at": 1}), encoding="utf-8")

    return started, states, moved, open_tabs


def spawn(**more):
    (failed, said), = call(("delegate_spawn", {"provider": "claude", "prompt": "hi", "cwd": "C:/x", **more}))
    return failed, str(said)


def test_a_confirmed_helper_is_refused_too(desk):
    started = desk[0]
    failed, said = spawn(provider="omp", model=ZEN, confirm_spend=True, confirm_effort=True)
    assert failed and "switched off" in said and not started


def test_a_dry_provider_stops_instead_of_moving_there(desk):
    started, states, *_ = desk
    spent = {"available": False, "quota_exhausted": True, "problem": "quota exhausted: 7d 100% used"}
    states.update(agy=spent, omp={**ROOMY, "subscriptions": {"stencil": spent, "opencode": ROOMY}})
    failed, said = spawn(provider="agy", model="gemini-4-neon", confirm_spend=True)
    assert failed and "can't take this now" in said and not started
    (failed, said), = call(("chat_handoff", {"to": "neon", "note": "n", "chat": "claude-1"}))
    assert failed and "can't take over now" in said


def test_a_follow_up_does_not_revive_a_job_that_ran_there(fake, repo, tmp_path):
    job = tmp_path / "state" / "jobs" / "omp-abc123"
    (job / "turn-1").mkdir(parents=True)
    (job / "job.json").write_text(json.dumps({"id": "omp-abc123", "provider": "omp", "model": ZEN, "effort": "high", "access": "write",
                                              "label": "x", "cwd": str(repo), "worktree": None, "git": None, "parent_pane": None}), encoding="utf-8")
    (job / "turn-1" / "result.json").write_text(json.dumps({"status": "completed", "session_id": "s-1", "text": "ok"}), encoding="utf-8")
    with pytest.raises(DelegateError, match="switched off"):
        jobs.send("omp-abc123", "go on")
    assert not (job / "turn-2").exists() and not fake


def test_no_chat_is_moved_there(monkeypatch, tmp_path):
    monkeypatch.setattr(tern, "new_tab", lambda *a: pytest.fail("opened a tab"))
    monkeypatch.setattr(handover, "_centaur", lambda *a, **kw: pytest.fail("read a chat first"))
    with pytest.raises(DelegateError, match="switched off"):
        handover.start("opus", chat="claude-1", provider="omp", model=ZEN)
    with pytest.raises(DelegateError, match="OpenCode is switched off"):
        cli._resolve_reroute_target("OpenCode", "opus")


def test_no_note_is_written_there_even_if_an_old_order_names_it(monkeypatch, tmp_path):
    monkeypatch.setitem(panel.HANDOFF, "order", ("opencode", "stencil"))
    monkeypatch.setattr(handoff_writer, "_run_omp_writer", lambda exe, model, *a, **kw: f"by {model}")
    subs = {"opencode": ROOMY, "stencil": ROOMY}
    assert handoff_writer.write_handoff("ctx", slot="opus", subs=subs, exe=["omp"])[1].startswith("stencil:")
    del subs["stencil"]
    assert handoff_writer.write_handoff("ctx", slot="opus", subs=subs, exe=["omp"])[1] == "deterministic"


def test_its_budget_is_not_even_read(monkeypatch):
    monkeypatch.setattr(handoff_writer, "read_opencode_spend", lambda **kw: pytest.fail("read the budget"))
    assert handoff_writer.omp_subscriptions(["omp"], stencil_raw="{}") == {}


def test_a_setting_that_names_it_as_another_writer_does_not_run_it(monkeypatch):
    monkeypatch.setattr(handoff_writer.subprocess, "run", lambda *a, **kw: pytest.fail("ran it"))
    assert handoff_writer._run_omp_writer(["omp"], "OpEnCoDe-Go/claude-opus-5-6:high", "high", "p", ".") is None


@pytest.mark.parametrize("model", [
    ["--model", ZEN],
    ["--model"],
    [],
    ["--model", "stencil/a", "--model", "OpenCode-Go/opus:high"],
    ["--model=stencil/a", "-m", "OpenCode-Go/opus:high"],
    ["-mOpenCode-Go/opus:high"],
    ["--model", " OpEnCoDe-Go/opus:high"],
    ["--model", "stencil/a", "--model"],
])
def test_a_command_saved_before_it_was_off_is_not_run(model):
    with pytest.raises(DelegateError, match="switched off"):
        worker._validate_argv("omp", [*providers.find_exe(providers.get("claude")), "-p", *model])


def test_conflicting_enabled_model_flags_are_rejected(monkeypatch, tmp_path):
    file = tmp_path / "routes.toml"
    monkeypatch.setenv("CENTAUR_ROUTES", str(file))
    monkeypatch.setitem(panel.OVERFLOW, "off", ())
    file.write_text("[overflow]\noff = []\n", encoding="utf-8")
    exe = providers.find_exe(providers.get("claude"))
    monkeypatch.setattr(providers, "find_exe", lambda p: exe)
    with pytest.raises(DelegateError, match="conflicting model flags"):
        worker._validate_argv("omp", [*exe, "-p", "--model", "stencil/a", "--model", "stencil/b"])
    worker._validate_argv("omp", [*exe, "-p", "--model", "stencil/a", "-m", "stencil/a"])


@pytest.mark.parametrize("moment", ["note", "launch"])
def test_switching_off_during_handoff_aborts_before_launch(monkeypatch, tmp_path, moment):
    file = tmp_path / "routes.toml"
    monkeypatch.setenv("CENTAUR_ROUTES", str(file))
    monkeypatch.setitem(panel.OVERFLOW, "off", ())
    monkeypatch.setenv("TERN_ORCH_HANDOFFS", str(tmp_path / "handoffs"))
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(panel, "SLOTS", {"opus": {"provider": "claude", "model": "claude-opus-5-6"}})
    monkeypatch.setattr(handover, "_centaur", lambda *a, **kw: json.dumps([
        {"id": "claude-1", "app": "Claude", "title": "t", "model": "m", "folder": str(tmp_path), "at": 1, "mine": True}
    ]) if a[0] == "chats" else "record")
    monkeypatch.setattr(tern, "new_tab", lambda *a: pytest.fail("launched OpenCode after toggle"))
    file.write_text("[overflow]\noff = []\n", encoding="utf-8")

    def reached(now):
        if now == moment:
            file.write_text('[overflow]\noff = ["opencode"]\n', encoding="utf-8")
        return "note", "test"

    monkeypatch.setattr(handoff_writer, "write_handoff", lambda *a, **kw: reached("note"))
    with pytest.raises(DelegateError, match="switched off"):
        handover.start("opus", chat="claude-1", provider="omp", model=ZEN, auto_note=True, on_status=lambda stage, _: reached(stage))
    assert not list((tmp_path / "handoffs").glob("handoff-*.md"))


def test_switching_it_off_counts_at_once(monkeypatch, tmp_path):
    file = tmp_path / "routes.toml"
    monkeypatch.setenv("CENTAUR_ROUTES", str(file))
    monkeypatch.setitem(panel.OVERFLOW, "off", ())  # a server that started while it was on
    file.write_text("[overflow]\noff = []\n", encoding="utf-8")
    assert not panel.is_off("opencode") and providers.build_command("omp", ["omp"], "hi", ".", model=ZEN)
    file.write_text('[overflow]\noff = ["opencode"]\n', encoding="utf-8")
    with pytest.raises(DelegateError):
        providers.build_command("omp", ["omp"], "hi", ".", model=ZEN)


def test_a_chat_there_is_known_for_what_it_is():
    assert handover._guess_app("", "opencode-go/claude-opus-5-6:high") == "OMP"
    assert panel.slot_for("omp", "opencode-go/claude-opus-5-6:high") == "opus"


def test_a_local_model_needs_no_subscription(desk):
    started, states, *_ = desk
    spent = {"available": False, "quota_exhausted": True, "problem": "7d 100% used"}
    states.update(omp={**spent, "subscriptions": {"stencil": spent}})
    assert not spawn(provider="omp", model="llama.cpp/muse-glimmer-30b")[0] and len(started) == 1
    assert spawn(provider="omp", model="stencil/openai/gpt-6.3-astra")[0]


# -- a chat that was moved ---------------------------------------------------------------


def test_a_moved_chat_can_not_start_or_direct_helpers(desk, monkeypatch):
    started, _, moved, _ = desk
    sent = []
    monkeypatch.setattr(jobs, "send", lambda *a: sent.append(a))
    moved(10, 20)
    failed, said = spawn()
    assert failed and "The new lead" in said and not started
    (failed, said), = call(("delegate_send", {"delegate_id": "claude-1", "prompt": "x"}))
    assert failed and "leads the work now" in said and not sent
    (failed, said), = call(("chat_handoff", {"to": "opus", "note": "n"}))
    assert failed and "leads the work now" in said  # or there would be three
    (failed, said), = call(("chat_handoff", {"to": "opus", "note": "n", "chat": "claude-1"}))
    assert failed and "leads the work now" in said  # nor by naming itself
    monkeypatch.setattr(jobs, "stop", lambda *a: sent.append(a) or {"status": "stopped"})
    (failed, said), = call(("delegate_stop", {"delegate_id": "claude-1"}))
    assert failed and "leads the work now" in said and not sent
    (failed, said), = call(("orchestrator_capabilities", {}))
    assert not failed and "leads the work now" in said["this_chat_moved"]


def test_the_owner_can_come_back_to_a_moved_chat(desk, monkeypatch):
    started, _, moved, _ = desk
    moved(10, 20)
    assert not spawn(confirm_moved=True)[0] and len(started) == 1
    monkeypatch.setattr(handover, "start", lambda *a, **kw: {"moved": "x"})
    (failed, said), = call(("chat_handoff", {"to": "opus", "note": "n", "confirm_moved": True}))
    assert not failed, said


def test_it_does_not_guess_which_of_several_omp_chats_is_calling(desk, monkeypatch, tmp_path):
    started, _, moved, _ = desk
    moved(10, 20)
    logs = {pane: tmp_path / f"{pane}.jsonl" for pane in (10, 11)}
    for log in logs.values():
        log.write_text("x", encoding="utf-8")
    monkeypatch.setattr(tern, "omp_chats", lambda: logs)
    assert not spawn()[0]
    del logs[11]
    assert spawn()[0]


def test_a_chat_that_leads_is_left_alone(desk, monkeypatch):
    started, _, moved, open_tabs = desk
    assert not spawn()[0]
    (_, said), = call(("orchestrator_capabilities", {}))
    assert "this_chat_moved" not in said
    moved(10, 30)  # to a tab that has been closed since: this one is all there is
    assert not spawn()[0]
    moved(30, 20)  # which had been moved on itself, to one that is open
    assert spawn()[0]
    moved(20, 10)  # and back here
    assert not spawn()[0]
    assert len(started) == 3


def test_outside_tern_nothing_counts_as_moved(desk, monkeypatch):
    monkeypatch.delenv("TERN_PANE")
    assert not spawn()[0]


FIRST, SECOND = "00000000-0000-0000-0000-000011111111", "00000000-0000-0000-0000-000022222222"


@pytest.fixture
def claude(monkeypatch, tmp_path):
    """`claude(session)`: Claude, and so its MCP server, starts now with that session. `saved` says if it has a transcript."""
    folder = tmp_path / "claude" / "projects" / "p"
    folder.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))

    def start(session, saved=True):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        monkeypatch.setattr(jobs, "_BEGAN", time.time() + 0.001)
        if saved:
            (folder / f"{session}.jsonl").write_text("{}", encoding="utf-8")

    return start


def test_a_moved_chat_stays_moved_after_a_clear(desk, claude):
    """Claude keeps giving its MCP server the id from before the `/clear`, so that id can't free the pane."""
    started, _, _, _ = desk
    claude(FIRST)
    time.sleep(0.02)
    assert handover._leave_a_card("claude-22222222", 20, pane_override=10)  # what was on screen when Route was pressed
    assert spawn()[0] and not started
    claude(SECOND)  # opened again
    assert spawn()[0] and not started
    claude("00000000-0000-0000-0000-000033333333", saved=False)  # `--continue` can pass on an id that no chat has
    assert spawn()[0] and not started
    claude("00000000-0000-0000-0000-000033333333")  # a chat of its own, begun since
    assert not spawn()[0] and len(started) == 1


def test_a_handoff_after_a_clear_leaves_a_card(desk, claude, monkeypatch):
    asked = []
    listed = {"calls": [{"id": "claude-22222222"}]}
    monkeypatch.setattr(handover, "_listed", lambda *a, **kw: asked.append(a) or listed["calls"])
    claude(FIRST)
    assert handover._called_from("claude-22222222", "a note of some length")  # the call is saved there
    assert not handover._called_from("claude-11111111", "a note of some length")
    listed["calls"] = [{"id": "claude-11111111"}, {"id": "claude-22222222"}]  # both once made this call: the app decides
    assert handover._called_from("claude-11111111", "") and not handover._called_from("claude-22222222", "")
    listed["calls"] = [{"id": "claude-11111111", "at": 50}, {"id": "claude-22222222", "at": 60}]  # this call is the later one
    assert handover._called_from("claude-22222222", "") and not handover._called_from("claude-11111111", "")
    listed["calls"] = []  # not saved yet
    assert handover._called_from("claude-11111111", "") and not handover._called_from("claude-22222222", "")
    assert asked[0][2:] == ("--calling", "chat_handoff", "a note of some length")


def test_each_chat_moved_out_of_a_pane_is_remembered(desk, claude):
    started, _, _, open_tabs = desk
    open_tabs.add(30)
    assert handover._leave_a_card("claude-11111111", 20, pane_override=10)
    assert handover._leave_a_card("claude-22222222", 30, pane_override=10)
    time.sleep(0.02)
    for session, to in ((FIRST, 20), (SECOND, 30)):
        claude(session)
        assert jobs.moved_to(10, chat=jobs.sure_chat_id(10)) == to
    claude("00000000-0000-0000-0000-000033333333")
    assert not spawn()[0] and len(started) == 1
    assert handover._leave_a_card("claude-22222222", 20, pane_override=10)  # again: once is enough
    rec = jobs.read_record(jobs.state_home() / "moved" / "10.json")
    assert [m["chat"] for m in rec["earlier"]] == ["claude-11111111"] and "earlier" not in rec["earlier"][0]


def test_a_move_is_followed_past_other_chats_that_left_the_same_tab(desk, claude):
    started, _, _, open_tabs = desk
    open_tabs.update({30, 40})
    assert handover._leave_a_card("claude-11111111", 20, pane_override=10)
    assert handover._leave_a_card("codex-99999999", 30, pane_override=20)
    assert handover._leave_a_card("gemini-55555555", 40, pane_override=20)  # another chat, opened there later
    time.sleep(0.02)
    claude(FIRST)
    assert jobs.moved_to(10, chat="claude-11111111") == 30
    open_tabs.discard(40)
    assert spawn()[0] and not started


def test_moved_protection_tracks_chat_identity_and_direction(desk, claude, monkeypatch):
    started, _, _, open_tabs = desk
    open_tabs.update({10, 20})
    assert handover._leave_a_card("claude-11111111", 20, pane_override=10)
    # Different session reused in pane 10 is allowed.
    time.sleep(0.02)
    claude(SECOND)
    assert not spawn()[0] and len(started) == 1
    # Same moved session in pane 10 is still refused.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-0000-0000-000011111111")
    assert spawn()[0]
    # Round-trip 10 -> 20 -> 10 across providers (new chat id in pane 20): pane 10 leads again, pane 20 is refused.
    assert handover._leave_a_card("codex-99999999", 10, pane_override=20)
    assert not spawn()[0] and len(started) == 2
    monkeypatch.setenv("TERN_PANE", "20")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "00000000-0000-0000-0000-000099999999")
    failed, said = spawn()
    assert failed and "leads the work now" in said
    # Multi-hop cross-provider chain 10 -> 20 -> 30 with closed middle pane 20 still blocks pane 10.
    open_tabs.discard(20)
    open_tabs.add(30)
    assert handover._leave_a_card("codex-99999999", 30, pane_override=20)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("TERN_PANE", "10")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-0000-0000-000011111111")
    failed, said = spawn()
    assert failed and "leads the work now" in said


def test_explicit_handoff_with_empty_note_still_protects_old_chat(desk, claude, monkeypatch, tmp_path):
    started, _, _, open_tabs = desk
    open_tabs.add(20)
    monkeypatch.setenv("TERN_PANE", "10")
    monkeypatch.setattr(panel, "SLOTS", {"opus": {"provider": "claude", "model": "claude-opus-5-6"}})
    monkeypatch.setattr(handover, "_centaur", lambda *a, **kw: json.dumps([
        {"id": "claude-11111111", "app": "Claude", "title": "t", "model": "m", "folder": str(tmp_path), "at": 1, "mine": True},
        {"id": "claude-22222222", "app": "Claude", "title": "t2", "model": "m", "folder": str(tmp_path), "at": 1, "mine": False},
    ]) if a[0] == "chats" else "record")
    monkeypatch.setattr(tern, "new_tab", lambda *a: 20)
    monkeypatch.setattr(tern, "rename", lambda *a: None)
    monkeypatch.setattr(tern, "tab_name", lambda *a: None)
    # Case 1: session id matches caller.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-0000-0000-000011111111")
    (failed, out), = call(("chat_handoff", {"to": "opus", "chat": "claude-11111111", "note": ""}))
    assert not failed and out["this_tab"] != "stays open"
    failed, said = spawn()
    assert failed and "leads the work now" in said and not started
    # Counterfactual: moving a different chat leaves pane 10 unblocked.
    (jobs.state_home() / "moved" / "10.json").unlink()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "00000000-0000-0000-0000-000022222222")
    (failed, out), = call(("chat_handoff", {"to": "opus", "chat": "claude-11111111", "note": ""}))
    assert not failed and out["this_tab"] == "stays open"
    assert not spawn()[0] and len(started) == 1
    # Case 2: no env var, resolved via --calling chat_handoff <chat>.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    asked = []
    def centaur_calling(*a, **kw):
        asked.append(a)
        if a[0] == "chats":
            return json.dumps([
                {"id": "claude-11111111", "app": "Claude", "title": "t", "model": "m", "folder": str(tmp_path), "at": 1, "mine": True}
            ])
        return "record"
    monkeypatch.setattr(handover, "_centaur", centaur_calling)
    (failed, out), = call(("chat_handoff", {"to": "opus", "chat": "claude-11111111", "note": ""}))
    assert not failed and out["this_tab"] != "stays open"
    assert any("--calling" in call_args and "claude-11111111" in call_args for call_args in asked)
    assert spawn()[0]
