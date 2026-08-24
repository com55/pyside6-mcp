"""
FastMCP server for pyside6-mcp.

Run as MCP server:
    pyside6-mcp
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Annotated, IO

import httpx
from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from pydantic import Field

from pyside6_mcp.launch import (
    LAUNCH_EXAMPLE,
    SCRIPT_GUIDE,
    TIMEOUT_HINTS,
    child_creationflags,
    prepare_launch,
)
from pyside6_mcp.session import SessionError, SessionRegistry, read_handshake

_sessions = SessionRegistry()
_clients: dict[int, httpx.Client] = {}
_last_log_path: str | None = None
_finished_logs: dict[int, str] = {}

_PID_FIELD = Field(
    description=(
        "App pid from launch_app. Omit to target the last launched app. "
        "Required only when several apps are running and you need a specific one."
    ),
)
PidParam = Annotated[int | None, _PID_FIELD]

mcp = FastMCP(
    "pyside6-mcp",
    instructions=(
        "Controls and inspects a running PySide6 application, like Playwright for Qt GUIs.\n\n"
        "=== START THE APP (required first step) ===\n"
        "Call launch_app(cwd=..., script=..., app_args=..., timeout=...).\n"
        "It returns {pid}. Do NOT pass port= — the server binds an ephemeral localhost "
        "port and keys the session by the app pid.\n\n"
        "Parameters:\n"
        "  cwd (REQUIRED): absolute project root — folder with pyproject.toml.\n"
        "  script (optional, default main.py): entry .py RELATIVE to cwd.\n"
        "    - main.py at root → omit script\n"
        "    - other name at root → script='app.py'\n"
        "    - in subfolder → script='src/run.py' or script='backend/gui.py'\n"
        "  app_args: CLI flags for the script, e.g. ['--verbose']\n"
        "  timeout: default 45; use 60+ for slow cold starts\n\n"
        "Examples:\n"
        f"  {json.dumps({'cwd': '/abs/project'})}\n"
        f"  {json.dumps({'cwd': '/abs/project', 'script': 'app.py'})}\n"
        f"  {json.dumps({'cwd': '/abs/project', 'script': 'backend/gui.py', 'app_args': ['--flag']})}\n\n"
        "If unsure about the entry file, call get_launch_help() or list the project root first.\n"
        "Do NOT pass command= or shell strings. Do NOT add pyside6-mcp to pyproject.toml.\n"
        "You may launch several apps from one MCP server. list_apps() lists pids. "
        "screenshot/click/stop_app omit pid to target the last launched app; "
        "pass pid= when several are running.\n\n"
        "=== AFTER LAUNCH ===\n"
        "screenshot() + get_widget_tree() to orient yourself, then use widget IDs "
        "from the tree for subsequent operations.\n"
        "If launch fails: get_app_output() for stderr; get_app_status() for process health."
    ),
)


def _read_log_tail_path(path: str, n: int, fh: IO | None = None) -> str:
    if fh is not None:
        try:
            fh.flush()
        except (ValueError, OSError):
            pass
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    return "".join(lines[-n:]) if n > 0 else "".join(lines)


def _bridge_unreachable_error() -> RuntimeError:
    return RuntimeError(
        "Cannot reach the app bridge. "
        "Start the app with launch_app(cwd=..., script=...) — it injects the bridge "
        "automatically, with no changes needed to the app's source code."
    )


def _client_for(port: int) -> httpx.Client:
    client = _clients.get(port)
    if client is None:
        client = httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            timeout=10,
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
        )
        _clients[port] = client
    return client


def _drop_client(port: int) -> None:
    client = _clients.pop(port, None)
    if client is not None:
        client.close()


_RETRY_BACKOFFS = (0.1, 0.3, 0.6)


def _request_with_retry(
    method: str, path: str, *, pid: int | None = None, **kwargs
) -> httpx.Response:
    """Issue a request on the pooled client, retrying transient connection errors."""
    try:
        session = _sessions.resolve(pid)
    except SessionError as exc:
        raise RuntimeError(str(exc)) from exc
    client = _client_for(session.port)
    last_exc: Exception | None = None
    for attempt in range(len(_RETRY_BACKOFFS) + 1):
        try:
            r = client.request(method, path, **kwargs)
            r.raise_for_status()
            return r
        except httpx.HTTPStatusError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _should_retry(exc) or attempt == len(_RETRY_BACKOFFS):
                break
            time.sleep(_RETRY_BACKOFFS[attempt])
    assert last_exc is not None
    raise last_exc


def _get(path: str, pid: int | None = None, **params) -> dict:
    try:
        r = _request_with_retry(
            "GET",
            path,
            pid=pid,
            params={k: v for k, v in params.items() if v is not None},
        )
        return r.json()
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadError,
        httpx.RemoteProtocolError,
    ):
        raise _bridge_unreachable_error()
    except httpx.HTTPStatusError as exc:
        raise _bridge_http_error(exc)


def _post(path: str, data: dict, pid: int | None = None) -> dict:
    try:
        r = _request_with_retry("POST", path, pid=pid, json=data)
        return r.json()
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.ReadError,
        httpx.RemoteProtocolError,
    ):
        raise _bridge_unreachable_error()
    except httpx.HTTPStatusError as exc:
        raise _bridge_http_error(exc)


def _bridge_http_error(exc: httpx.HTTPStatusError) -> RuntimeError:
    """Turn a bridge 4xx/5xx into a readable message, surfacing its error body."""
    detail = None
    try:
        detail = exc.response.json().get("error")
    except Exception:
        detail = exc.response.text.strip() or None
    suffix = f": {detail}" if detail else ""
    return RuntimeError(f"Bridge returned {exc.response.status_code}{suffix}")


_TRANSIENT_EXC = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadError,
    httpx.ReadTimeout,
    httpx.RemoteProtocolError,
)


def _should_retry(exc: Exception) -> bool:
    """True for transient connection hiccups that warrant a quick retry."""
    return isinstance(exc, _TRANSIENT_EXC)


def _app_status_from(
    proc_alive: bool, exit_code, bridge_ok: bool, timed_out: bool
) -> dict:
    """Combine process liveness with bridge responsiveness into one status dict."""
    return {
        "running": bool(proc_alive),
        "exit_code": exit_code,
        "bridge_responsive": bool(bridge_ok),
        "likely_modal_block": bool(proc_alive and timed_out and not bridge_ok),
    }


def _kill_proc_tree(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Terminate a process and all its children (e.g. uv → python → app)."""
    if proc.poll() is not None:
        return

    pid = proc.pid
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except ProcessLookupError:
            proc.terminate()

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        if sys.platform != "win32":
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except ProcessLookupError:
                proc.kill()
            proc.wait(timeout=timeout)


