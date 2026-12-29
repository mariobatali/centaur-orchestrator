import json

import pytest

from tern_orchestrator import DelegateError, panel, providers

# Trimmed from what the CLIs printed on 2026-12-12 (claude 2.1.346, codex 0.177.3, agy 1.5.30).
CLAUDE_OK = (
    '{"session_id":"46322609-47a3-4049-bec9-64376e813eec","usage":{"output_tokens":5},'
    '"permission_denials":[],"is_error":false,"subtype":"success","result":"PONG","type":"result"}'
)
CODEX_LIMIT = """\
{"type":"thread.started","thread_id":"01a26bbc-cbf3-7c31-a7a4-e24c987277a5"}
{"type":"turn.started"}
{"type":"error","message":"You've hit your usage limit. Try again at 1:06 PM."}
{"type":"turn.failed","error":{"message":"You've hit your usage limit. Try again at 1:06 PM."}}
"""
AGY_OK = (
    '{"conversation_id":"3e9b96ed-d62b-4022-963d-6a62eeea6060","status":"SUCCESS",'
    '"response":"PONG\\n","num_turns":1,"usage":{"total_tokens":19590}}'
)
AGY_DENIED = (
    '{"conversation_id":"d2ff4c10-f92a-4c11-bcef-a8bb6aa2a90d","status":"SUCCESS","response":"",'
    '"denied_actions":[{"action":"command","display_name":"Bash"}]}'
)
AGY_BAD_MODEL = '{"conversation_id":"","status":"ERROR","response":"","error":"invalid model"}'


def build(provider, prompt="do it", **kw):
    return providers.build_command(provider, [provider], prompt, r"C:\it's here", **kw)


def test_claude_command():
    argv, stdin = build("claude", model="opus", effort="high", new_session_id="abc")
    assert argv[:4] == ["claude", "-p", "--output-format", "json"]
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--session-id") + 1] == "abc"
    assert stdin == "do it"  # never on the command line


def test_claude_resume_replaces_the_new_session():
    argv, _ = build("claude", resume="abc", new_session_id="abc")
    assert argv[argv.index("--resume") + 1] == "abc"
    assert "--session-id" not in argv


def test_claude_delegates_can_not_start_subagents():
    assert "--disallowedTools=Agent" in build("claude")[0]
    assert "Agent" not in build("claude", access="read")[0][build("claude", access="read")[0].index("--tools") + 1]


def test_codex_command():
    argv, stdin = build("codex", model="gpt-6.3-astra", effort="medium")
    assert argv[:5] == ["codex", "exec", "--json", "--sandbox", "workspace-write"]
    assert "model_reasoning_effort=medium" in argv
    assert "approval_policy=never" in argv
    assert "mcp_servers.tern-orchestrator={command='tern-orch',enabled=false}" in argv
    assert "--skip-git-repo-check" not in argv
    assert argv.index("--no-subagents") < argv.index("-c")
    assert argv[-1] == "-" and stdin.endswith("do it")
    assert r"Set-Location -LiteralPath 'C:\it''s here';" in stdin


def test_codex_resume_puts_options_before_the_subcommand():
    argv, _ = build("codex", resume="id-1", effort="low", in_git=False)
    assert argv[-3:] == ["resume", "id-1", "-"]
    assert "--no-subagents" not in argv  # Codex 0.180+ rejects --no-subagents on resume; retained from turn 1
    assert argv.index("--sandbox") < argv.index("resume")
    assert argv.index("--skip-git-repo-check") < argv.index("resume")


def test_agy_command_attaches_the_prompt_and_uses_the_subscription():
    argv, stdin = build("agy", prompt="--say hi", resume="c-1")
    assert argv[-1] == "-p=--say hi"
    assert json.loads(argv[argv.index("--settings") + 1]) == {"modelProvider": ""}
    assert argv[argv.index("--conversation") + 1] == "c-1"
    assert stdin is None


def test_agy_prompt_too_long_for_windows():
    with pytest.raises(DelegateError, match="too long"):
        build("agy", prompt="x" * 33_000)


def test_read_access_blocks_edits_everywhere():
    claude = build("claude", access="read")[0]
    assert "--disallowedTools=Bash,Edit,Write,NotebookEdit" in claude
    assert "--strict-mcp-config" in claude and "--restricted" in claude
    assert claude[claude.index("--tools") + 1] == "Read,Grep,Glob"
    assert "read-only" in build("codex", access="read")[0]
    argv = build("agy", access="read")[0]
    assert argv[argv.index("--mode") + 1] == "plan"
    assert argv[-1] == f"-p={providers.AGY_READ_NOTE}do it"
    assert providers.AGY_READ_NOTE not in build("agy")[0][-1]


