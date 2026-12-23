"""display.py — Terminal presentation helpers for cliMEM.

Pure standard-library ANSI rendering: startup banner, session-history
table, and small formatting utilities. No external dependencies — every
color degrades gracefully when stdout is not a TTY.

All interpolated values (provider/model/host names, DB rows, extra
lines) are treated as untrusted: control characters are stripped before
rendering so they cannot inject ANSI escapes, carriage returns, or fake
lines into the user's terminal. The only escape sequences in the output
are the ones this module adds itself.
"""

import os
import shutil
import sys
from datetime import datetime, timezone

from .utils import strip_control_chars


# ─── ANSI plumbing ────────────────────────────────────────────────────────────

def _supports_color() -> bool:
    if "NO_COLOR" in os.environ:  # presence disables, per no-color.org
        return False
    force = os.getenv("FORCE_COLOR")
    if force is not None:
        return force not in ("", "0", "false", "no")
    if os.getenv("TERM") == "dumb":
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


_COLOR = _supports_color()

_RESET = "\033[0m" if _COLOR else ""
_BOLD = "\033[1m" if _COLOR else ""
_DIM = "\033[2m" if _COLOR else ""
_CYAN = "\033[36m" if _COLOR else ""
_GREEN = "\033[32m" if _COLOR else ""
_YELLOW = "\033[33m" if _COLOR else ""
_RED = "\033[31m" if _COLOR else ""
_MAGENTA = "\033[35m" if _COLOR else ""


def bold(text: str) -> str:
    return f"{_BOLD}{text}{_RESET}"


def dim(text: str) -> str:
    return f"{_DIM}{text}{_RESET}"


def green(text: str) -> str:
    return f"{_GREEN}{text}{_RESET}"


def yellow(text: str) -> str:
    return f"{_YELLOW}{text}{_RESET}"


def red(text: str) -> str:
    return f"{_RED}{text}{_RESET}"


def cyan(text: str) -> str:
    return f"{_CYAN}{text}{_RESET}"


def magenta(text: str) -> str:
    return f"{_MAGENTA}{text}{_RESET}"


def _clean(text: object, max_len: int = 200) -> str:
    """Single-line, control-free, length-capped rendering of a value."""
    return _shorten(strip_control_chars(text), max_len)


# ─── Banner ───────────────────────────────────────────────────────────────────

_LOGO = r"""
   _____ _ _       __  __ ___  __  ___
  / ____| (_)     |  \/  |_ _|/ _|/ _ \
 | |     | |_ ___ | \  / || || |_| (_) |
 | |     | | / __|| |\/| || ||  _|\__, |
 | |____| | \__ \| |  | || || |     / /
  \_____|_|_|___/|_|  |_|___|_|    /_/
"""


def render_banner(
    *,
    version: str,
    provider_name: str,
    provider_base_url: str,
    model_proxy: str,
    host: str,
    port: int,
    cli_tool: str,
    extra_lines: list[str] | None = None,
) -> str:
    """Startup panel shown by `climem start` before uvicorn takes over."""
    width = max(20, min(shutil.get_terminal_size((80, 24)).columns, 78))
    out: list[str] = []

    def rule(char: str = "─") -> None:
        out.append(dim(char * width))

    out.append(cyan(_LOGO))
    rule("═")
    out.append(f"  {bold('cliMEM')} {dim('v' + _clean(version, 32))}   "
               f"{dim('— persistent memory for CLI coding agents')}")
    out.append("")
    out.append(f"  {bold('proxy')}      http://{_clean(host, 64)}:{_clean(port, 8)}/v1"
               f"   {dim('(point your agent here)')}")
    out.append(f"  {bold('agent')}      {_clean(cli_tool, 64)}")
    out.append(f"  {bold('provider')}   {_clean(provider_name, 64)}  "
               f"{dim(_clean(provider_base_url, 40))}")
    out.append(f"  {bold('model')}      {_clean(model_proxy, 46)}")
    for line in (extra_lines or [])[:20]:
        out.append(f"  {_clean(line)}")
    out.append("")
    out.append(f"  {dim('stop:')} Ctrl+C  "
               f"{dim('| sessions flush to memory automatically on idle/shutdown')}")
    rule("═")
    return "\n".join(out)


def _shorten(text: str, max_len: int) -> str:
    text = "" if text is None else str(text)
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


# ─── History table ────────────────────────────────────────────────────────────

_STATUS_STYLES = {
    "active": lambda s: green("● " + s),
    "idle_timeout": lambda s: cyan("◐ " + s),
    "normal_shutdown": lambda s: green("✓ " + s),
}

_MAX_ROWS = 100
_MAX_CELL = 80


def render_history_table(rows: list[tuple]) -> str:
    """
    Render get_recent_sessions() rows as an aligned table.

    Row shape (from storage.get_recent_sessions):
        (session_name, working_directory, cli_tool, provider_name,
         model, started_at, ended_at, ended_reason)

    Malformed rows (wrong arity, None/non-string fields, unparseable or
    timezone-aware timestamps) render as placeholders instead of raising.
    """
    if not rows:
        return dim("No sessions recorded yet.")

    def rel_time(iso: str | None) -> str:
        if not iso:
            return "—"
        try:
            dt = datetime.fromisoformat(str(iso))
        except ValueError:
            return _clean(iso, 32)
        now = datetime.now(timezone.utc) if dt.tzinfo else datetime.now()
        seconds = int((now - dt).total_seconds())
        if seconds < 0:
            return "now"
        if seconds < 60:
            return f"{seconds}s ago"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes}m ago"
        hours = minutes // 60
        if hours < 24:
            return f"{hours}h ago"
        days = hours // 24
        return f"{days}d ago"

    headers = ["SESSION", "PROJECT", "AGENT/MODEL", "STATUS", "ENDED"]
    cells_raw: list[list[str]] = []
    for row in list(rows)[:_MAX_ROWS]:
        fields = list(row) if isinstance(row, (list, tuple)) else []
        fields += [None] * (8 - len(fields))
        session_name, wd, cli_tool, _provider, model, _started, ended, reason = fields[:8]
        wd_text = strip_control_chars(wd)
        project = wd_text.rstrip("/").split("/")[-1] or "/"
        status = strip_control_chars(reason).strip() or "active"
        cells_raw.append([
            _clean(session_name, _MAX_CELL),
            _clean(project, _MAX_CELL),
            _clean(f"{strip_control_chars(cli_tool)}/{strip_control_chars(model)}",
                   _MAX_CELL),
            _clean(status, _MAX_CELL),
            rel_time(ended),
        ])

    widths = [
        max(len(headers[i]), *(len(r[i]) for r in cells_raw))
        for i in range(len(headers))
    ]

    # Colorize AFTER padding so ANSI escape bytes never affect alignment.
    def style_cell(col: int, text: str) -> str:
        if col == 0:
            return bold(text)
        if col == 3:
            styler = _STATUS_STYLES.get(text.strip(), lambda s: yellow("? " + s))
            return styler(text.strip()) + " " * (len(text) - len(text.strip()))
        if col == 4:
            return dim(text)
        return text

    def line(cells: list[str], colorize: bool) -> str:
        parts = []
        for i, cell in enumerate(cells):
            padded = cell.ljust(widths[i])
            parts.append(style_cell(i, padded) if colorize else padded)
            if i < len(cells) - 1:
                parts.append(dim("  │  "))
        return "".join(parts).rstrip()

    out = [line(headers, colorize=False), dim("─" * (
        sum(widths) + 5 * (len(widths) - 1)))]
    for row in cells_raw:
        out.append(line(row, colorize=True))
    return "\n".join(out)
