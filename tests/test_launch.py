import json
from pathlib import Path

import pyside6_mcp.launch as launch_mod
from pyside6_mcp.launch import (
    bridge_package_root,
    launch_argv,
    launch_env_overrides,
    launch_error,
    prepare_launch,
    resolve_entry_script,
    validate_project_root,
)


def test_launch_argv_default_uses_pythonpath_not_with(monkeypatch):
    monkeypatch.delenv("PYSIDE6_MCP_USE_WITH", raising=False)
    argv = launch_argv("main.py", ["--verbose"])
    assert argv == [
        "uv",
        "run",
        "python",
        "-u",
        "-m",
        "pyside6_mcp",
        "main.py",
        "--verbose",
    ]


def test_launch_argv_with_mode(monkeypatch):
    monkeypatch.setenv("PYSIDE6_MCP_USE_WITH", "1")
    argv = launch_argv("main.py", ["--flag"])
    assert argv[:4] == [
        "uv",
        "run",
        "--with",
        "pyside6-mcp @ git+https://github.com/com55/pyside6-mcp",
    ]
    assert "-u" in argv


def test_windows_child_creationflags_break_away_from_job():
    import subprocess
    import sys

    from pyside6_mcp.launch import child_creationflags

    if sys.platform != "win32":
        assert child_creationflags() == 0
        return
    flags = child_creationflags()
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    assert flags & subprocess.CREATE_BREAKAWAY_FROM_JOB


def test_launch_env_overrides_pythonpath(monkeypatch):
    monkeypatch.delenv("PYSIDE6_MCP_USE_WITH", raising=False)
    root = bridge_package_root()
    assert root is not None
    overrides = launch_env_overrides()
    assert overrides["PYTHONUNBUFFERED"] == "1"
    assert root in overrides["PYTHONPATH"]


def test_launch_env_overrides_ignores_server_pythonpath(monkeypatch):
    monkeypatch.delenv("PYSIDE6_MCP_USE_WITH", raising=False)
    monkeypatch.setenv("PYTHONPATH", "/mcp-server/site-packages")
    overrides = launch_env_overrides()
    assert "/mcp-server/site-packages" not in overrides["PYTHONPATH"]


def test_inject_root_from_site_packages_excludes_siblings(tmp_path: Path):
    from pyside6_mcp.launch import inject_root_for

    site = tmp_path / "site-packages"
    pkg = site / "pyside6_mcp"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text("")
    (pkg / "bridge.py").write_text("")
    (pkg / "session.py").write_text("")
    (pkg / "server.py").write_text("import httpx\n")
    (site / "httpx").mkdir()
    (site / "httpx" / "__init__.py").write_text("")
    root = Path(inject_root_for(pkg, dest_root=tmp_path / "inject"))
    assert root != site
    assert not (root / "httpx").exists()
    assert (root / "pyside6_mcp" / "bridge.py").is_file()
    assert (root / "pyside6_mcp" / "session.py").is_file()
    assert not (root / "pyside6_mcp" / "server.py").exists()


def test_prepare_launch_requires_cwd():
    result = prepare_launch(cwd=None, script="main.py", app_args=None)
    assert isinstance(result, str)
    body = json.loads(result)
    assert "error" in body
    assert "example" in body
    assert "cwd" in body["hint"]


def test_prepare_launch_rejects_legacy_command_without_cwd():
    result = prepare_launch(
        cwd=None,
        script="main.py",
        app_args=None,
        legacy_command="uv run python -m pyside6_mcp main.py",
    )
    body = json.loads(result)
    assert "deprecated_command" in body
    assert "Do NOT pass command" in body["hint"]


def test_prepare_launch_ok(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("PYSIDE6_MCP_USE_WITH", raising=False)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (tmp_path / "main.py").write_text("print('hi')\n")
    result = prepare_launch(cwd=str(tmp_path), script="main.py", app_args=["--flag"])
    assert isinstance(result, tuple)
    argv, resolved_cwd, resolved_script, env_overrides = result
    assert "--with" not in argv
    assert argv[-1] == "--flag"
    assert resolved_script == "main.py"
    assert Path(resolved_cwd) == tmp_path.resolve()
    assert "PYTHONPATH" in env_overrides


def test_resolve_entry_script_fallback(tmp_path: Path):
    (tmp_path / "app.py").write_text("")
    script, err = resolve_entry_script(str(tmp_path), "main.py")
    assert err is None
    assert script == "app.py"


def test_validate_project_root_missing(tmp_path: Path):
    assert validate_project_root(str(tmp_path)) is not None


def test_launch_error_includes_example():
    raw = launch_error("boom", hint="fix it")
    body = json.loads(raw)
    assert body["error"] == "boom"
    assert body["hint"] == "fix it"
    assert "cwd" in body["example"]


def test_script_guide_in_script_not_found_error(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    result = prepare_launch(cwd=str(tmp_path), script="missing.py", app_args=None)
    body = json.loads(result)
    assert "script_guide" in body
    assert any("subfolder" in r for r in body["script_guide"]["rules"])


def test_prepare_launch_fails_without_bridge_package(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("PYSIDE6_MCP_USE_WITH", raising=False)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    (tmp_path / "main.py").write_text("")
    monkeypatch.setattr(launch_mod, "bridge_package_root", lambda: None)
    result = prepare_launch(cwd=str(tmp_path), script="main.py", app_args=None)
    body = json.loads(result)
    assert "PYTHONPATH" in body["error"]
