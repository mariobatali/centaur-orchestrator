import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import git
from test_server import call

from tern_orchestrator import DelegateError, cli, jobs, panel, providers, server, teamnotes


@pytest.fixture
def launch(fake, monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "_launch_worker", lambda job, turn: None)
    monkeypatch.setattr(server, "_describe", lambda p: {"quota": {"summary": "5h 40%"}})
    monkeypatch.setattr(jobs.gitinfo, "snapshot", lambda *a, **kw: None)

    def spawn(**options):
        args = dict(provider="claude", prompt="review", cwd=str(tmp_path), judge_of="openai")
        return jobs.spawn(**{**args, **options})

    return spawn


def finish(helper, **fields):
    turn = jobs._turns(jobs._job_dir(helper))[-1]
    jobs.write_json(turn / "result.json", {"status": "completed", "session_id": "s", **fields})


@pytest.mark.parametrize("answer,want", [
    ("VERDICT: PASS", "PASS"),
    ("**VERDICT: revise**", "REVISE"),
    ("### Verdict: **Backtrack**.", "BACKTRACK"),
    ("**Verdict:** PASS.\nVERDICT: pass", "PASS"),
    ("VERDICT: PASS\nVERDICT: REVISE", "none given"),
    ("My verdict: PASS\nVERDICT: PASS if fixed", "none given"),
    ("- `VERDICT: PASS`", "PASS"),
    ("> VERDICT: REVISE", "REVISE"),
    ("- `VERDICT: PASS`\nVERDICT: BACKTRACK", "none given"),
    ("", "none given"),
])
def test_verdict(answer, want):
    assert teamnotes.verdict(answer) == want


def test_declaration_and_exact_binding(launch):
    with pytest.raises(DelegateError, match="judge_of"):
        launch(notes="blind", judge_of=None)
    with pytest.raises(DelegateError, match="anthropic.*gemini.*openai"):
        launch(judge_of="openai,other")
    with pytest.raises(DelegateError, match="unknown judge model"):
        launch(model="other", confirm_review=True)
    wrapped = panel.FALLBACKS["astra"][0]["model"]
    with pytest.raises(DelegateError, match="openai"):
        launch(provider="omp", model=wrapped)
    with pytest.raises(DelegateError, match="anthropic"):
        launch(judge_of="openai, anthropic")
    assert not jobs.all_ids()
    explorer = launch(notes="blind", judge_of="none")
    assert "judge_of" not in jobs.read_record(jobs._job_dir(explorer) / "job.json")
    for mode in ("share", "off"):
        helper = launch(notes=mode, judge_of="OpenAI, gemini")
        job = jobs.read_record(jobs._job_dir(helper) / "job.json")
        assert job["notes"] == "blind" and job["judge_of"] == ["openai", "gemini"]


def test_undeclared_writer(launch):
    writer = launch(judge_of=None, notes="off")
    finish(writer, changes={"modified_untracked": ["a"]})
    with pytest.raises(DelegateError, match=writer):
        launch()
    with pytest.raises(DelegateError, match=writer):
        launch(confirm_review=True)  # a yes to more reviews is not a yes to this
    state = jobs.status(launch(confirm_same_family=True))
    assert state["reviews"] == "1 of 3" and state["same_family"]


def test_same_family_needs_its_own_yes(launch):
    with pytest.raises(DelegateError, match="confirm_same_family=true"):
        launch(judge_of="anthropic", confirm_review=True)
    other = launch()
    assert "same_family" not in jobs.status(other)
    judge = launch(judge_of="anthropic", confirm_same_family=True)
    assert jobs.status(judge)["same_family"] and jobs.status(judge)["reviews"] == "2 of 3"
    briefs = [(jobs._job_dir(j) / "turn-1/prompt.md").read_text() for j in (other, judge)]
    assert [teamnotes.ONE_AT_A_TIME in b for b in briefs] == [False, True]
    assert all(b.endswith(teamnotes.ASK_VERDICT) for b in briefs)
    finish(judge)
    jobs.send(judge, "look again")  # the yes holds for this judge
    assert jobs.status(judge)["same_family"]
    with pytest.raises(jobs.ReviewLimit):  # but opens no more reviews
        launch(judge_of="anthropic", confirm_same_family=True)
    with pytest.raises(DelegateError, match="confirm_same_family=true"):  # and holds for no other judge
        launch(judge_of="anthropic", confirm_review=True)


