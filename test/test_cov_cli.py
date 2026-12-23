"""Lane-4 tests: CLI / config / agents / install.

Everything runs against tmp dirs / a sandbox HOME. app.config is only ever
imported in subprocesses with a controlled environment, so no real .env,
agent config, or salt file is ever touched.
"""

import hashlib
import hmac
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import cli  # noqa: E402
from app.agent_handlers import claude, codex, opencode  # noqa: E402
from app.agent_handlers._utils import ConfigError  # noqa: E402
from app.agents import AGENTS, resolve_agent_config, validate_base_url  # noqa: E402

BASE = "http://127.0.0.1:8000/v1"


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://integrate.api.nvidia.com/v1",
    "https://api.openai.com/v1",
    "http://127.0.0.1:8000/v1",
    "http://localhost:11434/v1",
    "http://[::1]:8000/v1",
    "https://192.168.1.10:8443/v1",
])
def test_validate_base_url_accepts(url):
    assert validate_base_url(url) == url


@pytest.mark.parametrize("url", [
    "",
    "ftp://example.com/v1",
    "http://example.com/v1",                    # plain http, non-loopback
    "http://192.168.1.10/v1",                   # plain http, LAN
    "https://user:pass@example.com/v1",         # embedded credentials
    "https://example.com/v1#frag",
    "https://example.com/v1?key=1",
    "https://169.254.169.254/latest/meta-data",  # cloud metadata IP
    "http://metadata.google.internal/computeMetadata/v1",
    "https://[fe80::1]/v1",                     # link-local
    "https://0.0.0.0/v1",
    "https://exa mple.com/v1",
    "https://example.com:99999/v1",
    "example.com/v1",
])
def test_validate_base_url_rejects(url):
    with pytest.raises(ValueError):
        validate_base_url(url, "PROVIDER_BASE_URL")


# ---------------------------------------------------------------------------
# agents: lazy paths
# ---------------------------------------------------------------------------

def test_agent_paths_are_relative_until_resolved(tmp_path):
    for info in AGENTS.values():
        assert not info["config_rel"].is_absolute()
    assert resolve_agent_config("claude", home=tmp_path) == (
        tmp_path / ".claude" / "settings.json"
    )
    with pytest.raises(ValueError):
        resolve_agent_config("nope", home=tmp_path)