def test_agy_read_note_names_what_ends_the_session_and_a_folder_without_git():
    assert "git -C" in providers.AGY_READ_NOTE and "outside this workspace" in providers.AGY_READ_NOTE
    bare = build("agy", access="read", in_git=False)[0][-1]
    assert bare == f"-p={providers.AGY_READ_NOTE}{providers.AGY_NO_GIT_NOTE}do it"
    assert "not inside a git repository" in bare
    assert build("agy", access="write", in_git=False)[0][-1] == "-p=do it"


@pytest.mark.parametrize(
    "command, allowed",
    [
        ("git diff", True),
        ("git diff --stat", True),
        ("git log --oneline -5", True),
        ("git show HEAD:README.md", True),
        ("git status -s", True),
        ("git blame -L 1,5 src/foo-o.py", True),
        ("git diff HEAD~1..HEAD -- src/foo.py", True),
        ("git diff --no-ext-diff", True),
        ("git diff -C", True),
        ("git show -c", False),
        ("git show -ccore.pager=other", False),
        ("git log --config-env core.pager=other", False),
        ("git status --work-tree=elsewhere", False),
        ("git show --upload-pack other", False),
        ("git diff -oout.txt", False),
        ("git push", False),
        ("git diff; rm -rf .", False),
        ("git diff > out.txt", False),
        ("git diff && git commit", False),
        ("git log --oneline; Get-Content calc.py", False),
        ("git diff --output=review.txt", False),
        ("git diff --output review.txt", False),
        ("git diff -o x", False),
        ("git diff --ext-diff", False),
        ("git diff --textconv", False),
        ("git diff --exec-path=/tmp", False),
        ("git diff --git-dir=/tmp", False),
        ("git -c core.pager=calc diff", False),
        ('git diff "--output=evil.txt"', False),
        ("git diff '--output=evil.txt'", False),
        ('git diff --output"=evil.txt"', False),
        ("git diff (New-Item evil.txt)", False),
        (r"git diff \--output=evil.txt", False),
        ("git diff \u201c--output=evil.txt\u201d", False),
        ("git diff --out^put=evil.txt", False),
    ],
)
def test_agy_read_rule(command, allowed):
    import re

    allow_pat = providers.AGY_READ_RULE.removeprefix("command(regex:").removesuffix(")")
    deny_pat = providers.AGY_READ_DENY_RULE.removeprefix("command(regex:").removesuffix(")")
    # agy is Go (RE2), which rejects Perl lookahead/lookbehind syntax.
    assert "(?" not in allow_pat and "(?" not in deny_pat
    effective = bool(re.fullmatch(allow_pat, command)) and not bool(re.fullmatch(deny_pat, command))
    assert effective is allowed


def test_agy_read_permissions_include_allow_and_deny():
    argv, _ = build("agy", access="read")
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings["permissions"] == {
        "allow": [providers.AGY_READ_RULE],
        "deny": [providers.AGY_READ_DENY_RULE],
    }


def test_claude_defaults_and_explicit_overrides():
    claude = providers.get("claude")
    assert claude.default_model == panel.SLOTS["opus"]["model"]
    assert claude.default_effort == "medium"
    codex = providers.get("codex")
    assert codex.default_model == panel.SLOTS["astra"]["model"]
    assert codex.default_effort == "medium"
    agy = providers.get("agy")
    assert agy.default_model == panel.SLOTS["helium"]["model"]
    assert agy.default_effort == "medium"
    for model in ("fable", "opus", "sonnet", "haiku"):
        providers.check_options(claude, model, "high", "write")
    argv, _ = build("claude", model="opus", effort="high")
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--effort") + 1] == "high"


@pytest.mark.parametrize("model", ["a b", "x&calc", "%PATH%", '"', "-c", ""])
def test_odd_model_ids_never_reach_a_shell(model):
    with pytest.raises(DelegateError):
        providers.check_options(providers.get("codex"), model, None, "write")


def test_unknown_options_are_named():
    with pytest.raises(DelegateError, match="ultra"):
        providers.check_options(providers.get("claude"), None, "ultra", "write")
    with pytest.raises(DelegateError, match="claude, codex, agy"):
        providers.get("gemini")


def test_parse_claude():
    out = providers.parse_output("claude", CLAUDE_OK, 0)
    assert (out["ok"], out["text"]) == (True, "PONG")
    assert out["session_id"] == "46322609-47a3-4049-bec9-64376e813eec"


