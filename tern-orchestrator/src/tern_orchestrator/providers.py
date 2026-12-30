"""How each official CLI is launched headlessly and how its JSON is read back.

Only the stock binaries are run, under whatever login they already have. Nothing here
reads, copies or forwards credentials.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from . import DelegateError, panel

ACCESS = ("write", "read")

# Removed from direct-CLI workers so a stray key can't switch a CLI from subscription to API billing.
API_KEY_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENCODE_API_KEY",
)

# For omp workers, still strip direct vendor API keys. OPENCODE_API_KEY only passes while OpenCode is on.
OMP_STRIP_KEY_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)


def strip_env(provider: str, base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for `provider` without stray API keys that could bypass subscriptions."""
    src = os.environ if base is None else base
    banned = OMP_STRIP_KEY_VARS if provider == "omp" and not panel.is_off("opencode") else API_KEY_VARS
    return {k: v for k, v in src.items() if k.upper() not in banned}


@dataclass(frozen=True)
class Provider:
    name: str
    exe: str
    efforts: tuple[str, ...]
    default_model: str | None
    default_effort: str | None
    recommended_models: tuple[str, ...] = ()


PROVIDERS = {
    p.name: p
    for p in (
        Provider(
            "claude",
            "claude",
            ("low", "medium", "high", "xhigh", "max"),
            panel.default_model("claude"),
            "medium",
            panel.models("claude"),
        ),
        # Effort is always explicit: Codex otherwise takes whatever config.toml says.
        Provider(
            "codex",
            "codex",
            ("low", "medium", "high", "xhigh", "max", "ultra"),
            panel.default_model("codex"),
            "medium",
            panel.models("codex"),
        ),
        Provider(
            "agy",
            "agy",
            ("none", "low", "medium", "high", "xhigh", "max"),
            panel.default_model("agy"),
            "medium",
            panel.models("agy"),
        ),
        Provider(
            "omp",
            "omp",
            panel.WRAPPER_EFFORTS["omp"],
            panel.default_model("omp"),
            "medium",
            panel.models("omp"),
        ),
    )
}

# An empty modelProvider selects agy's default backend, the signed-in Google subscription.
# --settings lasts for one run and is never saved.
AGY_SETTINGS: dict[str, Any] = {"modelProvider": ""}
# Plan mode denies every command, git diff included, unless a rule allows it. On Windows a
# rule must match the whole command line, and agy is Go (RE2: no negative lookahead).
# Use a strict character allowlist (blocking quotes, backslashes, carets, parentheses, braces,
# wildcards, %, and shell metacharacters) paired with an explicit deny rule (Deny > Ask > Allow).
AGY_READ_RULE = r"command(regex:git (diff|log|show|status|blame)( [A-Za-z0-9 ._/:,=~@+-]*)?)"
AGY_READ_DENY_RULE = (
    r"command(regex:.*\s(-[oc]|(--output|--ext-d|--textc|--exec-p|--git-d"
    r"|--config-e|--work-t|--upload-p|--no-in)[A-Za-z0-9-]*(\s|=|$)).*)"
)
# agy ends the whole run at the first denied command, so it has to know the rule beforehand.
AGY_READ_NOTE = (
    "[Read-only session. Shell commands are limited to a single plain git diff, git log, "
    "git show, git status or git blame per call: no chaining, pipes, redirection, quotes, "
    "backslashes, carets, parentheses, braces, % or * wildcards, or write/exec flags like "
    "--output, -o, -c, --ext-diff, --textconv, --exec-path, --config-env, --work-tree, "
    "--git-dir or --upload-pack (use forward slashes and HEAD~1), and any other command ends the "
    "session. So do git -C and reading a file outside this workspace: stay in this folder, and say "
    "what you couldn't check. Open files with your file-reading tool, not the shell. Give your answer as the "
    "reply itself, not as a plan to approve.]\n\n"
)

AGY_NO_GIT_NOTE = (
    "[This folder is not inside a git repository, so plain git commands fail here too. Work from the "
    "files and the brief.]\n\n"
)

# Sent once, in the same conversation, when a blocked command ended the run without an answer.
AGY_RESCUE_PROMPT = (
    "A command you tried was blocked by this session's permissions, and that ended the run before "
    "you answered. Don't retry it or a variant of it. Continue the task from where you stopped, "
    "using only what is allowed, and say in your answer what you couldn't check because of it."
)

# openai/codex#21606: the Windows sandbox starts PowerShell in C:\ whatever the folder.
CODEX_WINDOWS_NOTE = (
    "[Your shell may start in C:\\ instead of the project. Begin every shell command with: "
    "Set-Location -LiteralPath '{cwd}'; ]\n\n"
)

# Values also pass through codex.cmd, where cmd.exe would interpret & | % and friends.
_SAFE_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*")
_MAX_COMMAND_LINE = 32_000  # Windows allows 32,767 UTF-16 units; an emoji is two

# Codes a CLI gives in its own JSON for a used-up window or a spent budget. Seen in real stops:
# usage_limit_reached (claude), plan_limit (omp pass). The others are in the vendors' API docs or CLIs.
# Not `billing_error`: that is also a declined card.
_EXHAUSTED_CODES = {"usage_limit_reached", "usage_limit_exceeded", "plan_limit", "insufficient_quota"}
_THROTTLE_CODES = {"429", "503", "529", "rate_limit_error", "rate_limit_exceeded", "rate_limited", "overloaded_error", "overloaded"}
# HTTP statuses a used-up quota comes with. Any other names another cause.
_QUOTA_STATUSES = {"402", "403", "429"}

