"""climem command-line interface.

Heavy imports (uvicorn, storage, memory, config) are deferred into the
commands that need them, so `climem --help` / configure / restore / setup
work even when the proxy stack or `.env` is broken. User-facing failures
are reported as one clean `error: ...` line with a non-zero exit code,
never a traceback.
"""

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from app.agent_handlers import HANDLERS
from app.agent_handlers._utils import (
    ConfigError,
    atomic_write_bytes,
    atomic_write_text,
)
from app.agents import AGENTS, CLIMEM_BASE_URL, resolve_agent_config
from app.agents import validate_base_url

VERSION = "0.2.0"
_REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------
# start / configure / restore / forget / history / graph
# --------------------------------------------------------------------------

def cmd_start(reload: bool = False, banner_only: bool = False) -> None:
    from app.config import (
        CLI_TOOL,
        MODEL_MAP,
        PROVIDER_API_KEY,
        PROVIDER_BASE_URL,
        PROVIDER_NAME,
    )
    from app.display import render_banner

    print(render_banner(
        version=VERSION,
        provider_name=PROVIDER_NAME,
        provider_base_url=PROVIDER_BASE_URL,
        model_proxy=MODEL_MAP.get("proxy", ""),
        host="127.0.0.1",
        port=8000,
        cli_tool=CLI_TOOL,
    ))
    if banner_only:
        return
    if not PROVIDER_BASE_URL:
        raise ConfigError(
            "PROVIDER_BASE_URL is not set. Run `climem setup` or edit "
            f"{_REPO_ROOT / '.env'} first."
        )
    if not PROVIDER_API_KEY:
        print(
            "warning: PROVIDER_API_KEY is empty; the provider will "
            "probably reject requests.",
            file=sys.stderr,
        )
    import uvicorn

    # reload is opt-in (--reload): auto-reload watches the filesystem and
    # restarts the proxy on any file change, which is a dev-only behaviour.
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=reload)


def cmd_configure(agent: str, home: Path | None = None) -> list[str]:
    info = AGENTS[agent]
    notes = HANDLERS[agent]["configure"](
        resolve_agent_config(agent, home), AGENTS[agent].get("base_url", CLIMEM_BASE_URL)
    )
    for note in notes:
        print(f"  note: {note}")
    print(f"✓ {info['name']} configured (undo: climem restore {agent}).")
    return notes


def cmd_restore(agent: str, home: Path | None = None) -> list[str]:
    info = AGENTS[agent]
    notes = HANDLERS[agent]["restore"](resolve_agent_config(agent, home))
    for note in notes:
        print(f"  note: {note}")
    print(f"✓ {info['name']} restored.")
    return notes


async def _forget_task(dataset_name: str) -> None:
    from app.memory import ensure_cognee_connection, forget_memory

    await ensure_cognee_connection()
    await forget_memory(dataset_name)


def cmd_forget(yes: bool) -> None:
    from app.memory import get_dataset_name
    from app.utils import get_cwd

    working_directory = str(get_cwd())
    dataset_name = get_dataset_name(working_directory)
    if not yes:
        confirm = input(
            "This will permanently delete all remembered context for "
            f"{working_directory}\n({dataset_name}). Continue? [y/N] "
        )
        if confirm.strip().lower() != "y":
            print("Aborted.")
            return
    asyncio.run(_forget_task(dataset_name))
    print(f"✓ Memory forgotten for {working_directory}")


def _validate_limit(limit: int) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
        raise ValueError("--limit must be an integer between 1 and 1000")
    return limit


def cmd_history(limit: int) -> None:
    _validate_limit(limit)
    from app.display import render_history_table
    from app.storage import close_database, get_recent_sessions, init_database

    init_database()
    try:
        rows = get_recent_sessions(limit=limit)
    finally:
        close_database()
    print(render_history_table(rows))


def cmd_graph(dataset: str | None, output: str | None, open_browser: bool) -> None:
    """Generate the knowledge-graph HTML view for this project's memory."""
    import webbrowser

    from app.memory import ensure_cognee_connection, get_dataset_name
    from app.utils import get_cwd

    working_directory = str(get_cwd())
    dataset_name = dataset or get_dataset_name(working_directory)
    out_path = Path(output) if output else Path.cwd() / "graph_after_recall.html"

    async def run():
        await ensure_cognee_connection()
        from cognee.api.v1.visualize.visualize import visualize_graph

        await visualize_graph(str(out_path), dataset=dataset_name)

    asyncio.run(run())
    print(f"✓ Graph written to {out_path}")
    if open_browser:
        webbrowser.open(out_path.as_uri())


