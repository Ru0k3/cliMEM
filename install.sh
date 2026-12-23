#!/usr/bin/env bash
# cliMEM installer — sets up a venv, installs cliMEM, and puts `climem`
# on your PATH via ~/.local/bin (no venv activation needed afterwards).
#
# Usage:  ./install.sh [--force]
#   --force   replace a foreign ~/.local/bin/climem and/or recreate a
#             broken venv (a venv is only deleted if it really looks like
#             one, i.e. it contains pyvenv.cfg).
#
# Overrides (mainly for tests): CLIMEM_VENV_DIR, CLIMEM_BIN_DIR,
# CLIMEM_SKIP_PIP=1 (skip dependency installation; venv must already work).
set -euo pipefail

FORCE=0
for arg in "$@"; do
    case "$arg" in
        --force) FORCE=1 ;;
        -h|--help)
            echo "Usage: ./install.sh [--force]"
            echo "  --force  replace a foreign ~/.local/bin/climem / recreate a broken venv"
            exit 0
            ;;
        *)
            echo "ERROR: unknown argument: $arg (try --help)" >&2
            exit 2
            ;;
    esac
done

if [ -z "${HOME:-}" ]; then
    echo "ERROR: HOME is not set, so cliMEM cannot find ~/.local/bin." >&2
    echo "       Set HOME to your home directory and re-run ./install.sh" >&2
    exit 1
fi
if [ ! -d "$HOME" ]; then
    echo "ERROR: HOME=$HOME does not exist or is not a directory." >&2
    exit 1
fi

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")"
REPO_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd)"
VENV_DIR="${CLIMEM_VENV_DIR:-$REPO_DIR/.venv}"
BIN_DIR="${CLIMEM_BIN_DIR:-$HOME/.local/bin}"
LINK_PATH="$BIN_DIR/climem"
TARGET_PATH="$VENV_DIR/bin/climem"

# Fail fast on a symlinked .env before doing any install work.
if [ -L "$REPO_DIR/.env" ]; then
    echo "ERROR: $REPO_DIR/.env is a symlink; refusing to write secrets through it." >&2
    echo "       Replace it with a regular file and re-run." >&2
    exit 1
fi

echo "==> Installing cliMEM from $REPO_DIR"

# 1 ── Python 3.10+
if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 not found. Install Python 3.10 or newer first." >&2
    exit 1
fi

check_python() {  # $1 = interpreter, $2 = label
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null
}
if ! check_python python3; then
    echo "ERROR: Python >= 3.10 required (found $(python3 --version 2>&1))." >&2
    exit 1
fi

# 2 ── venv module availability (missing python3-venv is the #1 setup failure)
if ! python3 -c "import ensurepip" >/dev/null 2>&1; then
    echo "ERROR: your Python is missing the venv/ensurepip module." >&2
    echo "       Debian/Ubuntu:  sudo apt install python3-venv python3-pip" >&2
    echo "       Fedora:         sudo dnf install python3-pip" >&2
    echo "       Arch:           sudo pacman -S python-pip" >&2
    exit 1
fi

# 3 ── create or verify the venv (never silently reuse a broken one)
venv_ok() {
    [ -f "$VENV_DIR/pyvenv.cfg" ] &&
        [ -x "$VENV_DIR/bin/python" ] &&
        check_python "$VENV_DIR/bin/python" &&
        "$VENV_DIR/bin/python" -c \
            'import sys; raise SystemExit(0 if sys.prefix != sys.base_prefix else 1)' \
            >/dev/null 2>&1
}
if [ -e "$VENV_DIR" ] || [ -L "$VENV_DIR" ]; then
    if venv_ok; then
        echo "==> Reusing existing venv at $VENV_DIR"
    elif [ "$FORCE" -eq 1 ] && [ -f "$VENV_DIR/pyvenv.cfg" ] && [ ! -L "$VENV_DIR" ]; then
        echo "==> Existing venv at $VENV_DIR is broken; recreating (--force)"
        rm -rf "$VENV_DIR"
        python3 -m venv "$VENV_DIR"
    else
        echo "ERROR: $VENV_DIR exists but is not a working Python venv" >&2
        echo "       (missing pyvenv.cfg, or bin/python is missing/broken/too old)." >&2
        echo "       Move it aside, or re-run with --force to recreate it" >&2
        echo "       (--force only deletes it if it contains pyvenv.cfg)." >&2
        exit 1
    fi
else
    echo "==> Creating virtual environment at $VENV_DIR"
    python3 -m venv "$VENV_DIR"
fi
if ! venv_ok; then
    echo "ERROR: venv at $VENV_DIR still does not work after creation." >&2
    exit 1
fi