def test_parse_codex_success_takes_the_last_message():
    events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "looking"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
        {"type": "turn.completed", "usage": {"output_tokens": 2}},
    ]
    out = providers.parse_output("codex", "\n".join(map(json.dumps, events)), 0)
    assert (out["ok"], out["text"], out["session_id"]) == (True, "done", "t")


def test_parse_codex_usage_limit_keeps_the_session_for_a_retry():
    out = providers.parse_output("codex", CODEX_LIMIT, 1)
    assert not out["ok"]
    assert "usage limit" in out["error"]
    assert out["session_id"] == "01a26bbc-cbf3-7c31-a7a4-e24c987277a5"


def test_parse_agy():
    assert providers.parse_output("agy", AGY_OK, 0)["text"] == "PONG\n"
    bad = providers.parse_output("agy", AGY_BAD_MODEL, 1)
    assert (bad["ok"], bad["error"], bad["session_id"]) == (False, "invalid model", None)


def agy_step(state, name="run_command", **params):
    info = {"name": name, "parameters": params}
    step = {"step_index": 2, "state": state, "step_type": "tool", "tool_name": name, "tool_info": info}
    return json.dumps({"event": "step_update", "step_update": step})


def test_parse_agy_event_stream():
    # Trimmed from agy 1.6.1 with --output-format stream-json, 2026-12-23.
    init = '{"event":"init","conversation_id":"c-1","init":{"model":"gemini-helium"}}'
    done = json.dumps({"event": "result", "result": json.loads(AGY_OK)})
    denied = json.dumps({"event": "result", "result": json.loads(AGY_DENIED)})
    out = providers.parse_output("agy", "\n".join([init, agy_step("DONE"), done]), 0)
    assert (out["ok"], out["text"], out["usage"]) == (True, "PONG\n", {"total_tokens": 19590})
    assert out["session_id"] == "3e9b96ed-d62b-4022-963d-6a62eeea6060"
    out = providers.parse_output("agy", f"{init}\n{denied}", 0)
    assert not out["ok"] and out["denied"] == ["Bash"]
    # Killed before a result: still resumable.
    out = providers.parse_output("agy", init, 1)
    assert not out["ok"] and out["session_id"] == "c-1"


def test_agy_tools_show_while_they_run():
    start = providers.parse_stream_event("agy", agy_step("ACTIVE", CommandLine="git status"))
    assert (start["kind"], start["tool"], start["target"]) == ("tool_start", "bash", "git status")
    end = providers.parse_stream_event("agy", agy_step("ERROR", CommandLine="python -V"))
    assert (end["kind"], end["id"], end["exit_code"]) == ("tool_end", start["id"], 1)
    assert providers.parse_stream_event("agy", agy_step("CANCELED"))["exit_code"] == 1
    assert providers.parse_stream_event("agy", agy_step("WAITING")) is None, "not finished"
    read = providers.parse_stream_event("agy", agy_step("DONE", "read_file", Path="C:/a.txt"))
    assert (read["tool"], read["target"], read["exit_code"]) == ("read", "C:/a.txt", 0)
    assert providers.describe_event("agy", agy_step("ACTIVE", CommandLine="git status")) == "$ git status"
    for junk in ("", "[1]", '{"step_update":3}', '{"step_update":{"step_type":"tool","tool_info":[]}}'):
        providers.parse_stream_event("agy", junk)
        providers.describe_event("agy", junk)


def test_agy_empty_success_is_a_failure():
    out = providers.parse_output("agy", AGY_DENIED, 0)
    assert not out["ok"]
    assert "Bash" in out["error"]


@pytest.mark.parametrize("provider", list(providers.PROVIDERS))
@pytest.mark.parametrize("stdout", ["", "not json", "[1]", '{"half":'])
def test_garbage_is_a_failure_with_a_reason(provider, stdout):
    out = providers.parse_output(provider, stdout, 1)
    assert not out["ok"] and out["error"]


def test_codex_commands_read_plainly_in_the_tab():
    # As codex 0.177.3 printed it, with the folder note in effect.
    command = "\"C:\\\\Users\\\\me\\\\pwsh.exe\" -Command \"Set-Location -LiteralPath 'C:\\\\it''s'; git status\""
    event = {"type": "item.started", "item": {"type": "command_execution", "command": command}}
    assert providers.describe_event("codex", json.dumps(event)) == "$ git status"
    assert providers.describe_event("codex", "not json") is None
    assert providers.describe_event("claude", json.dumps(event)) is None


def test_usage_is_only_totals():
    out = providers.parse_output(
        "claude",
        '{"type":"result","subtype":"success","result":"x","usage":{"output_tokens":5,"cache":{"a":1}}}',
        0,
    )
    assert out["usage"] == {"output_tokens": 5}


