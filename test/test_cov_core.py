"""Lane5 core/session/storage audit tests. Tmp dirs only; no network.

app.session/app.main import app.memory (-> cognee) and app.proxy; when
cognee is not installed those two modules are stubbed just long enough
to import, then sys.modules is restored.
"""

import asyncio
import os
import stat
import sys
import threading
import types

import pytest

from app import display, filetree, storage, utils


def _import_with_stubs(name):
    try:
        __import__(name)
        return sys.modules[name]
    except ModuleNotFoundError:
        pass
    saved = {}
    stubs = {}

    memory = types.ModuleType("app.memory")
    memory.ensure_cognee_connection = lambda: asyncio.sleep(0)
    memory.get_dataset_name = lambda wd: f"ds:{wd}"
    memory.store_memory = lambda facts, ds: asyncio.sleep(0)
    memory.improve_memory = lambda ds: asyncio.sleep(0)
    stubs["app.memory"] = memory

    cognee = types.ModuleType("cognee")
    cognee.run_migrations = lambda: asyncio.sleep(0)
    stubs["cognee"] = cognee

    from fastapi import APIRouter

    proxy = types.ModuleType("app.proxy")
    proxy.router = APIRouter()
    stubs["app.proxy"] = proxy

    for key, mod in stubs.items():
        saved[key] = sys.modules.get(key)
        sys.modules[key] = mod
    try:
        __import__(name)
        return sys.modules[name]
    finally:
        for key, old in saved.items():
            if old is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = old


session = _import_with_stubs("app.session")
main = _import_with_stubs("app.main")


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "APP_DIR", tmp_path / ".climem")
    monkeypatch.setattr(storage, "DATABASE", tmp_path / ".climem" / "sessions.db")
    storage.close_database()
    storage.init_database()
    yield tmp_path / ".climem"
    storage.close_database()


class FakeStorage:
    def __init__(self):
        self.inserted = []
        self.ended = []
        self.fail = False

    def insert_session(self, **kw):
        if self.fail:
            raise RuntimeError("db down")
        self.inserted.append(kw)

    def update_session_end(self, **kw):
        if self.fail:
            raise RuntimeError("db down")
        self.ended.append(kw)


@pytest.fixture
def sess(monkeypatch):
    fake = FakeStorage()
    monkeypatch.setattr(session, "_storage", fake)
    for attr in ("_session_name", "_working_directory", "_cli_tool",
                 "_provider_name", "_model", "_api_key_fingerprint",
                 "_last_activity"):
        monkeypatch.setattr(session, attr, None)
    log = []
    monkeypatch.setattr(session, "get_chat_log", lambda: log)
    monkeypatch.setattr(session, "clear_chat_log", log.clear)
    monkeypatch.setattr(
        session, "process_session",
        lambda raw, wd, name: [{"text": raw, "wd": wd, "name": name}],
    )
    monkeypatch.setattr(session, "get_dataset_name", lambda wd: f"ds:{wd}")
    stored = []

    async def store(facts, ds):
        stored.append((facts, ds))

    async def improve(ds):
        pass

    monkeypatch.setattr(session, "store_memory", store)
    monkeypatch.setattr(session, "improve_memory", improve)
    return types.SimpleNamespace(fake=fake, log=log, stored=stored)


def start(sess, **over):
    kw = dict(working_directory="/proj", cli_tool="claude",
              provider_name="p", model="m", api_key_fingerprint="fp")
    kw.update(over)
    session.start_session(**kw)
    return kw


# ── storage ───────────────────────────────────────────────────────────────────

def _insert(name="s1", **over):
    kw = dict(session_name=name, working_directory="/p", cli_tool="c",
              provider_name="p", model="m", api_key_fingerprint="fp",
              started_at="2026-01-01T00:00:00")
    kw.update(over)
    storage.insert_session(**kw)


def test_storage_roundtrip_and_injection_is_data(db):
    evil = "x'); DROP TABLE sessions;--"
    _insert(model=evil, working_directory="/p\x1b[31m")
    rows = storage.get_recent_sessions()
    assert len(rows) == 1 and rows[0][4] == evil
    _insert("s2")  # table survived
    assert len(storage.get_recent_sessions()) == 2


def test_storage_wal_and_private_perms(db):
    mode = storage.connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"
    if os.name == "posix":
        assert stat.S_IMODE(db.stat().st_mode) == 0o700
        assert stat.S_IMODE((db / "sessions.db").stat().st_mode) == 0o600


