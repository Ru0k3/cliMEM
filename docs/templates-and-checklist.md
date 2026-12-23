# Templates and checklists

Copy, paste, fill in. These templates match what the code does today.
If a template and the code disagree, trust the code and fix the template.

## 1. Minimal `.env` template

For the full commented version, use [.env.example](../.env.example).
This is the smallest set worth checking by hand:

```env
# Chat provider (OpenAI-compatible Chat Completions endpoint)
PROVIDER_NAME=NVIDIA
PROVIDER_BASE_URL=https://integrate.api.nvidia.com/v1
PROVIDER_API_KEY=replace-with-your-key
MODEL_PROXY=replace-with-a-real-model-id
MODEL_FALLBACK=
CLI_TOOL=opencode

# Cognee memory engine, local mode
COGNEE_MODE=local
LLM_PROVIDER=custom
LLM_ENDPOINT=https://integrate.api.nvidia.com/v1
LLM_API_KEY=replace-with-your-key
LLM_MODEL=nvidia_nim/replace-with-a-real-model-id
VECTOR_DB_PROVIDER=lancedb
GRAPH_DATABASE_PROVIDER=kuzu
EMBEDDING_PROVIDER=fastembed
EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2
EMBEDDING_DIMENSIONS=384
EMBEDDING_MAX_TOKENS=256
```

Rules:

- Keep this file in the cliMEM checkout. Never commit it.
- `MODEL_PROXY` must be a model ID your provider will actually run.
- If `PROVIDER_API_KEY` and `LLM_API_KEY` point at the same provider,
  they are usually the same key. Change both together.

## 2. Hosted Cognee template

Add or change these lines in `.env` to use Cognee Cloud or a self-hosted
Cognee server instead of local storage:

```env
COGNEE_MODE=cloud
COGNEE_SERVICE_URL=https://replace-with-your-cognee-instance
COGNEE_API_KEY=replace-with-your-cognee-key
```

Both values are required. Startup fails if one is missing. Local
datasets are not copied to the remote instance for you.

## 3. OpenCode config that cliMEM writes

`climem configure opencode` merges this into
`~/.config/opencode/opencode.json` and sets the default model. Shown so
you can check or repair it by hand:

```json
{
  "provider": {
    "climem": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "CliMEM Local",
      "options": {
        "baseURL": "http://127.0.0.1:8000/v1"
      },
      "models": {
        "proxy": {
          "name": "Local Proxy"
        }
      }
    }
  },
  "model": "climem/proxy"
}
```

Your file may have other keys. cliMEM keeps them. It overwrites the
`climem` provider entry and the top-level `model` value.

## 4. What the other configure commands write

For repair and restore checks only. These agents do not work through
cliMEM today. See [platforms.md](platforms.md).

Claude Code, `~/.claude/settings.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8000/v1"
  }
}
```

Codex CLI, `~/.codex/config.toml`, one line added or replaced:

```toml
openai_base_url = "http://127.0.0.1:8000/v1"
```

Backups sit next to each config with `.bak` added, for example
`opencode.json.bak`. A backup is taken once, on first configure.

## 5. Sentences that extract well

Extraction is rules plus local embeddings. Plain, complete sentences
work best. Say the decision out loud in the chat:

```text
Decision: the API uses cursor pagination, not offset pagination.
We decided to store sessions in SQLite because the app is single-user.
Convention: all route handlers live in app/routes and stay thin.
Open thread: the retry limit for uploads is still not decided.
The project is called cliMEM and it proxies OpenCode traffic.
Goal: ship the OpenCode path first, then add protocol translation.
```

Weak input that usually gets dropped:

```text
ok
yes do that
fix it
[long code block with no explanation]
```

Sentences under six words are dropped. Code blocks are stripped.
Questions alone rarely become facts. State the answer, not only the
question.

## 6. First-run checklist

- [ ] Python 3.10 or newer. `python3 --version`
- [ ] `./install.sh` finished without errors.
- [ ] `climem --version` works in a new terminal.
- [ ] `.env` in the cliMEM checkout has real keys and a real
      `MODEL_PROXY`. No placeholder text left.
- [ ] `climem configure opencode` run once. Backup `.bak` file exists
      if you had a config before.
- [ ] Terminal 1: `cd` to the project root, then `climem start`.
- [ ] Banner shows the provider and model you expect.
- [ ] `curl http://127.0.0.1:8000/` returns the alive message.
- [ ] Terminal 2: OpenCode opened in the same project, model
      `climem/proxy`.
- [ ] One small prompt answered through cliMEM.
- [ ] One decision stated in a plain sentence.
- [ ] Session saved: idle gap, or Ctrl+C in terminal 1, and the save
      message seen.
- [ ] cliMEM restarted from the same folder. Decision recalled in a
      new OpenCode session.

If the last step fails, work through
[troubleshooting.md](troubleshooting.md) before changing code.

## 7. Daily-use checklist

- [ ] cliMEM started from the project root. Not from home. Not from the
      cliMEM checkout, unless that is the project.
- [ ] Only one agent and one project using cliMEM at a time.
- [ ] Decisions stated in plain sentences during the session.
- [ ] Clean stop at the end, or a short idle gap so the save runs.
- [ ] Port 8000 not exposed beyond this machine.

## 8. Issue report template

```markdown
## What happened


## What I expected


## Setup
- cliMEM version: (climem --version)
- Python version:
- OS:
- Agent and version: (for example OpenCode x.y.z)
- Provider and model: (no keys)
- Folder cliMEM was started from:
- Folder the agent ran in:

## Banner from climem start (keys removed)


## Error output


## Checks done
- [ ] curl http://127.0.0.1:8000/ works while cliMEM runs
- [ ] Banner provider/model match my .env
- [ ] Same prompt works against the provider without cliMEM
```

## 9. Release / docs checklist for maintainers

Use before tagging, posting, or updating share copy:

- [ ] README support table checked against `app/proxy.py` endpoints.
- [ ] Agent config writers checked against current agent docs.
      Date the check in [platforms.md](platforms.md).
- [ ] `.env.example` lists every variable the code reads.
- [ ] Commands and flags in README match `climem --help`.
- [ ] CI badge points at the real workflow. No other badges unless
      the claim behind them is true.
- [ ] CHANGELOG updated. No invented release dates or user numbers.
- [ ] Share copy in [share-kit.md](share-kit.md) still true.
- [ ] Licence file present before calling the project open source.
- [ ] No API keys, `.env` contents, or chat logs in the diff.
