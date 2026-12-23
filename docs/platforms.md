# Platform, agent, and provider matrix

Checked: **24 Dec 2026**. Sources are the projects' own docs, listed at
the end. No prices are listed here. Provider and hosted-service pricing
changes often, so check the provider's own page before you budget.

This page exists because the old README claimed more than the code does.
The code is the ground truth for cliMEM. The linked docs are the ground
truth for each agent and for Cognee.

## What cliMEM actually serves

From `app/proxy.py` and `app/main.py`:

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat/completions` | The only inference endpoint. OpenAI Chat Completions shape. |
| `GET /` | Health check. Returns `{"message": "server is alive"}`. |
| `GET /chat-log` | Current in-memory chat log. No auth. Loopback only. |

There is no `/v1/messages` (Anthropic Messages), no `/v1/responses`
(OpenAI Responses), and no `/v1/models`. The server binds to
`127.0.0.1:8000`. Host and port are fixed in `app/cli.py`. The base URL
written into agent configs is `http://127.0.0.1:8000/v1`
(`app/agents.py`).

Every agent verdict below follows from that one fact.

## Agent matrix

| Agent | What `climem configure` writes | What the agent speaks | Verdict on 24 Dec 2026 |
|---|---|---|---|
| OpenCode | `~/.config/opencode/opencode.json`: provider `climem` with `"npm": "@ai-sdk/openai-compatible"`, `baseURL` `http://127.0.0.1:8000/v1`, model `proxy`; sets `"model": "climem/proxy"` | OpenAI-compatible Chat Completions through that provider package | **Supported path.** Matches OpenCode's V1 provider docs. See the version note below. |
| Claude Code | `~/.claude/settings.json`: `env.ANTHROPIC_BASE_URL` set to `http://127.0.0.1:8000`. Nothing else. No auth token, no model change. | Anthropic Messages API. Claude Code's gateway guide says an `ANTHROPIC_BASE_URL` gateway must serve `/v1/messages` (and optionally `/v1/messages/count_tokens`). | **Supported via translation** (0.2.0): cliMEM serves `/v1/messages`, configure writes the root URL without `/v1`. Thinking/server tools dropped; not verified against a real binary yet. |
| Codex CLI | `~/.codex/config.toml`: one line, `openai_base_url = "http://127.0.0.1:8000/v1"`. No `model_provider`, no `wire_api`, no model change. | OpenAI Responses API. OpenAI's config reference says `model_providers.<id>.wire_api` accepts only `responses`, and that is the default. `openai_base_url` only overrides the base URL of the built-in `openai` provider. | **Supported via translation** (0.2.0): cliMEM serves `/v1/responses` incl. custom tools. `previous_response_id` rejected; not verified against a real binary yet. |
| Any other client | Nothing. You configure it yourself. | Must send Chat Completions to `http://127.0.0.1:8000/v1` | **May work, untested.** Use model `proxy` or an alias from `.env`. The client must handle streamed responses. Tool calls pass through in the stream, but cliMEM does not record tool-call text in its chat log. |

### OpenCode version note

cliMEM writes the provider shape from OpenCode's V1 docs: a `provider`
object, an `npm` package name (`@ai-sdk/openai-compatible`), and
`options.baseURL`. OpenCode's current docs (checked 24 Dec 2026) show a
changed shape for new setups: a `providers` object with a `package` field
such as `@opencode/ai/providers/openai-compatible`. The global config
path is still `~/.config/opencode/opencode.json` (or `.jsonc`).

So: the written config follows the V1 docs. Whether a given new OpenCode
release still accepts the V1 shape is an OpenCode question, not something
cliMEM controls. After a major OpenCode upgrade, run one small prompt and
confirm the request reaches cliMEM before you trust a long session to it.
If OpenCode stops accepting the shape, `climem configure opencode` needs
a code change. This page will not pretend otherwise.

Also note: cliMEM writes `opencode.json` as plain JSON. If your existing
config is `opencode.jsonc` with comments, cliMEM will not edit that file.
It will create or edit `opencode.json` next to it. Which file wins is
OpenCode's config precedence, so check before you debug the wrong file.

### What would make Claude Code and Codex work

Not a config tweak. cliMEM would need new endpoints that translate
between protocols, in both directions, including streaming and tool
calls:

- Claude Code: serve Anthropic Messages (`POST /v1/messages`), translate
  to and from Chat Completions, and write `ANTHROPIC_BASE_URL` without
  the `/v1` suffix.
- Codex: serve OpenAI Responses (`POST /v1/responses`) with its event
  stream, or translate Responses requests to Chat Completions and back.

Until that code exists and is tested against the real agents, this repo
should not claim either agent works. The configure commands stay in the
CLI because they exist in code today. Treat them as scaffolding, not
support.

## Operating system matrix

| Platform | Status |
|---|---|
| Linux | Primary path. `install.sh` uses Bash, a venv, and `~/.local/bin/climem`. CI runs Ubuntu, Python 3.12. |
| macOS | Same installer shape (`~/.local/bin`, `~/.config/opencode/...`). Not covered by CI. Treat as expected to work, not proven here. |
| Windows | No installer, no CI. The agent config paths in code use `Path.home()`, so paths resolve, but `install.sh` and the `~/.local/bin` symlink step are Unix shell steps. Use WSL for the documented path, or set up a venv by hand and treat it as untested. |
| Python | `>=3.10` per `pyproject.toml`. Cognee's current docs require Python 3.10 to 3.14 for Cognee itself, and cliMEM pins `cognee==1.5.3`. A very new Python may fail to install the pinned Cognee. CI uses 3.12. |