def test_agent_path_uses_home_at_call_time(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert resolve_agent_config("codex") == tmp_path / ".codex" / "config.toml"


# ---------------------------------------------------------------------------
# handler backup lifecycle (shared behaviour, exercised via claude/opencode)
# ---------------------------------------------------------------------------

HANDLER_CASES = [
    (claude, "settings.json", '{"env": {"ANTHROPIC_BASE_URL": "https://old.example"}}\n'),
    (opencode, "opencode.json", '{"model": "other/model"}\n'),
    (codex, "config.toml", 'openai_base_url = "https://old.example/v1"\n'),
]


@pytest.mark.parametrize("handler,name,original", HANDLER_CASES)
def test_absent_config_configure_then_restore_removes_it(tmp_path, handler, name, original):
    cfg = tmp_path / name
    handler.configure(cfg, BASE)
    assert cfg.exists()
    marker = tmp_path / (name + ".bak.absent")
    assert marker.exists() and not (tmp_path / (name + ".bak")).exists()
    notes = handler.restore(cfg)
    assert not cfg.exists() and not marker.exists()
    assert notes
    with pytest.raises(FileNotFoundError):
        handler.restore(cfg)


@pytest.mark.parametrize("handler,name,original", HANDLER_CASES)
def test_existing_config_roundtrip_exact_bytes_and_mode(tmp_path, handler, name, original):
    cfg = tmp_path / name
    cfg.write_text(original)
    os.chmod(cfg, 0o640)
    handler.configure(cfg, BASE)
    assert mode_of(cfg) == 0o640  # mode preserved through atomic write
    assert (tmp_path / (name + ".bak")).read_text() == original
    handler.restore(cfg)
    assert cfg.read_text() == original
    assert mode_of(cfg) == 0o640
    assert not (tmp_path / (name + ".bak")).exists()  # backup consumed


@pytest.mark.parametrize("handler,name,original", HANDLER_CASES)
def test_restore_edit_configure_takes_fresh_backup(tmp_path, handler, name, original):
    """Regression: a stale .bak must not resurrect pre-edit content."""
    cfg = tmp_path / name
    cfg.write_text(original)
    handler.configure(cfg, BASE)
    handler.restore(cfg)
    edited = original.replace("old.example", "edited.example").replace(
        "other/model", "edited/model"
    )
    cfg.write_text(edited)
    handler.configure(cfg, BASE)
    handler.restore(cfg)
    assert cfg.read_text() == edited


@pytest.mark.parametrize("handler,name,original", HANDLER_CASES)
def test_reconfigure_keeps_original_backup(tmp_path, handler, name, original):
    cfg = tmp_path / name
    cfg.write_text(original)
    handler.configure(cfg, BASE)
    handler.configure(cfg, BASE)  # idempotent re-run
    handler.restore(cfg)
    assert cfg.read_text() == original


@pytest.mark.parametrize("handler,name,original", HANDLER_CASES)
def test_symlinked_config_refused_target_untouched(tmp_path, handler, name, original):
    target = tmp_path / "elsewhere"
    target.write_text(original)
    cfg = tmp_path / name
    cfg.symlink_to(target)
    with pytest.raises(ConfigError):
        handler.configure(cfg, BASE)
    assert target.read_text() == original


def test_symlinked_backup_refused(tmp_path):
    cfg = tmp_path / "settings.json"
    cfg.write_text("{}\n")
    (tmp_path / "settings.json.bak").symlink_to(tmp_path / "nope")
    with pytest.raises(ConfigError):
        claude.configure(cfg, BASE)


def test_new_config_is_0600_and_no_temp_leftovers(tmp_path):
    cfg = tmp_path / "sub" / "settings.json"
    claude.configure(cfg, BASE)
    assert mode_of(cfg) == 0o600
    assert list(cfg.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# JSON shape validation / no silent clobber
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"text"', "42", "\xff\xfe"])
def test_claude_malformed_json_refused_unchanged(tmp_path, content):
    cfg = tmp_path / "settings.json"
    cfg.write_bytes(content.encode("latin-1"))
    with pytest.raises(ConfigError):
        claude.configure(cfg, BASE)
    assert cfg.read_bytes() == content.encode("latin-1")
    assert not (tmp_path / "settings.json.bak").exists()  # no backup taken


@pytest.mark.parametrize("handler,name,content", [
    (claude, "settings.json", '{"env": "oops"}'),
    (claude, "settings.json", '{"env": null}'),
    (opencode, "opencode.json", '{"provider": [1]}'),
    (opencode, "opencode.json", '{"provider": null}'),
])
def test_non_object_fields_refused(tmp_path, handler, name, content):
    cfg = tmp_path / name
    cfg.write_text(content)
    with pytest.raises(ConfigError):
        handler.configure(cfg, BASE)
    assert cfg.read_text() == content


def test_overwrite_is_reported_in_notes(tmp_path):
    cfg = tmp_path / "settings.json"
    cfg.write_text('{"env": {"ANTHROPIC_BASE_URL": "https://old.example", "X": "1"}}')
    notes = claude.configure(cfg, BASE)
    assert any("ANTHROPIC_BASE_URL" in n for n in notes)
    data = json.loads(cfg.read_text())
    assert data["env"] == {"ANTHROPIC_BASE_URL": BASE, "X": "1"}


def test_opencode_preserves_other_providers(tmp_path):
    cfg = tmp_path / "opencode.json"
    cfg.write_text(json.dumps({"provider": {"mine": {"npm": "x"}}, "theme": "dark"}))
    opencode.configure(cfg, BASE)
    data = json.loads(cfg.read_text())
    assert data["provider"]["mine"] == {"npm": "x"}
    assert data["provider"]["climem"]["options"]["baseURL"] == BASE
    assert data["theme"] == "dark" and data["model"] == "climem/proxy"


# ---------------------------------------------------------------------------
# Codex TOML safety
# ---------------------------------------------------------------------------

def codex_cfg(tmp_path, text):
    cfg = tmp_path / "config.toml"
    cfg.write_text(text)
    return cfg


def test_codex_similar_key_not_matched(tmp_path):
    cfg = codex_cfg(tmp_path, 'openai_base_url_extra = "keep"\n')
    codex.configure(cfg, BASE)
    text = cfg.read_text()
    assert 'openai_base_url_extra = "keep"' in text
    assert f'openai_base_url = "{BASE}"' in text


def test_codex_table_key_not_matched_insert_before_table(tmp_path):
    cfg = codex_cfg(
        tmp_path,
        'model = "gpt-x"\n\n[profiles.work]\nopenai_base_url = "https://table.example"\n',
    )
    codex.configure(cfg, BASE)
    lines = cfg.read_text().splitlines()
    assert lines.index(f'openai_base_url = "{BASE}"') < lines.index("[profiles.work]")
    assert 'openai_base_url = "https://table.example"' in lines


def test_codex_append_when_no_table(tmp_path):
    cfg = codex_cfg(tmp_path, 'model = "gpt-x"')
    codex.configure(cfg, BASE)
    assert cfg.read_text() == f'model = "gpt-x"\nopenai_base_url = "{BASE}"\n'


def test_codex_duplicate_top_level_refused(tmp_path):
    cfg = codex_cfg(tmp_path, 'openai_base_url = "a"\nopenai_base_url = "b"\n')
    with pytest.raises(ConfigError):
        codex.configure(cfg, BASE)


def test_codex_quoted_key_and_comment_preserved(tmp_path):
    cfg = codex_cfg(tmp_path, '"openai_base_url" = "https://old.example" # mine\n')
    notes = codex.configure(cfg, BASE)
    assert cfg.read_text() == f'"openai_base_url" = "{BASE}" # mine\n'
    assert notes


def test_codex_crlf_preserved(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_bytes(b'model = "x"\r\n')
    codex.configure(cfg, BASE)
    assert cfg.read_bytes() == f'model = "x"\r\nopenai_base_url = "{BASE}"\r\n'.encode()


def test_codex_invalid_toml_refused(tmp_path):
    cfg = codex_cfg(tmp_path, "this is [not toml\n")
    with pytest.raises(ConfigError):
        codex.configure(cfg, BASE)
    assert not (tmp_path / "config.toml.bak").exists()


def test_codex_non_string_value_refused(tmp_path):
    cfg = codex_cfg(tmp_path, "openai_base_url = 42\n")
    with pytest.raises(ConfigError):
        codex.configure(cfg, BASE)


def test_codex_base_url_escaped(tmp_path):
    weird = 'https://example.com/v1"x'
    text, _ = codex.render_codex_config("", weird, tmp_path / "config.toml")
    import tomllib
    assert tomllib.loads(text)["openai_base_url"] == weird


def test_codex_bad_base_url_refused(tmp_path):
    cfg = codex_cfg(tmp_path, "")
    with pytest.raises(ValueError):
        codex.configure(cfg, "http://evil.example/v1")


# ---------------------------------------------------------------------------
# config.py via subprocess (sandbox HOME + explicit env)
# ---------------------------------------------------------------------------

def run_cli_subprocess(tmp_path, args, env_extra=None):
    env_file = tmp_path / "overlay.env"
    env_file.write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "CLIMEM_ENV_FILE": str(env_file),
        "CLIMEM_FINGERPRINT_SALT": "test-salt",
    }
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
    )


def read_config(tmp_path, env_extra=None):
    code = (
        "import json, app.config as c;"
        "print(json.dumps({k: getattr(c, k) for k in "
        "['PROVIDER_NAME','PROVIDER_BASE_URL','CLI_TOOL','COGNEE_MODE',"
        "'API_KEY_FINGERPRINT']}))"
    )
    env_file = tmp_path / "overlay.env"
    env_file.write_text("")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "CLIMEM_ENV_FILE": str(env_file),
        "CLIMEM_FINGERPRINT_SALT": "test-salt",
    }
    env.update(env_extra or {})
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_config_defaults(tmp_path):
    cfg = read_config(tmp_path)
    assert cfg["CLI_TOOL"] == "opencode"
    assert cfg["COGNEE_MODE"] == "local"
    assert cfg["API_KEY_FINGERPRINT"] == ""  # no key -> no fingerprint


