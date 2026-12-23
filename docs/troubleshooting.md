# Failure modes and troubleshooting

Plain list of what breaks, why, and what to do. If your problem is not
here, check the banner first: `climem start` prints the provider, model,
and base URL it loaded from `.env`. Half of all "cliMEM is broken"
reports are a wrong value in that banner.

## Quick checks

```bash
climem --version
curl http://127.0.0.1:8000/
climem history --limit 5
```

The health check should return `{"message":"server is alive"}`. If curl
cannot connect, cliMEM is not running, it crashed at startup, or port
8000 belongs to something else.

## Failure table

| Symptom | Likely cause | What to do |
|---|---|---|
| `climem: command not found` | `~/.local/bin` is not on your `PATH`. The installer warns about this. | Add it: bash/zsh `export PATH="$HOME/.local/bin:$PATH"`, fish `fish_add_path ~/.local/bin`. Open a new terminal. |
| Installer says Python is too old, or venv is missing | Python below 3.10, or no `ensurepip` / `python3-venv` package. | Install Python 3.10+ (CI uses 3.12). On Debian/Ubuntu: `sudo apt install python3-venv python3-pip`. Then run `./install.sh` again. |
| Address already in use on port 8000 | Another cliMEM, a Cognee server, or any local dev server holds 8000. Port is fixed. There is no `--port` flag. | Find and stop the other process, or stop the old cliMEM. Do not run two cliMEM copies for two projects. One global session means they would fight anyway. |
| Banner shows wrong provider or model | `.env` values, or you edited the wrong `.env`. Config loads from the cliMEM checkout, searching upward from the `app/` package. Shell exports do not beat `.env`. | Edit `.env` in the cliMEM checkout. Restart cliMEM. Confirm the banner changed. |
| OpenCode ignores cliMEM | Config precedence. A project `opencode.json`, an `opencode.jsonc`, or a managed config may override the global file cliMEM edited. Or OpenCode was already running when you configured it. | Restart OpenCode. Check which config files exist. Confirm the selected model is `climem/proxy`. |
| Claude Code fails after `climem configure claude` | Expected today. Claude Code speaks Anthropic Messages (`/v1/messages`). cliMEM serves only Chat Completions. | Run `climem restore claude`. Use OpenCode, or wait for a Messages endpoint in cliMEM. See [platforms.md](platforms.md). |
| Codex fails after `climem configure codex` | Expected today. Current Codex speaks the Responses API. cliMEM does not serve `/v1/responses`. | Run `climem restore codex`. Use OpenCode, or wait for a Responses endpoint in cliMEM. |
| `restore` says backup not found | The agent had no config file before configure, so no backup was made. Or the `.bak` file was deleted. | Remove or hand-edit the generated config. For OpenCode, delete the `climem` provider and reset `model`. For Claude Code, remove `ANTHROPIC_BASE_URL`. For Codex, remove the `openai_base_url` line. |
| Restore brings back a very old config | Backups are made once. If `<config>.bak` already exists, configure keeps it. | That backup is from your first configure. Edit the restored file by hand, or delete the stale `.bak` before the next configure so a fresh backup is taken. Check the `.bak` contents before you delete it. |
| Chat fails with 401 or 403 | Wrong `PROVIDER_API_KEY`, or the key is for a different provider than `PROVIDER_BASE_URL`. | Test the key and model against the provider directly, outside cliMEM. Fix `.env`. Restart cliMEM. |
| Chat fails with 404, or model not found | `MODEL_PROXY` is not a real, callable model ID on your provider. Some providers list models that fail when called. | Pick a model ID you have called successfully before. Consider a `MODEL_FALLBACK` chain with models you trust. |
| Replies start, then stop mid-stream | Provider dropped the stream, or hit the timeout. Fallback only works before streaming starts. | Retry the prompt. If it keeps happening, raise `CLIMEM_PROVIDER_TIMEOUT_SECONDS` (default 30) or change provider/model. Check whether the provider is rate-limiting you. |
| First request is very slow | Recall search runs before forwarding. First semantic extraction downloads the embedding model (about 90 MB per the code's own message). Cognee may also be building indexes. | Wait for the first run to finish. Later requests should be faster. If every request is slow, your Cognee LLM endpoint is probably slow. |
| Memory is empty next session | cliMEM was started from a different folder, so it used a different dataset. Or the session never saved: hard kill, crash, or power loss. Or extraction found no facts. | Start cliMEM from the project root. Stop it with Ctrl+C and let it save. Say decisions in plain sentences: "We decided to use X because Y." Short fragments under six words are dropped. |
| Memory from the wrong project appears | Same cause, reversed. Or parallel agents rotated one global session. | One cliMEM, one project, one agent at a time. Check terminal 1's folder before you start. |
| Junk facts get remembered | Extraction is heuristics. Rules plus embeddings keep some noise. | Use `climem forget` for that project and start clean, or accept the noise. Plain, specific sentences extract better than vague chat. |
| Good facts are missed | Sentence too short, buried in a code block, phrased as a question, or reverted later in the session. Code blocks are stripped before extraction. Tool-call text is not logged. | Restate the decision in one plain sentence outside code. Example: "Decision: the API uses cursor pagination, not offsets." |
| Session saves while you are still thinking | Idle watcher checks every 30 seconds. If the last message is at least 10 seconds old at check time, it saves. | Normal today. The next message starts a new session. Facts still land in the same project dataset. |
| `climem forget` deleted memory but history still shows sessions | By design. Forget deletes the Cognee dataset only. Session metadata stays in `~/.climem/sessions.db`. | If you want metadata gone too, delete rows or the database file yourself while cliMEM is stopped. Back it up first if you might want it. |
| `climem graph` fails or shows nothing | No memory stored for the current folder's dataset yet, Cognee LLM credentials broken, or you ran it from the wrong folder. | Run it from the project root, after at least one saved session. Check `LLM_*` values in `.env`. |
| Startup fails with `COGNEE_MODE=cloud but ... missing` | Cloud mode needs both `COGNEE_SERVICE_URL` and `COGNEE_API_KEY`. | Set both, or set `COGNEE_MODE=local`. Do not leave it half-configured. |
| Cognee schema errors with OpenRouter | Known case in `patches/`. Cognee 1.5.3 can hard-fail instead of demoting strict schemas for some OpenRouter models. | Run `./patches/apply-cognee-patches.sh`. Re-run it after reinstalling Cognee. Or use a different Cognee LLM provider. |
| Server restarts while you work | Only if you started with `--reload`. Editing Python files triggers a restart in that mode. | Start without `--reload` for real sessions. |
| Costs are higher than expected | Recall, file-tree injection, cognify, and improve all add tokens. Fallback retries can add more. | Use a cheaper model for `LLM_MODEL` (Cognee's memory LLM) than for chat. Keep `MODEL_FALLBACK` short. Watch your provider dashboard during the first week. |

## Honest limits, in one place

- One global session and chat log. No parallel projects or agents.
- Chat log is in memory only. Hard crashes lose unsaved facts.
- Extraction is heuristic. It will miss things and keep some junk.
- Recall is best-effort. Empty or wrong memory is possible.
- Extra LLM calls, tokens, and latency are part of the design.
- No auth on the proxy. Loopback only. Never expose port 8000.
- `GET /chat-log` exposes the current chat log to anything local.
- Fixed port 8000. No host or port flags.
- Claude Code and current Codex do not work through cliMEM today.
- No Windows installer. No licence file yet.

## Before you file an issue

Include these. They save a round of questions:

1. `climem --version` output and your Python version.
2. Your OS, and the agent name and version.
3. The banner lines from `climem start`, with keys removed.
4. The folder you started cliMEM from, and the folder the agent ran in.
5. The exact error, and whether it happens on the first request or later.
6. Whether `curl http://127.0.0.1:8000/` works while cliMEM runs.

Never paste `.env` contents or API keys into an issue.