def test_storage_corrupt_db_quarantined_and_recreated(tmp_path, monkeypatch):
    app_dir = tmp_path / ".climem"
    app_dir.mkdir()
    (app_dir / "sessions.db").write_bytes(b"not a database" * 64)
    monkeypatch.setattr(storage, "APP_DIR", app_dir)
    monkeypatch.setattr(storage, "DATABASE", app_dir / "sessions.db")
    storage.close_database()
    storage.init_database()
    try:
        _insert()
        assert len(storage.get_recent_sessions()) == 1
        quarantined = list(app_dir.glob("sessions.db.corrupt-*"))
        assert quarantined and quarantined[0].read_bytes().startswith(b"not a")
    finally:
        storage.close_database()


def test_storage_limit_clamped(db):
    for i in range(3):
        _insert(f"s{i}", started_at=f"2026-01-0{i + 1}T00:00:00")
    assert storage.get_recent_sessions(limit=-1) == []  # not "unlimited"
    assert storage.get_recent_sessions(limit=0) == []
    assert len(storage.get_recent_sessions(limit=10**9)) == 3
    assert len(storage.get_recent_sessions(limit="bogus")) == 3


def test_storage_no_connection_is_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "APP_DIR", tmp_path / "x")
    monkeypatch.setattr(storage, "DATABASE", tmp_path / "x" / "s.db")
    storage.close_database()
    _insert()  # must not raise
    storage.update_session_end("s", "t", "r")
    assert storage.get_recent_sessions() == []
    storage.close_database()  # idempotent


def test_storage_update_end_only_newest_open_duplicate(db):
    _insert("dup", started_at="2026-01-01T00:00:00")
    _insert("dup", started_at="2026-01-02T00:00:00")
    storage.update_session_end("dup", "2026-01-03T00:00:00", "idle_timeout")
    rows = storage.get_recent_sessions()
    assert rows[0][7] == "idle_timeout" and rows[1][7] is None


