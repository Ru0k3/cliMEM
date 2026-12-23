"""filetree.py — Bounded, secret-aware project tree for model context.

Only names are included; contents are never read. Symlinked directories
are listed but never descended into (a link inside the project must not
leak the layout of e.g. ~/.ssh into memory), and secret-bearing files
(.env, keys, credential stores) are excluded by name.
"""

import fnmatch
import os
from pathlib import Path

from .utils import strip_control_chars

IGNORE = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    ".climem",
    "node_modules",
    "dist",
    "build",
    "target",
    ".next",
    ".idea",
    ".vscode",
    # Credential directories: never even list their contents.
    ".ssh",
    ".aws",
    ".gnupg",
    ".azure",
    ".kube",
}

# Secret-bearing file names (matched case-insensitively). Templates that
# ship no real secrets (.env.example etc.) stay visible.
_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.keystore",
    "*.jks",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "credentials",
    "credentials.*",
    "*credentials*.json",
    "secrets.*",
    "*.secret",
    "auth.json",
    ".docker/config.json",
)
_SECRET_EXEMPT = {".env.example", ".env.sample", ".env.template", ".env.dist"}

# Hard ceilings regardless of caller arguments, so a bad call cannot
# turn this into an unbounded filesystem walk.
_MAX_DEPTH_CEILING = 10
_MAX_ENTRIES_CEILING = 5_000
# Per-directory scan bound: sorting requires collecting names, so stop
# collecting a pathological directory instead of materialising it all.
_MAX_SCAN_PER_DIR = 5_000


def _is_secret(name: str) -> bool:
    lowered = name.lower()
    if lowered in _SECRET_EXEMPT:
        return False
    return any(fnmatch.fnmatchcase(lowered, pat) for pat in _SECRET_PATTERNS)


def _clamp(value: int, low: int, high: int) -> int:
    try:
        value = int(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(value, high))


def build_file_tree(
    root: Path,
    *,
    max_depth: int = 4,
    max_entries: int = 250,
) -> str:
    """
    Return a human-readable project tree.

    Only names are included.
    File contents are never read.

    The tree is intentionally limited so very large repositories
    don't consume the model's context window.
    """
    max_depth = _clamp(max_depth, 0, _MAX_DEPTH_CEILING)
    max_entries = _clamp(max_entries, 0, _MAX_ENTRIES_CEILING)

    root = Path(root)
    label = strip_control_chars(root.name or str(root))[:255]
    if not root.is_dir():
        return f"{label} (not found)"

    lines = [label]
    state = {"entries": 0, "truncated": False}

    _walk(
        directory=root,
        prefix="",
        lines=lines,
        depth=0,
        max_depth=max_depth,
        max_entries=max_entries,
        state=state,
    )

    if state["truncated"] or state["entries"] >= max_entries:
        lines.append("... (tree truncated)")

    return "\n".join(lines)


def _walk(
    directory: Path,
    prefix: str,
    lines: list[str],
    depth: int,
    max_depth: int,
    max_entries: int,
    state: dict,
):
    if depth >= max_depth or state["entries"] >= max_entries:
        return

    entries: list[os.DirEntry] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.lower() in IGNORE or _is_secret(entry.name):
                    continue
                if len(entries) >= _MAX_SCAN_PER_DIR:
                    state["truncated"] = True
                    break
                entries.append(entry)
    except OSError:
        return

    # Directories first, then files, alphabetical within each group.
    # follow_symlinks=False: a symlink is listed as a leaf, never walked.
    def sort_key(entry: os.DirEntry):
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            is_dir = False
        return (not is_dir, entry.name.lower())

    entries.sort(key=sort_key)

    for index, entry in enumerate(entries):
        if state["entries"] >= max_entries:
            state["truncated"] = True
            return

        last = index == len(entries) - 1
        branch = "└── " if last else "├── "
        # A crafted filename must not inject extra tree lines / ANSI.
        name = strip_control_chars(entry.name)[:255]
        lines.append(prefix + branch + name)
        state["entries"] += 1

        try:
            is_real_dir = entry.is_dir(follow_symlinks=False)
        except OSError:
            is_real_dir = False
        if is_real_dir:
            extension = "    " if last else "│   "
            _walk(
                directory=Path(entry.path),
                prefix=prefix + extension,
                lines=lines,
                depth=depth + 1,
                max_depth=max_depth,
                max_entries=max_entries,
                state=state,
            )