def _bridge_gone(exc: Exception) -> bool:
    """True when the bridge is no longer accepting connections."""
    return isinstance(exc, (httpx.ConnectError, httpx.ReadError, httpx.ConnectTimeout))


def _request_app_quit(port: int, timeout: float = 5.0) -> dict:
    """Ask the app to quit gracefully via the bridge, then wait for it to stop."""
    bridge_url = f"http://127.0.0.1:{port}"
    try:
        r = httpx.post(f"{bridge_url}/quit", timeout=5)
        r.raise_for_status()
    except httpx.ConnectError:
        return {"bridge_reachable": False}
    except httpx.HTTPError as exc:
        if _bridge_gone(exc):
            return {"bridge_reachable": True, "bridge_stopped": True}
        return {"bridge_reachable": True, "quit_error": str(exc)}

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            httpx.get(f"{bridge_url}/app", timeout=0.5)
        except httpx.HTTPError as exc:
            if _bridge_gone(exc):
                return {
                    "bridge_reachable": True,
                    "bridge_stopped": True,
                    "quit": r.json(),
                }
            raise
        time.sleep(0.2)

    return {"bridge_reachable": True, "bridge_stopped": False, "quit": r.json()}


# ---------------------------------------------------------------------------
# Visual / inspection tools
# ---------------------------------------------------------------------------


