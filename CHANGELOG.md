# Changelog

All notable changes to cliMEM are recorded here.

Version numbers come from `pyproject.toml`. Dates are only written when
they are known. This file was started on 24 Dec 2026, so older work is
summarised under 0.1.0 without invented dates.

## 0.2.0 — 24 Dec 2026

### Added
- Anthropic Messages (`/v1/messages`) and OpenAI Responses (`/v1/responses`)
  translation, so Claude Code and Codex CLI work through cliMEM, not only
  OpenCode. Limits are labelled in README/docs.
- Interactive `climem setup`: one decision at a time, options with
  trade-offs, recommended default, confirm-back before writing.
- MIT `LICENSE`.

### Security / reliability
- Cognee is optional and lazy: proxy starts and chats fail-open without it.
- Secret/PII redaction and prompt-injection screening before facts are stored;
  recalled memory is framed as untrusted data.
- Trusted-host + JSON content-type guards against drive-by websites and DNS
  rebinding; docs endpoints off; request/stream caps; SSE chunks no longer
  buffered by httpx chunk size.
- Exact atomic config backup/restore for agent configs; URL validation;
  `.env`/`~/.climem` permissions; corrupt-DB quarantine.
- Dead duplicate modules (`cues.py`, `parsers.py`, `chat_log.py`) deleted.
- CI: matrix 3.11–3.13, ruff, gitleaks, pip-audit, coverage floor 80%
  (measured 83% branch, 372 tests).


### Docs

- Rewrote the README against the code. Corrected claims that were wrong
  or stale:
  - Claude Code / Codex protocol gap was documented, then closed in this
    release with translation endpoints (see Added).
  - Memory building and recall do call the configured LLM through
    Cognee. The old "no extra LLM calls, no added cost or latency" line
    was removed.
  - Memory scope follows the folder cliMEM is started from, not the
    agent's folder. The quickstart now says to start cliMEM from the
    project root.
  - Fallback order corrected: the model chain is walked first, and only
    the last model gets a same-model retry.
  - Cognee local vs hosted behaviour spelled out, including what still
    leaves the machine in local mode.
- Added [docs/platforms.md](docs/platforms.md): platform, agent, and
  provider matrix, checked 24 Dec 2026 against Cognee, Claude Code,
  OpenCode, and Codex primary docs.
- Added [docs/troubleshooting.md](docs/troubleshooting.md): failure
  modes, fixes, and honest limits in one place.
- Added [docs/share-kit.md](docs/share-kit.md): draft posts, reel
  script, carousel, and suggested repo description and topics.
  Drafts only. Nothing posted.
- Added [docs/templates-and-checklist.md](docs/templates-and-checklist.md):
  `.env` templates, written-config templates, first-run and daily
  checklists, issue template.
- Expanded `.env.example` to cover every variable the code reads,
  including hosted Cognee settings and model aliases.

## 0.1.0

Current version in `pyproject.toml`. First recorded state in this
changelog. No release date is recorded here.

### Added

- Local FastAPI proxy on `127.0.0.1:8000` serving
  `POST /v1/chat/completions`, with streamed responses passed through.
- Recall injection: Cognee search results and a file-tree snapshot are
  added to the system message before forwarding.
- Session memory: rule-based fact extraction with a local embedding
  fallback, stored through Cognee `add`, `cognify`, and `improve` on
  idle timeout, session rotation, or clean shutdown.
- Per-project datasets keyed to the folder cliMEM is started from.
- Model aliases (`proxy`, `kimi`, `claude`, `codex`, `gemini`,
  `deepseek`, `qwen`, `nemotron`) and a `MODEL_FALLBACK` chain for
  provider errors before streaming starts.
- CLI commands: `start`, `configure`, `restore`, `history`, `forget`,
  `graph`, `--version`.
- Agent config writers for OpenCode, Claude Code, and Codex CLI, with
  one-time config backups. Only the OpenCode path matches a protocol
  cliMEM serves. See [docs/platforms.md](docs/platforms.md).
- Cognee local mode by default, hosted mode through
  `COGNEE_MODE=cloud` with `COGNEE_SERVICE_URL` and `COGNEE_API_KEY`.
  Cognee pinned to 1.5.3.
- SQLite session metadata at `~/.climem/sessions.db`.
- Knowledge-graph HTML export through `climem graph`.
- Installer (`install.sh`): venv, `~/.local/bin/climem`, `.env`
  bootstrap from `.env.example`.
- Tests and CI: mock-provider schema and concurrency tests, streaming
  chaos tests, fallback integration test, and an end-to-end
  remember/recall test. GitHub Actions on Ubuntu, Python 3.12.
- Optional Cognee patch for an OpenRouter schema case, under
  `patches/`. Not applied by the installer.

### Known limits at 0.1.0

- Claude Code and current Codex CLI do not work through cliMEM.
  Protocol translation endpoints do not exist yet.
- One global session and chat log. No parallel projects or agents.
- Chat log is in memory only. Hard crashes lose unsaved facts.
- No auth on the proxy. Loopback only.
- Fixed host and port: `127.0.0.1:8000`.
- No Windows installer. No licence file yet.
