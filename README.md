# cliMEM

**Your coding agent forgets your project every time you close it. cliMEM remembers, and puts the memory back next session.**

cliMEM is a small local proxy. It sits between a CLI coding agent and an
OpenAI-compatible provider. Before each request, it adds remembered project
facts and a file-tree snapshot. After a session goes idle or shuts down
cleanly, it pulls facts out of the chat and stores them in
[Cognee](https://docs.cognee.ai/), a graph + vector memory engine.

[![CI](https://github.com/Ru0k3/cliMEM/actions/workflows/ci.yml/badge.svg)](https://github.com/Ru0k3/cliMEM/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![Cognee 1.5.3](https://img.shields.io/badge/cognee-1.5.3%20pinned-informational)

> **Read this first (checked 24 Dec 2026).** The OpenCode path matches the
> OpenAI Chat Completions format cliMEM actually serves. The `claude` and
> `codex` configure commands exist, but they do **not** make those agents
> work today: Claude Code speaks the Anthropic Messages API and current
> Codex speaks the OpenAI Responses API, while cliMEM only serves
> `POST /v1/chat/completions`. Details and sources:
> [docs/platforms.md](docs/platforms.md).

## Who this is for

- You use OpenCode (or another client that can call an OpenAI-compatible
  Chat Completions endpoint) on one project at a time.
- You keep re-explaining the same decisions, names, and open threads.
- You are fine running a local Python service and editing a `.env` file.

## Who this is not for

- You need Claude Code or current Codex CLI to work through it today.
  They do not. See the note above.
- You run many agents or many projects against one cliMEM at the same time.
  cliMEM keeps one global session and one chat log. Parallel use will mix
  or rotate sessions.
- You need a hosted, multi-user, or production service. There is no auth on
  the proxy. It binds to `127.0.0.1` only, and it should stay that way.
- You cannot send project context to an LLM provider. Recall and memory
  building call the LLM you configure. "Local mode" does not change that
  unless you point every model at local services yourself.

## How it works

```text
OpenCode (or other Chat Completions client)
        |
        |  POST http://127.0.0.1:8000/v1/chat/completions
        v
     cliMEM  ---- recall: search Cognee, add facts + file tree
        |
        |  POST {PROVIDER_BASE_URL}/chat/completions
        v
  your provider (any OpenAI-compatible Chat Completions endpoint)

  session idle / clean shutdown
        |
        v
  rule-based fact extraction (+ local embedding fallback)
        |
        v
  Cognee add + cognify + improve  (this step calls your configured LLM)
```

Three parts do the work:

- **Recall.** On every real chat request, cliMEM searches memory for the
  project and appends what it finds to the system message. Your agent's own
  system text is kept, not replaced. A file tree (names only, depth 4, at
  most 250 entries) is added every time, even when no memory matches.
- **Remember.** When the session ends, the chat log is scanned for plain
  sentences that look like facts. Categories: `decision`, `state`,
  `convention`, `open_thread`, `architecture`, `api`, `implementation`,
  `database`, `identity`, `goal`. Extraction itself makes no LLM call: it
  is rules first, then a local embedding model for sentences the rules
  miss. Storing the facts in Cognee **does** call your configured LLM
  (`cognify` and `improve`), and recall can call it too. That costs tokens
  and adds latency. An older version of this README said otherwise. That
  was wrong.
- **Scope.** Memory is keyed to the folder **cliMEM was started from**, not
  the folder your agent is in. Start cliMEM from your project root. If you
  start it somewhere else, you get that folder's memory and file tree.

## 2-minute quickstart

Install download time is not counted. Cognee and its dependencies are
large, so the first install can take a few minutes.

Requirements: Python 3.10 or newer, Bash, and an API key for an
OpenAI-compatible provider. The installer targets Linux and macOS style
shells (`~/.local/bin`). There is no Windows installer; use WSL or set up
the venv by hand, and treat that path as untested.

```bash
# 1. Install
git clone https://github.com/Ru0k3/cliMEM.git
cd cliMEM
./install.sh

# 2. Put your keys in .env (the installer created it from .env.example)
#    Set at least: PROVIDER_API_KEY, LLM_API_KEY, MODEL_PROXY
$EDITOR .env
```

Then run it from the project you want remembered:

```bash
# 3. Terminal 1: start cliMEM from the project root
cd ~/Projects/my-app
climem start

# 4. Terminal 2: point OpenCode at cliMEM (backs up its config first)
climem configure opencode
cd ~/Projects/my-app
opencode
```

Use OpenCode as normal. When you stop, leave cliMEM running for a short
idle gap or stop it cleanly with Ctrl+C, so the session can save. Next
time you start cliMEM from the same folder, the facts come back.

To undo the OpenCode change:

```bash
climem restore opencode
```

### Two different folders. Do not mix them up.

- **Config** comes from the `.env` in your cliMEM checkout. The code loads
  it by searching upward from the installed `app/` package, so it is found
  even when you start cliMEM from another folder. Keep your keys there,
  and never commit that file.
- **Memory scope** comes from the folder you start `climem start` in.
  That folder decides the dataset name and the file tree. Start cliMEM
  from your project root, not from the cliMEM checkout, unless the cliMEM
  checkout is the project you want remembered.

This split is easy to get wrong. If memory looks empty or the file tree
looks like the wrong project, check where terminal 1 is sitting.

## What setup actually looks like

There is no setup wizard. Setup is: run the installer, edit `.env`, start
the proxy, configure the agent. Example session, with paths shortened:

```text
$ ./install.sh
==> Installing cliMEM from /home/you/cliMEM
==> Creating virtual environment at /home/you/cliMEM/.venv
==> Installing dependencies (this can take a few minutes)
==> Linked climem -> /home/you/.local/bin/climem
==> Created .env from .env.example

NEXT STEP (required): edit /home/you/cliMEM/.env and set PROVIDER_API_KEY
(and optionally LLM_API_KEY — cognee's memory engine uses it).

cliMEM installed. Quick start:
    climem start                 # terminal 1 — the memory proxy
    climem configure opencode    # terminal 2 — route your agent (or: claude / codex)
    <use your agent normally>    # memory just works
```

Ignore the `claude / codex` part of that last line for now. See
[docs/platforms.md](docs/platforms.md).

```text
$ cd ~/Projects/my-app
$ climem start
  cliMEM v0.2.0 — persistent memory for CLI coding agents
  proxy      http://127.0.0.1:8000/v1   (point your agent here)
  agent      opencode
  provider   NVIDIA  https://integrate.api.nvidia.com/v1
  model      moonshotai/kimi-k2-instruct
  stop: Ctrl+C | sessions flush to memory automatically on idle/shutdown
```

The banner shows the values from your `.env`. If the provider or model
looks wrong there, fix `.env` before you blame the agent.

The one interactive prompt in the CLI is `forget`:

```text
$ climem forget
This will permanently delete all remembered context for /home/you/Projects/my-app
(climem_my-app_1a2b3c4d5e6f). Continue? [y/N] y
✓ Memory forgotten for /home/you/Projects/my-app
```

## Commands

| Command | What it does |
|---|---|
| `climem start` | Run the proxy on `127.0.0.1:8000`. Fixed host and port. |
| `climem start --banner-only` | Print the startup banner and exit. Debug aid. |
| `climem configure <agent>` | Rewrite an agent config to point at cliMEM. Agent is `opencode`, `claude`, or `codex`. Only `opencode` is expected to work today. |
| `climem restore <agent>` | Copy the saved backup config back. Fails if no backup exists. |
| `climem history [--limit N]` | Show recent sessions from SQLite. Default limit is 5. Metadata only, no chat text. |
| `climem forget [--yes]` | Delete Cognee memory for the current folder's dataset. Asks first unless `--yes`. |
| `climem graph [--open] [--dataset NAME] [-o PATH]` | Write the project knowledge graph to HTML. Default file: `./graph_after_recall.html`. |
| `climem --version` | Print `CliMEM 0.2.0`. |
| `climem --help` | Show all commands and flags. |

Notes that matter:

- `configure` backs up the old config once, as `<config>.bak` next to it.
  If a backup already exists, it is kept, not overwritten. So the backup
  is your config from the **first** time you ran configure.
- `restore` copies the backup back and leaves the backup file in place.
  If the agent had no config file before configure, there is no backup,
  and restore will fail. Delete the generated config by hand in that case.
- `forget` deletes the Cognee dataset for the current folder. It does not
  delete session rows in `~/.climem/sessions.db`, graph HTML files, or
  config backups.
- `graph` is the only graphical surface. Everything else is terminal text.

## Configuration

Full list with comments: [.env.example](.env.example). The short version:

| Variable | Meaning |
|---|---|
| `PROVIDER_BASE_URL` | OpenAI-compatible base URL, for example `https://integrate.api.nvidia.com/v1`. cliMEM posts to `{PROVIDER_BASE_URL}/chat/completions`. |
| `PROVIDER_API_KEY` | Key sent to that provider as a Bearer token. |
| `PROVIDER_NAME` | Label shown in the banner and saved with sessions. |
| `MODEL_PROXY` | Real model ID used when the agent asks for model `proxy`. This is the one OpenCode uses. |
| `MODEL_FALLBACK` | Optional comma-separated backup model IDs, tried in order. |
| `MODEL_KIMI`, `MODEL_CLAUDE`, `MODEL_CODEX`, `MODEL_GEMINI`, `MODEL_DEEPSEEK`, `MODEL_QWEN`, `MODEL_NEMOTRON` | Optional aliases. If a client asks for one of these names, cliMEM swaps in the model ID you set. Any other model name is passed through unchanged. |
| `CLI_TOOL` | Label saved with sessions: `opencode`, `claude`, or `codex`. It does not change proxy behaviour. |
| `COGNEE_MODE` | `local` (default) or `cloud`. See below. |
| `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_ENDPOINT` | The LLM Cognee uses to build and search memory. In the sample config this is the same provider and key as the proxy hop. |
| `EMBEDDING_*` | Embedding settings. Sample uses local `fastembed` with `sentence-transformers/all-MiniLM-L6-v2`. First use downloads the model (the code prints about 90 MB). |
| `VECTOR_DB_PROVIDER`, `GRAPH_DATABASE_PROVIDER` | Sample local stores: `lancedb` and `kuzu`. |

Two warnings:

- **`.env` wins.** cliMEM and Cognee load `.env` with override. Exported
  shell variables will not beat values in `.env`. Edit the file.
- **Model IDs must be real for your provider.** Some providers list models
  that fail when called. If chat fails but the banner looks right, test
  `MODEL_PROXY` against the provider directly.

### Provider failures and fallback

If the provider returns an error before streaming starts, cliMEM walks the
chain `[MODEL_PROXY, ...MODEL_FALLBACK]` in order. Transient errors
(402, 404, 408, 425, 429, and common 5xx codes) and transport failures
move to the next model. Other errors, like 400 or 401, also try the next
model if one is set, because a different model may accept the request.
Only the last model in the chain gets one extra same-model retry, and only
for transient errors. Each hop is logged as
`model X unavailable — falling back to Y`.

Once streaming has started, there is no fallback. A mid-stream failure
ends the response. The provider timeout defaults to 30 seconds and can be
set with `CLIMEM_PROVIDER_TIMEOUT_SECONDS`.

### Cognee: local vs hosted, honestly

- **Local mode is the default.** `COGNEE_MODE=local`. Cognee stores graph
  and vector data on your disk with the stores named in `.env`
  (`kuzu` + `lancedb` in the sample). No Cognee account is needed.
- **Local does not mean offline.** With the sample config, Cognee still
  calls the LLM at `LLM_ENDPOINT` to build and search memory, and your
  chat provider sees the full request, including injected memory and the
  file tree. Embeddings run locally with fastembed. For a fully local
  setup you must point both the LLM and embeddings at local services
  yourself; Cognee's own local-setup guide explains that pairing.
- **Hosted mode exists in code.** Set `COGNEE_MODE=cloud` plus
  `COGNEE_SERVICE_URL` and `COGNEE_API_KEY`. At startup cliMEM calls
  `cognee.serve(url=..., api_key=...)`, and Cognee operations then run
  against that remote instance (Cognee Cloud or a self-hosted Cognee
  server) instead of local storage. If either value is missing, startup
  fails with a clear error. Local datasets are not copied to the remote
  instance for you.
- Cognee is pinned to `1.5.3` in `requirements.txt`. Current Cognee docs
  describe a newer line. Behaviour here follows the pinned version.
- If you use OpenRouter for Cognee's LLM and hit schema errors, see
  `patches/`. The installer does not apply that patch. Run
  `./patches/apply-cognee-patches.sh` after reinstalling Cognee, if you
  need it.

## Where your data goes

| Data | Where it goes |
|---|---|
| Your prompt, agent system text, injected memory, file-tree names | Your configured chat provider, on every request. |
| Extracted fact sentences | Cognee storage (local disk, or your remote Cognee instance in cloud mode), and the LLM Cognee is configured with, during cognify / improve / recall. |
| Session metadata (folder, agent label, provider, model, times) | SQLite at `~/.climem/sessions.db`. No chat text. |
| Current chat log | Memory only, while cliMEM runs. Also readable at `GET http://127.0.0.1:8000/chat-log` with no auth. Anyone or anything that can reach your loopback interface can read it. |
| File contents | cliMEM does not read them for the file tree. Names only. Your agent may still send file contents to the provider as part of its own requests. |

Do not expose port 8000 beyond your own machine. There is no login, no
token check, and no rate limit on the proxy.

## Failure modes and honest limits

Short list. Full table: [docs/troubleshooting.md](docs/troubleshooting.md).

- **Wrong folder, wrong memory.** Memory follows cliMEM's start folder.
  Start it from the project root, every time.
- **Crash loses the session.** The chat log lives in memory. Kill -9,
  power loss, or a hard crash before idle/shutdown save means those facts
  are gone.
- **Idle save is quick.** The watcher checks every 30 seconds. If the
  last message is at least 10 seconds old at check time, the session
  saves. So a short pause can split one sitting into more than one saved
  session. That is normal today.
- **Extraction is heuristics.** Rules plus embeddings will miss facts and
  will sometimes keep junk. Sentences under six words are dropped. Code
  blocks are stripped before extraction. Tool-call text is not captured
  into the chat log; only user text and streamed assistant text are.
- **Recall can be wrong or empty.** A light relevance check can return no
  memory even when some exists. Wrong memory can also be injected. The
  system prompt tells the model to prefer the current conversation, but
  that is a request, not a guarantee.
- **Extra cost and latency are real.** Recall search, file-tree injection,
  and Cognee LLM calls add tokens and time to requests and session saves.
- **One session at a time.** One global chat log, one current session.
  Changing folder, agent label, provider, model, or API key rotates the
  session and saves the old one first.
- **Port 8000 is fixed.** If something else uses it, cliMEM will not
  start. There is no `--port` flag.
- **Reload mode is off by default.** Opt in with `climem start --reload` for development.
- **MIT licensed.** See `LICENSE`.

## Platform and agent support

Summary. Full matrix with sources and dates:
[docs/platforms.md](docs/platforms.md).

| Agent | Status on 24 Dec 2026 |
|---|---|
| OpenCode | Supported path. `climem configure opencode` writes a provider using `@ai-sdk/openai-compatible`, model `climem/proxy`, base URL `http://127.0.0.1:8000/v1`. That matches OpenCode's V1 provider docs. Newer OpenCode docs show a changed provider format, so re-check after major OpenCode upgrades. |
| Claude Code | Supported via translation. Configure sets `ANTHROPIC_BASE_URL` to `http://127.0.0.1:8000`; cliMEM serves Anthropic Messages `/v1/messages` and translates to/from your provider. Thinking blocks and server tools are dropped. Not yet verified against a real Claude Code binary. |
| Codex CLI | Supported via translation. Configure sets `openai_base_url` in `~/.codex/config.toml`; cliMEM serves OpenAI Responses `/v1/responses` (incl. custom tools like apply_patch) and translates. `previous_response_id` is rejected. Not yet verified against a real Codex binary. |
| Any other client | Works only if it can send OpenAI Chat Completions requests to `http://127.0.0.1:8000/v1` with model `proxy` (or an alias you set), and can handle streamed responses. Untested clients are untested. |

## Tests

CI (`.github/workflows/ci.yml`) runs on Ubuntu with Python 3.12: compile
check, mock-provider schema and concurrency tests, streaming chaos tests,
a fallback integration test, and the end-to-end test.

```bash
.venv/bin/python test/e2e.py
```

The e2e test uses a mock provider for the chat hop, so that part spends
no provider credits. Cognee still runs for real in local mode and calls
the LLM configured in `.env` during cognify. That part can cost money
and needs working Cognee LLM credentials.

## Project structure

```text
app/
  cli.py               climem commands
  main.py              FastAPI app, startup/shutdown, / and /chat-log
  proxy.py             POST /v1/chat/completions, fallback chain, streaming
  memory.py            Cognee store/search/forget, recall injection
  filter.py            rule-based fact extraction from the chat log
  semantic.py          local embedding fallback for extraction
  session.py           session state, idle watcher, save on end
  storage.py           SQLite session metadata (~/.climem/sessions.db)
  filetree.py          file-tree snapshot (names only)
  agents.py            agent names, config paths, base URL
  agent_handlers/      per-agent config writers (opencode, claude, codex)
  config.py            .env loading, model aliases, Cognee mode
  display.py           banner and history table
docs/                  platform matrix, troubleshooting, share kit, templates
patches/               optional local Cognee patch (OpenRouter schema case)
test/                  mock provider, e2e, fallback, chaos and schema tests
install.sh             venv + ~/.local/bin/climem + .env bootstrap
```

## Demo and team

Built by **Team AIALCHEMISTS** for the
[WeMakeDevs](https://www.wemakedevs.org/) hackathon,
*The Hangover Part AI: Where's My Context?*

- Demo video: https://youtu.be/uCybQO2Kptk
- Instagram: https://www.instagram.com/alchemists.ai/

The demo shows the idea. It is not proof that every agent named in older
docs works today. The support table above is the current truth.