# --------------------------------------------------------------------------
# climem setup — one decision at a time, options + trade-offs + ★ default,
# `back` returns to the previous decision, final summary can go back too.
# The decision logic is pure: it only talks to the injected `ask` callable
# (ask(prompt, secret=False) -> str), so tests drive it without a terminal.
# Nothing is written until every decision is collected and confirmed.
# --------------------------------------------------------------------------

_BACK = object()

_PROVIDER_PRESETS = [
    {
        "key": "nvidia",
        "label": "NVIDIA NIM",
        "tradeoff": "hosted, needs a free API key; the models in .env.example",
        "name": "NVIDIA",
        "url": "https://integrate.api.nvidia.com/v1",
        "model": "moonshotai/kimi-k2-instruct",
        "aliases": {
            "kimi": "moonshotai/kimi-k2-instruct",
            "claude": "openai/gpt-oss-120b",
            "codex": "openai/gpt-oss-120b",
        },
        "llm_provider": "custom",
        "llm_model_prefix": "nvidia_nim/",
    },
    {
        "key": "openai",
        "label": "OpenAI",
        "tradeoff": "hosted, paid API key; verify the model id on your account",
        "name": "OpenAI",
        "url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "aliases": {},
        "llm_provider": "openai",
        "llm_model_prefix": "",
    },
    {
        "key": "local",
        "label": "Local server (Ollama-style, 127.0.0.1:11434)",
        "tradeoff": "private and free, but uses your hardware; you serve the model",
        "name": "Local",
        "url": "http://127.0.0.1:11434/v1",
        "model": "llama3.1",
        "aliases": {},
        "llm_provider": "custom",
        "llm_model_prefix": "",
    },
    {
        "key": "custom",
        "label": "Custom OpenAI-compatible endpoint",
        "tradeoff": "any provider; you supply the URL (https, or http on loopback)",
        "name": "Custom",
        "url": "",
        "model": "",
        "aliases": {},
        "llm_provider": "custom",
        "llm_model_prefix": "",
    },
]


@dataclass
class SetupChoices:
    agent: str = "opencode"
    provider_key: str = "nvidia"
    provider_name: str = "NVIDIA"
    provider_base_url: str = "https://integrate.api.nvidia.com/v1"
    model_proxy: str = "moonshotai/kimi-k2-instruct"
    model_aliases: dict = field(default_factory=dict)
    api_key: str = ""
    cognee_mode: str = "local"
    cognee_service_url: str = ""
    cognee_api_key: str = ""
    configure_now: bool = True
    overwrite_env: bool = False


def _ask_choice(ask, title, options, default_index):
    """options: list of (label, trade-off). Returns index or _BACK."""
    lines = [title]
    for i, (label, tradeoff) in enumerate(options, start=1):
        star = " ★ recommended" if i - 1 == default_index else ""
        lines.append(f"  {i}) {label}{star} — {tradeoff}")
    lines.append(
        f"Choose 1-{len(options)} [{default_index + 1}] "
        "(or type 'back' for the previous question): "
    )
    while True:
        answer = ask("\n".join(lines)).strip().lower()
        if answer in ("back", "b"):
            return _BACK
        if answer == "":
            return default_index
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        print(f"Please enter a number between 1 and {len(options)}, or 'back'.")


def _ask_text(ask, prompt, default="", secret=False, validate=None):
    """Free-text answer or _BACK. Blank keeps the default."""
    shown = f" [{default}]" if default and not secret else ""
    if secret and default:
        shown = " [keep the key already entered]"
    while True:
        answer = ask(f"{prompt}{shown} (or 'back'): ", secret=secret).strip()
        if answer.lower() in ("back", "b"):
            return _BACK
        value = answer or default
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
            print("That contains control characters; please re-enter it.")
            continue
        if validate is not None:
            problem = validate(value)
            if problem:
                print(problem)
                continue
        return value


def _url_problem(field_name):
    def check(value):
        try:
            validate_base_url(value, field_name)
        except ValueError as exc:
            return str(exc) + " Please re-enter it."
        return None

    return check


def _required(label):
    return lambda v: None if v else f"{label} must not be empty."


