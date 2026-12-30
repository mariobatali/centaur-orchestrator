# Provider terms

How this project uses each provider's command-line app, checked against their published terms on **2026-12-29**. This is the maintainers' reading, not legal advice, and no provider has reviewed or endorsed it. Terms change: read the current ones before you rely on this.

**In short:** it starts the official, unmodified CLIs on your own computer, under your own login, through the scripting modes their makers document. We believe that is within the terms below.

## What it does and doesn't do
- **Runs the stock apps:** `claude -p`, `codex exec` and Antigravity's headless mode. It doesn't patch them or stand in for them.
- **Never handles your login:** you sign in through each provider's own app. The code doesn't read, copy, store or forward tokens, and API keys are removed from the helpers' environment.
- **Respects limits:** it reads usage from the CLIs' own commands and logs. When a subscription runs out, work waits or goes to a different provider you already pay for. It doesn't rotate accounts or reset limits.
- **Serves one person:** it isn't a hosted service, a shared account, a resale or a model proxy.
- **Keeps permission checks on:** Claude, Codex and Antigravity helpers run in each app's own sandbox or approval mode. OMP helpers are the exception: OMP approves their tools automatically.

## What each provider says
| Provider | Allows | Doesn't allow |
|---|---|---|
| **Anthropic** (Claude Code) | [Running `claude -p` from scripts](https://code.claude.com/docs/en/headless), and signing in to the unmodified app with your own subscription | [Offering Claude.ai login in another app, or routing requests through subscription logins for others](https://code.claude.com/docs/en/legal-and-compliance). Automated access [without an API key or explicit permission](https://www.anthropic.com/legal/consumer-terms) |
| **OpenAI** (Codex) | [Running `codex exec` from scripts](https://learn.chatgpt.com/docs/non-interactive-mode) with your saved login. It recommends API keys for automation such as CI, and advises against a ChatGPT login in public repositories' workflows | [Sharing accounts, getting around rate limits, or extracting output automatically](https://openai.com/policies/row-terms-of-use/) |
| **Google** (Antigravity) | [Headless use, and calling the unmodified app as a tool or subagent from another harness](https://antigravity.google/terms) (section 6) | Using its login tokens in other software, using it as a raw model proxy, or pooling or reselling accounts |

## What stays uncertain
- Anthropic and OpenAI restrict automated access in general and document these scripting modes separately. We read the documented modes as permitted. Google's terms name this use directly.
- Anthropic's advertised limits [assume ordinary, individual use](https://code.claude.com/docs/en/legal-and-compliance). Many helpers around the clock may not count as that, and a provider can act without notice.
- OMP and OpenCode are separate products with their own terms, which this page doesn't cover.

## Staying within the terms
- Use your own accounts, and don't share or pool them.
- Don't sign in to OMP or any other third-party app with a Claude or Antigravity subscription login. Use an API key there, or let it call the official CLI through `tern-orchestrator`.
- For CI, a team, a hosted service or a product, use API keys and the provider's commercial terms.
- Leave the limits and approval prompts on.

Claude, Codex, ChatGPT, Gemini and Antigravity are their owners' trademarks. This project is independent and not affiliated with them.