def test_success_with_a_bad_exit_code_is_a_failure():
    assert not providers.parse_output("claude", CLAUDE_OK, 1)["ok"]


@pytest.mark.parametrize(
    "provider, events",
    [
        (
            "claude",
            [
                {
                    "type": "result",
                    "result": {"a": 1},
                    "errors": {"problem": 1},
                    "permission_denials": [None],
                    "usage": "invalid",
                }
            ],
        ),
        (
            "agy",
            [
                {
                    "status": "ERROR",
                    "response": ["a"],
                    "denied_actions": [None],
                    "error": {"problem": 1},
                }
            ],
        ),
        (
            "codex",
            [
                {"type": "item.completed", "item": 3},
                {"type": "item.completed", "item": {"type": "agent_message", "text": ["a"]}},
                {"type": "turn.failed", "error": {"message": {"problem": 1}}},
            ],
        ),
    ],
)
def test_structured_results_and_errors_are_strings(provider, events):
    parsed = providers.parse_output(provider, "\n".join(map(json.dumps, events)), 1)
    assert not parsed["ok"] and parsed["usage"] is None
    assert "a" in parsed["text"].strip()
    assert "problem" in parsed["error"].strip()


@pytest.mark.parametrize(
    "item",
    [
        None,
        42,
        ["broken"],
        {"type": "command_execution", "command": {}},
        {"type": "agent_message", "text": [1]},
    ],
)
def test_malformed_stream_items_are_ignored(item):
    for kind in ("item.started", "item.completed"):
        line = json.dumps({"type": kind, "item": item})
        assert providers.parse_stream_event("codex", line) is None
        assert providers.describe_event("codex", line) is None


def test_malformed_changes_do_not_hide_valid_paths():
    changes = [None, "bad", {"path": {}}, {"path": "good.py"}]
    line = json.dumps(
        {"type": "item.completed", "item": {"type": "file_change", "changes": changes}}
    )
    assert providers.parse_stream_event("codex", line)["target"] == "good.py"
    assert providers.describe_event("codex", line) == "± change good.py"


def test_agy_read_deny_blocks_abbreviated_git_flags_and_no_index():
    import re

    deny = re.compile(providers.AGY_READ_DENY_RULE.removeprefix("command(regex:").removesuffix(")"))
    for bad in (
        "git diff --ext-dif",
        "git diff --textcon",
        "git diff --no-index /etc/hosts /dev/null",
        "git status --work-t=/tmp",
    ):
        assert deny.fullmatch(bad), f"expected deny for {bad}"
    for good in (
        "git log --oneline -n 5",
        "git diff --stat --no-ext-diff HEAD~1",
    ):
        assert not deny.fullmatch(good), f"unexpected deny for {good}"


def test_omp_command_write_read_and_session():
    argv, stdin = build(
        "omp",
        model="stencil/google/gemini-4-neon",
        effort="high",
        new_session_id="11111111-2222-4333-8444-555555555555",
        session_dir="/tmp/sess",
    )
    assert argv[:6] == ["omp", "-p", "--mode", "json", "--no-extensions", "--no-title"]
    assert "--no-tools" in argv and "--auto-approve" in argv
    assert argv[argv.index("--tools") + 1] == "read,edit,write,bash,grep,glob"
    assert argv[argv.index("--model") + 1] == "stencil/google/gemini-4-neon"
    assert argv[argv.index("--thinking") + 1] == "high"
    assert argv[argv.index("--session-dir") + 1] == "/tmp/sess"
    assert argv[argv.index("--session-id") + 1] == "11111111-2222-4333-8444-555555555555"
    assert stdin == "do it"

    ro_argv, _ = build("omp", model="stencil/google/gemini-4-neon", access="read", resume="11111111-2222-4333-8444-555555555555")
    assert "--auto-approve" not in ro_argv
    assert ro_argv[ro_argv.index("--tools") + 1] == "read,grep,glob"
    assert ro_argv[ro_argv.index("--session-id") + 1] == "11111111-2222-4333-8444-555555555555"