def collect_setup_choices(ask, env_exists: bool) -> SetupChoices | None:
    """Walk the decisions. None means "keep the existing .env, change nothing"."""
    choices = SetupChoices()
    if env_exists:
        picked = _ask_choice(
            ask,
            "An .env file already exists. What should setup do?",
            [
                ("Keep it and stop", "nothing changes; edit .env by hand"),
                ("Overwrite it", "old file is backed up to .env.bak first"),
            ],
            default_index=0,
        )
        if picked is _BACK or picked == 0:
            return None
        choices.overwrite_env = True

    agent_keys = list(AGENTS)
    preset_keys = [p["key"] for p in _PROVIDER_PRESETS]

    # Outer loop: confirm-back re-walks the decisions with the current
    # answers as defaults, without recursion.
    while True:
        step = 0
        while step < 6:
            if step == 0:  # agent
                picked = _ask_choice(
                    ask,
                    "Which coding agent should cliMEM route through "
                    "the memory proxy?",
                    [
                        (
                            AGENTS[k]["name"],
                            f"edits ~/{AGENTS[k]['config_rel']} "
                            f"({AGENTS[k]['format']}); backed up, restorable",
                        )
                        for k in agent_keys
                    ],
                    default_index=agent_keys.index(choices.agent),
                )
                if picked is _BACK:
                    step = max(0, step - 1)
                    continue
                choices.agent = agent_keys[picked]
            elif step == 1:  # provider (+ URL/name for custom)
                picked = _ask_choice(
                    ask,
                    "Which AI provider should the proxy forward to?",
                    [(p["label"], p["tradeoff"]) for p in _PROVIDER_PRESETS],
                    default_index=preset_keys.index(choices.provider_key),
                )
                if picked is _BACK:
                    step -= 1
                    continue
                preset = _PROVIDER_PRESETS[picked]
                if preset["key"] != choices.provider_key:
                    choices.model_proxy = preset["model"]
                    choices.provider_base_url = preset["url"]
                prev_custom_name = (
                    choices.provider_name
                    if choices.provider_key == "custom" else "Custom"
                )
                choices.provider_key = preset["key"]
                choices.provider_name = preset["name"]
                choices.model_aliases = dict(preset["aliases"])
                if preset["key"] == "custom":
                    url = _ask_text(
                        ask,
                        "Provider base URL",
                        default=choices.provider_base_url,
                        validate=_url_problem("Provider base URL"),
                    )
                    if url is _BACK:
                        continue  # re-ask the provider decision
                    choices.provider_base_url = validate_base_url(
                        url, "Provider base URL"
                    )
                    name = _ask_text(
                        ask, "Provider name (label only)",
                        default=prev_custom_name,
                        validate=_required("Provider name"),
                    )
                    if name is _BACK:
                        continue
                    choices.provider_name = name
            elif step == 2:  # model
                model = _ask_text(
                    ask,
                    "Model id the proxy should request "
                    "(must exist on your provider)",
                    default=choices.model_proxy,
                    validate=_required("Model id"),
                )
                if model is _BACK:
                    step -= 1
                    continue
                choices.model_proxy = model
            elif step == 3:  # api key
                key = _ask_text(
                    ask,
                    "Provider API key (blank is OK for a local server; "
                    "stored only in .env, mode 600)",
                    default=choices.api_key,
                    secret=True,
                )
                if key is _BACK:
                    step -= 1
                    continue
                choices.api_key = key
            elif step == 4:  # memory mode (+ cloud endpoint)
                picked = _ask_choice(
                    ask,
                    "Where should the memory engine (Cognee) run?",
                    [
                        ("Local", "offline, on this machine; uses some disk/CPU"),
                        ("Cognee Cloud", "hosted; needs a service URL + API key"),
                    ],
                    default_index=0 if choices.cognee_mode == "local" else 1,
                )
                if picked is _BACK:
                    step -= 1
                    continue
                choices.cognee_mode = "local" if picked == 0 else "cloud"
                if choices.cognee_mode == "cloud":
                    url = _ask_text(
                        ask, "Cognee Cloud service URL",
                        default=choices.cognee_service_url,
                        validate=_url_problem("Cognee Cloud service URL"),
                    )
                    if url is _BACK:
                        continue
                    choices.cognee_service_url = validate_base_url(
                        url, "Cognee Cloud service URL"
                    )
                    key = _ask_text(
                        ask, "Cognee Cloud API key",
                        default=choices.cognee_api_key, secret=True,
                        validate=_required("Cognee Cloud API key"),
                    )
                    if key is _BACK:
                        continue
                    choices.cognee_api_key = key
            elif step == 5:  # configure now?
                picked = _ask_choice(
                    ask,
                    f"Route {AGENTS[choices.agent]['name']} through cliMEM now?",
                    [
                        (
                            "Yes, configure it now",
                            "original config is backed up; "
                            f"`climem restore {choices.agent}` undoes it",
                        ),
                        (
                            "No, I'll do it later",
                            f"run `climem configure {choices.agent}` when ready",
                        ),
                    ],
                    default_index=0 if choices.configure_now else 1,
                )
                if picked is _BACK:
                    step -= 1
                    continue
                choices.configure_now = picked == 0
            step += 1

        # Final summary: apply, go back and change answers, or cancel.
        masked = "set (hidden)" if choices.api_key else "blank"
        summary = "\n".join([
            "Setup summary:",
            f"  agent:          {AGENTS[choices.agent]['name']}",
            f"  provider:       {choices.provider_name} "
            f"({choices.provider_base_url})",
            f"  model:          {choices.model_proxy}",
            f"  provider key:   {masked}",
            f"  memory:         {choices.cognee_mode}",
            f"  configure now:  {'yes' if choices.configure_now else 'no'}",
        ])
        picked = _ask_choice(
            ask,
            summary + "\nApply this setup?",
            [
                ("Apply", "writes .env (mode 600)"
                 + (" and configures the agent" if choices.configure_now else "")),
                ("Go back and change answers", "your answers stay as defaults"),
                ("Cancel", "nothing is written"),
            ],
            default_index=0,
        )
        if picked == 0:
            return choices
        if picked == 2:
            return None
        # _BACK or "change answers": loop re-walks with answers as defaults.


