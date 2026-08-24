"""In-memory app sessions: PID is the public key, ephemeral TCP port stays internal."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any


@dataclass
class AppSession:
    pid: int
    port: int
    proc: Any
    log_path: str
    log_file: Any = field(default=None, repr=False)


class SessionError(LookupError):
    """No matching launched app — message is safe to show to the agent."""


def write_handshake(path: str, pid: int, port: int) -> None:
    payload = json.dumps({"pid": pid, "port": port})
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp, path)


def read_handshake(path: str) -> dict[str, int] | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    pid = data.get("pid")
    port = data.get("port")
    if not isinstance(pid, int) or not isinstance(port, int) or port <= 0:
        return None
    return {"pid": pid, "port": port}


class SessionRegistry:
    def __init__(self) -> None:
        self._by_pid: dict[int, AppSession] = {}
        self._current: int | None = None

    def add(
        self,
        *,
        pid: int,
        port: int,
        proc: Any,
        log_path: str,
        log_file: Any = None,
    ) -> AppSession:
        session = AppSession(
            pid=pid, port=port, proc=proc, log_path=log_path, log_file=log_file
        )
        self._by_pid[pid] = session
        self._current = pid
        return session

    def resolve(self, pid: int | None) -> AppSession:
        if pid is not None:
            session = self._by_pid.get(pid)
            if session is None:
                running = ", ".join(str(p) for p in self._by_pid) or "(none)"
                raise SessionError(
                    f"No launched app with pid={pid}. Running: {running}. "
                    "Call list_apps() or launch_app()."
                )
            return session
        if self._current is not None and self._current in self._by_pid:
            return self._by_pid[self._current]
        if len(self._by_pid) == 1:
            return next(iter(self._by_pid.values()))
        if not self._by_pid:
            raise SessionError(
                "No app launched. Call launch_app(cwd=..., script=...) first."
            )
        running = ", ".join(str(p) for p in self._by_pid)
        raise SessionError(
            f"Multiple apps running ({running}). Pass pid= to pick one."
        )

    def remove(self, pid: int) -> AppSession | None:
        session = self._by_pid.pop(pid, None)
        if session is None:
            return None
        if self._current == pid:
            self._current = next(iter(self._by_pid), None)
        return session

    def summaries(self) -> list[dict[str, int]]:
        return [{"pid": pid} for pid in self._by_pid]

    def get(self, pid: int) -> AppSession | None:
        return self._by_pid.get(pid)