# Codes that may stand beside a quota notice. Any other one says that something else ended the turn.
_BESIDE_A_STOP = {*_QUOTA_STATUSES, "rate_limit_error", "resource_exhausted"}

# What may stand before the CLI's own words: "API Error: 429 ", "RESOURCE_EXHAUSTED (code 429): ".
_ERROR_PREFIX_RE = re.compile(
    r"(?:(?:api )?error:?\s+)?(?:[a-z_]+ \(code (\d+)\):\s*)?(?:(?:http )?(\d{3}):?\s+)?", re.IGNORECASE
)
_RESETS = (
    r"resets? (?:in (?:\d+ ?(?:d|h|m|days?|hours?|min(?:ute)?s?)\b ?)+"
    r"|(?:(?:at|on) )?(?:[a-z]{3,9} \d{1,2}(?:st|nd|rd|th)?,? |[a-z]{3,6}day,? )?(?:\d{4},? )?(?:at )?"
    r"\d{1,2}(?::\d\d)? ?(?:[ap]m)?(?: ?\([\w/+-]+\))?)"
)
_CLAUDE_STOP = (
    # A usage window by name, or any that says when it resets. Not a context, turn or rate limit.
    r"(?:you've hit your (?:(?:[\w.-]+ ){0,2}?(?:5[- ]hour|daily|weekly|monthly|session|usage) limit"
    rf"|(?!rate |context |turn )(?:[\w.-]+ )?limit(?=\s*[·∙•|.]\s*{_RESETS}))"
    r"|(?:claude (?:ai )?)?(?:usage|session|weekly|opus weekly|5[- ]hour) limit reached"
    r"|you're out of (?:extra )?usage"
    r"|credit balance is too low)"
    # Its error is the turn's result text, so the whole of it must be the notice, not a sentence about one.
    rf"(?:\s*[·∙•|.]\s*(?:{_RESETS}|\d{{9,}}))?\.?$"
)
_CODEX_STOP = (
    r"(?:(?:you've hit your usage limit|usage limit reached)(?=$|[.!]| for )|quota exceeded\. check your plan"
    r"|(?:your workspace is|you're) out of credits|you hit your spend cap)"
)
# Google says "quota exceeded" of a per-minute limit too, so the words must name whose or which window's.
_AGY_STOP = (
    r"(?:(?:individual|daily|weekly|monthly|your) quota (?:reached|exhausted|exceeded)"
    r"|you have exhausted your (?:(?:daily )?quota|capacity on this model\. your quota will reset))"
)
_OMP_STOP = (
    r"(?:your omp pass usage limit has been reached|monthly usage limit reached"
    r"|insufficient (?:credits|(?:account )?balance)|budget (?:exhausted|exceeded))"
)
# Only ever matched at the start of the error that ended the turn. omp passes on what any vendor said.
_STOP_RES = {
    "claude": re.compile(_CLAUDE_STOP, re.IGNORECASE),
    "codex": re.compile(_CODEX_STOP, re.IGNORECASE),
    "agy": re.compile(_AGY_STOP, re.IGNORECASE),
    "omp": re.compile("|".join((_OMP_STOP, _CLAUDE_STOP, _CODEX_STOP, _AGY_STOP)), re.IGNORECASE),
}
_THROTTLE_RE = re.compile(
    r"too many requests|rate[_\s-]?limit|overloaded|at capacity|capacity (?:exhausted|unavailable)|retry[-_ ]?after"
    r"|(?:http|status:?|error:?|code) (?:429|503|529)\b",
    re.IGNORECASE,
)
# A limit counted per minute or second refills by itself, whatever the sentence around it calls it.
_PER_MINUTE_RE = re.compile(r"(?:per|\b(?:this|each|every))[\s_-]?(?:minute|second|min\b|sec\b)|/\s?(?:min|sec|s)\b|\b[rt]p[ms]\b", re.IGNORECASE)
# So does one that says to come back within this time. Per-minute limits and retry back-offs stay well
# under it, and even at the end of a real window that short a wait is cheaper than a move.
SHORT_WAIT_S = 15 * 60
_UNIT_S = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
_AMOUNT = r"\d+(?:\.\d+)?\s*(?:ms|milliseconds?|seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)(?![a-z])"
_WAIT_RE = re.compile(
    # "retry in 34s", "Resets in 4h24m58s", "wait 20 seconds", `"retryDelay": "34s"`
    rf"(?:(?:retry|try again|resets?)\s+(?:in|after)|wait(?:\s+for)?|retry[-_ ]?delay[\"']?\s*[:=])\s*[\"']?(?P<spans>{_AMOUNT}(?:\s*{_AMOUNT})*)"
    # "Retry-After: 15", "retry-after-ms=15000", `"resets_in_seconds": 60`, but not "retry after 11:14 AM" or ISO dates
    rf"|(?:(?:retry|resets?)_(?:in|after)_seconds|retry[-_ ]?after(?P<ms>[-_ ]?ms)?)[\"']?\s*[:=]?\s*[\"']?(?:(?P<more>{_AMOUNT})|(?P<bare>\d+(?:\.\d+)?)(?![\d:.-]*[\d:-]|\s*[ap]m\b))",
    re.IGNORECASE,
)
_LIMIT_TALK_RE = re.compile(
    r"(?:usage|weekly|session|spending|5[-\s]?hour|hit your(?: \w+)?) limit|quota|rate[_\s-]?limit|too many requests"
    r"|resource[_\s]exhausted|out of credits|credit balance|budget (?:exhausted|exceeded)|\b429\b",
    re.IGNORECASE,
)
_STOP_NOTES = {
    "exhausted": "this subscription has run out, and the job was not moved: no other one could take it",
    "throttled": "a brief limit, not a used-up window, so the job was not moved: send it again shortly",
    "unclear": "limits are mentioned, but not in a quota stop from the provider, so the job was not moved",
}