_SAFE_ENV_VALUE = re.compile(r"^[A-Za-z0-9_./:@%+=,-]+$")


def _env_value(value: str) -> str:
    if value == "":
        return ""
    if _SAFE_ENV_VALUE.match(value):
        return value
    return json.dumps(value)  # quoted + escaped for dotenv


def render_env(choices: SetupChoices) -> str:
    """Pure: the .env file contents for these choices."""
    preset = next(p for p in _PROVIDER_PRESETS if p["key"] == choices.provider_key)
    aliases = {
        "kimi": choices.model_aliases.get("kimi", choices.model_proxy),
        "claude": choices.model_aliases.get("claude", choices.model_proxy),
        "codex": choices.model_aliases.get("codex", choices.model_proxy),
    }
    lines = [
        "# cliMEM configuration — written by `climem setup`.",
        "# Holds secrets: keep mode 600, never commit.",
        f"PROVIDER_NAME={_env_value(choices.provider_name)}",
        f"PROVIDER_API_KEY={_env_value(choices.api_key)}",
        f"PROVIDER_BASE_URL={_env_value(choices.provider_base_url)}",
        "",
        f"MODEL_PROXY={_env_value(choices.model_proxy)}",
        f"MODEL_KIMI={_env_value(aliases['kimi'])}",
        f"MODEL_CLAUDE={_env_value(aliases['claude'])}",
        f"MODEL_CODEX={_env_value(aliases['codex'])}",
        "MODEL_FALLBACK=",
        "",
        f"CLI_TOOL={choices.agent}",
        "",
        "# Cognee memory engine.",
        f"LLM_PROVIDER={preset['llm_provider']}",
        f"LLM_API_KEY={_env_value(choices.api_key)}",
        "LLM_MODEL=" + _env_value(
            preset["llm_model_prefix"] + choices.model_proxy
        ),
        f"LLM_ENDPOINT={_env_value(choices.provider_base_url)}",
        "VECTOR_DB_PROVIDER=lancedb",
        "GRAPH_DATABASE_PROVIDER=kuzu",
        "",
        "EMBEDDING_PROVIDER=fastembed",
        "EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2",
        "EMBEDDING_DIMENSIONS=384",
        "EMBEDDING_MAX_TOKENS=256",
        "",
        f"COGNEE_MODE={choices.cognee_mode}",
    ]
    if choices.cognee_mode == "cloud":
        lines += [
            f"COGNEE_SERVICE_URL={_env_value(choices.cognee_service_url)}",
            f"COGNEE_API_KEY={_env_value(choices.cognee_api_key)}",
        ]
    return "\n".join(lines) + "\n"


def apply_setup(
    choices: SetupChoices, env_path: Path, home: Path | None = None
) -> list[str]:
    """Write .env (0600, atomic, symlink-refusing) and configure the agent."""
    notes = []
    if env_path.is_symlink():
        raise ConfigError(
            f"{env_path} is a symlink; refusing to write secrets through "
            "it. Replace it with a regular file and retry."
        )
    if env_path.exists():
        if not choices.overwrite_env:
            raise ConfigError(
                f"{env_path} already exists and setup was not told to "
                "overwrite it."
            )
        backup = env_path.with_name(env_path.name + ".bak")
        if backup.exists() or backup.is_symlink():
            raise ConfigError(
                f"{backup} already exists; move it aside first so setup "
                "does not destroy an older backup."
            )
        atomic_write_bytes(backup, env_path.read_bytes(), mode=0o600)
        notes.append(f"backed up the old .env to {backup}")
    atomic_write_text(env_path, render_env(choices), mode=0o600)
    notes.append(f"wrote {env_path} (mode 600)")
    if choices.configure_now:
        try:
            notes += HANDLERS[choices.agent]["configure"](
                resolve_agent_config(choices.agent, home), AGENTS[choices.agent].get("base_url", CLIMEM_BASE_URL)
            )
        except (ValueError, OSError) as exc:
            raise ConfigError(
                f".env was written to {env_path}, but configuring "
                f"{AGENTS[choices.agent]['name']} failed: {exc} "
                f"Fix that, then run `climem configure {choices.agent}`."
            ) from None
        notes.append(
            f"configured {AGENTS[choices.agent]['name']} "
            f"(undo: climem restore {choices.agent})"
        )
    return notes


