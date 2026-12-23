"""Agent definitions and endpoint-URL validation.

Config paths are stored *relative* to the user's home directory and only
resolved when a command actually runs (``resolve_agent_config``), so merely
importing this module never touches ``Path.home()`` and tests/embedders can
point ``HOME`` (or pass ``home=``) at a sandbox.
"""

import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

CLIMEM_BASE_URL = "http://127.0.0.1:8000/v1"
# Claude Code appends /v1/messages to ANTHROPIC_BASE_URL itself.
CLIMEM_ROOT_URL = "http://127.0.0.1:8000"

AGENTS = {
    "opencode": {
        "name": "OpenCode",
        "handler": "opencode",
        "base_url": CLIMEM_BASE_URL,
        "config_rel": Path(".config") / "opencode" / "opencode.json",
        "format": "json",
        "supported": True,
    },
    "claude": {
        "name": "Claude Code",
        "handler": "claude",
        "base_url": CLIMEM_ROOT_URL,
        "config_rel": Path(".claude") / "settings.json",
        "format": "json",
        "supported": True,
    },
    "codex": {
        "name": "Codex CLI",
        "handler": "codex",
        "base_url": CLIMEM_BASE_URL,
        "config_rel": Path(".codex") / "config.toml",
        "format": "toml",
        "supported": True,
    },
}

# Hostnames that resolve to cloud metadata services; never a legit provider.
_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
}


def resolve_agent_config(agent: str, home: Path | None = None) -> Path:
    """Absolute config path for *agent*, resolved at call time."""
    try:
        rel = AGENTS[agent]["config_rel"]
    except KeyError:
        raise ValueError(
            f"unknown agent {agent!r}; choose one of: {', '.join(AGENTS)}"
        ) from None
    return (home if home is not None else Path.home()) / rel


def _is_loopback_host(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_base_url(url: str, field: str = "URL") -> str:
    """Validate an outbound base URL; return it stripped or raise ValueError.

    Rules (SSRF / credential-leak guardrails for user-configured endpoints):
    https anywhere, http only to loopback; no embedded credentials, query or
    fragment; no cloud-metadata / link-local / unspecified hosts. This checks
    the literal host only — it does not resolve DNS, so it cannot stop DNS
    rebinding of a public hostname.
    """
    if not isinstance(url, str):
        raise ValueError(f"{field} must be a string")
    url = url.strip()
    if not url:
        raise ValueError(f"{field} must not be empty")
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise ValueError(
            f"{field} must not contain whitespace or control characters"
        )
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises on a malformed/out-of-range port
    except ValueError as exc:
        raise ValueError(f"{field} is not a valid URL: {exc}") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError(
            f"{field} must start with https:// (http:// only for loopback)"
        )
    if parts.username or parts.password:
        raise ValueError(f"{field} must not embed credentials")
    if parts.query or parts.fragment:
        raise ValueError(f"{field} must not contain a query string or fragment")
    host = parts.hostname
    if not host:
        raise ValueError(f"{field} must include a host")
    host = host.lower()
    if host in _METADATA_HOSTS:
        raise ValueError(
            f"{field} points at a cloud metadata host, which is blocked"
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_link_local or ip.is_unspecified or ip.is_multicast):
        raise ValueError(f"{field} points at a blocked address ({host})")
    if parts.scheme == "http" and not _is_loopback_host(host):
        raise ValueError(
            f"{field} uses plain http to a non-loopback host; use https:// "
            "(http:// is only allowed for localhost/127.0.0.1/::1)"
        )
    return url
