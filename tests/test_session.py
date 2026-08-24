import json
from pathlib import Path

import pytest

from pyside6_mcp.session import SessionError, SessionRegistry, read_handshake, write_handshake


def test_write_and_read_handshake(tmp_path: Path):
    path = tmp_path / "hs.json"
    write_handshake(str(path), pid=4242, port=54321)
    assert read_handshake(str(path)) == {"pid": 4242, "port": 54321}


def test_read_handshake_missing_returns_none(tmp_path: Path):
    assert read_handshake(str(tmp_path / "nope.json")) is None


def test_read_handshake_rejects_incomplete(tmp_path: Path):
    path = tmp_path / "hs.json"
    path.write_text(json.dumps({"pid": 1}), encoding="utf-8")
    assert read_handshake(str(path)) is None


def test_resolve_requires_an_app():
    reg = SessionRegistry()
    with pytest.raises(SessionError, match="launch_app"):
        reg.resolve(None)


def test_resolve_single_app_without_pid():
    reg = SessionRegistry()
    sess = reg.add(pid=11, port=50001, proc=None, log_path="a.log")
    assert reg.resolve(None) is sess
    assert sess.pid == 11


def test_resolve_uses_current_when_multiple():
    reg = SessionRegistry()
    first = reg.add(pid=11, port=50001, proc=None, log_path="a.log")
    second = reg.add(pid=22, port=50002, proc=None, log_path="b.log")
    assert reg.resolve(None) is second
    assert reg.resolve(11) is first
    assert reg.resolve(22) is second


def test_resolve_unknown_pid_lists_running():
    reg = SessionRegistry()
    reg.add(pid=11, port=50001, proc=None, log_path="a.log")
    with pytest.raises(SessionError, match="11"):
        reg.resolve(99)


def test_remove_clears_current_and_falls_back():
    reg = SessionRegistry()
    reg.add(pid=11, port=50001, proc=None, log_path="a.log")
    reg.add(pid=22, port=50002, proc=None, log_path="b.log")
    removed = reg.remove(22)
    assert removed is not None and removed.pid == 22
    assert reg.resolve(None).pid == 11


def test_list_apps_returns_pids_not_ports():
    reg = SessionRegistry()
    reg.add(pid=11, port=50001, proc=None, log_path="a.log")
    summaries = reg.summaries()
    assert summaries == [{"pid": 11}]