def shortest_wait(text: str) -> float | None:
    """The shortest wait in seconds that an error asks for, or None. A time of day is not a wait."""

    def unit(name: str) -> str:
        name = name.lower()
        return "ms" if name.startswith(("ms", "milli")) else name[0]

    waits = []
    for hit in _WAIT_RE.finditer(text):
        if hit["bare"]:
            waits.append(float(hit["bare"]) * (0.001 if hit["ms"] else 1))
        else:
            spans = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", hit["spans"] or hit["more"], re.IGNORECASE)
            waits.append(sum(float(number) * _UNIT_S[unit(name)] for number, name in spans))
    return min(waits, default=None)


def _unwrap_error(error: str) -> tuple[list[str], str]:
    """(codes, words) of an error message: its HTTP status and, when all the rest of it is the vendor's
    own JSON, that JSON's codes and message. JSON quoted inside a sentence proves nothing."""
    prefix = _ERROR_PREFIX_RE.match(error)
    codes, words = [c for c in prefix.groups() if c], error[prefix.end() :]
    if words.startswith("{"):
        try:
            body = json.loads(words)
        except (ValueError, RecursionError):
            return codes, words
        body = body["error"] if isinstance(body.get("error"), dict) else body
        codes += _codes(body.get("code"), body.get("type"), body.get("status"))
        words = _text(body.get("message"))
    return codes, words


def quota_stop(provider: str, parsed: dict[str, Any], stderr: str = "") -> dict[str, str] | None:
    """What a failed turn says about limits: {"kind", "source", "evidence", "note"}, or None for nothing.

    `exhausted`: a used-up window or spent budget, by a code in the event that ended the turn or by the
    CLI's own wording there. Only this may move a job to another subscription, which can cost money by
    itself, so any doubt means one of the others: `throttled`, a limit that passes within
    `SHORT_WAIT_S`, or `unclear`, mere talk of limits in the reply, stderr or another error.
    """
    if parsed.get("ok"):
        return None
    error = _text(parsed.get("error")).replace("\u2019", "'").strip()
    # Claude's error can be the reply itself, which may be about anything: only its codes, its "API Error"
    # or a text that is nothing but the notice count.
    own_words = provider != "claude" or error.lower().startswith("api error")
    more, words = _unwrap_error(error) if own_words else ([], error)
    codes = [c.lower() for c in (*(parsed.get("error_codes") or ()), *more)]
    spent = next((c for c in codes if c in _EXHAUSTED_CODES), None)

    def found(kind: str, source: str, evidence: str) -> dict[str, str]:
        seen = " ".join(evidence.split())
        return {"kind": kind, "source": source, "evidence": seen[:300], "note": _STOP_NOTES[kind]}

    if parsed.get("terminal", True):
        whole = f"{error}\n{parsed.get('error_detail') or ''}"
        wait = shortest_wait(whole)
        brief = bool(_PER_MINUTE_RE.search(whole)) or (wait is not None and wait < SHORT_WAIT_S)
        statuses = {c for c in codes if re.fullmatch(r"[1-5]\d\d", c)}
        if not brief and statuses <= _QUOTA_STATUSES:
            if spent and set(codes) <= (_BESIDE_A_STOP | _EXHAUSTED_CODES):
                return found("exhausted", "provider code", f"{spent}: {error}")
            if set(codes) <= _BESIDE_A_STOP and _STOP_RES[provider].match(words):
                return found("exhausted", "terminal error", error)
        if code := next((c for c in codes if c in _THROTTLE_CODES), spent if brief else None):
            return found("throttled", "provider code", f"{code}: {error}")
        if own_words and (_THROTTLE_RE.search(error) or (brief and _LIMIT_TALK_RE.search(error))):
            return found("throttled", "terminal error", error)
    if spent:
        return found("unclear", "provider code", f"{spent}: {error}")
    for source, text in (("terminal error", error), ("reply", _text(parsed.get("text"))), ("stderr", stderr or "")):
        if hit := _LIMIT_TALK_RE.search(text):
            return found("unclear", source, text[max(0, hit.start() - 100) : hit.end() + 100])
    return None


def is_quota_error(provider: str, parsed: dict[str, Any]) -> bool:
    """Whether a failed turn ended because the subscription's window or budget is used up."""
    stop = quota_stop(provider, parsed)
    return stop is not None and stop["kind"] == "exhausted"


def _codes(*values: Any) -> list[str]:
    """Error codes, types and HTTP statuses from a CLI's own error event."""
    return [str(v) for v in values if isinstance(v, (str, int)) and not isinstance(v, bool) and v != ""]


