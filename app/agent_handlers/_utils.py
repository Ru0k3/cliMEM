"""Safe config-file primitives shared by the agent handlers.

Invariants:
- Writes are atomic (temp file in the same directory + fsync + os.replace),
  preserve the existing file's permission bits, and default new files to
  0o600 (agent configs can hold secrets).
- Symlinks are never followed for the config, its backup, or its
  absent-marker: a symlinked path is refused with a clear error instead of
  writing through it to some other file.
- Backup lifecycle is exact: ``backup_config`` records either a byte copy of
  the original (``<name>.bak``) or, if no config existed, an absent-marker
  (``<name>.bak.absent``). ``restore_config`` consumes whichever record
  exists — restoring the bytes, or deleting the cliMEM-created config — and
  removes the record, so a later edit + configure takes a *fresh* backup
  instead of resurrecting a stale one.
"""

import json
import os
import stat
import tempfile
from pathlib import Path


class ConfigError(ValueError):
    """A user-facing configuration problem (shown without a traceback)."""


def backup_path_for(config_path: Path) -> Path:
    """``opencode.json`` -> ``opencode.json.bak`` (suffix kept, .bak added)."""
    return config_path.with_name(config_path.name + ".bak")


def absent_marker_for(config_path: Path) -> Path:
    """Marker recording "no config file existed before configure"."""
    return config_path.with_name(config_path.name + ".bak.absent")


def _refuse_symlink(path: Path, what: str) -> None:
    if path.is_symlink():
        raise ConfigError(
            f"{what} {path} is a symlink; refusing to follow it. "
            "Replace it with a regular file (or remove it) and retry."
        )


def _check_regular_or_absent(path: Path, what: str) -> None:
    _refuse_symlink(path, what)
    if path.exists() and not path.is_file():
        raise ConfigError(f"{what} {path} exists but is not a regular file.")


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Atomically write *data* to *path*, preserving mode if it exists."""
    _check_regular_or_absent(path, "config file")
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = (
            stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
        )
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    # Best-effort directory fsync so the rename itself is durable.
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def read_config_bytes(config_path: Path) -> bytes | None:
    """Config bytes, or None if absent. Refuses symlinks/non-files."""
    _check_regular_or_absent(config_path, "config file")
    if not config_path.exists():
        return None
    return config_path.read_bytes()


def backup_config(config_path: Path) -> Path | None:
    """Record the pre-configure state exactly once.

    If a backup/marker already exists (a previous configure that was never
    restored), it is kept untouched — it holds the true original. Returns
    the backup path, or None when the absent-marker was recorded.
    """
    backup = backup_path_for(config_path)
    marker = absent_marker_for(config_path)
    _check_regular_or_absent(backup, "backup file")
    _check_regular_or_absent(marker, "backup marker")
    if backup.exists() and marker.exists():
        raise ConfigError(
            f"both {backup} and {marker} exist; cliMEM cannot tell which "
            "is the original. Inspect them, remove the wrong one, retry."
        )
    if backup.exists():
        return backup
    if marker.exists():
        return None
    data = read_config_bytes(config_path)
    if data is None:
        atomic_write_text(
            marker,
            "cliMEM: no config file existed before `climem configure`.\n"
            "`climem restore` deletes the created config and this marker.\n",
            mode=0o600,
        )
        return None
    mode = stat.S_IMODE(config_path.stat().st_mode)
    atomic_write_bytes(backup, data, mode=mode)
    return backup


def restore_config(config_path: Path) -> list[str]:
    """Undo a configure exactly, consuming the backup record.

    Returns human-readable notes. Raises FileNotFoundError (clean message)
    when there is nothing to restore.
    """
    backup = backup_path_for(config_path)
    marker = absent_marker_for(config_path)
    _check_regular_or_absent(backup, "backup file")
    _check_regular_or_absent(marker, "backup marker")
    if backup.exists() and marker.exists():
        raise ConfigError(
            f"both {backup} and {marker} exist; cliMEM cannot tell which "
            "is the original. Inspect them, remove the wrong one, retry."
        )
    if marker.exists():
        _check_regular_or_absent(config_path, "config file")
        existed = config_path.exists()
        if existed:
            config_path.unlink()
        marker.unlink()
        if existed:
            return [
                f"removed {config_path} (no config existed before configure)"
            ]
        return ["no config file to remove (none existed before configure)"]
    if not backup.exists():
        raise FileNotFoundError(
            f"nothing to restore for {config_path}: no cliMEM backup found. "
            "Run `climem configure <agent>` first."
        )
    data = backup.read_bytes()
    mode = stat.S_IMODE(backup.stat().st_mode)
    atomic_write_bytes(config_path, data, mode=mode)
    backup.unlink()
    return [f"restored {config_path} from backup"]


def read_json_config(config_path: Path) -> dict:
    """Read a JSON config object; {} if absent; ConfigError if malformed."""
    data = read_config_bytes(config_path)
    if data is None:
        return {}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{config_path} is not valid UTF-8 text.") from None
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{config_path} is not valid JSON ({exc.msg} at line "
            f"{exc.lineno}). Fix it by hand; cliMEM will not overwrite it."
        ) from None
    if not isinstance(parsed, dict):
        raise ConfigError(
            f"{config_path} must contain a JSON object at the top level, "
            f"found {type(parsed).__name__}. Fix it by hand; "
            "cliMEM will not overwrite it."
        )
    return parsed


def write_json_config(config_path: Path, config: dict) -> None:
    if not isinstance(config, dict):
        raise ConfigError("internal error: JSON config must be an object")
    atomic_write_text(config_path, json.dumps(config, indent=2) + "\n")


def dict_field(config: dict, key: str, config_path: Path) -> dict:
    """config[key] as a dict, creating it if absent.

    Refuses (rather than silently clobbering) when the existing value is
    some other JSON type.
    """
    if key not in config:
        value = {}
        config[key] = value
        return value
    value = config[key]
    if not isinstance(value, dict):
        raise ConfigError(
            f"{config_path}: \"{key}\" is a {type(value).__name__}, not an "
            "object. Fix it by hand; cliMEM will not overwrite it."
        )
    return value