@mcp.tool()
def screenshot(widget_id: str | None = None, pid: PidParam = None) -> Image:
    """
    Capture a screenshot of the app window (or a specific widget by ID).
    Returns the image so you can see the current UI state.
    Call this first to orient yourself.
    """
    data = _get("/screenshot", pid=pid, widget_id=widget_id)
    import base64

    return Image(data=base64.b64decode(data["image"]), format="png")


@mcp.tool()
def get_widget_tree(pid: PidParam = None) -> str:
    """
    Get the full widget hierarchy of all visible windows as JSON.
    Each widget has: id, class, object_name, visible, enabled, geometry, text, children.
    Use widget IDs from this tree in other tools.
    """
    return json.dumps(_get("/widgets", pid=pid), indent=2)


@mcp.tool()
def get_widget_info(widget_id: str, pid: PidParam = None) -> str:
    """
    Get detailed properties and state of a specific widget.
    Includes geometry, text, enabled/visible state, and dynamic Qt properties.
    """
    return json.dumps(_get(f"/widget/{widget_id}", pid=pid), indent=2)


@mcp.tool()
def get_app_state(pid: PidParam = None) -> str:
    """
    Get app-level state: active window, focused widget, screen info.
    Useful to understand focus before sending keyboard events.
    """
    return json.dumps(_get("/app", pid=pid), indent=2)


@mcp.tool()
def find_widget(
    class_name: str | None = None,
    object_name: str | None = None,
    text: str | None = None,
    visible: bool | None = None,
    pid: PidParam = None,
) -> str:
    """
    Search for widgets by class, objectName, text content, or visibility.
    Returns a list of matching widgets with their IDs.
    Examples:
      find_widget(class_name="QPushButton")
      find_widget(text="Apply Mods")
      find_widget(object_name="enabledCheckBox")
    """
    body = {}
    if class_name is not None:
        body["class"] = class_name
    if object_name is not None:
        body["object_name"] = object_name
    if text is not None:
        body["text"] = text
    if visible is not None:
        body["visible"] = visible
    return json.dumps(_post("/find", body, pid=pid), indent=2)


# ---------------------------------------------------------------------------
# Control tools
# ---------------------------------------------------------------------------


@mcp.tool()
def click(
    widget_id: str | None = None,
    x: int | None = None,
    y: int | None = None,
    button: str = "left",
    pid: PidParam = None,
) -> str:
    """
    Click a widget or screen coordinate.
    - widget_id only: clicks the center of that widget
    - widget_id + x/y: clicks at (x, y) relative to the widget's top-left
    - x/y only: clicks at (x, y) relative to the main window
    button: 'left' (default), 'right', or 'middle'
    """
    if widget_id:
        body: dict = {"button": button}
        if x is not None:
            body["x"] = x
        if y is not None:
            body["y"] = y
        return json.dumps(_post(f"/widget/{widget_id}/click", body, pid=pid))
    return json.dumps(_post("/click", {"x": x, "y": y, "button": button}, pid=pid))


@mcp.tool()
def double_click(
    widget_id: str,
    x: int | None = None,
    y: int | None = None,
    pid: PidParam = None,
) -> str:
    """Double-click a widget. Sends two rapid left-clicks."""
    body: dict = {"button": "left"}
    if x is not None:
        body["x"] = x
    if y is not None:
        body["y"] = y
    _post(f"/widget/{widget_id}/click", body, pid=pid)
    return json.dumps(_post(f"/widget/{widget_id}/click", body, pid=pid))


@mcp.tool()
def type_text(text: str, widget_id: str | None = None, pid: PidParam = None) -> str:
    """
    Type text into a widget (focuses it first) or the currently focused widget.
    For special characters use press_key instead.
    """
    if widget_id:
        return json.dumps(_post(f"/widget/{widget_id}/type", {"text": text}, pid=pid))
    # fallback: use find_widget to get focused widget, then type
    state = _get("/app", pid=pid)
    fw = state.get("focus_widget")
    if fw:
        return json.dumps(_post(f"/widget/{fw}/type", {"text": text}, pid=pid))
    return json.dumps({"error": "No focused widget. Provide widget_id."})