def _event_error(event: dict[str, Any]) -> tuple[Any, list[str], str]:
    """(message, codes, all of a structured error, for its retry delay) from the fields of an event that reports an error, never from inside the message."""
    error = event.get("error")
    codes, detail = _codes(event.get("code"), event.get("error_code")), ""
    if isinstance(error, dict):
        codes += _codes(error.get("code"), error.get("type"), error.get("status"))
        detail = _text(error)
        error = error.get("message") or error
    return event.get("message") or error, codes, detail


# The omp pass writes its code into the message, always here: "429 Your omp pass usage limit has been
# reached […] (type=plan_limit) retry-after-ms=506386000".
_OMP_PASS_CODE_RE = re.compile(r"(?:\d{3} )?Your omp pass .*\(type=(\w+)\)(?:\s+retry-after-ms=\d+)?\s*", re.DOTALL)
# What omp still prints after the message that ended the run.
_OMP_CLOSING = {"turn_end", "agent_end", "auto_retry_end", "advisor_cost_changed"}


def get(name: str) -> Provider:
    try:
        return PROVIDERS[name]
    except KeyError:
        raise DelegateError(
            f"unknown provider {name!r}; use one of: {', '.join(PROVIDERS)}"
        ) from None


def refuse_if_off(provider: str, model: str | None) -> None:
    """Every launch passes here, so what the owner switched off can't be reached by any path."""
    if panel.is_off(panel.subscription_for(provider, model)):
        raise DelegateError(
            f"{model} runs on a subscription the owner switched off ([overflow] off in core/routes.toml). No flag "
            "overrides that: use the next model `cent-orc route <task>` gives"
        )
    if provider == "omp" and "/" not in (model or "") and panel.switched_off():
        raise DelegateError(f"{model!r} doesn't say which subscription omp should use, and it could pick one that is switched off")


def check_options(provider: Provider, model: str | None, effort: str | None, access: str) -> None:
    if model is not None and not _SAFE_VALUE.fullmatch(model):
        raise DelegateError(f"not a model id: {model!r}")
    if effort is not None and effort not in provider.efforts:
        raise DelegateError(
            f"{provider.name} has no effort {effort!r}; use one of: {', '.join(provider.efforts)}"
        )
    if access not in ACCESS:
        raise DelegateError(f"access must be one of: {', '.join(ACCESS)}")
    refuse_if_off(provider.name, model)


def find_exe(provider: Provider) -> list[str]:
    path = shutil.which(provider.exe)
    if path is None:
        raise DelegateError(f"the {provider.exe} CLI is not on PATH")
    return [path]


# -- the live board ----------------------------------------------------------------------

# Each takes a tool server and a hook for one run, without touching the owner's own settings. omp delegates run
# with extensions and MCP switched off, so they only have the notes at the end.
BOARD_PROVIDERS = ("claude", "codex", "agy")
_AGY_BOARD_RULE = "mcp(run-board_run-board/board)"  # <plugin>_<server>/<tool>
_HOOK_SECONDS = 5


@dataclass(frozen=True)
class BoardLink:
    server: tuple[str, ...]
    badge: tuple[str, ...]
    folder: str  # of the files that tell the CLI about both

    @property
    def hook(self) -> str | None:
        """One command line. Each CLI hands it to another shell, so a path that needs quotes means no badge."""
        return " ".join(self.badge) if all(re.fullmatch(r"[\w./:-]+", a, re.ASCII) for a in self.badge) else None


def _board_files(provider: str, link: BoardLink) -> dict[str, Any]:
    servers = {"mcpServers": {"run-board": {"command": link.server[0], "args": list(link.server[1:])}}}
    run = {"type": "command", "command": link.hook, "timeout": _HOOK_SECONDS}
    if provider == "claude":
        hooks = {"PostToolUse": [{"matcher": "", "hooks": [run]}]} if link.hook else {}
        return {"claude-mcp.json": servers, "claude-settings.json": {"hooks": hooks}}
    if provider == "agy":
        plugin = "agy/.agents/plugins/run-board"
        return {
            f"{plugin}/plugin.json": {"name": "run-board"},
            f"{plugin}/mcp_config.json": servers,
            f"{plugin}/hooks.json": {"run-board": {"PreInvocation": [run]}} if link.hook else {},
        }
    return {}


def write_board_files(provider: str, link: BoardLink) -> None:
    for name, value in _board_files(provider, link).items():
        path = Path(link.folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=1), encoding="utf-8")


def can_use_board(provider: str, link: BoardLink) -> bool:
    """Asked before the brief is written, so it never speaks of a tool that isn't there."""
    from .livecheck import board_works  # it needs this module too

    if not board_works(provider):
        return False
    if provider == "codex":
        return bool(_codex_board(link))
    return provider != "agy" or _agy_permissions() is not None


