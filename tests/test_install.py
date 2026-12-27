"""Installer regression tests. Never invoke the actual Codex CLI or alter CODEX_HOME."""

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from scripts import manage


@pytest.fixture
def installed(tmp_path, monkeypatch):
    src = tmp_path / "source"
    shutil.copytree(manage.ORIGIN, src, ignore=shutil.ignore_patterns("__pycache__", ".venv"))
    monkeypatch.setattr(manage, "ORIGIN", src)
    cache = tmp_path / "cached version"
    shutil.copytree(src, cache)
    data = tmp_path / "数据目录"
    version = json.loads((src / "plugin.json").read_text(encoding="utf-8"))["version"]
    return {
        "enabled": True,
        "transport": {
            "command": "uv",
            "cwd": str(data),
            "env": {
                "PLUGIN_ROOT": str(cache),
                "PLUGIN_DATA": str(data),
                "UV_PROJECT_ENVIRONMENT": str(data / f"venv-{version}"),
            },
        },
    }


def fake_cli(monkeypatch, cfg, *, other=None):
    calls = []

    def codex(*args, quiet=False):
        calls.append(args)
        if args[:3] == ("plugin", "marketplace", "add"):
            return {"marketplaceName": manage.MARKETPLACE, "installedRoot": str(other or manage.ROOT)}
        if args == ("mcp", "get", "qq-mail"):
            if quiet and cfg is None:
                raise subprocess.CalledProcessError(1, "codex")
            return cfg
        if args == ("plugin", "add", manage.PLUGIN):
            return {"pluginId": manage.PLUGIN}
        pytest.fail(f"Unexpected call {args}")

    monkeypatch.setattr(manage, "codex", codex)
    monkeypatch.setattr(manage, "command", lambda tool: tool)
    return calls


def test_repeated_setup_does_not_replace_in_use_cache(monkeypatch, installed):
    calls = fake_cli(monkeypatch, installed)
    runs = []

    def run(args, **kw):
        runs.append((args, kw))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    assert manage.manage(["install"]) == 0
    assert ("plugin", "add", manage.PLUGIN) not in calls
    argv, options = runs[0]
    assert argv[-6:] == ["python", "-I", "-B", "-m", "qqmail", "doctor"]
    transport = installed["transport"]
    assert str(options["cwd"]) == transport["cwd"]
    assert options["env"]["UV_PROJECT_ENVIRONMENT"] == transport["env"]["UV_PROJECT_ENVIRONMENT"]


@pytest.mark.parametrize("issue", ["disabled", "altered", "missing", "command"])
def test_changed_install_is_refreshed_before_any_credentials(monkeypatch, installed, issue):
    calls = fake_cli(monkeypatch, installed)
    if issue == "disabled":
        installed["enabled"] = False
    elif issue == "altered":
        (manage.ORIGIN / "plugin.json").write_text("{}", encoding="utf-8")
    elif issue == "missing":
        installed["transport"]["env"].pop("PLUGIN_ROOT")
    else:
        installed["transport"]["command"] = "different"
    assert not manage.matches_source(installed)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("must not launch a process"))
    with pytest.raises(RuntimeError):
        manage.manage(["setup", "--guide"])
    with pytest.raises(RuntimeError):
        manage.manage(["install"])
    assert ("plugin", "add", manage.PLUGIN) in calls


def test_first_run_registers_correct_marketplace_and_plugin(monkeypatch):
    calls = fake_cli(monkeypatch, None)
    manage.register()
    assert calls == [
        ("plugin", "marketplace", "add", str(manage.ROOT)),
        ("mcp", "get", "qq-mail"),
        ("plugin", "add", manage.PLUGIN),
        ("mcp", "get", "qq-mail"),
    ]


def test_reject_different_marketplace_root(monkeypatch, installed, tmp_path):
    calls = fake_cli(monkeypatch, installed, other=tmp_path)
    with pytest.raises(RuntimeError):
        manage.register()
    assert len(calls) == 1


@pytest.mark.parametrize("entry", ["cwd", "UV_PROJECT_ENVIRONMENT"])
def test_reject_unexpected_runtime_folder(monkeypatch, installed, tmp_path, entry):
    fake_cli(monkeypatch, installed)
    transport = installed["transport"]
    parent = transport if entry == "cwd" else transport["env"]
    parent[entry] = str(tmp_path / "wrong")
    with pytest.raises(RuntimeError):
        manage.manage(["doctor"])
    assert not (tmp_path / "wrong").exists()