def test_parse_omp_output_and_stream_events():
    lines = [
        json.dumps({"type": "session", "id": "sess-omp-1"}),
        json.dumps({"type": "tool_execution_start", "toolCallId": "c1", "toolName": "read", "args": {"path": "a.py"}}),
        json.dumps({"type": "tool_execution_end", "toolCallId": "c1", "toolName": "read", "isError": False}),
        json.dumps({
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "ALL DONE"}],
                "usage": {"input": 100, "output": 20, "totalTokens": 120},
                "stopReason": "stop",
            },
        }),
    ]
    parsed = providers.parse_output("omp", "\n".join(lines), 0)
    assert parsed["ok"] is True
    assert parsed["session_id"] == "sess-omp-1"
    assert parsed["text"] == "ALL DONE"
    assert parsed["usage"] == {"input": 100, "output": 20, "totalTokens": 120}

    ev_start = providers.parse_stream_event("omp", lines[1])
    ev_end = providers.parse_stream_event("omp", lines[2])
    assert ev_start["kind"] == "tool_start" and ev_start["tool"] == "read" and ev_start["target"] == "a.py"
    assert ev_end["kind"] == "tool_end" and ev_end["exit_code"] == 0

    err_out = json.dumps({
        "type": "message_end",
        "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "HTTP 429 rate limit exceeded"},
    })
    failed = providers.parse_output("omp", err_out, 1)
    assert failed["ok"] is False and "429" in failed["error"]
    assert providers.is_quota_error("omp", failed) is False  # a throttle, not a spent window


# Terminal events as the CLIs printed them in December 2026, without ids.
CLAUDE_STOP = {
    "type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
    "api_error_status": 429, "api_error_type": "rate_limit_error", "api_error": "usage_limit_reached",
    "result": "You've hit your 5-hour limit \u00b7 resets 9pm (America/Los_Angeles)", "session_id": "s-1",
}
CODEX_STOP = (
    "You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
    "https://chatgpt.com/settings/usage to purchase more credits or try again at 11:14 AM."
)
AGY_STOP = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h24m58s."
OMP_STOP = (
    "429 Your omp pass usage limit has been reached until the current window resets. Models hosted by "
    "Stencil keep working past it: DeepSeek V4.1 Flash. (type=plan_limit) retry-after-ms=506386000"
)


def claude_end(**changes):
    return json.dumps({**CLAUDE_STOP, **changes})


def codex_end(message, reply="working on it"):
    said = {"type": "item.completed", "item": {"type": "agent_message", "text": reply}}
    return "\n".join(map(json.dumps, (said, {"type": "turn.failed", "error": {"message": message}})))


def agy_end(error, response=""):
    result = {"conversation_id": "c-1", "status": "ERROR", "response": response, "error": error}
    return json.dumps({"event": "result", "result": result})


def omp_end(error, status=None, reply=""):
    message = {"role": "assistant", "content": [{"type": "text", "text": reply}], "stopReason": "error",
               "errorStatus": status, "errorMessage": error}
    return json.dumps({"type": "message_end", "message": message})


def why(provider, stdout, stderr="", code=1):
    stop = providers.quota_stop(provider, providers.parse_output(provider, stdout, code), stderr)
    return stop and stop["kind"]


OLD_CLAUDE = {"api_error": None, "api_error_status": None, "api_error_type": None}


@pytest.mark.parametrize("provider, stdout", [
    ("claude", claude_end()),
    ("claude", claude_end(result="Limit wording nobody has seen yet")),  # the code is enough
    ("claude", claude_end(**OLD_CLAUDE)),  # a CLI without the codes
    ("claude", claude_end(**OLD_CLAUDE, result="You've hit your weekly limit \u00b7 resets Dec 28, 9am (America/Los_Angeles)")),
    ("claude", claude_end(**OLD_CLAUDE, result="Credit balance is too low")),
    ("codex", CODEX_LIMIT),
    ("codex", codex_end(CODEX_STOP)),
    ("codex", codex_end("Quota exceeded. Check your plan and billing details.")),
    ("codex", codex_end("Your workspace is out of credits. Add credits to continue.")),
    ("agy", agy_end(AGY_STOP)),
    ("omp", omp_end(OMP_STOP, 429)),
    ("omp", omp_end(f"429 {CODEX_STOP}", 429)),
    ("omp", omp_end('402 {"error":{"type":"insufficient_quota","message":"Add funds"}}', 402)),
])
def test_a_real_quota_stop_is_recognised(provider, stdout):
    assert why(provider, stdout) == "exhausted"


CHATTER = "I added rate limit middleware: it returns 429 too many requests once the usage limit is reached."