def _codex_board(link: BoardLink) -> list[str]:
    """Codex takes both on its command line, in single quotes, since codex.cmd passes it through cmd.exe."""
    if any(c in part for part in link.server for c in "'\"%&|<>^\n"):
        return []
    args = ", ".join(f"'{a}'" for a in link.server[1:])
    argv = [
        "-c",
        f"mcp_servers.run-board={{ command = '{link.server[0]}', args = [{args}], default_tools_approval_mode = 'approve' }}",
    ]
    if link.hook:
        # Codex runs a hook only when its hash is trusted. Vouch for this one alone: the flag that skips the
        # check would also run whatever hooks the repo brings along.
        hook = {"type": "command", "command": link.hook, "timeout": _HOOK_SECONDS, "async": False}
        same = json.dumps({"event_name": "post_tool_use", "matcher": "", "hooks": [hook]}, sort_keys=True, separators=(",", ":"))
        source = "C:\\<session-flags>\\config.toml" if os.name == "nt" else "/<session-flags>/config.toml"
        argv += [
            "-c",
            f"hooks.PostToolUse=[{{ matcher = '', hooks = [{{ type = 'command', command = '{link.hook}', timeout = {_HOOK_SECONDS} }}] }}]",
            "-c",
            f"hooks.state={{ '{source}:post_tool_use:0:0' = {{ trusted_hash = 'sha256:{sha256(same.encode()).hexdigest()}' }} }}",
        ]
    return argv


def _agy_permissions() -> dict[str, Any] | None:
    """The owner's own rules, which a `permissions` in --settings would replace. None if they can't be read."""
    path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        found = json.loads(path.read_text(encoding="utf-8-sig")).get("permissions", {})
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        return None
    return found if isinstance(found, dict) and isinstance(found.get("allow", []), list) else None