@mcp.tool()
def press_key(key: str, pid: PidParam = None) -> str:
    """
    Press a key on the currently focused widget.
    Named keys: enter, return, escape, tab, backtab, backspace, delete,
                up, down, left, right, space, home, end, pageup, pagedown,
                f1–f6
    Single characters: pass the character directly, e.g. 'a', 'A', '1'
    """
    return json.dumps(_post("/key", {"key": key}, pid=pid))


@mcp.tool()
def scroll(
    dy: int, widget_id: str | None = None, dx: int = 0, pid: PidParam = None
) -> str:
    """
    Scroll a widget. dy > 0 scrolls down, dy < 0 scrolls up.
    dx: horizontal scroll (positive = right).
    widget_id: target widget; omit to scroll the main window.
    """
    body: dict = {"dy": dy, "dx": dx}
    if widget_id:
        body["widget_id"] = widget_id
    return json.dumps(_post("/scroll", body, pid=pid))


# ---------------------------------------------------------------------------
# Debugging / inspection tools
# ---------------------------------------------------------------------------


@mcp.tool()
def get_logs(n: int = 50, pid: PidParam = None) -> str:
    """
    Get the last n log messages captured from the app's Python logging system.
    Includes timestamp, level, logger name, and message.
    """
    return json.dumps(_get("/logs", pid=pid, n=n), indent=2)


@mcp.tool()
def get_app_output(n: int = 200, pid: PidParam = None) -> str:
    """
    Get the last n lines of the launched app's real stdout/stderr: print()
    output, uncaught tracebacks, and Qt/console warnings.

    This is the app's actual console output, captured because launch_app
    redirects it to a log file. Use this to debug crashes or startup failures.
    For structured Python logging records use get_logs() instead.

    Only works for apps started via launch_app on this server.
    """
    try:
        session = _sessions.resolve(pid)
    except SessionError as exc:
        if pid is not None:
            path = _finished_logs.get(pid)
            if not path:
                return json.dumps({"error": str(exc)})
            return json.dumps(
                {"pid": pid, "output": _read_log_tail_path(path, n)}, indent=2
            )
        if _last_log_path and os.path.exists(_last_log_path):
            return json.dumps(
                {"output": _read_log_tail_path(_last_log_path, n)}, indent=2
            )
        return json.dumps(
            {"error": "No captured output. The app must be started via launch_app."}
        )
    return json.dumps(
        {
            "pid": session.pid,
            "output": _read_log_tail_path(session.log_path, n, session.log_file),
        },
        indent=2,
    )


@mcp.tool()
def eval_python(code: str, pid: PidParam = None) -> str:
    """
    Evaluate a Python expression or execute a statement inside the app process.
    Context provides:
      - app: QApplication instance
      - widgets: dict mapping widget_id → QWidget
    Examples:
      eval_python("app.activeWindow().windowTitle()")
      eval_python("widgets['3'].isEnabled()")
      eval_python("list(app.allWidgets())")
    WARNING: runs arbitrary code in the app — use only for debugging.
    """
    return json.dumps(_post("/eval", {"code": code}, pid=pid), indent=2)


@mcp.tool()
def get_launch_help() -> str:
    """
    Return how to call launch_app — especially the script parameter.

    Call this before launch_app when you are unsure which entry .py to use or
    whether script should include a subfolder path.
    """
    return json.dumps(
        {
            "launch_example": LAUNCH_EXAMPLE,
            "script_guide": SCRIPT_GUIDE,
            "launch_app_parameters": {
                "cwd": "REQUIRED — absolute project root (pyproject.toml directory)",
                "script": "optional — entry .py relative to cwd; default main.py",
                "app_args": "optional — CLI flags, e.g. ['--verbose']",
                "timeout": "optional — seconds to wait; default 45",
            },
            "sessions": {
                "launch_app": "returns {pid} — the Qt app pid, not the uv wrapper",
                "list_apps": "lists running pids",
                "pid": "omit on screenshot/click/stop_app to target the last launched app",
            },
        },
        indent=2,
    )