def _terminal_ask(prompt: str, secret: bool = False) -> str:
    if secret and sys.stdin.isatty():
        import getpass

        return getpass.getpass(prompt)
    return input(prompt)


def run_setup(
    ask=None, env_path: Path | None = None, home: Path | None = None
) -> int:
    env_path = env_path or (_REPO_ROOT / ".env")
    choices = collect_setup_choices(ask or _terminal_ask, env_path.exists())
    if choices is None:
        print("Setup stopped; nothing was changed.")
        return 0
    for note in apply_setup(choices, env_path, home):
        print(f"  note: {note}")
    print("✓ Setup complete. Next:")
    print("    climem start        # terminal 1 — the memory proxy")
    if not choices.configure_now:
        print(f"    climem configure {choices.agent}   # terminal 2")
    print("    <use your agent normally>")
    return 0


# --------------------------------------------------------------------------
# argument parsing / entry point
# --------------------------------------------------------------------------

def _limit_arg(value: str) -> int:
    try:
        return _validate_limit(int(value))
    except ValueError:
        raise argparse.ArgumentTypeError(
            "--limit must be an integer between 1 and 1000"
        ) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="climem",
        description="CliMEM - Memory-aware wrapper for CLI coding agents",
    )
    parser.add_argument(
        "--version", action="version", version=f"CliMEM {VERSION}"
    )
    sub = parser.add_subparsers(dest="command")

    start = sub.add_parser("start", help="Run the memory proxy server")
    start.add_argument("--banner-only", action="store_true",
                       help="Print the startup panel and exit (debug)")
    start.add_argument("--reload", action="store_true",
                       help="Auto-restart on code changes (development only)")

    setup = sub.add_parser(
        "setup", help="Guided first-time setup (writes .env, configures agent)"
    )
    setup.add_argument("--env-file", default=None,
                       help="Where to write .env (default: repo .env)")

    configure = sub.add_parser(
        "configure", help="Route an agent through cliMEM (backs up config)"
    )
    configure.add_argument("agent", choices=list(AGENTS))

    restore = sub.add_parser(
        "restore", help="Restore an agent's original config"
    )
    restore.add_argument("agent", choices=list(AGENTS))

    forget = sub.add_parser(
        "forget",
        help="Delete all remembered context for the current project directory.",
    )
    forget.add_argument("--yes", action="store_true",
                        help="Skip the confirmation prompt.")

    history = sub.add_parser(
        "history", help="Show recent sessions across all projects."
    )
    history.add_argument("--limit", type=_limit_arg, default=5)

    graph = sub.add_parser(
        "graph", help="Render the project knowledge graph to HTML."
    )
    graph.add_argument("--dataset", default=None,
                       help="Dataset name (default: current project).")
    graph.add_argument("--output", "-o", default=None,
                       help="Output HTML path (default: ./graph_after_recall.html).")
    graph.add_argument("--open", action="store_true", dest="open_browser",
                       help="Open the generated file in a browser.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "start":
            cmd_start(reload=args.reload, banner_only=args.banner_only)
        elif args.command == "setup":
            return run_setup(
                env_path=Path(args.env_file) if args.env_file else None
            )
        elif args.command == "configure":
            cmd_configure(args.agent)
        elif args.command == "restore":
            cmd_restore(args.agent)
        elif args.command == "forget":
            cmd_forget(args.yes)
        elif args.command == "history":
            cmd_history(args.limit)
        elif args.command == "graph":
            cmd_graph(args.dataset, args.output, args.open_browser)
        else:
            parser.print_help()
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        return 130
    except EOFError:
        print("\nAborted (no input). Nothing was changed.", file=sys.stderr)
        return 1
    except (ValueError, OSError, ImportError) as exc:
        # ConfigError (both modules), validation, filesystem and missing-
        # dependency errors: one clean line, no traceback.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