def test_a_judge_whose_family_then_fixes_it_needs_a_yes(launch):
    judge = launch()
    finish(judge)
    fixer = launch(judge_of=None, notes="off")
    finish(fixer, changes={"diff_stat": "1 file changed"})
    (error, message), = call(("delegate_send", dict(delegate_id=judge, prompt="recheck")))
    assert error and fixer in message and "confirm_same_family=true" in message
    (error, sent), = call(("delegate_send", dict(delegate_id=judge, prompt="recheck", compact=True, confirm_same_family=True)))
    assert not error and sent["same_family"] and sent["reviews"] == "2 of 3"


def test_a_writer_that_moved_counts_for_both_families(launch):
    writer = launch(judge_of=None, notes="off")
    finish(writer, changes={"diff_stat": "1 file changed"})
    path = jobs._job_dir(writer) / "job.json"
    job = jobs.read_record(path)
    jobs.write_json(path, {**job, "provider": "codex", "model": panel.default_model("codex"),
                           "original_provider": job["provider"], "original_model": job["model"]})
    with pytest.raises(DelegateError, match=writer):
        launch(judge_of="gemini")  # a claude judge
    with pytest.raises(DelegateError, match=writer):
        launch(judge_of="gemini", provider="codex")


def test_a_judge_that_leaves_a_file_is_no_author(launch):
    judge = launch(access="write")
    finish(judge, verdict="REVISE", changes={"new_files": ["repro.py"]})
    jobs.send(judge, "look again")
    finish(judge)
    assert jobs.status(launch())["reviews"] == "3 of 3"


def test_overflow_checks_the_new_binding(launch, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_describe", lambda p: {"quota_exhausted": True})
    monkeypatch.setattr(server, "_pick_overflow", lambda *a: panel.FALLBACKS["astra"][0])
    (error, message), = call(("delegate_spawn", dict(provider="claude", cwd=str(tmp_path),
                                                    prompt="review", judge_of="openai")))
    assert error and "openai" in message and not jobs.all_ids()


def test_race_for_last_review(launch, monkeypatch):
    launch()
    launch()
    ready = threading.Barrier(2, timeout=10)

    def snapshot(*args, **kwargs):
        ready.wait()

    monkeypatch.setattr(jobs.gitinfo, "snapshot", snapshot)

    def try_one(_):
        try:
            return jobs.status(launch())["reviews"]
        except jobs.ReviewLimit:
            return "blocked"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(try_one, range(2))) == ["3 of 3", "blocked"]
    assert len(list((jobs.state_home() / "jobs").iterdir())) == 3


def test_last_place_taken_while_making_a_worktree(launch, repo, monkeypatch):
    launch(cwd=str(repo))
    launch(cwd=str(repo))
    original = jobs.gitinfo.add_worktree

    def add(*args):
        tree = original(*args)
        launch(cwd=str(repo))
        return tree

    monkeypatch.setattr(jobs.gitinfo, "add_worktree", add)
    with pytest.raises(jobs.ReviewLimit):
        launch(cwd=str(repo), worktree=True)
    assert not list(jobs.worktree_home().iterdir())
    assert not git(repo, "branch", "--list", "tern/*")
    assert len(jobs.all_ids()) == 3


def test_refusal_and_confirmation(launch, monkeypatch):
    helper = launch()
    for _ in range(2):
        finish(helper)
        jobs.send(helper, "more")
    finish(helper, verdict="REVISE")
    folder = jobs._job_dir(helper)
    lead = jobs._lead_of(folder)
    monkeypatch.setattr(jobs.gitinfo, "add_worktree", lambda *a: pytest.fail("created a worktree"))
    with pytest.raises(jobs.ReviewLimit):
        launch(worktree=True)
    assert jobs.all_ids() == [helper]
    args = dict(delegate_id=helper, prompt="again", compact=True)
    (error, message), = call(("delegate_send", args))
    assert error and all(s in message for s in ("3 of 3", helper, "REVISE", "5h 40%", "confirm_review=true"))
    assert jobs._lead_of(folder) == lead and jobs.latest_turn(helper) == 3
    (error, sent), = call(("delegate_send", dict(args, confirm_review=True)))
    assert not error and sent["reviews"] == "1 of 3"
    assert jobs._lead_of(folder)["confirm_review"] is True
    assert jobs.status(launch())["reviews"] == "2 of 3"


