"""Quota-aware routing, machine.json, per-tool overlays and generated files."""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from open_centaur import cli, machine, quota, route_text, routes, routing, rules

REPO_ROOT = Path(__file__).resolve().parent.parent


def reading(session=0.0, week=0.0, available=True, problem=None):
    return {"available": available, "session_used": session, "week_used": week, "problem": problem}


def fleet(**changes):
    return {**{p: reading() for p in ("claude", "codex", "agy")}, **changes}


def opencode(spent=5.0, budget=50.0):
    return {"available": True, "session_used": None, "week_used": None, "budget": budget, "spent": spent, "problem": None}


OUT = reading(available=False, problem="7d 100% used")


def launcher_panel():
    """tern-orchestrator's reader of the same registry. It is stdlib only, so it loads without that package."""
    path = REPO_ROOT / "tern-orchestrator" / "src" / "tern_orchestrator" / "panel.py"
    spec = importlib.util.spec_from_file_location("launcher_panel", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict("os.environ", {"CENTAUR_ROUTES": str(REPO_ROOT / "core" / "routes.toml")}):
        spec.loader.exec_module(module)
    return module


class QuotaRoutingTests(unittest.TestCase):
    def test_a_dry_provider_is_skipped_and_named(self):
        res = routing.resolve_route("scan", quota=fleet(claude=reading(available=False, problem="weekly limit")))
        self.assertEqual((res["status"], res["slot"], res["fallback_used"]), ("ok", "astra", True))
        self.assertEqual(res["skipped"], {"claude": "weekly limit"})

    def test_long_jobs_need_more_headroom_than_short_ones(self):
        limit = routes.load_routes(REPO_ROOT)["tasks"]["build"]["session_max"]
        # Just past the build limit: enough left for a scan, not for a build that may run half an hour.
        low = fleet(codex=reading(session=limit + 1), claude=reading(session=limit + 1))
        self.assertEqual(routing.resolve_route("scan", quota=low)["slot"], "sonnet")
        self.assertEqual(routing.resolve_route("build", quota=low)["slot"], "helium")
        # The boundary itself.
        self.assertEqual(routing.resolve_route("build", quota=fleet(codex=reading(session=limit - 0.1)))["slot"], "astra")
        self.assertEqual(routing.resolve_route("build", quota=fleet(codex=reading(session=limit)))["slot"], "opus")

    def test_a_spent_week_blocks_even_with_a_fresh_session(self):
        self.assertEqual(routing.resolve_route("build", quota=fleet(codex=reading(week=98)))["slot"], "opus")

    def test_when_everyone_is_low_the_best_option_runs_with_a_warning(self):
        limit = routes.load_routes(REPO_ROOT)["tasks"]["build"]["session_max"]
        res = routing.resolve_route("build", quota={p: reading(session=limit) for p in ("claude", "codex", "agy")})
        self.assertEqual((res["status"], res["slot"], res["low_headroom"]), ("ok", "astra", True))
        self.assertIn("low headroom", route_text.format_cli_route(res))
        dry = {p: reading(session=99) for p in ("claude", "codex", "agy")}
        self.assertEqual(routing.resolve_route("build", quota=dry)["status"], "blocked")

    def test_unknown_usage_does_not_block(self):
        res = routing.resolve_route("build", quota=fleet(codex=reading(session=None, week=None)))
        self.assertEqual(res["slot"], "astra")

    def test_no_quota_leaves_the_old_result_shape(self):
        self.assertNotIn("quota", routing.resolve_route("build"))
        self.assertNotIn("skipped", routing.resolve_route("build"))

    def test_slices_never_share_a_provider(self):
        res = routing.resolve_route("build", slices=5, runtime="t3")
        providers = [s["target"]["providerInstanceId"] for s in res["slices"]]
        self.assertEqual(providers, ["codex", "claudeAgent", "antigravity"])
        self.assertEqual(res["unplaced"], 2)
        self.assertIn("2 more: run after", route_text.format_cli_route(res))
        fewer = routing.resolve_route("build", slices=3, quota=fleet(codex=reading(available=False, problem="out")))
        self.assertEqual([s["provider"] for s in fewer["slices"]], ["claude", "agy"])
        self.assertEqual(fewer["unplaced"], 1)
        with self.assertRaises(ValueError):
            routing.resolve_route("build", slices=0)

    def test_judge_still_avoids_the_author_family(self):
        res = routing.resolve_route("judge_test", author_family="anthropic", quota=fleet(codex=reading(available=False, problem="out")))
        self.assertEqual(res["slot"], "helium")

    def test_t3_routes_say_whether_access_is_read_or_write(self):
        self.assertEqual(routing.resolve_route("judge_static", author_family="openai", runtime="t3")["access"], "read")
        self.assertEqual(routing.resolve_route("build", runtime="t3")["access"], "write")

    def test_limits_must_be_percentages(self):
        for where in ("quota", "build"):
            data = json.loads(json.dumps(routes.load_routes(REPO_ROOT)))
            (data["quota"] if where == "quota" else data["tasks"]["build"])["session_max"] = 0
            with self.assertRaises(ValueError):
                routes.validate_routes(data)


class QuotaProbeTests(unittest.TestCase):
    def probe(self, code):
        return [sys.executable, "-c", code]

    def test_probe_is_read_cached_and_refreshed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(quota.tempfile, "gettempdir", return_value=tmp):
            log = Path(tmp) / "calls"
            cmd = self.probe(
                f"import json,pathlib; p=pathlib.Path({str(log)!r}); p.write_text((p.read_text() if p.exists() else '')+'x');"
                "print(json.dumps({'claude': {'available': True, 'session_used': 40, 'week_used': None}}))"
            )
            first = quota.read_quota(cmd, Path(tmp), now=1000)
            self.assertEqual(first, {"claude": {"available": True, "problem": None, "session_used": 40.0, "week_used": None}})
            quota.read_quota(cmd, Path(tmp), now=1000 + quota.CACHE_SECONDS - 1)
            self.assertEqual(log.read_text(), "x")
            quota.read_quota(cmd, Path(tmp), now=1000 + quota.CACHE_SECONDS)
            self.assertEqual(log.read_text(), "xx")

    def answers(self, tmp, *readings):
        """A probe that gives these readings in turn, then repeats the last one. Also its call log."""
        log, script = Path(tmp) / "calls", Path(tmp) / "probe.py"
        script.write_text(
            "import json, pathlib\n"
            f"log = pathlib.Path({str(log)!r})\n"
            "n = len(log.read_text()) if log.exists() else 0\n"
            "log.write_text('x' * (n + 1))\n"
            f"rows = {list(readings)!r}\n"
            "print(json.dumps(rows[min(n, len(rows) - 1)]))\n",
            encoding="utf-8",
        )
        return [sys.executable, str(script)], log

    def test_what_a_sandboxed_shell_sees_is_not_kept_for_the_next_caller(self):
        well = {p: {**reading(10, 10), "reason": "ok"} for p in ("claude", "codex", "agy")}
        for why in ("no_login", "probe_failed"):
            blind = {**reading(None, None, False, why), "reason": why}
            # All three unseen, or only one of them beside a good and a spent one.
            spent = {**reading(100, 5, False, "quota exhausted"), "reason": "exhausted"}
            for first in ({p: blind for p in well}, {**well, "agy": blind}, {**well, "codex": spent, "agy": blind}):
                with self.subTest(why=why, first=first), tempfile.TemporaryDirectory() as tmp, \
                        patch.object(quota.tempfile, "gettempdir", return_value=tmp):
                    cmd, log = self.answers(tmp, first, well)
                    got = quota.read_quota(cmd, Path(tmp), now=1000)
                    self.assertEqual(got["agy"]["reason"], why)
                    self.assertFalse(got["agy"]["available"])
                    again = quota.read_quota(cmd, Path(tmp), now=1001)
                    self.assertTrue(all(r["available"] for r in again.values()))
                    self.assertEqual(routing.resolve_route("build", quota=again)["slot"], "astra")
                    quota.read_quota(cmd, Path(tmp), now=1002)
                    self.assertEqual(log.read_text(), "xx", "the good reading is kept")

    def test_three_spent_providers_stay_blocked_and_are_kept(self):
        spent = {p: {**reading(100, 20, False, "quota exhausted: 5h 100% used"), "reason": "exhausted"} for p in ("claude", "codex", "agy")}
        with tempfile.TemporaryDirectory() as tmp, patch.object(quota.tempfile, "gettempdir", return_value=tmp):
            cmd, log = self.answers(tmp, spent)
            for now in (1000, 1001):
                got = quota.read_quota(cmd, Path(tmp), now=now)
                self.assertIsNotNone(got)
                self.assertEqual(routing.resolve_route("build", quota=got)["status"], "blocked")
            self.assertEqual(log.read_text(), "x")

    def test_a_probe_without_reasons_is_kept_when_it_reached_an_account(self):
        out = reading(None, None, False, "no login")
        for first, calls in (
            ({"claude": out, "codex": out}, "xx"),
            ({"claude": out, "codex": reading(100, 5, False, "limit")}, "x"),
            ({"claude": out, "codex": reading(None, None)}, "x"),
        ):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(quota.tempfile, "gettempdir", return_value=tmp):
                cmd, log = self.answers(tmp, first)
                for now in (1000, 1001):
                    self.assertNotIn("reason", quota.read_quota(cmd, Path(tmp), now=now)["claude"])
                self.assertEqual(log.read_text(), calls)

    def test_a_broken_probe_means_unknown_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(quota.tempfile, "gettempdir", return_value=tmp):
            for code in ("raise SystemExit(3)", "print('not json')", "print('[]')"):
                self.assertIsNone(quota.read_quota(self.probe(code), Path(tmp)))
            self.assertIsNone(quota.read_quota(["no-such-probe-anywhere"], Path(tmp)))
            self.assertIsNone(quota.read_quota(None, Path(tmp)))

    def test_impossible_numbers_are_unknown_not_exhausted(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(quota.tempfile, "gettempdir", return_value=tmp):
            for number in ("1" + "0" * 400, "1e999", "-1", "110", "true", '"50"', "null"):
                row = '{"available": true, "session_used": %s, "week_used": 5}' % number
                got = quota.read_quota(self.probe(f"print('{{\"claude\": {row}}}')"), Path(tmp))
                self.assertEqual((got["claude"]["session_used"], got["claude"]["week_used"]), (None, 5.0), number)
                self.assertEqual(routing.resolve_route("scan", quota=got)["slot"], "sonnet")

    def test_the_timeout_covers_children_the_probe_started(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(quota.tempfile, "gettempdir", return_value=tmp), \
                patch.object(quota, "TIMEOUT_SECONDS", 1):
            child = "import time; time.sleep(20)"
            started = time.monotonic()
            hang = self.probe(f"import subprocess,sys; subprocess.run([sys.executable, '-c', {child!r}])")
            self.assertIsNone(quota.read_quota(hang, Path(tmp)))
            # A probe that answers and exits is not held up by a child it left behind.
            leave = self.probe(f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)']); print('{{\"claude\": {{}}}}')")
            self.assertIn("claude", quota.read_quota(leave, REPO_ROOT))
            self.assertLess(time.monotonic() - started, 5)

    def test_cli_routes_without_quota_when_the_probe_fails(self):
        facts = {"quota_command": ["no-such-probe-anywhere"]}
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli.machine, "load_machine", return_value=facts), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["route", "build"]), 0)
        self.assertIn("OK (build)", out.getvalue())
        self.assertIn("quota unknown", err.getvalue())


class MachineTests(unittest.TestCase):
    def workspace(self, tmp, facts=None):
        """A fake workspace: <tmp>/open_centaur checkout, <tmp>/notes.md, and a `demo` profile."""
        repo = Path(tmp) / "open_centaur"
        profile = repo / "profiles.local" / "demo"
        profile.mkdir(parents=True)
        (repo / "core").mkdir()
        for name in ("FLOW.md", "routes.toml"):
            (repo / "core" / name).write_text((REPO_ROOT / "core" / name).read_text(encoding="utf-8"), encoding="utf-8")
        (profile / "overlay.md").write_text("Shared overlay.\n", encoding="utf-8")
        (profile / "overlay.omp.md").write_text("Only for OMP.\n", encoding="utf-8")
        (Path(tmp) / "notes.md").write_text(
            "before\n<!-- GENERATED:BEGIN repos -->\nstale\n<!-- GENERATED:END -->\nafter\n", encoding="utf-8")
        facts = facts if facts is not None else {
            "repos": [{"name": "game", "path": "games/game", "branch": "main", "push": "ask", "remote": "me/game"}],
            "generated": {"notes.md": "repos"},
        }
        (profile / "machine.json").write_text(json.dumps(facts), encoding="utf-8")
        home = Path(tmp) / "home"
        (home / ".omp").mkdir(parents=True)
        return repo, home

    def sync(self, repo, home, check=False):
        with contextlib.redirect_stdout(io.StringIO()):
            return rules.sync_rules(check=check, profile="demo", repo_root=repo, home=home, guard_worktree=False)

    def test_sync_fills_generated_blocks_and_only_omp_gets_its_overlay(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = self.workspace(tmp)
            self.assertEqual(self.sync(repo, home, check=True), 1)
            self.assertEqual(self.sync(repo, home), 0)
            self.assertEqual(self.sync(repo, home, check=True), 0)
            notes = (Path(tmp) / "notes.md").read_text(encoding="utf-8")
            self.assertTrue(notes.startswith("before\n") and notes.endswith("\nafter\n"))
            self.assertIn("| `game` | `games/game` | `main` | `me/game` (**PUBLIC**, ask before pushing) |", notes)
            self.assertNotIn("stale", notes)
            omp = (home / ".omp" / "agent" / "AGENTS.md").read_text(encoding="utf-8")
            claude = (home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("Only for OMP.", omp)
            self.assertNotIn("Only for OMP.", claude)
            self.assertIn("Shared overlay.", claude)
            shared = json.loads((home / ".omp" / "agent" / "centaur-panel.json").read_text(encoding="utf-8"))
            self.assertEqual(shared, routes.panel(routes.load_routes(REPO_ROOT)))

    def test_sessions_hears_of_opencode_only_when_toml_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = self.workspace(tmp)
            routes_toml, stamp = repo / "core" / "routes.toml", repo / "tern-orchestrator" / ".state" / "opencode-on.json"
            text = routes_toml.read_text(encoding="utf-8")
            self.sync(repo, home)
            self.assertFalse(stamp.exists())
            quoted = text + '\n[note]\nsays = """\n[overflow]\noff = []\n"""\n'
            routes_toml.write_text(quoted, encoding="utf-8")
            self.sync(repo, home)
            self.assertFalse(stamp.exists())
            on = text.replace('off = ["opencode"]', "off = []")
            self.assertNotEqual(on, text)
            routes_toml.write_text(on, encoding="utf-8")
            self.assertEqual(self.sync(repo, home, check=True), 1)
            self.sync(repo, home)
            self.assertEqual(json.loads(stamp.read_text(encoding="utf-8")), {"routes": on})
            self.assertEqual(self.sync(repo, home, check=True), 0)

    def test_a_model_change_reaches_every_generated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            facts = {"generated": {"notes.md": "tern-rows"}}
            repo, home = self.workspace(tmp, facts)
            notes = Path(tmp) / "notes.md"
            notes.write_text("<!-- GENERATED:BEGIN tern-rows -->\n<!-- GENERATED:END -->\n", encoding="utf-8")
            routes = repo / "core" / "routes.toml"
            routes.write_text(routes.read_text(encoding="utf-8").replace("claude-opus-5-6", "claude-opus-9"), encoding="utf-8")
            self.sync(repo, home)
            for path in (notes, repo / "core" / "FLOW.md", home / ".claude" / "CLAUDE.md", home / ".omp" / "agent" / "centaur-panel.json"):
                text = path.read_text(encoding="utf-8")
                self.assertIn("claude-opus-9", text, path)
                self.assertNotIn("claude-opus-5-6", text, path)

    def test_bad_facts_stop_before_any_write(self):
        bad = [
            {"repos": [{"name": "a", "path": "a", "branch": "main", "push": "sometimes"}]},
            {"repos": [{"name": "a", "path": "a", "push": "auto"}]},
            {"repos": [{"name": "a", "path": p, "branch": "main", "push": "auto"} for p in "ab"]},
            {"quota_command": "probe --json"},
            {"generated": {"notes.md": "nonsense"}},
            {"generated": {"missing.md": "repos"}},
            {"generated": {"notes.md": "tern-rows"}},  # the file has a repos block, not this one
        ]
        for facts in bad:
            with self.subTest(facts=facts), tempfile.TemporaryDirectory() as tmp:
                repo, home = self.workspace(tmp, facts)
                with self.assertRaises(ValueError):
                    self.sync(repo, home)
                self.assertFalse((home / ".claude" / "CLAUDE.md").exists())

    def test_profiles_without_machine_json_are_unchanged(self):
        self.assertIsNone(machine.load_machine(None))
        self.assertIsNone(machine.load_machine(REPO_ROOT / "profiles" / "example-windows"))

    def test_a_name_belongs_to_one_repo(self):
        def repo(name, *aliases):
            return {"name": name, "path": name, "branch": "main", "push": "ask", "aliases": list(aliases)}

        with tempfile.TemporaryDirectory() as tmp:
            def load(*repos):
                (Path(tmp) / "machine.json").write_text(json.dumps({"repos": repos}), encoding="utf-8")
                return machine.load_machine(Path(tmp))

            self.assertEqual(len(load(repo("app", "the-app"), repo("lib"))["repos"]), 2)
            for clash in ((repo("app", "lib"), repo("lib")), (repo("app", "x"), repo("lib", "x"))):
                with self.assertRaisesRegex(ValueError, "names two repos"):
                    load(*clash)
            for bad in ("the-app", [1], [""]):
                with self.assertRaisesRegex(ValueError, "aliases must be a list of names"):
                    load({**repo("app"), "aliases": bad})




class OpenCodeOffTests(unittest.TestCase):
    """As it ships: `[overflow] off` names OpenCode, so it is never offered, whatever its budget says."""

    def test_no_task_is_ever_sent_there_or_offers_to_be(self):
        dry = {**{p: OUT for p in ("claude", "codex", "agy", "stencil")}, "opencode": opencode()}
        for task in routes.load_routes(REPO_ROOT)["tasks"]:
            for q in (dry, fleet(codex=OUT, stencil=OUT, opencode=opencode()), {**dry, "claude": reading(session=96)}):
                for effort in (None, "high", "xhigh"):
                    for slices in (1, 3):
                        res = routing.resolve_route(task, quota=q, requested_effort=effort, slices=slices, author_family="openai")
                        said = json.dumps(res) + route_text.format_cli_route(res)
                        self.assertNotIn("opencode", said.lower(), (task, effort, slices))
                        self.assertNotIn("confirm_spend", said)
        self.assertEqual(routing.resolve_route("build", quota=dry)["status"], "blocked")

    def test_it_is_off_unless_the_list_says_otherwise(self):
        for table in ({}, {"overflow": {}}, {"overflow": {"stencil_week_max": 40}}):
            self.assertEqual(routes.overflow(table)["off"], ("opencode",))
        self.assertEqual(routes.overflow({"overflow": {"off": []}})["off"], ())
        self.assertEqual(routes.overflow({"overflow": {"off": ["Stencil"]}})["off"], ("stencil", "opencode"))
        with self.assertRaisesRegex(ValueError, "unknown subscriptions: opencod"):
            routes.validate_routes({**routes.load_routes(REPO_ROOT), "overflow": {"off": ["opencod"]}})
        self.assertIn("opencode", routes.load_routes(REPO_ROOT)["overflow"]["off"])

    def test_the_launcher_reads_the_switch_the_same_way(self):
        panel = launcher_panel()
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "routes.toml"
            for text, off in (("[overflow]\noff = []\n", ()), ("[overflow]\n", ("opencode",)), ("[overflow]\noff = ['stencil']\n", ("stencil", "opencode")), ("[overflow]\noff = true\n", ("opencode",)), ("", ("opencode",)), ("not toml [", ("opencode",)), ('[overflow]\noff = "x"\n', ("opencode",))):
                file.write_text(text, encoding="utf-8")
                self.assertEqual(panel.load_overflow(file)["off"], off, text)
            self.assertEqual(panel.load_overflow(Path(tmp) / "gone.toml")["off"], ("opencode",))


class SubscriptionFailoverTests(unittest.TestCase):
    def setUp(self):
        # OpenCode ships switched off (above). These cover it for someone who turned it on.
        data = routes.load_routes(REPO_ROOT)
        data["overflow"]["off"] = []
        on = patch.object(routing, "load_routes", lambda: data)
        on.start()
        self.addCleanup(on.stop)

    def test_exhausted_primary_routes_to_stencil_then_next_slot_then_opencode(self):
        # agy exhausted -> neon reroutes to stencil (same model)
        q1 = fleet(
            agy=reading(available=False, problem="7d 100% used"),
            stencil=reading(session=10.0, week=20.0),
            opencode={"available": True, "session_used": None, "week_used": None, "budget": 50.0, "spent": 6.47, "problem": None},
        )
        res1 = routing.resolve_route("plan", quota=q1)
        self.assertEqual(
            (res1["status"], res1["slot"], res1["provider"], res1["subscription"], res1["model"], res1["rerouted_from"]),
            ("ok", "neon", "omp", "stencil", "stencil/google/gemini-4-neon", "agy"),
        )
        self.assertIn("[rerouted agy->stencil]", route_text.format_cli_route(res1))
        self.assertIn("opencode $6.47/$50", route_text.format_cli_route(res1))

        # agy + stencil exhausted -> the task's next included subscription, not paid OpenCode
        q2 = {**q1, "stencil": reading(available=False, problem="5h 100% used")}
        res2 = routing.resolve_route("plan", quota=q2)
        self.assertEqual((res2["status"], res2["slot"], res2["provider"]), ("ok", "opus", "claude"))
        self.assertNotIn("needs", res2)

        # Everything included is out -> OpenCode, which the owner must approve
        q3 = {**q2, "claude": OUT, "codex": OUT}
        res3 = routing.resolve_route("plan", quota=q3)
        self.assertEqual(
            (res3["status"], res3["slot"], res3["provider"], res3["subscription"], res3["model"], res3["needs"]),
            ("confirm", "neon", "omp", "opencode", "opencode-zen/gemini-4-neon", ["confirm_spend"]),
        )
        # The budget is spent as well -> nothing
        self.assertEqual(routing.resolve_route("plan", quota={**q3, "opencode": opencode(50.0)})["status"], "blocked")

    def test_cross_family_judge_preserved_under_subscription_failover(self):
        q = fleet(
            codex=reading(week=99.0),
            stencil=reading(session=5.0, week=10.0),
        )
        # Author is anthropic -> opus skipped, astra reroutes codex -> stencil (still openai != anthropic)
        res = routing.resolve_route("judge_test", author_family="anthropic", quota=q)
        self.assertEqual((res["slot"], res["family"], res["provider"], res["model"]),
                         ("astra", "openai", "omp", "stencil/openai/gpt-6.3-astra"))

    def test_parallel_slices_never_share_a_subscription_bucket(self):
        q = fleet(
            codex=reading(available=False, problem="out"),
            stencil=reading(session=5.0, week=10.0),
            opencode={"available": True, "session_used": None, "week_used": None, "budget": 50.0, "spent": 5.0, "problem": None},
        )
        res = routing.resolve_route("build", slices=4, quota=q)
        buckets = [s.get("subscription") or s["provider"] for s in res["slices"]]
        self.assertEqual(len(buckets), len(set(buckets)))
        self.assertEqual(buckets, ["stencil", "claude", "agy"])
        self.assertEqual(res["unplaced"], 1)
        self.assertEqual([q.get("subscription") or q["provider"] for q in res["queued"]], ["stencil"])

    def test_a_paid_route_never_reads_as_ready(self):
        q = {**{p: OUT for p in ("claude", "codex", "agy", "stencil")}, "opencode": opencode()}
        for slices in (1, 3):
            res = routing.resolve_route("build", quota=q, slices=slices)
            self.assertEqual((res["status"], res["needs"], res["model"]), ("confirm", ["confirm_spend"], "opencode-zen/gpt-6.3-astra"))
            text = route_text.format_cli_route(res)
            self.assertTrue(text.startswith("CONFIRM (build) [rerouted codex->opencode]"), text)
            for said in ("confirm_spend", "costs the owner money", "effort=medium", "worktree=True"):
                self.assertIn(said, text)
            self.assertEqual(json.loads(route_text.format_cli_route(res, as_json=True))["needs"], ["confirm_spend"])

    def test_todays_slices_stay_off_opencode_while_gemini_is_free(self):
        q = fleet(codex=OUT, claude=reading(session=20), stencil=reading(week=50.0), opencode=opencode())
        res = routing.resolve_route("build", slices=3, quota=q)
        self.assertEqual([s["provider"] for s in res["slices"]], ["claude", "agy"])
        self.assertEqual((res["status"], res["unplaced"], [s["provider"] for s in res["queued"]]), ("ok", 1, ["claude"]))
        self.assertNotIn("opencode-zen", route_text.format_cli_route(res))

    def test_low_headroom_comes_before_paying(self):
        q = {**{p: reading(session=92) for p in ("claude", "codex", "agy")}, "stencil": OUT, "opencode": opencode()}
        res = routing.resolve_route("build", quota=q)
        self.assertEqual((res["status"], res["slot"], res["low_headroom"]), ("ok", "astra", True))

    def test_codex_and_the_pass_out_uses_the_other_subscriptions(self):
        q = fleet(codex=OUT, stencil=OUT, opencode=opencode())
        self.assertEqual(routing.resolve_route("build", quota=q)["provider"], "claude")
        self.assertEqual(routing.resolve_route("build", quota={**q, "claude": OUT})["provider"], "agy")

    def test_helpers_leave_the_reserve_of_the_pass_alone(self):
        def build(stencil):
            return routing.resolve_route("build", quota=fleet(codex=OUT, stencil=stencil, opencode=opencode()))

        self.assertEqual(build(reading(week=49.0))["subscription"], "stencil")
        at_cap = build(reading(week=50.0))
        self.assertEqual(at_cap["provider"], "claude")
        self.assertIn("helpers stop at 50%", at_cap["skipped"]["stencil"])
        self.assertNotIn("exhausted", at_cap["skipped"]["stencil"])
        spent = build(reading(week=100.0))
        self.assertNotIn("helper", spent["skipped"]["stencil"])
        # Unknown usage: left alone too, and called unknown.
        for unknown in (reading(week=None), None):
            quota_now = fleet(codex=OUT, opencode=opencode(), **({"stencil": unknown} if unknown else {}))
            res = routing.resolve_route("build", quota=quota_now)
            self.assertEqual(res["provider"], "claude")
            self.assertIn("unknown", res["skipped"]["stencil"])
            self.assertNotIn("exhausted", res["skipped"]["stencil"])

    def test_judges_stay_out_of_the_authors_family_whatever_the_order(self):
        cases = [fleet(opencode=opencode(), **{p: OUT for p in out}) for out in (
            ("codex",), ("codex", "stencil"), ("codex", "stencil", "agy"), ("claude", "codex", "agy", "stencil"))]
        for q in cases:
            for family in ("anthropic", "openai", "gemini"):
                for task in ("judge_static", "judge_test", "verdict"):
                    for same in (False, True):
                        res = routing.resolve_route(task, author_family=family, quota=q, allow_same_family_isolated=same)
                        self.assertNotEqual(res["family"], family, (task, res))
        # Another family that costs money still comes before the author's own, and has to be asked for.
        res = routing.resolve_route("judge_test", author_family="anthropic", quota=cases[2], allow_same_family_isolated=True)
        self.assertEqual((res["status"], res["family"], res["needs"]), ("confirm", "openai", ["confirm_spend"]))
        own = routing.resolve_route("judge_test", author_family="anthropic", quota={**cases[2], "opencode": opencode(50)}, allow_same_family_isolated=True)
        self.assertEqual((own["status"], own["family"], own["same_family_isolated"]), ("ok", "anthropic", True))
        # A costly effort is asked for on the judge that may do it, not on the author's own model.
        costly = routing.resolve_route("judge_test", author_family="anthropic", requested_effort="xhigh")
        self.assertEqual((costly["status"], costly["slot"], costly["needs"]), ("confirm", "astra", ["confirm_effort"]))

    def test_costly_effort_is_asked_for_on_any_subscription(self):
        everything = {p: OUT for p in ("claude", "codex", "agy", "stencil")}
        for q, needs in (
            (fleet(), ["confirm_effort"]),
            (fleet(claude=OUT, stencil=reading()), ["confirm_effort"]),
            ({**everything, "opencode": opencode()}, ["confirm_effort", "confirm_spend"]),
        ):
            res = routing.resolve_route("complex", quota=q, requested_effort="max")
            self.assertEqual((res["status"], res["slot"], res["effort"], res["needs"]), ("confirm", "opus", "max", needs))
        self.assertEqual(routing.resolve_route("complex", quota=fleet(claude=OUT, stencil=reading()), requested_effort="high")["status"], "ok")

    def test_debate_pays_for_nobody_unasked(self):
        res = routing.resolve_route("debate", quota=fleet(codex=OUT, stencil=OUT, opencode=opencode()))
        self.assertEqual((res["status"], [d["slot"] for d in res["delegates"]], res["left_out"]), ("ok", ["opus"], ["astra"]))
        self.assertIn("astra", route_text.format_cli_route(res))
        dry = {**{p: OUT for p in ("claude", "codex", "agy", "stencil")}, "opencode": opencode()}
        paid = routing.resolve_route("debate", quota=dry)
        self.assertEqual((paid["status"], len(paid["delegates"]), paid["needs"]), ("confirm", 2, ["confirm_spend"]))
        self.assertIn("confirm_spend", route_text.format_cli_route(paid))
        both = routing.resolve_route("debate", quota=dry, requested_effort="xhigh")
        self.assertEqual(both["status"], "confirm")
        self.assertIn("confirm_spend", both["reason"])
        self.assertEqual(both["needs"], ["confirm_effort", "confirm_spend"])
        self.assertEqual([(d["model"], d["effort"], d["needs"]) for d in both["delegates"]], [
            ("opencode-zen/gpt-6.3-astra", "xhigh", both["needs"]), ("opencode-zen/claude-opus-5-6", "xhigh", both["needs"])])
        self.assertEqual((both["synthesizer"]["model"], both["synthesizer"]["needs"]), ("opencode-zen/gemini-4-neon", ["confirm_spend"]))
        for flag in both["needs"]:
            self.assertIn(flag, route_text.format_cli_route(both))

    def test_every_confirm_names_its_flags_and_its_dispatch(self):
        dry = {**{p: OUT for p in ("claude", "codex", "agy", "stencil")}, "opencode": opencode()}
        found = 0
        for task in routes.load_routes(REPO_ROOT)["tasks"]:
            for effort in (None, "high", "xhigh", "max", "ultra"):
                for runtime, q in (("tern", None), ("tern", fleet()), ("tern", dry), ("t3", None)):
                    for slices in (1, 3):
                        res = routing.resolve_route(task, requested_effort=effort, runtime=runtime, quota=q, slices=slices, author_family="openai")
                        if res["status"] != "confirm":
                            self.assertNotIn("needs", res)
                            continue
                        found += 1
                        self.assertTrue(res["needs"])
                        for row in res.get("delegates") or [res]:
                            self.assertLessEqual({"slot", "provider", "model", "effort", "access"}, set(row))
        self.assertGreater(found, 20)

    def test_an_effort_the_wrapper_lacks_is_not_offered_on_it(self):
        def build(effort, **changes):
            return routing.resolve_route("build", requested_effort=effort, quota=fleet(stencil=reading(), opencode=opencode(), **changes))

        self.assertEqual((build("ultra")["provider"], build("ultra")["needs"]), ("codex", ["confirm_effort"]))
        self.assertEqual(build("ultra", codex=OUT)["status"], "blocked")
        self.assertEqual(build("max", codex=OUT)["subscription"], "stencil")

    def test_t3_answers_costly_efforts_as_before(self):
        def t3(task, effort, **more):
            return routing.resolve_route(task, requested_effort=effort, runtime="t3", **more)

        # Only the first usable model is asked about: none further down is offered instead.
        self.assertEqual(t3("plan", "max")["status"], "blocked")
        self.assertEqual((t3("plan", "xhigh")["status"], t3("plan", "xhigh")["slot"]), ("ok", "neon"))
        asked = t3("build", "xhigh")
        self.assertEqual((asked["status"], asked["slot"], asked["provider"]), ("confirm", "astra", "codex"))
        self.assertEqual(route_text.format_cli_route(asked), "CONFIRM (build) [t3]: codex/gpt-6.3-astra effort='xhigh' requires owner confirmation first")
        self.assertEqual(t3("judge_static", "xhigh", author_family="gemini")["status"], "blocked")
        # The one change: the author's own family is never the judge it asks about.
        self.assertEqual(t3("judge_test", "xhigh", author_family="anthropic")["slot"], "astra")

    def test_planner_and_launcher_read_the_same_approval_rules(self):
        data = routes.load_routes(REPO_ROOT)
        panel = launcher_panel()
        self.assertEqual(panel.load_overflow(), {k: tuple(v) if isinstance(v, (list, tuple)) else v for k, v in routes.overflow(data).items()})
        self.assertEqual(panel.PREPAID, routes.PREPAID)
        for sid, spec in data["slots"].items():
            homes = [(spec["provider"], spec["model"]), *((f["provider"], f["model"]) for f in spec["fallbacks"])]
            for provider, model in homes:
                self.assertEqual(panel.slot_for(provider, model), sid)
                for effort in ("low", "medium", "high", "xhigh", "max", "ultra"):
                    self.assertEqual(
                        panel.needs_effort_approval(provider, model, effort),
                        "confirm_effort" in routes.approvals(data, sid, effort, None),
                        (model, effort),
                    )
            for fb in spec["fallbacks"]:
                self.assertEqual(panel.costs_money(fb["subscription"]), "confirm_spend" in routes.approvals(data, sid, "low", fb["subscription"]))

    def test_routes_validation_checks_overflow(self):
        for section in ({"stencil_week_max": 0}, {"stencil_week_max": "50"}, {"confirm_spend": "opencode"}, {"off": "opencode"}, {"off": [1]}):
            with self.subTest(section=section), self.assertRaises(ValueError):
                routes.validate_routes({**routes.load_routes(REPO_ROOT), "overflow": section})

    def test_routes_validation_checks_fallbacks_and_handoff(self):
        bad = json.loads(json.dumps(routes.load_routes(REPO_ROOT)))
        bad["slots"]["opus"]["fallbacks"][0]["model"] = "stencil/anthropic/claude-opus-5-5"
        with self.assertRaises(ValueError):
            routes.validate_routes(bad)

        bad_ho = json.loads(json.dumps(routes.load_routes(REPO_ROOT)))
        bad_ho["handoff"]["order"] = []
        with self.assertRaises(ValueError):
            routes.validate_routes(bad_ho)


if __name__ == "__main__":
    unittest.main()