def build_command(
    provider: str,
    exe: list[str],
    prompt: str,
    cwd: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    access: str = "write",
    resume: str | None = None,
    new_session_id: str | None = None,
    session_dir: str | None = None,
    in_git: bool = True,
    board: BoardLink | None = None,
) -> tuple[list[str], str | None]:
    """The command line for one turn, and the text to write to its stdin (None: no stdin)."""
    if resume is not None and not _SAFE_VALUE.fullmatch(resume):
        raise DelegateError(f"not a session id: {resume!r}")
    refuse_if_off(provider, model)
    read_only = access == "read"
    argv = list(exe)

    if provider == "claude":
        argv += ["-p", "--output-format", "json", "--strict-mcp-config"]
        if read_only:
            argv += [
                "--restricted",
                "--tools",
                "Read,Grep,Glob",
                "--permission-mode",
                "dontAsk",
                "--disallowedTools=Bash,Edit,Write,NotebookEdit",
            ]
        else:
            argv += ["--permission-mode", "auto", "--permission-prompts", "none"]
            argv += ["--disallowedTools=Agent"]  # delegates don't delegate; also ~1,900 tokens
        if board:
            argv += [f"--mcp-config={Path(board.folder, 'claude-mcp.json')}"]
            argv += [f"--settings={Path(board.folder, 'claude-settings.json')}"]
            argv += ["--allowedTools=mcp__run-board__board"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if resume:
            argv += ["--resume", resume]
        elif new_session_id:
            argv += ["--session-id", new_session_id]
        return argv, prompt

    if provider == "codex":
        # `exec resume` has no --sandbox of its own, so every option goes before it.
        argv += ["exec", "--json", "--sandbox", "read-only" if read_only else "workspace-write"]
        if not resume:
            argv += ["--no-subagents"]  # delegates don't delegate; retained on resume (~1,300 tokens)
        # Nobody can answer an approval here: a blocked command goes back to the model instead.
        argv += ["-c", "approval_policy=never"]
        # An enabled=false key alone is an invalid transport on hosts without this server.
        argv += ["-c", "mcp_servers.tern-orchestrator={command='tern-orch',enabled=false}"]
        if board:
            argv += _codex_board(board)
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        if model:
            argv += ["--model", model]
        if not in_git:
            argv += ["--skip-git-repo-check"]
        argv += ["resume", resume, "-"] if resume else ["-"]
        if os.name == "nt":
            prompt = CODEX_WINDOWS_NOTE.format(cwd=cwd.replace("'", "''")) + prompt
        return argv, prompt

    if provider == "agy":
        settings = dict(AGY_SETTINGS)
        if read_only:
            settings["permissions"] = {"allow": [AGY_READ_RULE], "deny": [AGY_READ_DENY_RULE]}
            prompt = AGY_READ_NOTE + ("" if in_git else AGY_NO_GIT_NOTE) + prompt
        if board:
            if (rules := settings.get("permissions", _agy_permissions())) is None:
                raise DelegateError("agy's own permission rules can't be read, so no rule for the board can be added to them")
            # A call to a tool without a rule would end the whole run.
            settings["permissions"] = {**rules, "allow": [*rules.get("allow", []), _AGY_BOARD_RULE]}
            argv += ["--add-dir", str(Path(board.folder, "agy"))]
        argv += ["--settings", json.dumps(settings), "--output-format", "stream-json"]
        argv += ["--mode", "plan" if read_only else "auto"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if resume:
            argv += ["--conversation", resume]
        argv += [f"-p={prompt}"]  # a bare -p takes the next flag as its prompt
        if len(subprocess.list2cmdline(argv).encode("utf-16-le", "replace")) // 2 > _MAX_COMMAND_LINE:
            raise DelegateError(
                "agy takes its prompt on the command line and this one is too long; "
                "write the brief to a file and send a prompt that points to it"
            )
        return argv, None

    if provider == "omp":
        # --no-tools with --tools restricts strictly to the named built-in tools:
        # no MCP (prevents delegate recursion), no `task` subagents, no extensions.
        argv += ["-p", "--mode", "json", "--no-extensions", "--no-title", "--no-tools"]
        if read_only:
            argv += ["--tools", "read,grep,glob"]
        else:
            argv += ["--auto-approve", "--tools", "read,edit,write,bash,grep,glob"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--thinking", effort]
        if session_dir:
            argv += ["--session-dir", session_dir]
        if resume:
            argv += ["--session-id", resume]
        elif new_session_id:
            argv += ["--session-id", new_session_id]
        else:
            argv += ["--no-session"]
        return argv, prompt

    raise DelegateError(f"unknown provider {provider!r}")


# -- reading results ---------------------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _records(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def parse_output(provider: str, stdout: str, exit_code: int) -> dict[str, Any]:
    """One shape for all providers: ok, session_id, text, error, error_codes, terminal, usage, denied.

    `terminal`: the error is what ended the turn, not something it met on the way."""
    parse = {
        "claude": _parse_claude,
        "codex": _parse_codex,
        "agy": _parse_agy,
        "omp": _parse_omp,
    }[provider]
    out = {"ok": False, "session_id": None, "text": "", "error": None, "error_codes": [], "usage": None, "denied": []}
    out["terminal"] = False
    out.update(parse(stdout))
    out["text"] = _text(out["text"])
    out["error"] = _text(out["error"]) or None
    if not isinstance(out["session_id"], str):
        out["session_id"] = None
    if isinstance(out["usage"], dict):  # Claude nests a page of detail under the totals
        out["usage"] = {k: v for k, v in out["usage"].items() if isinstance(v, int)}
    else:
        out["usage"] = None
    if out["ok"] and exit_code != 0:
        out.update(ok=False, error=f"exited with code {exit_code}")
    elif out["ok"] and not out["text"].strip():
        # agy reports SUCCESS with an empty response when headless mode denied what it needed.
        why = f" after these were denied: {', '.join(out['denied'])}" if out["denied"] else ""
        out.update(ok=False, error=f"finished without an answer{why}")
    elif not out["ok"] and not out["error"]:
        out["error"] = f"no result in the output (exit code {exit_code})"
    return out


def _json_objects(stdout: str) -> list[dict[str, Any]]:
    try:
        whole = json.loads(stdout)
        return [whole] if isinstance(whole, dict) else []
    except (ValueError, RecursionError):
        pass
    found = []
    for line in stdout.splitlines():
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def _parse_claude(stdout: str) -> dict[str, Any]:
    results = [o for o in _json_objects(stdout) if o.get("type") == "result"]
    if not results:
        return {}
    r = results[-1]
    text = r.get("result") or ""
    ok = not r.get("is_error") and r.get("subtype") == "success"
    errors = r.get("errors")
    errors = "; ".join(map(_text, errors)) if isinstance(errors, list) else _text(errors)
    return {
        "ok": ok,
        "session_id": r.get("session_id"),
        "text": text,
        "error": None if ok else (errors or text or r.get("subtype")),
        "error_codes": []
        if ok
        else _codes(r.get("api_error"), r.get("api_error_type"), r.get("api_error_status")),
        # Out of turns or cut off by us: then the text is the reply so far, whatever it talks about.
        "terminal": r.get("subtype") in (None, "success") and r.get("terminal_reason") in (None, "", "api_error"),
        "usage": r.get("usage"),
        "denied": [_text(d.get("tool_name")) or "?" for d in _records(r.get("permission_denials"))],
    }


def _parse_codex(stdout: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for event in _json_objects(stdout):
        kind = event.get("type")
        if kind == "thread.started":
            out["session_id"] = event.get("thread_id")
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                out["text"] = item.get("text")  # the last message is the answer
        elif kind == "turn.completed":
            out.update(ok=True, error=None, error_codes=[], usage=event.get("usage"))
        elif kind == "turn.failed":
            error, codes, detail = _event_error(event)
            out.update(ok=False, error=error or "turn failed", error_codes=codes, error_detail=detail, terminal=True)
            continue
        elif kind == "error" and "ok" not in out:
            # It also reports each reconnect here, so the last one counts, and only as a remark.
            out["error"], out["error_codes"], _ = _event_error(event)
        out["terminal"] = False  # it went on, or never said that the turn failed
    return out


def _parse_agy(stdout: str) -> dict[str, Any]:
    objects = _json_objects(stdout)
    # The `result` event, or the one object of plain json. A tool's own result can have a status too.
    results = [o["result"] if o.get("event") == "result" else o for o in objects if o.get("event") in (None, "result")]
    results = [r for r in results if isinstance(r, dict) and "status" in r]
    if not results:
        # Stopped or hung: the first event already named the conversation, so it can be resumed.
        started = [o.get("conversation_id") for o in objects if o.get("event") == "init"]
        return {"session_id": started[-1]} if started else {}
    r = results[-1]
    ok = r["status"] == "SUCCESS"
    error, codes, detail = _event_error({**r, "message": None})
    ended = objects[-1] is r or objects[-1].get("result") is r
    return {
        "ok": ok,
        "session_id": r.get("conversation_id") or None,
        "text": r.get("response") or "",
        "error": None if ok else (error or f"ended as {r['status']}"),
        "error_codes": [] if ok else codes,
        "error_detail": detail,
        "terminal": ended and r["status"] == "ERROR" and r.get("finished_reason") in (None, "", "error"),
        "usage": r.get("usage"),
        "denied": [
            _text(d.get("display_name") or d.get("action") or "?")
            for d in _records(r.get("denied_actions"))
        ],
    }


def _omp_message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        str(part.get("text") or "")
        for part in content
        if isinstance(part, dict) and part.get("type") == "text"
    )


def _parse_omp(stdout: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    totals: dict[str, int] = {}
    seen_assistant = False
    last_stop_reason: str | None = None
    last_error: str | None = None
    error_codes: list[str] = []
    detail = ""
    terminal = False

    def absorb_assistant(msg: dict[str, Any], *, add_usage: bool) -> None:
        nonlocal seen_assistant, last_stop_reason, last_error, error_codes, detail, terminal
        seen_assistant, terminal = True, msg.get("stopReason") == "error"
        text = _omp_message_text(msg)
        if text:
            out["text"] = text
        stop = msg.get("stopReason")
        if isinstance(stop, str):
            last_stop_reason = stop
        if stop in ("error", "aborted"):
            err = msg.get("error")
            last_error = _text(msg.get("errorMessage") or err) or f"ended as {stop}"
            detail = _text(err)
            pass_code = _OMP_PASS_CODE_RE.fullmatch(last_error)
            err_codes = _codes(err.get("code"), err.get("type"), err.get("status")) if isinstance(err, dict) else []
            error_codes = _codes(msg.get("errorStatus"), pass_code and pass_code[1], *err_codes)
        elif msg.get("errorMessage"):
            last_error, error_codes, detail = _text(msg.get("errorMessage")), [], ""
        elif isinstance(stop, str):
            last_error, error_codes, detail = None, [], ""  # omp retried by itself and went on
        if add_usage and isinstance(usage := msg.get("usage"), dict):
            for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens"):
                val = usage.get(key)
                if isinstance(val, int) and not isinstance(val, bool):
                    totals[key] = totals.get(key, 0) + val

    for event in _json_objects(stdout):
        kind = event.get("type")
        if kind == "session" and isinstance(event.get("id"), str):
            out["session_id"] = event["id"]
        elif kind == "message_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                absorb_assistant(msg, add_usage=True)
        elif kind == "agent_end":
            messages = event.get("messages")
            if isinstance(messages, list):
                for msg in messages:
                    if isinstance(msg, dict) and msg.get("role") == "assistant":
                        absorb_assistant(msg, add_usage=not totals)
        elif kind == "error":
            message, error_codes, _ = _event_error(event)
            last_error, terminal = _text(message) or "omp error", False
        if kind not in _OMP_CLOSING and not (kind == "message_end" and terminal):
            terminal = False  # it went on, e.g. to retry

    if totals:
        out["usage"] = totals
    if last_error or last_stop_reason in ("error", "aborted"):
        out.update(ok=False, error=last_error or f"ended as {last_stop_reason}", error_codes=error_codes, error_detail=detail, terminal=terminal)
    elif seen_assistant:
        out.update(ok=True, error=None)
    return out


def _plain_command(command: str) -> str:
    """What was run, without the PowerShell wrapper and the Set-Location we asked for."""
    command = re.sub(
        r"^.*?(?:pwsh|powershell)\.exe\"? -Command ", "", command, flags=re.IGNORECASE | re.DOTALL
    )
    command = re.sub(r"Set-Location -LiteralPath '(?:[^']|'')*'\s*;\s*", "", command)
    return command.strip("\"' ")[:300]


# agy tool -> the tool, title, target kind and access that Tern's chat view knows.
_AGY_TOOLS = {
    "run_command": ("bash", "Run", "command", "execute"),
    "read_file": ("read", "Read", "path", "read"),
}

_OMP_TOOLS = {
    "bash": ("bash", "Run", "command", "execute"),
    "read": ("read", "Read", "path", "read"),
    "edit": ("edit", "Edit", "path", "write"),
    "write": ("edit", "Write", "path", "write"),
    "grep": ("grep", "Grep", "text", "read"),
    "glob": ("glob", "Glob", "path", "read"),
}


def _omp_stream_event(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind in ("tool_execution_start", "tool_execution_end"):
        name = _text(event.get("toolName")) or "tool"
        tool, title, target_kind, access = _OMP_TOOLS.get(name, ("tool", name, "text", None))
        args = event.get("args")
        target = ""
        if isinstance(args, dict):
            for key in ("command", "path", "pattern", "query"):
                if isinstance(args.get(key), str) and args[key].strip():
                    target = args[key].strip()[:300]
                    break
            if not target:
                target = next((v.strip()[:300] for v in args.values() if isinstance(v, str) and v.strip()), "")
        out: dict[str, Any] = {
            "id": _text(event.get("toolCallId")) or None,
            "tool": tool,
            "title": title,
            "target": target,
            "target_kind": target_kind,
        }
        if access:
            out["access"] = access
        if kind == "tool_execution_start":
            return {"kind": "tool_start", **out}
        return {"kind": "tool_end", **out, "exit_code": 1 if event.get("isError") else 0}
    if kind == "message_end":
        msg = event.get("message")
        if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("stopReason") != "toolUse":
            text = _omp_message_text(msg)
            if text:
                return {"kind": "message", "text": text}
    return None


def _agy_tool_event(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    step = event.get("step_update") if isinstance(event, dict) else None
    if not isinstance(step, dict) or step.get("step_type") != "tool":
        return None
    name = _text(step.get("tool_name")) or "tool"
    info = step.get("tool_info")
    params = info.get("parameters") if isinstance(info, dict) else None
    # The first parameter that is text: CommandLine, Path, Query, ...
    values = params.values() if isinstance(params, dict) else ()
    target = next((v for v in values if isinstance(v, str) and v.strip()), "")
    tool, title, target_kind, access = _AGY_TOOLS.get(name, ("tool", name, "text", None))
    out: dict[str, Any] = {
        # A rescue goes on in the same conversation, whose step numbers keep counting.
        "id": f"a{step.get('step_index')}",
        "tool": tool,
        "title": title,
        "target": target.strip()[:300],
        "target_kind": target_kind,
    }
    if access:
        out["access"] = access
    state = step.get("state")
    if state == "ACTIVE":
        return {"kind": "tool_start", **out}
    if state in ("DONE", "ERROR", "CANCELED", "CANCELLED"):
        return {"kind": "tool_end", **out, "exit_code": 0 if state == "DONE" else 1}
    return None  # a state we haven't seen: it doesn't say the tool is finished


def _stream_item(provider: str, line: str) -> tuple[str, dict[str, Any]] | None:
    if provider != "codex":
        return None
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or not isinstance(event.get("item"), dict):
        return None
    item = event["item"]
    if item.get("type") == "command_execution" and not isinstance(item.get("command", ""), str):
        return None
    if item.get("type") == "agent_message" and not isinstance(item.get("text"), str):
        return None
    if item.get("type") == "file_change":
        item["changes"] = [
            c for c in _records(item.get("changes")) if isinstance(c.get("path"), str)
        ]
    return event.get("type", ""), item


def parse_stream_event(provider: str, line: str) -> dict[str, Any] | None:
    """Structured event for Tern's native TSP chat surface; None when nothing to render."""
    if provider == "agy":
        return _agy_tool_event(line)
    if provider == "omp":
        return _omp_stream_event(line)
    if not (pair := _stream_item(provider, line)):
        return None
    kind, item = pair
    what = item.get("type")
    item_id = item.get("id") if isinstance(item.get("id"), str) else None
    if kind == "item.started" and what == "command_execution":
        return {
            "kind": "tool_start",
            "id": item_id,
            "tool": "bash",
            "title": "Run",
            "target": _plain_command(item.get("command") or ""),
            "target_kind": "command",
            "access": "execute",
        }
    if kind == "item.completed":
        if what == "command_execution":
            return {
                "kind": "tool_end",
                "id": item_id,
                "tool": "bash",
                "title": "Run",
                "target": _plain_command(item.get("command") or ""),
                "target_kind": "command",
                "access": "execute",
                "exit_code": item["exit_code"] if isinstance(item.get("exit_code"), int) else 0,
            }
        if what == "file_change":
            changes = item.get("changes") or []
            paths = ", ".join(c.get("path", "") for c in changes if c.get("path"))
            return {
                "kind": "tool_end",
                "id": item_id,
                "tool": "edit",
                "title": "Edit",
                "target": paths or f"{len(changes)} file(s)",
                "target_kind": "path",
                "access": "write",
            }
        if what == "agent_message":
            text = item.get("text") or ""
            return {"kind": "message", "text": text} if text else None
        if what == "mcp_tool_call":
            return {
                "kind": "tool_end",
                "id": item_id,
                "tool": "mcp",
                "title": str(item.get("tool") or "mcp"),
                "target": str(item.get("server") or ""),
                "target_kind": "text",
            }
        if what == "web_search":
            return {
                "kind": "tool_end",
                "id": item_id,
                "tool": "web",
                "title": "Search",
                "target": str(item.get("query") or ""),
                "target_kind": "query",
            }
    return None


def describe_event(provider: str, line: str) -> str | None:
    """A line for the tab, for CLIs that stream events; None when there is nothing to say."""
    if provider == "agy":
        tool = _agy_tool_event(line)
        if tool is None:
            return None
        if tool["kind"] == "tool_start":
            return f"$ {tool['target']}" if tool["tool"] == "bash" else f"· {tool['title']} {tool['target']}"
        return "  blocked or failed" if tool["exit_code"] else None
    if provider == "omp":
        ev = _omp_stream_event(line)
        if ev is None:
            return None
        if ev["kind"] == "tool_start":
            return f"$ {ev['target']}" if ev["tool"] == "bash" else f"· {ev['title']} {ev['target']}"
        if ev["kind"] == "tool_end":
            return "  failed" if ev.get("exit_code") else None
        if ev["kind"] == "message":
            return ev.get("text")
        return None
    if not (pair := _stream_item(provider, line)):
        return None
    kind, item = pair
    what = item.get("type")
    if kind == "item.started" and what == "command_execution":
        return f"$ {_plain_command(item.get('command') or '')}"
    if kind == "item.completed":
        if what == "command_execution" and item.get("exit_code"):
            return f"  exit {item['exit_code']}"
        if what == "file_change":
            changes = item.get("changes") or []
            return "\n".join(f"± {c.get('kind', 'change')} {c.get('path', '')}" for c in changes)
        if what == "agent_message":
            return item.get("text")
        if what in ("mcp_tool_call", "web_search"):
            return f"· {what} {item.get('tool') or item.get('query') or ''}"
    return None