def test_moved_lead_and_quiet_gap(launch, monkeypatch):
    lead = {"lead_pane": 7, "lead_chat": "a"}
    monkeypatch.setattr(jobs, "_lead", lambda: lead)
    monkeypatch.setattr(jobs, "moved_to", lambda pane, chat=None: 9 if pane == 7 else None)
    launch(judge_of=None)
    finish(launch(), never_opened=True, status="failed")
    launch()
    lead.update(lead_pane=9, lead_chat="b")
    assert jobs.status(launch())["reviews"] == "2 of 3"
    for helper in jobs.all_ids():
        spec = jobs._job_dir(helper) / "turn-1/spec.json"
        jobs.write_json(spec, {**jobs.read_record(spec), "started_at": time.time() - 12 * 3600})
    assert jobs.status(launch())["reviews"] == "1 of 3"


def test_another_lead_cannot_take_over_on_refusal(launch, monkeypatch):
    lead = {"lead_chat": "a", "lead_pane": 7}
    monkeypatch.setattr(jobs, "_lead", lambda: lead)
    helper = launch()
    finish(helper)
    lead.update(lead_chat="b")
    for _ in range(3):
        launch()
    with pytest.raises(jobs.ReviewLimit):
        jobs.send(helper, "again")
    assert jobs._lead_of(jobs._job_dir(helper))["lead_chat"] == "a"


def test_long_series_and_broken_records(launch):
    for hours in (22, 11):
        spec = jobs._job_dir(launch()) / "turn-1/spec.json"
        jobs.write_json(spec, {**jobs.read_record(spec), "started_at": time.time() - hours * 3600})
    broken = jobs._job_dir(launch()) / "turn-1/spec.json"
    broken.write_text("{")
    assert jobs.status(launch())["reviews"] == "3 of 3"


def test_bad_review_settings(tmp_path):
    routes = tmp_path / "routes.toml"
    routes.write_text("[review]\nbefore_asking = true\nquiet_hours = -1\n")
    assert panel.load_review(routes) == {"before_asking": 3, "quiet_hours": 12}


def test_manual_reroute_counts(launch):
    launch()
    launch()
    helper = launch()
    finish(helper)
    before = jobs.read_record(jobs._job_dir(helper) / "job.json")
    with pytest.raises(DelegateError, match="openai wrote this change"):
        jobs.reroute_delegate(helper, "codex", panel.default_model("codex"), "continue")
    assert jobs.read_record(jobs._job_dir(helper) / "job.json") == before
    state = jobs.reroute_delegate(helper, "agy", panel.default_model("agy"), "continue")
    assert state["reviews"] == "4 of 3"
    with pytest.raises(jobs.ReviewLimit, match="4 of 3"):
        launch()


def test_short_brief_keeps_verdict(launch, monkeypatch):
    build = providers.build_command

    def short(*args, **kw):
        if teamnotes.ASK in kw["prompt"]:
            raise DelegateError("too long")
        return build(*args, **kw)

    monkeypatch.setattr(providers, "build_command", short)
    turn = jobs._job_dir(launch(provider="agy")) / "turn-1"
    assert (turn / "prompt.md").read_text().endswith(teamnotes.ASK_VERDICT)


def test_worker_to_compact_wait(fake, repo, monkeypatch):
    monkeypatch.setattr(server, "_describe", lambda p: {})
    args = dict(provider="claude", cwd=str(repo), prompt="check\nVERDICT: PASS", judge_of="openai", compact=True)
    (_, spawned), (_, waited) = call(
        ("delegate_spawn", args),
        ("delegate_wait", lambda out: {"delegate_ids": [out[0][1]["delegate_id"]], "compact": True}),
    )
    assert spawned["reviews"] == "1 of 3"
    assert waited["delegates"][0]["verdict"] == "PASS"
    assert "PASS" in cli._wait_line(jobs.turn_outcome(spawned["delegate_id"], 1))
