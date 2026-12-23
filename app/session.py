"""session.py — Session lifecycle and in-memory state.

This module owns all session-global state (_session_name, current project
context, _last_activity).  Persistence is delegated to storage.py, which
this module calls for SQLite reads/writes only.
"""

import asyncio
import time
import uuid
from datetime import datetime

from . import storage as _storage
from .filter import clear_chat_log, get_chat_log, process_session
from .memory import get_dataset_name, improve_memory, store_memory
from .utils import extract_text, get_cwd, strip_control_chars

CHECK_INTERVAL_SECONDS = 30
IDLE_TIMEOUT_SECONDS = 300  # flush after 5 min idle

# ── Session identity state ────────────────────────────────────────────────────

_session_name: str | None = None
_working_directory: str | None = None
_cli_tool: str | None = None
_provider_name: str | None = None
_model: str | None = None
_api_key_fingerprint: str | None = None

_last_activity: float | None = None

# Serialises save_current_session so idle/shutdown/rotation saves cannot
# extract+store the same log twice. Recreated if the event loop changes
# (tests, embedded restarts) since a contended Lock binds to its loop.
_save_lock: asyncio.Lock | None = None
_save_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_save_lock() -> asyncio.Lock:
    global _save_lock, _save_lock_loop
    loop = asyncio.get_running_loop()
    if _save_lock is None or _save_lock_loop is not loop:
        _save_lock = asyncio.Lock()
        _save_lock_loop = loop
    return _save_lock


# ── Public accessors ──────────────────────────────────────────────────────────

def get_current_session() -> str | None:
    """Return the active session name, or None if no session is running."""
    return _session_name


def mark_activity() -> None:
    """Record the timestamp of the most recent chat activity."""
    global _last_activity
    _last_activity = time.time()


# ── Session lifecycle ─────────────────────────────────────────────────────────

def _text(value: object) -> str:
    return "" if value is None else str(value)


def start_session(
    working_directory: str,
    cli_tool: str,
    provider_name: str,
    model: str,
    api_key_fingerprint: str,
) -> None:
    """Begin a new session, persisting it to the database.

    Starting over an active session ends the previous row first (it must
    not stay "active" forever). A database failure is reported but does
    not kill the in-memory session — chat keeps working, history is lost.
    """
    global _session_name, _working_directory, _cli_tool
    global _provider_name, _model, _api_key_fingerprint, _last_activity

    if _session_name is not None:
        end_session("replaced")

    # Second-resolution timestamps collide on fast rotation; the suffix
    # keeps session_name unique so end-updates hit exactly one row.
    _session_name = (
        datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    )
    _working_directory = _text(working_directory)
    _cli_tool = _text(cli_tool)
    _provider_name = _text(provider_name)
    _model = _text(model)
    _api_key_fingerprint = _text(api_key_fingerprint)
    # A fresh session is active now; without this the idle watcher could
    # end it immediately using the previous session's stale timestamp.
    _last_activity = time.time()

    try:
        _storage.insert_session(
            session_name=_session_name,
            working_directory=_working_directory,
            cli_tool=_cli_tool,
            provider_name=_provider_name,
            model=_model,
            api_key_fingerprint=_api_key_fingerprint,
            started_at=datetime.now().isoformat(),
        )
    except Exception as exc:  # DB down/corrupt must not break chat
        print(f"[WARN] session not recorded: {strip_control_chars(exc)!r}")

    print(f"✓ Session started : {_session_name}")
    print(f"✓ Project         : {strip_control_chars(_working_directory)}")
    print(f"✓ Provider        : {strip_control_chars(_provider_name)}")
    print(f"✓ Model           : {strip_control_chars(_model)}")


def ensure_session(
    working_directory: str,
    cli_tool: str,
    provider_name: str,
    model: str,
    api_key_fingerprint: str,
) -> str | None:
    """Ensure a session exists and return a rotation reason if any parameter changed."""
    if _session_name is None:
        start_session(
            working_directory,
            cli_tool,
            provider_name,
            model,
            api_key_fingerprint,
        )
        return None

    reason = None

    if _text(working_directory) != _working_directory:
        reason = "working_directory_changed"
    elif _text(cli_tool) != _cli_tool:
        reason = "cli_tool_changed"
    elif _text(provider_name) != _provider_name:
        reason = "provider_changed"
    elif _text(model) != _model:
        reason = "model_changed"
    elif _text(api_key_fingerprint) != _api_key_fingerprint:
        reason = "api_key_changed"

    return reason


