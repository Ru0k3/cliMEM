from pathlib import Path

from app.agents import validate_base_url

from ._utils import (
    backup_config,
    dict_field,
    read_json_config,
    restore_config,
    write_json_config,
)


def configure(config_path: Path, base_url: str) -> list[str]:
    """Configure Claude Code to use CliMEM. Returns change notes.

    Validates everything before touching disk, so a malformed config is
    reported cleanly and never backed up over / overwritten.
    """
    base_url = validate_base_url(base_url, "agent base URL")
    config = read_json_config(config_path)
    env = dict_field(config, "env", config_path)
    notes = []
    old = env.get("ANTHROPIC_BASE_URL")
    if old is not None and old != base_url:
        notes.append(
            "replaced the existing env.ANTHROPIC_BASE_URL "
            "(`climem restore claude` brings it back)"
        )
    env["ANTHROPIC_BASE_URL"] = base_url
    backup_config(config_path)
    write_json_config(config_path, config)
    return notes


def restore(config_path: Path) -> list[str]:
    """Restore the original Claude Code configuration."""
    return restore_config(config_path)
