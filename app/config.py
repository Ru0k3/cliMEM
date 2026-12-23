"""cliMEM settings, loaded from the environment / repo ``.env``.

Precedence (safest first): variables already in the process environment win
over the repo ``.env`` file — a stray ``.env`` can never silently override
what the caller explicitly exported. The one exception is the explicit
``CLIMEM_ENV_FILE`` overlay (embedders/tests point it at a file on purpose),
which is applied last with override semantics; if it is set but missing,
that is an error rather than a silent fall-back to real credentials.

Note: cognee calls ``load_dotenv(override=True)`` at its own import time,
usually before this module runs, which can already have replaced process
variables with ``.env`` values. That happens outside cliMEM's control; the
snapshot/restore below at least guarantees *this* module never does it.

All values are validated at import: URLs must be https (http only to
loopback, no embedded credentials/fragments/metadata hosts), COGNEE_MODE
and CLI_TOOL are allowlisted. Invalid values raise ConfigError with a
message naming the variable — never a bare traceback-worthy surprise later.
"""

import hashlib
import hmac
import os
import secrets
import stat
from pathlib import Path

from dotenv import load_dotenv

from app.agents import validate_base_url


class ConfigError(ValueError):
    """A user-facing configuration problem (shown without a traceback)."""


_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_env_files() -> None:
    snapshot = dict(os.environ)
    env_file = _REPO_ROOT / ".env"
    # Reading a symlinked .env is the user's own choice (dotfiles setups);
    # only the installer refuses to *write* through one.
    if env_file.is_file():
        load_dotenv(env_file, override=False)
    # Process environment is authoritative over the .env file.
    for key, value in snapshot.items():
        os.environ[key] = value
    overlay = os.getenv("CLIMEM_ENV_FILE")
    if overlay:
        if not Path(overlay).is_file():
            raise ConfigError(
                f"CLIMEM_ENV_FILE={overlay} does not exist; refusing to "
                "fall back to ambient credentials."
            )
        load_dotenv(overlay, override=True)


_load_env_files()


def _clean(value: str) -> str:
    """Strip whitespace and terminal control characters from a setting."""
    return "".join(c for c in value if ord(c) >= 0x20 and ord(c) != 0x7F).strip()


def _choice(name: str, value: str, allowed: tuple[str, ...], default: str) -> str:
    value = _clean(value).lower() or default
    if value not in allowed:
        raise ConfigError(
            f"{name}={value!r} is not supported; choose one of: "
            + ", ".join(allowed)
        )
    return value


def _url(name: str, value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        return validate_base_url(value, name)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


PROVIDER_NAME = _clean(os.getenv("PROVIDER_NAME", "Unknown")) or "Unknown"
PROVIDER_API_KEY = os.getenv("PROVIDER_API_KEY", "").strip()
PROVIDER_BASE_URL = _url("PROVIDER_BASE_URL", os.getenv("PROVIDER_BASE_URL", ""))
CLI_TOOL = _choice(
    "CLI_TOOL",
    os.getenv("CLI_TOOL", ""),
    ("opencode", "claude", "codex"),
    "opencode",
)

MODEL_MAP = {
    "proxy": _clean(os.getenv("MODEL_PROXY", "")),
    "kimi": _clean(os.getenv("MODEL_KIMI", "")),
    "claude": _clean(os.getenv("MODEL_CLAUDE", "")),
    "codex": _clean(os.getenv("MODEL_CODEX", "")),
    "gemini": _clean(os.getenv("MODEL_GEMINI", "")),
    "deepseek": _clean(os.getenv("MODEL_DEEPSEEK", "")),
    "qwen": _clean(os.getenv("MODEL_QWEN", "")),
    "nemotron": _clean(os.getenv("MODEL_NEMOTRON", "")),
}

COGNEE_MODE = _choice(
    "COGNEE_MODE", os.getenv("COGNEE_MODE", ""), ("local", "cloud"), "local"
)

# Optional comma-separated fallback chain for the proxied chat hop. When the
# primary model keeps answering with transient provider errors (429/5xx),
# the proxy automatically moves to the next model in this list, in order.
# Example: MODEL_FALLBACK=openai/gpt-4o-mini,moonshotai/kimi-k2-instruct
MODEL_FALLBACK = [
    m.strip()
    for m in os.getenv("MODEL_FALLBACK", "").split(",")
    if m.strip()
]
COGNEE_SERVICE_URL = _url(
    "COGNEE_SERVICE_URL", os.getenv("COGNEE_SERVICE_URL", "")
)
COGNEE_API_KEY = os.getenv("COGNEE_API_KEY", "").strip()


def api_key_fingerprint(api_key: str, salt: str) -> str:
    """Salted fingerprint of an API key ("" for an empty key).

    HMAC-SHA256 keyed by a per-install salt, so a leaked fingerprint (it is
    stored with session rows) cannot be used to brute-force / verify guesses
    of the key offline.
    """
    if not api_key:
        return ""
    return hmac.new(
        salt.encode("utf-8"), api_key.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _load_or_create_salt() -> str:
    """Per-install fingerprint salt.

    ``CLIMEM_FINGERPRINT_SALT`` wins (tests/embedders). Otherwise a random
    salt is kept at ``~/.local/state/climem/fingerprint-salt`` (0o600,
    symlinks refused). Any failure yields "" — fingerprinting must never
    crash startup; an empty salt degrades to the old unsalted behaviour
    rather than breaking the proxy.
    """
    env_salt = os.getenv("CLIMEM_FINGERPRINT_SALT")
    if env_salt:
        return env_salt
    try:
        state_dir = Path(
            os.getenv("CLIMEM_STATE_DIR")
            or Path.home() / ".local" / "state" / "climem"
        )
        salt_file = state_dir / "fingerprint-salt"
        if salt_file.is_symlink():
            return ""
        if salt_file.is_file():
            return salt_file.read_text(encoding="utf-8").strip()
        state_dir.mkdir(parents=True, exist_ok=True)
        salt = secrets.token_hex(32)
        try:
            fd = os.open(salt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process created it first
            return salt_file.read_text(encoding="utf-8").strip()
        try:
            os.write(fd, (salt + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(salt_file, stat.S_IRUSR | stat.S_IWUSR)
        return salt
    except (OSError, RuntimeError):  # RuntimeError: no HOME / no pwd entry
        return ""


# Only touch the salt file when there is a key to fingerprint.
API_KEY_FINGERPRINT = (
    api_key_fingerprint(PROVIDER_API_KEY, _load_or_create_salt())
    if PROVIDER_API_KEY
    else ""
)