@pytest.mark.parametrize("env_extra,needle", [
    ({"COGNEE_MODE": "banana"}, "COGNEE_MODE"),
    ({"CLI_TOOL": "emacs"}, "CLI_TOOL"),
    ({"PROVIDER_BASE_URL": "http://example.com/v1"}, "PROVIDER_BASE_URL"),
    ({"PROVIDER_BASE_URL": "https://169.254.169.254/v1"}, "PROVIDER_BASE_URL"),
    ({"COGNEE_SERVICE_URL": "https://u:p@example.com"}, "COGNEE_SERVICE_URL"),
])
def test_config_invalid_values_clean_cli_error(tmp_path, env_extra, needle):
    proc = run_cli_subprocess(tmp_path, ["start", "--banner-only"], env_extra)
    assert proc.returncode == 2
    assert needle in proc.stderr
    assert "Traceback" not in proc.stderr


def test_config_missing_overlay_is_error_not_fallback(tmp_path):
    proc = run_cli_subprocess(
        tmp_path, ["start", "--banner-only"],
        {"CLIMEM_ENV_FILE": str(tmp_path / "missing.env")},
    )
    assert proc.returncode == 2
    assert "CLIMEM_ENV_FILE" in proc.stderr


def test_config_overlay_applies(tmp_path):
    overlay = tmp_path / "real-overlay.env"
    overlay.write_text("PROVIDER_NAME=FromOverlay\nCLI_TOOL=codex\n")
    cfg = read_config(tmp_path, {"CLIMEM_ENV_FILE": str(overlay)})
    assert cfg["PROVIDER_NAME"] == "FromOverlay"
    assert cfg["CLI_TOOL"] == "codex"


