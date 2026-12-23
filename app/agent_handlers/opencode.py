from pathlib import Path

from app.agents import validate_base_url

from ._utils import (
    backup_config,
    dict_field,
    read_json_config,
    restore_config,
    write_json_config,
)

_CLIMEM_PROVIDER = {
    "npm": "@ai-sdk/openai-compatible",
    "name": "CliMEM Local",
    "models": {"proxy": {"name": "Local Proxy"}},
}


def configure(config_path: Path, base_url: str) -> list[str]:
    """Configure OpenCode to use CliMEM. Returns change notes.

    Validates everything before touching disk, so a malformed config is
    reported cleanly and never backed up over / overwritten.
    """
    base_url = validate_base_url(base_url, "agent base URL")
    config = read_json_config(config_path)
    provider = dict_field(config, "provider", config_path)
    entry = dict(_CLIMEM_PROVIDER)
    entry["options"] = {"baseURL": base_url}
    notes = []
    old_entry = provider.get("climem")
    if old_entry is not None and old_entry != entry:
        notes.append(
            "replaced the existing provider.climem entry "
            "(`climem restore opencode` brings it back)"
        )
    old_model = config.get("model")
    if old_model is not None and old_model != "climem/proxy":
        notes.append(
            "changed the default model to climem/proxy "
            "(`climem restore opencode` brings the old one back)"
        )
    provider["climem"] = entry
    config["model"] = "climem/proxy"
    backup_config(config_path)
    write_json_config(config_path, config)
    return notes


def restore(config_path: Path) -> list[str]:
    """Restore the original OpenCode configuration."""
    return restore_config(config_path)