@pytest.mark.parametrize("provider, stdout", [
    ("claude", claude_end(**OLD_CLAUDE, subtype="error_during_execution", result=CHATTER)),
    ("claude", claude_end(**OLD_CLAUDE, result="You've hit your 5-hour limit \u00b7 resets 9pm (America/Los_Angeles) is what it printed, so I switched models.")),
    ("claude", claude_end(api_error_status=500, api_error_type="api_error", api_error="server_error", result=CHATTER)),
    ("codex", codex_end("stream disconnected before completion: connection reset", CHATTER)),
    ("codex", codex_end("sandbox error in tests/test_usage_limit_reached.py: usage limit reached", CHATTER)),
    ("agy", agy_end("the connection to the agent was interrupted", CHATTER)),
    ("omp", omp_end("fetch failed: ECONNRESET", None, CHATTER)),
])
@pytest.mark.parametrize("stderr", ["", "warning: usage limit reached\nAGY_ERROR: RESOURCE_EXHAUSTED"])
def test_talk_about_limits_is_a_note_not_a_quota_stop(provider, stdout, stderr):
    parsed = providers.parse_output(provider, stdout, 1)
    stop = providers.quota_stop(provider, parsed, stderr)
    assert stop["kind"] == "unclear" and stop["evidence"]
    assert providers.is_quota_error(provider, parsed) is False


@pytest.mark.parametrize("provider, stdout", [
    ("claude", claude_end(api_error="rate_limited", result="API Error: Rate limit reached")),
    ("claude", claude_end(api_error_status=529, api_error_type="overloaded_error", api_error="overloaded", result="API Error: 529 Overloaded")),
    ("codex", codex_end("exceeded retry limit, last status: 429 Too Many Requests")),
    ("codex", codex_end("Selected model is at capacity. Please try a different model.")),
    ("agy", agy_end("RESOURCE_EXHAUSTED (code 429): Too many requests. Retry in 34s.")),
    ("agy", agy_end("You exceeded your current quota, please check your plan. Please retry in 34.2s.")),
    ("omp", omp_end("HTTP 429 rate limit exceeded", 429)),
    ("omp", omp_end("Provider busy", 429)),
    ("omp", omp_end("overloaded_error: retry-after-ms=20000", 529)),
])
def test_a_brief_throttle_is_not_a_spent_window(provider, stdout):
    assert why(provider, stdout) == "throttled"


def test_failures_and_answers_that_say_nothing_of_limits_carry_no_note():
    assert why("codex", codex_end("connection reset")) is None
    assert why("claude", claude_end(is_error=False), code=0) is None  # it answered
    # The same code is used for a per-minute limit and for a spent quota.
    assert why("agy", agy_end("RESOURCE_EXHAUSTED")) == "unclear"


def test_omp_forgets_an_error_it_recovered_from():
    done = {"type": "message_end", "message": {
        "role": "assistant", "content": [{"type": "text", "text": "done"}], "stopReason": "stop"}}
    parsed = providers.parse_output("omp", omp_end(OMP_STOP, 429) + "\n" + json.dumps(done), 0)
    assert parsed["ok"] is True and providers.quota_stop("omp", parsed) is None


def test_is_quota_error_patterns():
    codex_limit = providers.parse_output("codex", CODEX_LIMIT, 1)
    assert providers.is_quota_error("codex", codex_limit) is True
    assert providers.is_quota_error("claude", {"ok": False, "error": "5-hour limit reached", "text": ""}) is True
    assert providers.is_quota_error("agy", {"ok": False, "error": "RESOURCE_EXHAUSTED", "text": ""}) is False
    assert providers.is_quota_error("omp", {"ok": False, "error": "budget exhausted", "text": ""}) is True
    assert providers.is_quota_error("claude", {"ok": False, "error": "SyntaxError in foo.py", "text": ""}) is False
    assert providers.is_quota_error("claude", {"ok": True, "error": None, "text": "usage limit docs"}) is False


# -- what an independent review got past the first version (December 2026) ----------------

RESET = "Resets 9pm (America/Los_Angeles)"


@pytest.mark.parametrize("stdout", [
    claude_end(**OLD_CLAUDE, subtype="error_max_turns", result="Usage limit reached"),
    claude_end(**{**OLD_CLAUDE, "terminal_reason": "max_turns"}, result="Usage limit reached"),
    claude_end(terminal_reason="max_turns"),  # not even with a code left over from an earlier retry
    claude_end(**OLD_CLAUDE, result="You've hit your context limit."),
    claude_end(**OLD_CLAUDE, result="You've hit your tool call limit"),
    claude_end(**{**OLD_CLAUDE, "api_error_status": 400}, result="Usage limit reached"),
    claude_end(**{**OLD_CLAUDE, "api_error": "prompt_too_long"}, result="Usage limit reached"),
    claude_end(**OLD_CLAUDE, result="You've hit your 5-hour limit \u00b7 resets when I add tests"),
])
def test_claude_text_counts_only_for_a_window_and_with_no_other_cause(stdout):
    assert why("claude", stdout) in ("unclear", None)