def test_fingerprint_is_salted_hmac(tmp_path):
    cfg = read_config(tmp_path, {"PROVIDER_API_KEY": "sk-test-123"})
    expected = hmac.new(b"test-salt", b"sk-test-123", hashlib.sha256).hexdigest()
    assert cfg["API_KEY_FINGERPRINT"] == expected
    assert cfg["API_KEY_FINGERPRINT"] != hashlib.sha256(b"sk-test-123").hexdigest()


def test_no_salt_file_when_no_api_key(tmp_path):
    cfg = read_config(tmp_path, {"CLIMEM_FINGERPRINT_SALT": ""})
    assert cfg["API_KEY_FINGERPRINT"] == ""
    assert not (tmp_path / ".local").exists()


def test_fingerprint_salt_file_created_0600_in_sandbox_home(tmp_path):
    env = {"PROVIDER_API_KEY": "sk-test-123", "CLIMEM_FINGERPRINT_SALT": ""}
    first = read_config(tmp_path, env)
    salt = tmp_path / ".local" / "state" / "climem" / "fingerprint-salt"
    assert salt.exists() and mode_of(salt) == 0o600
    second = read_config(tmp_path, env)
    assert first["API_KEY_FINGERPRINT"] == second["API_KEY_FINGERPRINT"] != ""


# ---------------------------------------------------------------------------
# CLI behaviour
# ---------------------------------------------------------------------------

def test_history_limit_validation():
    for bad in ("0", "-1", "1001", "abc"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["history", "--limit", bad])
        assert exc.value.code == 2


def test_reload_is_opt_in():
    args = cli.build_parser().parse_args(["start"])
    assert args.reload is False
    args = cli.build_parser().parse_args(["start", "--reload"])
    assert args.reload is True


def test_restore_without_backup_clean_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["restore", "claude"]) == 2
    err = capsys.readouterr().err
    assert "nothing to restore" in err and "Traceback" not in err


def test_configure_restore_roundtrip_via_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["configure", "codex"]) == 0
    cfg = tmp_path / ".codex" / "config.toml"
    assert BASE in cfg.read_text()
    assert cli.main(["restore", "codex"]) == 0
    assert not cfg.exists()


def test_no_command_prints_help(capsys):
    assert cli.main([]) == 0
    assert "setup" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# climem setup
# ---------------------------------------------------------------------------

class ScriptedAsk:
    def __init__(self, answers):
        self.answers = list(answers)
        self.prompts = []

    def __call__(self, prompt, secret=False):
        self.prompts.append(prompt)
        assert self.answers, f"setup asked more than scripted:\n{prompt}"
        return self.answers.pop(0)


def test_setup_defaults_apply_and_configure(tmp_path, capsys):
    ask = ScriptedAsk(["", "", "", "sk-secret-xyz", "", "", ""])
    env_path = tmp_path / ".env"
    assert cli.run_setup(ask=ask, env_path=env_path, home=tmp_path) == 0
    assert mode_of(env_path) == 0o600
    text = env_path.read_text()
    assert "PROVIDER_API_KEY=sk-secret-xyz" in text
    assert "CLI_TOOL=opencode" in text
    assert "COGNEE_MODE=local" in text
    # key never echoed back in any prompt/summary
    assert all("sk-secret-xyz" not in p for p in ask.prompts)
    assert "sk-secret-xyz" not in capsys.readouterr().out
    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    assert json.loads(cfg.read_text())["model"] == "climem/proxy"
    # prompts carry options, trade-offs and the ★ default
    assert "★ recommended" in ask.prompts[0]
    assert "back" in ask.prompts[0]