# 4 ── install project + dependencies into the venv
if [ "${CLIMEM_SKIP_PIP:-0}" = "1" ]; then
    echo "==> Skipping dependency installation (CLIMEM_SKIP_PIP=1)"
else
    echo "==> Installing dependencies (this can take a few minutes)"
    "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --upgrade pip >/dev/null
    "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -r "$REPO_DIR/requirements.txt"
    "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -e "$REPO_DIR"
fi

# The entry point must really exist before we link to it — a dangling
# symlink that "installed successfully" helps nobody.
if [ ! -x "$TARGET_PATH" ]; then
    echo "ERROR: $TARGET_PATH does not exist or is not executable after install." >&2
    echo "       The package install did not produce the climem entry point." >&2
    exit 1
fi

# 5 ── expose `climem` outside the venv, without clobbering someone else's
mkdir -p "$BIN_DIR"
CREATED_LINK=0
if [ -L "$LINK_PATH" ]; then
    EXISTING_TARGET="$(readlink "$LINK_PATH")"
    if [ "$EXISTING_TARGET" = "$TARGET_PATH" ]; then
        echo "==> $LINK_PATH already points at this install"
    elif [ "$FORCE" -eq 1 ]; then
        echo "==> Replacing symlink $LINK_PATH -> $EXISTING_TARGET (--force)"
        ln -sfn "$TARGET_PATH" "$LINK_PATH"
        CREATED_LINK=1
    else
        echo "ERROR: $LINK_PATH is a symlink to $EXISTING_TARGET, not this install." >&2
        echo "       Refusing to clobber it. Remove it, or re-run with --force." >&2
        exit 1
    fi
elif [ -e "$LINK_PATH" ]; then
    if [ -d "$LINK_PATH" ]; then
        echo "ERROR: $LINK_PATH is a directory; refusing to touch it." >&2
        exit 1
    elif [ "$FORCE" -eq 1 ]; then
        echo "==> Replacing existing file $LINK_PATH (--force)"
        rm -f "$LINK_PATH"
        ln -s "$TARGET_PATH" "$LINK_PATH"
        CREATED_LINK=1
    else
        echo "ERROR: $LINK_PATH already exists and is not cliMEM's symlink." >&2
        echo "       Refusing to clobber it. Move it aside, or re-run with --force." >&2
        exit 1
    fi
else
    ln -s "$TARGET_PATH" "$LINK_PATH"
    CREATED_LINK=1
    echo "==> Linked climem -> $LINK_PATH"
fi

# Verify the linked command actually runs.
if ! "$LINK_PATH" --version >/dev/null 2>&1; then
    echo "ERROR: $LINK_PATH --version failed; the install is not usable." >&2
    if [ "$CREATED_LINK" -eq 1 ]; then
        rm -f "$LINK_PATH"
        echo "       Removed the broken link." >&2
    fi
    exit 1
fi
echo "==> Verified: $("$LINK_PATH" --version)"

case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *)
        echo ""
        echo "NOTE: $BIN_DIR is not on your PATH."
        echo "      Add this to your shell config (~/.bashrc, ~/.zshrc or fish: config.fish):"
        echo "          fish:   fish_add_path ~/.local/bin"
        echo "          bash/zsh:  export PATH=\"\$HOME/.local/bin:\$PATH\""
        ;;
esac

# 6 ── .env bootstrap (holds secrets: mode 600, never through a symlink)
ENV_PATH="$REPO_DIR/.env"
if [ -L "$ENV_PATH" ]; then
    echo "ERROR: $ENV_PATH is a symlink; refusing to write secrets through it." >&2
    echo "       Replace it with a regular file and re-run." >&2
    exit 1
elif [ -e "$ENV_PATH" ]; then
    if [ ! -f "$ENV_PATH" ]; then
        echo "ERROR: $ENV_PATH exists but is not a regular file." >&2
        exit 1
    fi
    chmod 600 "$ENV_PATH"
    echo "==> Existing .env left untouched (permissions tightened to 600)"
else
    if [ ! -f "$REPO_DIR/.env.example" ]; then
        echo "ERROR: $REPO_DIR/.env.example is missing; cannot create .env." >&2
        exit 1
    fi
    ( umask 077 && cp "$REPO_DIR/.env.example" "$ENV_PATH" )
    chmod 600 "$ENV_PATH"
    echo "==> Created .env from .env.example (mode 600)"
    echo ""
    echo "NEXT STEP (required): run 'climem setup' for guided configuration,"
    echo "or edit $ENV_PATH and set PROVIDER_API_KEY yourself."
fi

echo ""
echo "cliMEM installed. Quick start:"
echo "    climem setup                 # guided first-time setup"
echo "    climem start                 # terminal 1 — the memory proxy"
echo "    climem configure opencode    # terminal 2 — route your agent (or: claude / codex)"
echo "    <use your agent normally>    # memory just works"