@mcp.tool()
def launch_app(
    cwd: Annotated[
        str,
        Field(
            description=(
                "REQUIRED. Absolute path to the PySide6 project root — the folder "
                "that contains pyproject.toml (same directory you would cd into before "
                "running the app). Example: C:/dev/my-app or /home/dev/my-app"
            ),
        ),
    ],
    script: Annotated[
        str,
        Field(
            description=(
                "Entry .py path RELATIVE to cwd (not absolute). Default: main.py. "
                "Omit or keep default when main.py is at project root. "
                "Use script='app.py' if the entry has another name at root. "
                "Use script='src/run.py' or script='backend/gui.py' if the entry is in a "
                "subfolder — cwd must still be the project root, not the subfolder."
            ),
        ),
    ] = "main.py",
    app_args: Annotated[
        list[str] | None,
        Field(
            description="Optional CLI arguments forwarded to the script, e.g. ['--verbose'].",
        ),
    ] = None,
    timeout: Annotated[
        int,
        Field(
            description="Seconds to wait for UI readiness. Default 45; use 60–90 for cold starts."
        ),
    ] = 45,
    command: Annotated[
        str | None,
        Field(
            description=(
                "DEPRECATED — ignored. Do not use. Older MCP schemas listed this as "
                "required; pass cwd instead."
            ),
        ),
    ] = None,
) -> str:
    """
    Launch a PySide6 app with the MCP bridge injected, then wait until the UI is ready.

    Parameters
    ----------
    cwd : REQUIRED absolute path to project root (directory with pyproject.toml).
    script : Entry .py relative to cwd. Default main.py. See script examples below.
    app_args : Optional CLI arguments forwarded to the script.
    timeout : Seconds to wait for readiness (default 45).

    script — when to set it
    -----------------------
    | Entry location              | script value        |
    | main.py at project root     | omit (default)      |
    | app.py at project root      | "app.py"            |
    | src/run.py                  | "src/run.py"        |
    | backend/gui.py              | "backend/gui.py"    |

    cwd is always the project root, even when script points into a subfolder.

    Examples
    --------
      launch_app(cwd="/abs/project")
      launch_app(cwd="/abs/project", script="app.py")
      launch_app(cwd="/abs/project", script="backend/gui.py", app_args=["--verbose"])

    No pyside6-mcp install in the target project is needed. argv is built as:
      uv run python -u -m pyside6_mcp <script> [app_args…]
    Bridge code is an isolated copy of pyside6_mcp bridge modules on PYTHONPATH
    (the MCP server's site-packages is never injected into the app).
    """
    prepared = prepare_launch(
        cwd=cwd,
        script=script,
        app_args=app_args,
        legacy_command=command,
    )
    if isinstance(prepared, str):
        return prepared
    argv, resolved_cwd, resolved_script, env_overrides = prepared

    global _last_log_path
    hs_path = os.path.join(
        tempfile.gettempdir(), f"pyside6-mcp-hs-{uuid.uuid4().hex}.json"
    )
    log_path = os.path.join(
        tempfile.gettempdir(), f"pyside6-mcp-{uuid.uuid4().hex}.log"
    )
    _last_log_path = log_path

    env = {
        **os.environ,
        **env_overrides,
        "PYSIDE6_MCP_PORT": "0",
        "PYSIDE6_MCP_HANDSHAKE": hs_path,
    }
    env.pop("VIRTUAL_ENV", None)

    log_file = open(log_path, "w", encoding="utf-8")
    log_file.write(
        f"# launch_app handshake pending\n"
        f"# cwd={resolved_cwd}\n"
        f"# argv={' '.join(argv)}\n"
        f"# PYTHONPATH={env.get('PYTHONPATH', '')}\n"
    )
    log_file.flush()

    popen_kwargs: dict = {
        "args": argv,
        "cwd": resolved_cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
    }
    flags = child_creationflags()
    if flags:
        popen_kwargs["creationflags"] = flags
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(**popen_kwargs)

    app_pid: int | None = None
    last_ready: dict | None = None
    registered = False

    def result_json(**extra: object) -> str:
        body: dict = {
            "log_file": log_path,
            "cwd": resolved_cwd,
            "script": resolved_script,
            "argv": argv,
            **extra,
        }
        if app_pid is not None:
            body["pid"] = app_pid
        if command:
            body["deprecated_command_ignored"] = command
        return json.dumps(body)

    def absorb_handshake() -> None:
        nonlocal app_pid, registered
        if app_pid is not None:
            return
        hs = read_handshake(hs_path)
        if hs is None:
            return
        app_pid = hs["pid"]
        _sessions.add(
            pid=app_pid,
            port=hs["port"],
            proc=proc,
            log_path=log_path,
            log_file=log_file,
        )
        registered = True

    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                absorb_handshake()
                return result_json(
                    error=f"App exited early with code {proc.returncode}",
                    output=_read_log_tail_path(log_path, 50, log_file),
                    hints=TIMEOUT_HINTS,
                )
            absorb_handshake()
            session = _sessions.get(app_pid) if app_pid is not None else None
            if session is not None:
                try:
                    r = httpx.get(f"http://127.0.0.1:{session.port}/ready", timeout=1)
                    if r.status_code == 200:
                        last_ready = r.json()
                        if last_ready.get("ready"):
                            return result_json(ok=True, ready=last_ready)
                except (
                    httpx.ConnectError,
                    httpx.ConnectTimeout,
                    httpx.ReadTimeout,
                    httpx.ReadError,
                ):
                    pass
            time.sleep(0.4)

        output = _read_log_tail_path(log_path, 50, log_file)
        if last_ready is not None or registered:
            extra: dict = {
                "error": f"App started but UI not ready within {timeout}s",
                "output": output,
                "hints": TIMEOUT_HINTS,
            }
            if last_ready is not None:
                extra["ready"] = last_ready
            return result_json(**extra)
        _kill_proc_tree(proc)
        try:
            log_file.close()
        except OSError:
            pass
        return result_json(
            error=f"Bridge did not start within {timeout}s",
            output=output,
            hints=TIMEOUT_HINTS,
        )
    finally:
        try:
            os.unlink(hs_path)
        except OSError:
            pass