def test_setup_back_and_confirm_back(tmp_path):
    # agent=claude, provider: back -> agent again (keep claude), rest defaults,
    # summary: go back (2), change agent to codex (3), defaults, apply.
    ask = ScriptedAsk([
        "2", "back", "", "", "", "key1", "", "",
        "2",                      # summary: go back
        "3", "", "", "", "", "",  # agent=codex, defaults (key kept)
        "",                       # apply
    ])
    choices = cli.collect_setup_choices(ask, env_exists=False)
    assert choices.agent == "codex"
    assert choices.api_key == "key1"


def test_setup_cancel_writes_nothing(tmp_path):
    ask = ScriptedAsk(["", "", "", "", "", "", "3"])
    env_path = tmp_path / ".env"
    assert cli.run_setup(ask=ask, env_path=env_path, home=tmp_path) == 0
    assert not env_path.exists()
    assert not (tmp_path / ".config").exists()


def test_setup_existing_env_keep_and_overwrite(tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("OLD=1\n")
    ask = ScriptedAsk([""])  # keep (default)
    assert cli.run_setup(ask=ask, env_path=env_path, home=tmp_path) == 0
    assert env_path.read_text() == "OLD=1\n"

    ask = ScriptedAsk(["2", "", "", "", "k", "", "2", ""])  # overwrite, no configure
    assert cli.run_setup(ask=ask, env_path=env_path, home=tmp_path) == 0
    assert (tmp_path / ".env.bak").read_text() == "OLD=1\n"
    assert "OLD=1" not in env_path.read_text()


def test_setup_custom_provider_validates_url(tmp_path):
    ask = ScriptedAsk([
        "",          # agent default
        "4",         # custom provider
        "http://evil.example/v1",   # rejected, re-asked
        "https://llm.example.com/v1",
        "My Provider",
        "my-model",
        "k",
        "",          # local memory
        "2",         # don't configure now
        "",          # apply
    ])
    choices = cli.collect_setup_choices(ask, env_exists=False)
    assert choices.provider_base_url == "https://llm.example.com/v1"
    assert choices.provider_name == "My Provider"
    assert choices.configure_now is False


def test_setup_cloud_memory(tmp_path):
    ask = ScriptedAsk([
        "", "", "", "k",
        "2", "https://cognee.example.com", "cloud-key",
        "2", "",
    ])
    choices = cli.collect_setup_choices(ask, env_exists=False)
    assert choices.cognee_mode == "cloud"
    rendered = cli.render_env(choices)
    assert "COGNEE_MODE=cloud" in rendered
    assert "COGNEE_SERVICE_URL=https://cognee.example.com" in rendered


def test_render_env_quoting_roundtrip(tmp_path):
    choices = cli.SetupChoices(
        provider_name="My Provider #1",
        api_key='sk-"quoted" $HOME',
        configure_now=False,
    )
    env_path = tmp_path / ".env"
    env_path.write_text(cli.render_env(choices))
    from dotenv import dotenv_values
    values = dotenv_values(env_path)
    assert values["PROVIDER_NAME"] == "My Provider #1"
    assert values["PROVIDER_API_KEY"] == 'sk-"quoted" $HOME'


def test_apply_setup_refuses_symlinked_env(tmp_path):
    target = tmp_path / "elsewhere.env"
    target.write_text("X=1\n")
    env_path = tmp_path / ".env"
    env_path.symlink_to(target)
    with pytest.raises(ConfigError):
        cli.apply_setup(cli.SetupChoices(), env_path, home=tmp_path)
    assert target.read_text() == "X=1\n"


def test_apply_setup_configure_failure_reports_partial_state(tmp_path):
    cfg = tmp_path / ".claude" / "settings.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{broken json")
    choices = cli.SetupChoices(agent="claude", configure_now=True)
    with pytest.raises(ConfigError) as exc:
        cli.apply_setup(choices, tmp_path / ".env", home=tmp_path)
    assert ".env was written" in str(exc.value)
    assert (tmp_path / ".env").exists()


def test_setup_eof_aborts_cleanly(tmp_path, monkeypatch, capsys):
    def eof(prompt, secret=False):
        raise EOFError
    monkeypatch.setattr(cli, "_terminal_ask", eof)
    env_path = tmp_path / ".env"
    # main() catches EOFError from run_setup's default ask
    monkeypatch.setattr(
        cli, "run_setup",
        lambda **kw: cli.collect_setup_choices(eof, env_exists=False),
    )
    assert cli.main(["setup", "--env-file", str(env_path)]) == 1
    assert not env_path.exists()