@pytest.mark.parametrize("provider, stdout", [
    ("agy", agy_end("Quota exceeded for requests per minute. Retry-After: 15")),
    ("agy", agy_end("Individual quota reached for GenerateRequestsPerMinutePerProject")),
    ("agy", agy_end("Individual quota reached: 60 requests/min")),
    ("agy", agy_end("Individual quota reached. Resets in 4m58s.")),
    ("agy", agy_end({"code": 429, "message": "Individual quota reached", "details": [{"retryDelay": "34s"}]})),
    ("omp", omp_end("HTTP 429 Quota exceeded. retry-after-ms=15000", 429)),
    ("omp", omp_end("429 Your omp pass usage limit has been reached. (type=plan_limit) retry-after-ms=15000", 429)),
    ("omp", omp_end('429 {"error":{"type":"insufficient_quota","message":"tokens per second"}}', 429)),
    ("codex", codex_end("You've hit your usage limit. Try again in 5 minutes.")),
    ("codex", codex_end("You've hit your usage limit. retry_after: 899")),
])
def test_per_minute_wording_and_short_waits_beat_the_quota_wording(provider, stdout):
    assert why(provider, stdout) == "throttled"


def codex_failed(**error):
    return json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit.", **error}})


@pytest.mark.parametrize("provider, stdout, kind", [
    ("codex", codex_failed(), "exhausted"),
    ("codex", codex_failed(code="rate_limit_exceeded"), "throttled"),
    ("codex", codex_failed(code="overloaded_error"), "throttled"),
    ("codex", codex_failed(code="context_length_exceeded"), "unclear"),
    ("codex", codex_failed(code="usage_limit_reached", resets_in_seconds=60), "throttled"),
    ("codex", codex_failed(code="usage_limit_reached", resets_in_seconds=14400), "exhausted"),
    ("codex", codex_end("You've hit your usage limit for this minute."), "throttled"),
    ("claude", claude_end(result="You've hit your turn limit \u00b7 resets in 4h", api_error=None, api_error_type=None, api_error_status=None), "unclear"),
    ("omp", json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorStatus": 429,
        "errorMessage": "You've hit your usage limit.", "error": {"retry_after": 30}}}), "throttled"),
    ("omp", json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorStatus": 429,
        "errorMessage": "You've hit your usage limit.", "error": {"code": "rate_limit_exceeded"}}}), "throttled"),
    ("omp", json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorStatus": 429,
        "errorMessage": "You've hit your usage limit.", "error": {"code": "overloaded_error"}}}), "throttled"),
    ("omp", json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorStatus": 429,
        "errorMessage": "You've hit your usage limit.", "error": {"code": "context_length_exceeded"}}}), "throttled"),
    ("omp", json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorStatus": 402,
        "errorMessage": "You've hit your usage limit.", "error": {"type": "billing_error"}}}), "unclear"),
    ("omp", json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorStatus": 429,
        "errorMessage": "You've hit your usage limit.", "error": {"status": 500}}}), "throttled"),
    ("codex", codex_failed(code="insufficient_quota", type="overloaded_error"), "throttled"),
    ("codex", codex_failed(code="insufficient_quota", type="server_error"), "unclear"),
    ("claude", claude_end(result="You've hit your usage limit.", api_error="usage_limit_reached", api_error_type="overloaded_error", api_error_status=429), "throttled"),
    ("claude", claude_end(result="Credit balance is too low", api_error="usage_limit_reached", api_error_type="billing_error", api_error_status=402), "unclear"),
    ("claude", claude_end(result="Credit balance is too low", api_error="usage_limit_reached", api_error_type="rate_limit_error", api_error_status=429), "exhausted"),
])
def test_the_providers_own_fields_beat_its_wording(provider, stdout, kind):
    assert why(provider, stdout) == kind


@pytest.mark.parametrize("text, seconds", [
    ('"resets_in_seconds": 60', 60), ('"retry_after_seconds": 7200', 7200), ("Retry-After: 15", 15), ("retry-after-ms=15000", 15), ("retry-after-ms=506386000", 506386), ('"retryDelay": "34.5s"', 34.5),
    ("Please retry in 34s", 34), ("try again in 5 minutes", 300), ("Resets in 4h24m58s.", 15898), ("reset after 2 hours", 7200),
    ("Retry in 3600 seconds", 3600), ("wait 20 seconds", 20), ("retry in 90s, resets in 4h", 90),
    ("resets 9pm", None), ("try again at 11:14 AM", None), ("retry after 11:14 AM", None), ("reset after 3pm", None), ('"retry_after": "2026-12-28T22:00:00Z"', None), ("no wait here", None),
])
def test_waits_are_read_in_any_unit(text, seconds):
    assert providers.shortest_wait(text) == seconds


