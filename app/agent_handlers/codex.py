"""Codex CLI config (TOML) handler.

Only the *top-level* ``openai_base_url`` key is touched:
- similarly named keys (``openai_base_url_extra``) never match;
- a key inside a ``[table]`` is never matched, and a new key is inserted
  before the first table header, never appended inside a table;
- duplicate top-level keys are refused instead of guessed at;
- the value is written as a properly escaped TOML string, and the result
  is re-parsed (when ``tomllib`` is available) before anything is written.
"""

import json
import re
from pathlib import Path

from app.agents import validate_base_url

from ._utils import ConfigError, atomic_write_text, backup_config
from ._utils import read_config_bytes, restore_config

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

# A top-level `openai_base_url = "..."` line (bare or quoted key), capturing
# the prefix and any trailing comment so both survive the edit.
_KEY_LINE = re.compile(
    r"^(?P<prefix>\s*(?:openai_base_url|\"openai_base_url\"|'openai_base_url')"
    r"\s*=\s*)"
    r"(?P<value>\"(?:[^\"\\]|\\.)*\"|'[^']*')"
    r"(?P<comment>\s*(?:#.*)?)$"
)
# Any line that starts assigning the exact key, even if the value shape is
# one we refuse to rewrite (non-string, trailing junk, ...).
_KEY_START = re.compile(
    r"^\s*(?:openai_base_url|\"openai_base_url\"|'openai_base_url')\s*="
)


def _parse_toml(text: str, config_path: Path) -> dict | None:
    if tomllib is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"{config_path} is not valid TOML ({exc}). "
            "Fix it by hand; cliMEM will not overwrite it."
        ) from None


def render_codex_config(text: str, base_url: str, config_path: Path) -> tuple[str, list[str]]:
    """Pure transform: return (new_text, notes) or raise ConfigError."""
    base_url = validate_base_url(base_url, "agent base URL")
    parsed = _parse_toml(text, config_path)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()

    first_table = next(
        (i for i, line in enumerate(lines) if line.lstrip().startswith("[")),
        len(lines),
    )
    matches = [
        i for i in range(first_table) if _KEY_START.match(lines[i])
    ]
    if len(matches) > 1:
        raise ConfigError(
            f"{config_path} defines top-level openai_base_url "
            f"{len(matches)} times; remove the duplicates by hand first."
        )

    notes: list[str] = []
    new_line = f"openai_base_url = {json.dumps(base_url)}"
    if matches:
        i = matches[0]
        m = _KEY_LINE.match(lines[i])
        if m is None:
            raise ConfigError(
                f"{config_path}: the existing openai_base_url line is not "
                "a plain string assignment cliMEM can safely rewrite; "
                "edit it by hand."
            )
        old_value = None
        if parsed is not None:
            old_value = parsed.get("openai_base_url")
        if old_value is not None and old_value != base_url:
            notes.append(
                "replaced the existing top-level openai_base_url "
                "(`climem restore codex` brings it back)"
            )
        lines[i] = (
            m.group("prefix") + json.dumps(base_url) + m.group("comment")
        )
    else:
        # Insert before the first table header so the key stays top-level.
        lines.insert(first_table, new_line)

    new_text = newline.join(lines) + newline
    reparsed = _parse_toml(new_text, config_path)
    if reparsed is not None and reparsed.get("openai_base_url") != base_url:
        raise ConfigError(
            f"{config_path}: cliMEM could not safely set the top-level "
            "openai_base_url (the file structure is unusual); "
            "edit it by hand. Nothing was written."
        )
    return new_text, notes


def configure(config_path: Path, base_url: str) -> list[str]:
    """Configure Codex CLI to use CliMEM. Returns change notes."""
    data = read_config_bytes(config_path)
    if data is None:
        text = ""
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ConfigError(
                f"{config_path} is not valid UTF-8 text."
            ) from None
    new_text, notes = render_codex_config(text, base_url, config_path)
    backup_config(config_path)
    atomic_write_text(config_path, new_text)
    return notes


def restore(config_path: Path) -> list[str]:
    """Restore the original Codex CLI configuration."""
    return restore_config(config_path)
