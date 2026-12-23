"""utils.py — Shared utility functions for CliMEM."""

import re
import unicodedata
from pathlib import Path


def get_cwd() -> Path:
    """Return the current working directory as a Path.

    Centralizes ``Path.cwd()`` calls so the codebase uses a single
    import source, making mocking for tests straightforward.

    If the process cwd was deleted underneath us, ``Path.cwd()`` raises
    ``FileNotFoundError``; fall back to the home directory rather than
    crashing the request/save path.
    """
    try:
        return Path.cwd()
    except OSError:
        return Path.home()


# ─── Terminal safety ───────────────────────────────────────────────────────────

# ZWNJ/ZWJ are format chars but legitimate in Indic text and emoji
# sequences; every other Cc/Cf char (ESC, BEL, bidi overrides, ...) is
# stripped so untrusted text cannot inject terminal escape sequences.
_KEEP_FORMAT = {"\u200c", "\u200d"}


def strip_control_chars(text: object) -> str:
    """Return *text* as a single line with control/format chars removed.

    Newlines/tabs become spaces; ESC and other control characters are
    dropped, so the result is safe to print to a terminal or embed in a
    line-oriented structure (tree, table, log line).
    """
    if text is None:
        return ""
    out = []
    for ch in str(text):
        if ch in "\n\r\t":
            out.append(" ")
        elif ch in _KEEP_FORMAT or unicodedata.category(ch) not in ("Cc", "Cf"):
            out.append(ch)
    return "".join(out)


# ─── Regex helpers (shared by cues.py and parsers.py) ──────────────────────────

_NEVER_MATCH = re.compile(r"[^\s\S]")


def compile_boundary_pattern(words: list[str]) -> re.Pattern:
    """Join word/phrase fragments into a compiled ``\\b(?:...)\\b`` pattern.

    Each fragment can contain regex constructs (e.g. ``(?:\\s+to)?``) —
    they are joined verbatim, not escaped.

    Empty/blank fragments are dropped; with no usable fragment the
    pattern matches nothing (``\\b(?:)\\b`` would match everywhere).
    """
    fragments = [w for w in (words or []) if isinstance(w, str) and w.strip()]
    if not fragments:
        return _NEVER_MATCH
    return re.compile(
        r"\b(?:" + "|".join(fragments) + r")\b", re.IGNORECASE,
    )


# ─── Content extraction (shared by memory.py and parsers.py) ──────────────────

_MAX_PARTS = 10_000
_MAX_DEPTH = 5


def extract_text(content: str | list) -> str:
    """Normalize OpenAI-style message content into plain text.

    Some clients (e.g. OpenCode) send content as a list of parts like
    ``[{"type": "text", "text": "..."}]`` or a mix of strings and dicts,
    instead of a plain string. Nested ``content`` lists (tool results)
    are flattened; non-text parts and non-string text values are ignored
    rather than crashing the join.
    """
    return _extract_text(content, depth=0)


def _extract_text(content: object, depth: int) -> str:
    if isinstance(content, str):
        return content
    if depth > _MAX_DEPTH or not isinstance(content, list):
        return ""

    parts: list[str] = []
    for part in content[:_MAX_PARTS]:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and part.get("type") in (None, "text"):
                parts.append(text)
            elif isinstance(part.get("content"), (str, list)):
                parts.append(_extract_text(part["content"], depth + 1))
    return " ".join(p for p in parts if p)


# ─── Whitespace (shared by parsers.py, cues.py, filter.py) ────────────────────

_WHITESPACE_RE = re.compile(r"[ \t]{2,}")


def collapse_whitespace(text: str) -> str:
    """Collapse runs of 2+ spaces/tabs into a single space, then strip."""
    if not text:
        return ""
    return _WHITESPACE_RE.sub(" ", str(text)).strip()