@pytest.mark.parametrize("provider, stdout", [
    ("codex", codex_end('sandbox failed, command output: {"code":"insufficient_quota"}')),
    ("codex", codex_end('{"code":"insufficient_quota"} is what the tool printed')),
    ("codex", codex_end("the tool said (type=plan_limit)")),
    ("omp", omp_end('fetch failed: {"type":"usage_limit_reached"} quota')),
    ("omp", omp_end("tool output about a usage limit (type=plan_limit)", 429)),
    ("omp", omp_end('402 {"error":{"type":"billing_error","message":"Your card was declined, quota paused"}}', 402)),
    ("claude", claude_end(api_error="billing_error", api_error_type="billing_error", api_error_status=402, result="quota: update your card")),
    ("omp", omp_end("500 Individual quota reached", 500)),
])
def test_a_quoted_or_unrelated_code_is_no_proof(provider, stdout):
    assert why(provider, stdout) != "exhausted"


def after(first, *events):
    return "\n".join([first, *map(json.dumps, events)])


MORE_CODEX = {"type": "item.completed", "item": {"type": "agent_message", "text": "still working"}}
CODEX_NOTICE = {"type": "error", "message": CODEX_STOP}
AGY_TOOL = {"tool_name": "run_command", "status": "ERROR", "error": AGY_STOP}


@pytest.mark.parametrize("provider, stdout", [
    ("codex", after(json.dumps(CODEX_NOTICE), MORE_CODEX)),
    ("codex", after(codex_end(CODEX_STOP), MORE_CODEX)),
    ("codex", json.dumps(CODEX_NOTICE)),
    ("codex", json.dumps({"type": "error", "message": "stream closed", "code": "usage_limit_reached"})),
    ("codex", json.dumps({"type": "error", "error": {"type": "insufficient_quota", "message": "stream closed"}})),
    ("agy", json.dumps({"event": "tool_result", **AGY_TOOL})),
    ("agy", json.dumps({"event": "tool_result", "result": AGY_TOOL})),
    ("agy", json.dumps({"event": "tool_result", "tool_result": AGY_TOOL})),
    ("agy", after(agy_end(AGY_STOP), {"event": "step_update", "step_update": {"state": "ACTIVE"}})),
    ("omp", after(omp_end(OMP_STOP, 429), {"type": "auto_retry_start", "attempt": 1})),
    ("omp", after(omp_end(OMP_STOP, 429), {"type": "message_update"})),
    ("omp", json.dumps({"type": "error", "message": "stream closed", "code": "usage_limit_reached"})),
    ("omp", json.dumps({"type": "error", "error": {"code": "plan_limit", "message": "stream closed"}})),
])
def test_only_what_ended_the_turn_moves_a_job(provider, stdout):
    parsed = providers.parse_output(provider, stdout, 1)
    assert parsed["ok"] is False and parsed["error"]
    assert providers.is_quota_error(provider, parsed) is False
    if "tool_result" not in stdout:  # a tool's own trouble needs no note
        assert providers.quota_stop(provider, parsed)["kind"] == "unclear"


def test_omps_closing_events_do_not_hide_a_stop():
    # The order omp printed on 2026-12-27.
    last = json.loads(omp_end(OMP_STOP, 429))["message"]
    out = after(omp_end(OMP_STOP, 429), {"type": "turn_end", "message": last}, {"type": "auto_retry_end", "success": False},
                {"type": "agent_end", "messages": [last]})
    assert why("omp", out) == "exhausted"


@pytest.mark.parametrize("provider, stdout", [
    ("claude", claude_end(**OLD_CLAUDE, result=f"You've hit your 5-hour limit. {RESET}")),
    ("claude", claude_end(**OLD_CLAUDE, result=f"You've hit your limit \u00b7 {RESET.lower()}")),
    ("claude", claude_end(**OLD_CLAUDE, result="You've hit your Opus weekly limit \u00b7 resets Dec 28, 9am (America/Los_Angeles)")),
    ("agy", agy_end({"code": "usage_limit_reached", "message": "Individual quota reached"})),
    ("agy", agy_end({"type": "usage_limit_reached", "message": "Ran out"})),
    ("omp", omp_end('429 {"error":{"code":429,"message":"Individual quota reached. Resets in 4h."}}', 429)),
    ("codex", codex_end("You've hit your usage limit. Retry in 3600 seconds.")),
    ("codex", codex_end("You've hit your usage limit. Try again in 15 minutes.")),  # the threshold itself
    ("codex", json.dumps({"type": "turn.failed", "error": {"code": "insufficient_quota", "message": "No more"}})),
])
def test_real_stops_the_first_version_missed(provider, stdout):
    assert why(provider, stdout) == "exhausted"
