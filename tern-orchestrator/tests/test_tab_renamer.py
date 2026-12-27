import json
from unittest.mock import Mock

import pytest

from tern_orchestrator import cli, handoff_writer as writer, handover, panel, providers, server, tern
from tern_orchestrator import tab_renamer as tabs


def put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def tab(pid, name="", **fields):
    return dict(id=100 + pid, name=name, blocks=[dict(id=pid, **fields)])


@pytest.fixture
def layout(tmp_path, monkeypatch):
    monkeypatch.setenv("TERN_ORCH_HOME", str(tmp_path))
    monkeypatch.setattr(panel, "workspace_root", lambda root: tmp_path)
    monkeypatch.setattr(handover, "find_chat_for_pane", Mock(side_effect=ValueError))
    session = dict(tabs=[tab(1, command="codex")], parked=[])
    monkeypatch.setattr(tern, "inspect", lambda: dict(sessions=[session]))
    monkeypatch.setattr(tern, "rename", Mock())
    monkeypatch.setattr(server, "quota_report", lambda: {
        "claude": dict(available=True, week_used=20), "agy": dict(available=True, session_used=3),
        "codex": dict(available=True, week_used=10)})
    monkeypatch.setattr(writer, "_run_subscription_writer", Mock(return_value='{"1":"🔧 Atlas builds"}'))
    monkeypatch.setattr(writer, "_run_omp_writer", Mock(return_value=None))
    monkeypatch.setattr(writer, "omp_subscriptions", lambda *_: pytest.fail("paid writer probe"))
    monkeypatch.setattr(writer, "ensure_glimmer", Mock(return_value=True))
    monkeypatch.setattr(providers, "find_exe", lambda _: ["omp"])
    return session


def test_order_and_fallback(layout):
    writer._run_subscription_writer.side_effect = [None, "not json", '{"1":"Resume handoff"}']
    writer._run_omp_writer.return_value = '```json\n{"1":"🧭 Atlas map tests"}\n```'
    result = tabs.rename_tabs()
    assert result["writer"].startswith("glimmer:")
    assert [call.args[0] for call in writer._run_subscription_writer.call_args_list] == [
        "agy", "codex", "claude"]
    assert writer._run_omp_writer.call_args.args[1:3] == (panel.HANDOFF["glimmer_model"], "high")
    writer.ensure_glimmer.assert_called_once()
    tern.rename.assert_called_once_with(1, "🧭 Atlas map tests")


def test_unavailable(layout, monkeypatch):
    monkeypatch.setattr(server, "quota_report", lambda: {
        "agy": dict(available=False), "codex": dict(available=True, week_used=writer.SUBSCRIPTION_MAX_USED),
        "claude": dict(available=True, session_used=100)})
    assert not tabs.rename_tabs()["ok"]
    writer._run_subscription_writer.assert_not_called()
    writer._run_omp_writer.assert_called_once()
    tern.rename.assert_not_called()


def test_handoff_and_parked_cards(layout, tmp_path):
    root = tmp_path / ".tern_handoffs"
    root.mkdir()
    (root / "handoff-code-123.md").write_text(
        "# Atlas\n## The last lead's note\nMap work\n" + "x" * 5000 +
        "\n## What was done\nBuilt trails\n# The owner's next message\nCheck rivers")
    layout["tabs"][0]["blocks"][0]["args"] = ["read handoff-code-123.md"]
    layout["parked"] = [dict(id=i) for i in (2, 3, 4)]
    put(tmp_path / "moved/2.json", dict(to=20))
    put(tmp_path / "moved/20.json", dict(to=1))
    for pid, status in [(3, "completed"), (4, "running")]:
        put(tmp_path / f"panes/{pid}.json", dict(parent_pane=2, delegate_id="test", status=status))
    put(tmp_path / "jobs/test/job.json", dict(cwd="Atlas", label="review", provider="claude"))
    context = put(tmp_path / "ctx.json", [dict(pane=1, delegates=[dict(pane=5, label="earlier")])])
    writer._run_subscription_writer.return_value = 'Result: {"1":"`●9 ✓2  └ 🔧 Atlas builds · astra`"}'
    result = tabs.rename_tabs(context_file=context)
    assert result["ok"]
    row, = json.loads(writer._run_subscription_writer.call_args.args[2])
    assert all(word in row["handoff"] for word in ("Atlas", "Map work", "Built trails", "Check rivers"))
    assert row["moved_count"] == 1 and len(row["delegates"]) == 3
    assert row["delegates"][1]["cwd"] == "Atlas"
    handover.find_chat_for_pane.assert_not_called()
    tern.rename.assert_called_once_with(1, "●1 ✓1 ↩1  🔧 Atlas builds")