def test_storage_concurrent_inserts_and_reinit(db):
    threads = [threading.Thread(target=_insert, args=(f"t{i}",))
               for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(storage.get_recent_sessions(limit=100)) == 20
    storage.init_database()  # re-init must not leak/crash or lose data
    assert len(storage.get_recent_sessions(limit=100)) == 20


def test_storage_none_fields_coerced(db):
    _insert(model=None, cli_tool=None)
    assert storage.get_recent_sessions()[0][4] == ""


# ── session lifecycle ─────────────────────────────────────────────────────────

def test_session_names_unique_and_replace_ends_previous(sess):
    start(sess)
    first = session.get_current_session()
    start(sess)
    assert session.get_current_session() != first
    assert sess.fake.ended[0]["session_name"] == first
    assert sess.fake.ended[0]["ended_reason"] == "replaced"


def test_session_db_failure_does_not_wedge_state(sess):
    sess.fake.fail = True
    start(sess)  # must not raise
    assert session.get_current_session() is not None
    session.end_session()
    assert session.get_current_session() is None
    assert session._last_activity is None


def test_ensure_session_rotation_reasons(sess):
    kw = start(sess)
    assert session.ensure_session(**kw) is None
    assert session.ensure_session(**{**kw, "model": "m2"}) == "model_changed"
    assert session.ensure_session(
        **{**kw, "working_directory": "/other"}) == "working_directory_changed"
    assert session.ensure_session(**{**kw, "model": None}) == "model_changed"


def test_start_sets_activity_so_idle_cannot_kill_new_session(sess):
    start(sess)
    assert session._last_activity is not None


def test_save_success_drops_only_snapshot(sess, monkeypatch):
    start(sess)
    sess.log.append({"role": "user", "content": "hello"})

    async def store(facts, ds):
        sess.log.append({"role": "assistant", "content": "late reply"})

    monkeypatch.setattr(session, "store_memory", store)
    asyncio.run(session.save_current_session("idle_timeout"))
    assert sess.log == [{"role": "assistant", "content": "late reply"}]
    assert session.get_current_session() is None


def test_save_failure_keeps_log_then_orphan_recovery(sess, monkeypatch):
    start(sess)
    sess.log.append({"role": "user", "content": "keep me"})
    calls = {"n": 0}

    async def failing(facts, ds):
        calls["n"] += 1
        raise RuntimeError("provider 503")

    monkeypatch.setattr(session, "store_memory", failing)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(session.asyncio, "sleep", lambda s: real_sleep(0))
    asyncio.run(session.save_current_session("idle_timeout"))
    assert calls["n"] == 3
    assert len(sess.log) == 1  # kept for retry, session ended
    assert session.get_current_session() is None

    # Next save with no active session must store, not discard.
    async def ok(facts, ds):
        sess.stored.append((facts, ds))

    monkeypatch.setattr(session, "store_memory", ok)
    asyncio.run(session.save_current_session("normal_shutdown"))
    assert sess.log == [] and len(sess.stored) == 1
    assert sess.stored[0][0][0]["name"].startswith("recovered_")


def test_save_extraction_failure_keeps_log(sess, monkeypatch):
    start(sess)
    sess.log.append({"role": "user", "content": "x"})

    def boom(raw, wd, name):
        raise ValueError("bad log")

    monkeypatch.setattr(session, "process_session", boom)
    asyncio.run(session.save_current_session("idle_timeout"))
    assert len(sess.log) == 1
    assert session.get_current_session() is None


def test_save_malformed_messages_and_dataset_from_session_wd(sess):
    start(sess, working_directory="/session/proj")
    sess.log.extend([
        {"role": "user", "content": [{"type": "text", "text": "part text"}]},
        {"content": "no role"},
        "not a dict",
        {"role": "assistant", "content": None},
    ])
    asyncio.run(session.save_current_session("idle_timeout"))
    facts, ds = sess.stored[0]
    assert ds == "ds:/session/proj"
    assert "part text" in facts[0]["text"] and "no role" in facts[0]["text"]


def test_concurrent_saves_store_once(sess, monkeypatch):
    start(sess)
    sess.log.append({"role": "user", "content": "x"})
    count = {"n": 0}

    async def store(facts, ds):
        count["n"] += 1
        await asyncio.sleep(0.01)

    monkeypatch.setattr(session, "store_memory", store)

    async def both():
        await asyncio.gather(
            session.save_current_session("idle_timeout"),
            session.save_current_session("normal_shutdown"),
        )

    asyncio.run(both())
    assert count["n"] == 1


def test_idle_watcher_survives_save_error_and_cancels(sess, monkeypatch):
    start(sess)
    session._last_activity = 0  # long idle
    monkeypatch.setattr(session, "CHECK_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(session, "IDLE_TIMEOUT_SECONDS", 0.01)
    attempts = {"n": 0}

    async def flaky(reason):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("boom")
        session.end_session(reason)

    monkeypatch.setattr(session, "save_current_session", flaky)

    async def run():
        task = asyncio.create_task(session.idle_watcher())
        await asyncio.sleep(0.15)
        assert not task.done()  # error did not kill the watcher
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert attempts["n"] >= 2


# ── filetree ──────────────────────────────────────────────────────────────────

def test_filetree_excludes_secrets_keeps_templates(tmp_path):
    for name in (".env", ".env.local", "key.pem", "id_rsa", "id_rsa.pub",
                 "credentials.json", "app.key", ".npmrc", "secrets.yaml",
                 ".env.example", "main.py"):
        (tmp_path / name).write_text("x")
    tree = filetree.build_file_tree(tmp_path)
    for hidden in (".env.local", "key.pem", "id_rsa", "credentials.json",
                   "app.key", ".npmrc", "secrets.yaml"):
        assert hidden not in tree
    assert ".env.example" in tree and "main.py" in tree
    assert "\n├── .env\n" not in tree and "└── .env\n" not in tree


def test_filetree_symlink_dir_not_descended(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret_layout.txt").write_text("x")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "real.py").write_text("x")
    try:
        (proj / "linkdir").symlink_to(outside, target_is_directory=True)
        (proj / "linkfile").symlink_to(outside / "secret_layout.txt")
    except OSError:
        pytest.skip("symlinks unavailable")
    tree = filetree.build_file_tree(proj)
    assert "linkdir" in tree and "real.py" in tree
    assert "secret_layout" not in tree


def test_filetree_caps_and_missing_root(tmp_path):
    for i in range(20):
        (tmp_path / f"f{i:02}.py").write_text("x")
    tree = filetree.build_file_tree(tmp_path, max_entries=5)
    assert "truncated" in tree
    assert tree.count(".py") == 5
    assert filetree.build_file_tree(tmp_path, max_entries=-3).count(".py") == 0
    assert "not found" in filetree.build_file_tree(tmp_path / "nope")
    deep = tmp_path
    for i in range(15):
        deep = deep / f"d{i}"
        deep.mkdir()
    (deep / "bottom.py").write_text("x")
    assert "bottom.py" not in filetree.build_file_tree(
        tmp_path, max_depth=10**9)  # clamped to ceiling


def test_filetree_hostile_names_sanitized(tmp_path):
    (tmp_path / "evil\x1b[31mred.py").write_text("x")
    (tmp_path / ".SSH").mkdir()
    (tmp_path / ".SSH" / "inside.txt").write_text("x")
    tree = filetree.build_file_tree(tmp_path)
    assert "\x1b" not in tree
    assert "inside.txt" not in tree


# ── display terminal injection ────────────────────────────────────────────────

EVIL = "x\x1b[2J\x1b]8;;http://evil\x07link\rFAKE LINE\nnext\u202e"


def test_banner_strips_injection():
    out = display.render_banner(
        version=EVIL, provider_name=EVIL, provider_base_url=EVIL,
        model_proxy=EVIL, host=EVIL, port=8000, cli_tool=EVIL,
        extra_lines=[EVIL],
    )
    assert "\x1b[2J" not in out and "\x1b]8" not in out
    assert "\r" not in out and "\u202e" not in out
    assert "\nnext" not in out


def test_history_table_malformed_and_injection():
    rows = [
        ("s\x1b[31m1", "/proj\x1b[2J", "cli", "p", "m" * 500,
         "2026-01-01", "not-a-date\x1b[31m", EVIL),
        (None, None, None, None, None, None, None, None),
        ("only-one-field",),
        ("s2", "/p2", "cli", "p", "m", None,
         "2999-01-01T00:00:00+00:00", "idle_timeout"),  # tz-aware, future
    ]
    out = display.render_history_table(rows)
    assert "\x1b[2J" not in out and "\r" not in out and "\u202e" not in out
    assert "m" * 500 not in out  # cell capped
    assert "now" in out
    assert display.render_history_table([])


def test_display_helpers_edges(monkeypatch):
    assert display._shorten("abcdef", 3) == "abc"
    assert display._shorten("abcdef", 0) == ""
    assert display._shorten(None, 5) == ""
    monkeypatch.setenv("NO_COLOR", "")
    assert display._supports_color() is False
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("FORCE_COLOR", "0")
    assert display._supports_color() is False
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert display._supports_color() is True


# ── utils ─────────────────────────────────────────────────────────────────────

def test_extract_text_robust():
    assert utils.extract_text("a") == "a"
    assert utils.extract_text(None) == ""
    assert utils.extract_text([{"type": "text", "text": 42}, "b",
                               {"type": "image_url", "image_url": {}}]) == "b"
    nested = [{"type": "tool_result",
               "content": [{"type": "text", "text": "deep"}]}]
    assert utils.extract_text(nested) == "deep"
    deep = cur = []
    for _ in range(50):
        nxt = []
        cur.append({"content": nxt})
        cur = nxt
    cur.append("bottom")
    assert utils.extract_text(deep) == ""  # depth-capped, no recursion error


def test_compile_boundary_empty_never_matches():
    assert utils.compile_boundary_pattern([]).search("anything") is None
    assert utils.compile_boundary_pattern(["", "  ", None]).search("x") is None
    assert utils.compile_boundary_pattern(["cat"]).search("a cat!") is not None


def test_utils_misc_edges(monkeypatch):
    assert utils.collapse_whitespace(None) == ""
    assert utils.collapse_whitespace("a  \t b") == "a b"
    cleaned = utils.strip_control_chars("a\x1b[31mb\nc\u202ed\u200d")
    assert cleaned == "a[31mb cd\u200d"
    assert utils.strip_control_chars(None) == ""

    def boom():
        raise FileNotFoundError("cwd deleted")

    monkeypatch.setattr(utils.Path, "cwd", staticmethod(boom))
    assert utils.get_cwd() == utils.Path.home()


# ── main /chat-log privacy ────────────────────────────────────────────────────

def test_chat_log_endpoint_loopback_only():
    from fastapi.testclient import TestClient

    local = TestClient(main.app, raise_server_exceptions=False)
    assert local.get("/chat-log").status_code == 200
    assert local.get("/").status_code == 200

    remote = TestClient(main.app, client=("203.0.113.9", 1234),
                        raise_server_exceptions=False)
    assert remote.get("/chat-log").status_code == 403
