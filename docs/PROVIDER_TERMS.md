# Provider terms and local CLI use

Reviewed 2026-12-29 for one person running Centaur locally with their own accounts. We designed this workflow around documented CLI features. Google explicitly permits calling its unmodified CLI as a subagent. For Anthropic and OpenAI, the scripting documentation and the general restrictions below both matter. We cannot guarantee that every plan or workload qualifies.

## What Centaur runs

The [delegate launcher](../tern-orchestrator/src/tern_orchestrator/providers.py) starts the installed `claude -p`, `codex exec` or `agy -p` command and collects its output. Optional OMP helpers run `omp -p`. For shared work, Centaur can configure hooks and an MCP server for the live board. Each CLI handles its own sign-in. Centaur does not offer a separate provider login or extract OAuth tokens from the CLI's credential store.

- **Environment.** Direct helpers strip the variables listed in `API_KEY_VARS`, including common vendor API keys and `ANTHROPIC_AUTH_TOKEN`. Other environment variables and CLI settings can still supply credentials. OMP can inherit `OPENCODE_API_KEY` when OpenCode is enabled.
- **Limits.** The [status checks](../tern-orchestrator/src/tern_orchestrator/server.py) use CLI commands and local records, including Codex session logs. The router can select another configured provider or block a dispatch. It does not rotate accounts or reset a provider's limits. Missing usage data and parallel work can make estimates inaccurate.
- **Permissions.** Claude and Antigravity write helpers use auto mode. Codex runs in a read-only or workspace-write sandbox with escalation disabled. OMP write helpers automatically approve their enabled tools, including shell commands. Review the repository, hooks and local settings before delegating.

## What the providers say

### Google Antigravity

[Section 6 of the Antigravity terms](https://antigravity.google/terms/) expressly allows calling the unmodified harness as a subagent, including headless CLI use. It prohibits using its tokens outside the runtime, turning it into a raw model proxy, or pooling or reselling individual access.

### Anthropic Claude Code

Anthropic [documents scripting with `claude -p`](https://code.claude.com/docs/en/headless) and [allows individuals to sign in to the unmodified CLI](https://code.claude.com/docs/en/legal-and-compliance). Its [consumer terms](https://www.anthropic.com/legal/consumer-terms) restrict automated access unless Anthropic expressly permits it or you use an API key. We read the CLI documentation as support for personal scripting. It gives no blanket permission for continuous unattended operation. Do not offer Claude.ai login in another product or serve other users through a subscription.

### OpenAI Codex

[Codex documents non-interactive jobs](https://learn.chatgpt.com/docs/non-interactive-mode) with saved authentication and structured output. The [consumer terms](https://openai.com/policies/row-terms-of-use/) restrict automated extraction and bypassing usage limits. We use the command output to coordinate coding tasks. The scripting guide does not authorize bulk collection of model output. OpenAI recommends API keys for automation and warns against using its account-based CI workflow for public repositories.

## Other deployments

Keep accounts individual. Check the agreement for your plan and region before using hosted services, shared runners or sustained automation. OMP and OpenCode have separate terms outside this review. No provider has endorsed this project. This page records the maintainers' interpretation and offers no legal advice.