def test_filter_and_saved_chat(layout, tmp_path, monkeypatch):
    layout["tabs"][0]["blocks"][0]["program"] = "pwsh.exe"
    layout["tabs"].extend([tab(2, program="inbox.inbox"), tab(3, program="pwsh.exe", command="pwsh"),
                           tab(4, command="claude"), tab(5, command="agy"), tab(6, live=False),
                           tab(7, command="agy"), tab(8, command="claude"), tab(9, program="quota.usage")])
    layout["tabs"][3]["blocks"].append(dict(id=40))
    layout["parked"] = [dict(id=5)]
    put(tmp_path / "panes/7.json", {})
    put(tmp_path / "tern_orchestrator/.state/panes/8.json", {})
    monkeypatch.setattr(handover, "find_chat_for_pane", lambda *a, **kw: dict(id="abc"))
    monkeypatch.setattr(handover, "_centaur", lambda *a: "# Saved project")
    assert tabs.rename_tabs()["ok"]
    row, = json.loads(writer._run_subscription_writer.call_args.args[2])
    assert row["pane"] == 1 and "Saved project" in row["saved_chat"]
    ctx = put(tmp_path / "ctx.json", [dict(pane=i, provider="claude", model="opus", command="claude")
                                      for i in (2, 4, 5, 6, 7, 8, 9, 10)])
    assert not tabs.rename_tabs(context_file=ctx)["renamed"]
    writer._run_subscription_writer.assert_called_once()


def test_cli_and_stale_tallies(layout, capsys):
    layout["tabs"][0]["name"] = "●9  🔧 Atlas builds"
    assert cli.main(["rename-tabs", "--json", "--dry-run"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["dry_run"] and result["renamed"][0]["name"] == "🔧 Atlas builds"
    layout["tabs"][0]["name"] = "🔧 Atlas builds"
    assert tabs.rename_tabs()["unchanged"]
    tern.rename.assert_not_called()


def test_split_during_inference(layout):
    def split(*args, **kwargs):
        layout["tabs"][0]["blocks"].append(dict(id=42))
        return '{"1":"🔧 Atlas builds"}'
    writer._run_subscription_writer.side_effect = split
    assert tabs.rename_tabs()["skipped"] == [1]
    tern.rename.assert_not_called()


def test_fresh_counts_and_partial_response(layout, tmp_path):
    layout["tabs"].extend([tab(6, command="agy"), tab(7, command="claude")])
    layout["parked"] = [{"id": 2}]
    path = put(tmp_path / "panes/2.json", dict(parent_pane=1, status="running"))

    def finish(*args, **kwargs):
        put(path, dict(parent_pane=1, status="completed"))
        return '{"1":"🧭 Atlas route tests","6":"Take over","7":"🔧 Tools fixes","99":"🧭 Other tab"}'

    writer._run_subscription_writer.side_effect = finish
    result = tabs.rename_tabs()
    assert result["skipped"] == [6]
    assert [r["name"] for r in result["renamed"]] == ["✓1  🧭 Atlas route tests", "🔧 Tools fixes"]
    assert tern.rename.call_count == 2
    writer._run_subscription_writer.assert_called_once()


def test_no_paid_paths_even_with_invalid_config(layout, monkeypatch):
    monkeypatch.setitem(panel.TAB_RENAMER, "order", ("opencode", "stencil", "glimmer"))
    monkeypatch.setitem(panel.TAB_RENAMER, "glimmer_model", "stencil/other")
    assert not tabs.rename_tabs()["ok"]
    writer._run_omp_writer.assert_not_called()
    writer._run_subscription_writer.assert_not_called()


def test_clean():
    for name in (
        "Take over chat",
        "handoff takeover",
        "Agi_territory handoff takeover",
        "Claude-123 handoff",
        "resume handoff",
        "chat handoff",
        "🧭 Transfer chat",
        "🧭 Continue previous chat",
        "🧭 Codex-cb6dd498 chat continuation",
    ):
        assert not tabs._clean(name), name
    for name in (
        "🔧 Centaur handoff writer tests",
        "🔧 Centaur handoff quota routing",
        "🔧 Fix handoff_writer.py quota",
    ):
        assert tabs._clean(name) == name
    assert tabs._clean('"├ 🧭 Atlas\npaths · opus"') == "🧭 Atlas paths"
    assert tabs._clean("🧭 Atlas paths " + "x" * 40) == "🧭 Atlas paths"


def test_inherit_and_override(tmp_path):
    path = tmp_path / "routes.toml"
    path.write_text('[handoff]\nglimmer_model="llama.cpp/example"\nglimmer_effort="medium"\nsubscription_slots=["a"]\n'
                    '[tab_renamer]\norder=["subscriptions", "glimmer"]\n')
    assert panel.load_tab_renamer(path) == dict(order=("subscriptions", "glimmer"), glimmer_model="llama.cpp/example",
                                                glimmer_effort="high", subscription_slots=("a",))
    path.write_text('[handoff]\nglimmer_model="llama.cpp/example"\nsubscription_slots=["a"]\n'
                    '[tab_renamer]\norder=["glimmer"]\nglimmer_effort="low"')
    assert panel.load_tab_renamer(path) == dict(order=("glimmer",), glimmer_model="llama.cpp/example",
                                                glimmer_effort="low", subscription_slots=("a",))
