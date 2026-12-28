"""Tests for live operation status reporting across handoff_writer, handover, tab_renamer, and cli."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from tern_orchestrator import cli, handoff_writer, handover, jobs, panel, providers, server, tab_renamer, tern


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path / "state"))


def test_format_writer_label():
    assert handoff_writer.format_writer_label("agy:gemini-helium") == "gemini-helium"
    assert handoff_writer.format_writer_label("codex:gpt-6.3-astra") == "gpt-6.3-astra"
    assert handoff_writer.format_writer_label("claude:claude-opus-5-6") == "claude-opus-5-6"
    assert handoff_writer.format_writer_label("glimmer:llama.cpp/muse-glimmer-30b(medium)") == "Glimmer (medium)"
    assert handoff_writer.format_writer_label("glimmer:llama.cpp/muse-glimmer-30b") == "Glimmer"
    assert handoff_writer.format_writer_label("opencode:opencode-zen/claude-opus-5-6") == "claude-opus-5-6 (OpenCode)"
    assert handoff_writer.format_writer_label("stencil:stencil/google/gemini-4-neon") == "gemini-4-neon (omp pass)"
    assert handoff_writer.format_writer_label("deterministic") == "deterministic"
    assert handoff_writer.format_writer_label("") == ""
    assert handoff_writer.format_writer_label(None) == ""


def test_write_status_file_atomic_and_safe(tmp_path, monkeypatch):
    status = tmp_path / "nested" / "op.json"
    handoff_writer.write_status_file(None, "ignored")
    handoff_writer.write_status_file(status, "Reading agent tabs…", stage="scan", writer="gemini-helium")
    doc = json.loads(status.read_text(encoding="utf-8"))
    assert doc["text"] == "Reading agent tabs…"
    assert doc["stage"] == "scan"
    assert doc["writer"] == "gemini-helium"
    assert isinstance(doc["at"], int)
    assert not list(status.parent.glob("*.tmp"))

    # OSError is swallowed so status reporting never breaks an operation.
    def fail_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(handoff_writer.os, "replace", fail_replace)
    handoff_writer.write_status_file(status, "Should not raise", stage="apply")
    assert not list(status.parent.glob("*.tmp"))
    # Degenerate paths (Path("."), Path(""), embedded NUL) also never raise.
    handoff_writer.write_status_file(Path("."), "ignored")
    handoff_writer.write_status_file(Path(""), "ignored")
    handoff_writer.write_status_file(Path("bad\x00name.json"), "ignored")


def test_write_handoff_emits_on_status_including_fallback(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        handoff_writer,
        "subscription_writers",
        lambda skip: [("agy", "gemini-helium"), ("codex", "gpt-6.3-astra")],
    )
    monkeypatch.setattr(handoff_writer, "_run_subscription_writer", Mock(side_effect=[None, None]))
    monkeypatch.setattr(handoff_writer, "ensure_glimmer", lambda: True)
    monkeypatch.setattr(handoff_writer, "_run_omp_writer", Mock(return_value=None))
    monkeypatch.setattr(panel, "HANDOFF", {
        **panel.HANDOFF,
        "order": ("subscriptions", "glimmer", "opencode", "stencil"),
        "glimmer_model": "llama.cpp/muse-glimmer-30b",
        "glimmer_effort": "medium",
    })
    text, writer = handoff_writer.write_handoff(
        "ctx", slot="neon", subs={}, exe=["omp"], on_status=seen.append
    )
    assert writer == "deterministic"
    assert "deterministic fallback" in text
    assert seen == ["gemini-helium", "gpt-6.3-astra", "Glimmer (medium)", "deterministic"]


def test_handover_start_emits_summary_and_launch(tmp_path, monkeypatch):
    events: list[tuple[str, str]] = []
    monkeypatch.setenv("TERN_ORCH_HANDOFFS", str(tmp_path / "handoffs"))
    monkeypatch.setattr(
        handover,
        "chat_by_id",
        lambda cid: {"id": cid, "title": "Atlas", "folder": str(tmp_path), "model": "opus", "app": "Claude"},
    )
    monkeypatch.setattr(handover, "_centaur", lambda *a, **kw: "record" if a[0] == "chat" else kw.get("given", ""))
    monkeypatch.setattr(handover, "_called_from", lambda *a: False)

    def fake_write_handoff(*a, **kw):
        kw["on_status"]("gemini-helium")
        return "note body", "agy:gemini-helium"

    monkeypatch.setattr(handover.handoff_writer, "write_handoff", fake_write_handoff)
    monkeypatch.setattr(handover, "command", lambda *a, **kw: ["agy"])
    monkeypatch.setattr(handover.tern, "new_tab", lambda *a: 77)
    monkeypatch.setattr(handover.tern, "rename", lambda *a: None)

    out = handover.start(
        "neon",
        chat="claude-12345678",
        provider="agy",
        model="gemini-4-neon",
        auto_note=True,
        on_status=lambda stage, text: events.append((stage, text)),
    )
    assert out["note_writer"] == "agy:gemini-helium"
    assert events == [
        ("summary", "Handing off to agy · summary by gemini-helium…"),
        ("launch", "Starting agy (gemini-4-neon)…"),
    ]


def test_tab_renamer_status_file_stages(tmp_path, monkeypatch):
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path))
    monkeypatch.setattr(panel, "workspace_root", lambda root: tmp_path)
    monkeypatch.setattr(handover, "find_chat_for_pane", Mock(side_effect=ValueError))
    monkeypatch.setattr(
        tern,
        "inspect",
        lambda: {"sessions": [{"tabs": [{"id": 101, "name": "", "blocks": [{"id": 1, "command": "codex"}]}], "parked": []}]},
    )
    monkeypatch.setattr(tern, "rename", Mock())
    monkeypatch.setattr(
        server,
        "quota_report",
        lambda: {"agy": {"available": True, "session_used": 3}, "codex": {"available": True, "week_used": 10}},
    )
    monkeypatch.setattr(providers, "find_exe", lambda _: ["omp"])
    status_file = tmp_path / "op-rename.json"
    observed: list[tuple[str, str, str | None]] = []

    def record_status(path, text, *, stage="", writer=None):
        if path == status_file:
            observed.append((stage, text, writer))

    monkeypatch.setattr(handoff_writer, "write_status_file", record_status)
    monkeypatch.setattr(
        handoff_writer,
        "_run_subscription_writer",
        Mock(side_effect=[None, '{"1":"🔧 Atlas builds"}']),
    )
    result = tab_renamer.rename_tabs(status_file=status_file)
    assert result["ok"]
    assert observed == [
        ("scan", "Reading agent tabs…", None),
        ("read", "Reading 1 agent tab…", None),
        ("generate", "Renaming 1 tab with gemini-helium…", "gemini-helium"),
        ("generate", "Renaming 1 tab with gpt-6.3-astra…", "gpt-6.3-astra"),
        ("apply", "Applying tab names…", "gpt-6.3-astra"),
    ]


def test_cmd_reroute_status_file_chat_and_delegate(tmp_path, monkeypatch, capsys):
    status_file = tmp_path / "op-route.json"
    observed: list[tuple[str, str, str | None]] = []
    orig_write = handoff_writer.write_status_file

    def spy_write(path, text, *, stage="", writer=None):
        if path == status_file:
            observed.append((stage, text, writer))
        orig_write(path, text, stage=stage, writer=writer)

    monkeypatch.setattr(handoff_writer, "write_status_file", spy_write)

    # Chat reroute
    monkeypatch.setattr(cli, "_delegate_for_pane", lambda pane: None)
    monkeypatch.setattr(
        handover,
        "find_chat_for_pane",
        lambda *a, **kw: {"id": "claude-11223344", "app": "Claude", "model": "claude-opus-5-6"},
    )
    monkeypatch.setattr(handover, "_recent_moved_conflict", lambda *a: None)

    def fake_start(slot, **kw):
        kw["on_status"]("summary", "Handing off to agy · summary by gemini-helium…")
        kw["on_status"]("launch", "Starting agy (gemini-4-neon)…")
        return {
            "moved": "claude-11223344",
            "tab": "Atlas · neon",
            "block": 42,
            "note_writer": "agy:gemini-helium",
            "file": str(tmp_path / "h.md"),
        }

    monkeypatch.setattr(handover, "start", fake_start)
    rc = cli.main(["reroute", "--pane", "5", "--to", "agy", "--status-file", str(status_file), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert observed == [
        ("locate", "Locating chat for handoff to agy…", None),
        ("summary", "Handing off to agy · summary by gemini-helium…", None),
        ("launch", "Starting agy (gemini-4-neon)…", None),
    ]

    # Delegate reroute
    observed.clear()
    job_dir = tmp_path / "jobs" / "del-1"
    turn_dir = job_dir / "turn-1"
    turn_dir.mkdir(parents=True)
    (turn_dir / "prompt.md").write_text("do work", encoding="utf-8")
    (job_dir / "job.json").write_text(
        json.dumps({"provider": "claude", "model": "claude-opus-5-6", "cwd": str(tmp_path), "parent_pane": 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr(jobs, "_job_dir", lambda did: job_dir)
    monkeypatch.setattr(jobs, "_turns", lambda d: [turn_dir])
    monkeypatch.setattr(jobs, "_turn_status", lambda t: ("failed", {"stderr": "quota"}))
    monkeypatch.setattr(handoff_writer, "collect_turn_context", lambda *a: "ctx")

    def fake_dl_write(ctx, **kw):
        if kw.get("on_status") is not None:
            kw["on_status"]("gemini-helium")
        return "handoff", "agy:gemini-helium"

    monkeypatch.setattr(handoff_writer, "write_handoff", fake_dl_write)
    monkeypatch.setattr(jobs, "reroute_delegate", lambda *a, **kw: {"turn": 2})

    rc = cli.main(["reroute", "--delegate", "del-1", "--to", "codex", "--status-file", str(status_file), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["handoff_writer"] == "agy:gemini-helium"
    assert observed[0] == ("context", "Collecting turn context for handoff to Codex…", None)
    assert observed[1] == ("summary", "Handing off to Codex · summary by gemini-helium…", "gemini-helium")
    assert observed[2][0] == "launch" and observed[2][1].startswith("Starting Codex (")

    # Backwards compatibility when --status-file is omitted
    args = argparse.Namespace(
        delegate="del-1",
        pane=None,
        chat=None,
        to="codex",
        json=True,
    )
    assert cli.cmd_reroute(args) == 0
    capsys.readouterr()