def end_session(ended_reason: str = "normal_shutdown") -> None:
    """End the current session and record it in the database.

    In-memory state is always cleared, even if the database write fails —
    a stuck "active" session would block every later rotation.
    """
    global _session_name, _working_directory, _cli_tool
    global _provider_name, _model, _api_key_fingerprint, _last_activity

    if _session_name is None:
        return

    name = _session_name
    reason = strip_control_chars(ended_reason)[:64] or "normal_shutdown"
    try:
        _storage.update_session_end(
            session_name=name,
            ended_at=datetime.now().isoformat(),
            ended_reason=reason,
        )
    except Exception as exc:
        print(f"[WARN] session end not recorded: {strip_control_chars(exc)!r}")

    print(f"✓ Session ended : {name} ({reason})")

    _session_name = None
    _working_directory = None
    _cli_tool = None
    _provider_name = None
    _model = None
    _api_key_fingerprint = None
    _last_activity = None


# ── Idle detection ────────────────────────────────────────────────────────────

async def idle_watcher() -> None:
    """Background task that ends the session after IDLE_TIMEOUT_SECONDS of inactivity.

    A failed save must not kill the watcher (it is the only thing that
    flushes idle sessions), so errors are logged and the loop continues.
    """
    global _last_activity

    while True:
        try:
            # Never sleep longer than the idle timeout itself, or the
            # effective timeout silently becomes the check interval.
            await asyncio.sleep(
                max(0.05, min(CHECK_INTERVAL_SECONDS, IDLE_TIMEOUT_SECONDS))
            )

            if _session_name is None or _last_activity is None:
                continue

            idle_for = time.time() - _last_activity
            if idle_for >= IDLE_TIMEOUT_SECONDS:
                print(f"✓ Idle for {int(idle_for)}s, ending session")
                await save_current_session("idle_timeout")
                _last_activity = None

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[WARN] idle watcher: {strip_control_chars(exc)!r}")


# ── Save & flush ──────────────────────────────────────────────────────────────

def _raw_chat(messages: list) -> str:
    lines = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = strip_control_chars(message.get("role"))[:32] or "user"
        lines.append(f"{role}: {extract_text(message.get('content', ''))}")
    return "\n".join(lines)


def _drop_saved(snapshot: list) -> None:
    """Remove exactly the saved prefix; messages added mid-save survive."""
    current = get_chat_log()
    if isinstance(current, list) and current[: len(snapshot)] == snapshot:
        del current[: len(snapshot)]
    elif not current:
        clear_chat_log()
    # If get_chat_log ever returns a copy, the prefix check fails and we
    # keep the log (a duplicate save later) rather than lose messages.


async def save_current_session(reason: str) -> None:
    """Extract facts from the session log, store them in Cognee, then end the session."""
    async with _get_save_lock():
        await _save_current_session_locked(reason)


async def _save_current_session_locked(reason: str) -> None:
    messages = list(get_chat_log() or [])

    if not messages:
        end_session(reason)
        return

    # Orphan log (previous save failed and already ended its session):
    # still extract+store it instead of silently discarding the facts.
    session_name = _session_name or (
        "recovered_" + datetime.now().strftime("%Y%m%d_%H%M%S")
    )
    # Facts belong to the session's project, not wherever cwd is now.
    working_directory = _working_directory or str(get_cwd())

    try:
        facts = process_session(
            _raw_chat(messages), working_directory, session_name,
        )
        dataset_name = get_dataset_name(working_directory)
    except Exception as exc:
        print(f"[ERROR] fact extraction failed, keeping chat log: "
              f"{strip_control_chars(exc)!r}")
        end_session(reason)
        return

    # Providers (e.g. NVIDIA NIM) intermittently reject requests with
    # transient 404/5xx. A failed save used to silently destroy the chat
    # log, losing the session's facts forever — so retry, and on final
    # failure KEEP the log around for the next save cycle instead.
    # (Facts themselves are never printed: they are private chat content.)
    max_attempts = 3
    saved = False
    for attempt in range(1, max_attempts + 1):
        try:
            await store_memory(facts, dataset_name)
            await improve_memory(dataset_name)
            saved = True
            break
        except Exception as exc:
            print(f"[WARN] memory save attempt {attempt}/{max_attempts} "
                  f"failed: {strip_control_chars(exc)!r}")
            if attempt < max_attempts:
                await asyncio.sleep(2 * attempt)

    if saved:
        _drop_saved(messages)
        print("✓ Session memory saved")
    else:
        print(f"[ERROR] Session memory NOT saved after {max_attempts} attempts "
              f"— keeping chat log; it will be retried on the next save.")
    end_session(reason)