@mcp.tool()
def wait_until_ready(
    timeout: int = 30, quiet_ms: int = 500, pid: PidParam = None
) -> str:
    """
    Wait until the app UI is ready: a visible top-level window that has been
    quiet (no layout/paint activity) for `quiet_ms` milliseconds.

    Use after an action that reloads or rebuilds the UI. Returns the readiness
    snapshot. Does not launch anything — the app must already be running.
    """
    deadline = time.monotonic() + timeout
    last: dict | None = None
    while time.monotonic() < deadline:
        try:
            last = _get("/ready", pid=pid, quiet_ms=quiet_ms)
            if last.get("ready"):
                return json.dumps({"ok": True, "ready": last})
        except RuntimeError:
            pass
        time.sleep(0.3)
    return json.dumps(
        {"ok": False, "error": f"UI not ready within {timeout}s", "ready": last}
    )


@mcp.tool()
def wait_for_idle(
    timeout: float = 5.0, quiet_ms: int = 300, pid: PidParam = None
) -> str:
    """
    Wait until the app's UI has been quiet (no layout/paint activity) for
    `quiet_ms` ms, or until `timeout` seconds elapse. Call after a click or
    action that triggers async work, before taking a screenshot.
    """
    deadline = time.monotonic() + timeout
    last_idle = 0.0
    while time.monotonic() < deadline:
        try:
            last_idle = float(_get("/idle", pid=pid).get("idle_ms", 0.0))
        except RuntimeError:
            break
        if last_idle >= quiet_ms:
            return json.dumps({"ok": True, "idle_ms": last_idle})
        time.sleep(0.1)
    return json.dumps({"ok": False, "idle_ms": last_idle, "timeout": timeout})