## Provider matrix (the chat hop)

cliMEM forwards to `{PROVIDER_BASE_URL}/chat/completions` with a Bearer
key. So a provider works for the chat hop only if it offers an
OpenAI-compatible Chat Completions endpoint and accepts the model ID you
put in `MODEL_PROXY` or `MODEL_FALLBACK`.

| Provider kind | Works? | Notes |
|---|---|---|
| NVIDIA NIM (`https://integrate.api.nvidia.com/v1`) | Sample config | This is the default in `.env.example`, with `moonshotai/kimi-k2-instruct` as the sample model. Sample does not mean free, fast, or still available. Check the model ID on your account. |
| Any OpenAI-compatible gateway or aggregator | If it serves Chat Completions | Set `PROVIDER_BASE_URL`, `PROVIDER_API_KEY`, and real model IDs. Streaming and tool-call behaviour vary by gateway. Test with one small prompt first. |
| OpenAI's own API | Chat Completions endpoint exists, but untested here | Model aliases named `claude` or `codex` do not make cliMEM speak Anthropic or Responses formats. They are just names that map to model IDs. |
| Anthropic API directly | No | Anthropic's native format is Messages, not Chat Completions. You would need a gateway that translates, in front of cliMEM's provider hop. |
| Local model servers with a Chat Completions endpoint | If the endpoint matches | Point `PROVIDER_BASE_URL` at the local server. Watch context size: cliMEM adds memory plus a file tree to every request. Small local context windows fill fast. |
| Providers that only offer Responses or Messages | No | Same protocol problem as Codex and Claude Code, on the other side of the proxy. |

Model aliases in code (`app/config.py`): `proxy`, `kimi`, `claude`,
`codex`, `gemini`, `deepseek`, `qwen`, `nemotron`. Each maps to the
matching `MODEL_*` value in `.env`. A model name that is not an alias is
sent to the provider unchanged. An alias with an empty value sends an
empty model name, which the provider will reject. Only set aliases you
actually use.

## Cognee matrix (the memory engine)

cliMEM pins `cognee==1.5.3` (`requirements.txt`). Cognee's public docs
now describe a newer release line, so read them for concepts and this
repo's code for exact behaviour.

| Mode | How to turn it on | Where memory lives | What still leaves your machine |
|---|---|---|---|
| Local (default) | `COGNEE_MODE=local` | On disk, in the stores named in `.env`. Sample: `GRAPH_DATABASE_PROVIDER=kuzu`, `VECTOR_DB_PROVIDER=lancedb`. Embeddings run locally with `fastembed` in the sample config. | The LLM Cognee is configured with (`LLM_ENDPOINT`) receives fact text during cognify, improve, and recall synthesis. Your chat provider receives prompts, injected memory, and file-tree names. First embedding use downloads the model. |
| Hosted / remote | `COGNEE_MODE=cloud` plus `COGNEE_SERVICE_URL` and `COGNEE_API_KEY` | On the remote Cognee instance: Cognee Cloud, or a Cognee server you host. cliMEM calls `cognee.serve(url=..., api_key=...)` once at startup. | Fact text and recall queries go to that instance. Chat traffic still goes to your chat provider. Local datasets are not migrated for you. |
| Fully local / offline | Not a cliMEM switch. You must configure both Cognee's LLM and embeddings to local services. | On disk | Nothing, if every endpoint is truly local and models are already downloaded. Cognee's local-setup guide covers the pairing rule: configure LLM and embeddings together, or the other side falls back to a hosted default. |

Other Cognee facts that affect cliMEM users:

- `COGNEE_MODE=cloud` with a missing URL or key fails at startup with a
  clear error. That is deliberate. A silent fall back to local would
  split your memory across two places.
- Cognee's docs say `serve()` connects the SDK to a remote instance and
  later SDK calls run there instead of in local storage. It does not copy
  existing local datasets across.
- Cognee's local-setup guide notes anonymous usage telemetry is on by
  default in current Cognee, with `TELEMETRY_DISABLED=true` to turn it
  off. cliMEM's pinned version may differ. The variable is listed in
  `.env.example` as a commented option. Check your installed version if
  this matters to you.
- The sample graph store name is `kuzu`. Current Cognee docs describe
  Ladybug as the embedded graph engine, with `kuzu` kept as a legacy
  alias. With the pinned version, keep the sample value unless you know
  your install accepts another.

## Sources

Checked 24 Dec 2026. Primary sources only for platform claims.

- Cognee, serve operation: https://docs.cognee.ai/core-concepts/main-operations/serve
- Cognee, `serve()` API: https://docs.cognee.ai/python-api/serve
- Cognee, local setup: https://docs.cognee.ai/guides/local-setup
- Cognee, installation: https://docs.cognee.ai/getting-started/installation
- Claude Code, gateway compatibility guide: https://code.claude.com/docs/en/llm-gateway-protocol
- OpenCode, providers (current): https://opencode.ai/docs/providers
- OpenCode, providers (V1): https://opencode.ai/v1/docs/providers/
- OpenCode, config (current): https://opencode.ai/docs/config
- OpenCode, config (V1): https://dev.opencode.ai/v1/docs/config
- Codex, configuration reference: https://developers.openai.com/codex/config-file/config-reference.md

cliMEM claims on this page come from reading `app/` in this repo on the
same date: `app/proxy.py`, `app/main.py`, `app/cli.py`, `app/agents.py`,
`app/agent_handlers/`, `app/config.py`, `app/memory.py`,
`requirements.txt`, and `pyproject.toml`.