# ---------------------------------------------------------------------------
# install.sh (sandboxed copy + fake venv, CLIMEM_SKIP_PIP=1)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def fake_venv_template(tmp_path_factory):
    venv = tmp_path_factory.mktemp("venv-template") / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)],
        check=True, capture_output=True, timeout=120,
    )
    climem = venv / "bin" / "climem"
    climem.write_text('#!/bin/sh\necho "CliMEM 0.1.0"\n')
    climem.chmod(0o755)
    return venv


def make_install_sandbox(tmp_path, fake_venv_template):
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(ROOT / "install.sh", repo / "install.sh")
    shutil.copy(ROOT / ".env.example", repo / ".env.example")
    venv = tmp_path / "venv"
    shutil.copytree(fake_venv_template, venv, symlinks=True)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLIMEM_VENV_DIR": str(venv),
        "CLIMEM_BIN_DIR": str(home / ".local" / "bin"),
        "CLIMEM_SKIP_PIP": "1",
    }
    return repo, venv, home, env


def run_install(repo, env, *args):
    return subprocess.run(
        ["bash", str(repo / "install.sh"), *args],
        capture_output=True, text=True, env=env, timeout=120,
    )


def test_install_fresh_link_and_env_0600(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    proc = run_install(repo, env)
    assert proc.returncode == 0, proc.stderr
    link = home / ".local" / "bin" / "climem"
    assert link.is_symlink() and os.readlink(link) == str(venv / "bin" / "climem")
    assert mode_of(repo / ".env") == 0o600
    # second run is idempotent
    assert run_install(repo, env).returncode == 0


def test_install_refuses_foreign_file_and_symlinks(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    link = bin_dir / "climem"

    link.write_text("mine\n")
    proc = run_install(repo, env)
    assert proc.returncode != 0 and link.read_text() == "mine\n"

    link.unlink()
    link.symlink_to("/bin/true")
    proc = run_install(repo, env)
    assert proc.returncode != 0 and os.readlink(link) == "/bin/true"

    link.unlink()
    link.symlink_to(tmp_path / "gone")  # dangling
    proc = run_install(repo, env)
    assert proc.returncode != 0 and link.is_symlink()

    proc = run_install(repo, env, "--force")
    assert proc.returncode == 0, proc.stderr
    assert os.readlink(link) == str(venv / "bin" / "climem")


def test_install_broken_venv_refused(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    (venv / "bin" / "python").unlink()
    proc = run_install(repo, env)
    assert proc.returncode != 0
    assert "not a working Python venv" in proc.stderr
    # --force recreates it (pyvenv.cfg present), then SKIP_PIP means no
    # climem entry point -> must fail rather than link dangling.
    proc = run_install(repo, env, "--force")
    assert proc.returncode != 0
    assert not (home / ".local" / "bin" / "climem").exists()


def test_install_missing_entry_point_no_dangling_link(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    (venv / "bin" / "climem").unlink()
    proc = run_install(repo, env)
    assert proc.returncode != 0
    assert not (home / ".local" / "bin" / "climem").exists()


def test_install_broken_entry_point_removes_created_link(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    climem = venv / "bin" / "climem"
    climem.write_text("#!/bin/sh\nexit 1\n")
    climem.chmod(0o755)
    proc = run_install(repo, env)
    assert proc.returncode != 0
    assert not (home / ".local" / "bin" / "climem").exists()


def test_install_unset_home_clear_error(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    del env["HOME"]
    proc = run_install(repo, env)
    assert proc.returncode != 0
    assert "HOME is not set" in proc.stderr


def test_install_symlinked_env_refused(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    target = tmp_path / "secret.env"
    target.write_text("X=1\n")
    (repo / ".env").symlink_to(target)
    proc = run_install(repo, env)
    assert proc.returncode != 0
    assert target.read_text() == "X=1\n"


def test_install_existing_env_tightened_to_0600(tmp_path, fake_venv_template):
    repo, venv, home, env = make_install_sandbox(tmp_path, fake_venv_template)
    (repo / ".env").write_text("PROVIDER_API_KEY=x\n")
    os.chmod(repo / ".env", 0o644)
    proc = run_install(repo, env)
    assert proc.returncode == 0, proc.stderr
    assert mode_of(repo / ".env") == 0o600
    assert (repo / ".env").read_text() == "PROVIDER_API_KEY=x\n"