@mcp.tool()
def get_app_status(pid: PidParam = None) -> str:
    """
    Report combined health of a launched app: whether the process is alive,
    its exit code, whether the bridge responds, and whether the main thread is
    likely blocked by a modal dialog (process alive but bridge unresponsive).
    """
    try:
        session = _sessions.resolve(pid)
    except SessionError as exc:
        return json.dumps({"error": str(exc)})

    proc = session.proc
    proc_alive = proc is not None and proc.poll() is None
    exit_code = None if proc is None else proc.poll()

    bridge_ok = False
    timed_out = False
    try:
        r = httpx.get(f"http://127.0.0.1:{session.port}/app", timeout=2)
        bridge_ok = r.status_code == 200
    except (httpx.ConnectTimeout, httpx.ReadTimeout):
        timed_out = True
    except httpx.HTTPError:
        bridge_ok = False

    status = _app_status_from(proc_alive, exit_code, bridge_ok, timed_out)
    status["pid"] = session.pid
    if status["likely_modal_block"]:
        status["hint"] = (
            "The Qt main thread appears blocked — most likely a modal dialog "
            "(QDialog.exec()/QMessageBox) is running a nested event loop. "
            "Tools that marshal to the main thread will time out until it closes."
        )
    status["output"] = _read_log_tail_path(session.log_path, 30, session.log_file)
    return json.dumps(status, indent=2)


@mcp.tool()
def list_actions(pid: PidParam = None) -> str:
    """
    List all QActions (menu items, toolbar actions) in visible windows with their
    name, text, shortcut, and enabled/checked state.
    """
    return json.dumps(_get("/actions", pid=pid), indent=2)


@mcp.tool()
def trigger_action(
    name: str | None = None,
    text: str | None = None,
    pid: PidParam = None,
) -> str:
    """
    Trigger a QAction directly by objectName (`name`) or visible label (`text`),
    without clicking through menus. Useful to avoid opening modal menus and to
    reach toolbar/menu actions reliably. Provide at least one of name/text.
    """
    body: dict = {}
    if name is not None:
        body["name"] = name
    if text is not None:
        body["text"] = text
    return json.dumps(_post("/action", body, pid=pid))


@mcp.tool()
def list_apps() -> str:
    """
    List apps launched by this MCP server. Each entry is {pid}.
    Pass pid= to other tools when more than one app is running.
    """
    return json.dumps({"apps": _sessions.summaries()})


@mcp.tool()
def stop_app(pid: PidParam = None) -> str:
    """
    Stop a previously launched app (started via launch_app).
    Omit pid to stop the last launched app.
    """
    try:
        session = _sessions.resolve(pid)
    except SessionError as exc:
        return json.dumps({"error": str(exc)})

    result: dict = {"ok": True, "pid": session.pid}
    quit_status = _request_app_quit(session.port)
    result["quit"] = quit_status

    _sessions.remove(session.pid)
    _drop_client(session.port)
    _finished_logs[session.pid] = session.log_path

    proc = session.proc
    if proc is not None:
        _kill_proc_tree(proc)
        result["returncode"] = proc.returncode

    if session.log_file is not None:
        try:
            session.log_file.close()
        except OSError:
            pass
        result["log_file"] = session.log_path
    elif not quit_status.get("bridge_stopped"):
        if not quit_status.get("bridge_reachable"):
            return json.dumps(
                {
                    "error": f"No app tracked with pid={session.pid} and bridge unreachable"
                }
            )
        return json.dumps(
            {
                "error": f"App pid={session.pid} did not stop after quit request",
                **result,
            }
        )

    return json.dumps(result)


def main() -> None:
    # Suppress the FastMCP startup banner. On stdio transport it is printed to
    # stderr, which MCP clients (e.g. Cursor) surface as scary-looking [error]
    # log lines even though the server connects fine.
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
