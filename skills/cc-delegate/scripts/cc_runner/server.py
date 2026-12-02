"""Loopback dashboard HTTP server and standalone UI process lifecycle."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from urllib.parse import parse_qs, unquote

from .common import (
    CLAUDE_PROJECTS_ROOT, RUNS_ROOT, RUNNER_SCRIPT, UI_LOCK_FILE, UI_LOG_FILE, UI_PID_FILE,
    VIEW_PORT, atomic_write_text, compact_json, is_pid_alive, load_state, read_events,
    redact_data, requested_task, sanitize_task_name,
)
from .control import StopConflict, load_all_runs, load_receipt, steer_task, stop_task
from .execution import kill_process_group
from .git_ops import task_diff
from .transcript import load_transcript

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
DASHBOARD_HTML = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "assets", "dashboard.html"))


def view_url(port: int = VIEW_PORT) -> str:
    return f"http://127.0.0.1:{port}"


def validated_port(value) -> int:
    if type(value) is str and re.fullmatch(r"[0-9]{1,5}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Expected a port between 1 and 65535")
    return value


def view_pid_file(port):
    suffix = "" if port == VIEW_PORT else f"_{port}"
    return os.path.join(os.path.dirname(RUNS_ROOT), f"claude_view{suffix}.pid")


def view_process_identity(pid: int) -> str:
    if not is_pid_alive(pid) or os.getpgid(pid) != pid:
        return ""
    if sys.platform.startswith("linux"):
        with open(f"/proc/{pid}/stat", encoding="utf-8") as proc_stat:
            fields = proc_stat.read().rpartition(")")[2].split()
        return fields[19] if len(fields) > 19 and fields[0] != "Z" else ""
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=", "-o", "state="], capture_output=True, text=True, timeout=2)
    if result.returncode:
        return ""
    started, _, state = result.stdout.strip().rpartition(" ")
    return started.strip() if state and not state.startswith("Z") else ""


def view_pid(port):
    try:
        with open(view_pid_file(port), encoding="utf-8") as file:
            pid_text, identity = file.read().split("\n", 1)
        pid = int(pid_text)
        if identity and view_process_identity(pid) == identity:
            return pid
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


class LoopbackHealthHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # A health check must not follow redirects off loopback.


def view_healthy(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LoopbackHealthHandler())
    try:
        with opener.open(view_url(port) + "/", timeout=0.4) as response:
            return response.status == 200
    except OSError:
        return False


def view_status(port: int = VIEW_PORT) -> dict:
    pid = view_pid(port)
    return {"running": view_healthy(port), "port": port, "url": view_url(port), "pid": pid, "managed": pid is not None}


@contextmanager
def view_lock(port):
    pid_path = view_pid_file(port)
    os.makedirs(os.path.dirname(pid_path), mode=0o700, exist_ok=True)
    with open(pid_path + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield pid_path


def view_start(port: int = VIEW_PORT) -> dict:
    with view_lock(port) as pid_path:
        current = view_status(port)
        if current["running"]:
            return {**current, "ok": True, "already_running": True}
        if current["managed"]:
            return {**current, "ok": True, "starting": True}
        log_path = os.path.join(os.path.dirname(pid_path), "claude_view.log")
        # The npm package needs local runtime and proxy settings, not host/API credentials.
        runtime_key = re.compile(r"(?:PATH|HOME|TMPDIR|TMP|TEMP|LANG|LC_[A-Z_]+|(?:HTTP|HTTPS|NO|ALL)_PROXY)", re.I)
        env = {key: value for key, value in os.environ.items() if runtime_key.fullmatch(key)}
        env.update(CLAUDE_VIEW_PORT=str(port), BROWSER="none")
        with open(log_path, "a", encoding="utf-8") as log:
            proc = subprocess.Popen(["npx", "--yes", "claude-view"], stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, start_new_session=True, env=env)
        try:
            identity = view_process_identity(proc.pid)
            if not identity:
                raise OSError("Unable to identify the claude-view process")
            pid_record = f"{proc.pid}\n{identity}"
            atomic_write_text(pid_path, pid_record)
        except (OSError, subprocess.TimeoutExpired):
            kill_process_group(proc)
            proc.wait()
            return {"ok": False, "running": False, "port": port, "url": view_url(port), "error": "Unable to track claude-view; see claude_view.log"}
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and proc.poll() is None:
        if view_healthy(port):
            return {"ok": True, "running": True, "port": port, "url": view_url(port), "pid": proc.pid, "managed": True}
        time.sleep(0.1)
    if proc.poll() is not None:
        with view_lock(port) as path:
            try:
                with open(path, encoding="utf-8") as file:
                    owns_pid_file = file.read() == pid_record
                if owns_pid_file:
                    os.unlink(path)
            except FileNotFoundError:
                pass
        return {"ok": False, "running": False, "port": port, "url": view_url(port), "error": f"claude-view exited ({proc.returncode}); see claude_view.log"}
    return {"ok": True, "running": False, "starting": True, "port": port, "url": view_url(port), "pid": proc.pid}


def view_stop(port: int = VIEW_PORT) -> dict:
    with view_lock(port) as pid_path:
        if pid := view_pid(port):
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            else:
                try:
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and view_pid(port) == pid:
                        time.sleep(0.05)
                    if view_pid(port) == pid:
                        os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        try:
            os.unlink(pid_path)
        except FileNotFoundError:
            pass
    return {"ok": True, "running": False, "port": port}


def cmd_view(args: argparse.Namespace) -> int:
    try:
        result = args.view_action(args.port)
    except OSError as exc:
        result = {"ok": False, "running": False, "port": args.port, "error": str(exc)}
    print(compact_json(redact_data(result)))
    return 0 if result.get("ok", True) else 1


def make_handler():
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", hosts[0], re.IGNORECASE):
                self.send_error(403, "Loopback Host required")
                return False
            return True

        def send_body(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, code: int, payload) -> None:
            self.send_body(code, "application/json; charset=utf-8", compact_json(payload).encode("utf-8"))

        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            if path in ("/", "/index.html"):
                try:
                    with open(DASHBOARD_HTML, "rb") as f:
                        self.send_body(200, "text/html; charset=utf-8", f.read())
                except FileNotFoundError:
                    self.send_error(404, "dashboard.html not found")
                return
            if path == "/preload.js":
                self.send_body(200, "text/javascript; charset=utf-8", b"// Standalone dashboard: no sidecar bridge.\n")
                return
            if path == "/api/runs":
                self.send_json(200, load_all_runs())
                return

            params = parse_qs(query, keep_blank_values=True)
            if path == "/api/transcript":
                result = load_transcript(params.get("task", [None])[0], params.get("agent", [None])[0] or None,
                                         runs_root=RUNS_ROOT, projects_root=CLAUDE_PROJECTS_ROOT)
                self.send_json(result.get("http_status", 200), result)
                return

            legacy = re.fullmatch(r"/api/runs/([^/]+)/events", path)
            if path not in ("/api/events", "/api/diff", "/api/receipt") and not legacy:
                self.send_error(404, "Not found")
                return
            try:
                task = sanitize_task_name(unquote(legacy[1])) if legacy else requested_task(params.get("task", [None])[0])
                since = int(params.get("since", ["0"])[0]) if legacy or path == "/api/events" else 0
            except ValueError as exc:
                self.send_json(400, {"error": str(exc)})
                return
            run_dir = os.path.join(RUNS_ROOT, task)
            state_path = os.path.join(run_dir, "state.json")
            expected_start = params.get("started_at", [None])[0]
            try:
                if expected_start is not None:
                    expected_start = float(expected_start)
            except ValueError:
                self.send_json(400, {"error": "Invalid started_at timestamp"})
                return

            def matches_run(state):
                return expected_start is None or (not state.get("reserved") and state.get("started_at") == expected_start)

            state = load_state(state_path) if path == "/api/diff" or expected_start is not None else {}
            if not matches_run(state):
                self.send_json(409, {"error": "Task changed or is still starting"})
                return
            if path == "/api/diff":
                if state:
                    data = task_diff(run_dir, state)
                    code = data.get("http_status", 200)
                else:
                    code, data = 404, {"error": "Run not found"}
            elif path == "/api/receipt":
                from .collaboration_run import read_view
                try:
                    view = read_view(run_dir, with_receipt=True)
                    receipt = {**view.pop("receipt", {}), "collaboration": view} if view else load_receipt(task)
                    code, data = (200, receipt) if receipt else (404, {"error": "Receipt not found"})
                except ValueError:
                    code, data = 503, {"error": "Collaboration state unavailable"}
            else:
                code, data = 200, read_events(os.path.join(run_dir, "events.jsonl"), since)
            if expected_start is not None and not matches_run(load_state(state_path)):
                self.send_json(409, {"error": "Task changed or is still starting"})
            else:
                self.send_json(code, data)

        def do_POST(self) -> None:
            path = self.path.partition("?")[0]
            if path not in ("/api/stop", "/api/intervene"):
                self.send_error(404, "Not found")
                return
            origin = "http://" + self.headers["Host"]
            fetch_site = self.headers.get("Sec-Fetch-Site")
            if (any(value != origin for value in self.headers.get_all("Origin", []))
                    or fetch_site in ("cross-site", "same-site")):
                self.send_json(403, {"error": "Same-origin request required"})
                return
            try:
                size_limit = 16384 if path == "/api/intervene" else 4096
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= size_limit:
                    raise ValueError("Invalid request size")
                if self.headers.get_content_type() != "application/json":
                    self.send_json(415, {"error": "Expected application/json"})
                    return
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Expected a JSON object")
                if path == "/api/intervene":
                    result = steer_task(payload.get("task"), payload.get("prompt"),
                                        interrupt=payload.get("interrupt", False), runs_root=RUNS_ROOT)
                    self.send_json(result.get("http_status", 200), result)
                else:
                    started = payload.get("started_at")
                    if started is not None and (type(started) not in (int, float) or not started > 0):
                        raise ValueError("Expected a positive started_at timestamp")
                    self.send_json(200, stop_task(requested_task(payload.get("task")),
                                                  started_at=started, request_only=started is not None))
            except StopConflict as exc:
                self.send_json(409, {"error": str(exc)})
            except (ValueError, RecursionError) as exc:
                self.send_json(400, {"error": str(exc)})
            except FileNotFoundError:
                self.send_json(404, {"error": "Run not found"})
            except OSError:
                self.send_json(500, {"error": "Unable to complete request"})

    return DashboardHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def ui_pid_file_for_port(port: int) -> str:
    return UI_PID_FILE if port == 8765 else f"/tmp/claude-agent/ui-{port}.pid"


def is_ui_healthy(port: int) -> bool:
    url = f"http://127.0.0.1:{port}/api/runs"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LoopbackHealthHandler())
    try:
        with opener.open(url, timeout=0.4) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_ui_running(port: int = 8765) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}"
    if is_ui_healthy(port):
        return True, url
    os.makedirs(os.path.dirname(UI_LOCK_FILE), exist_ok=True)
    try:
        with open(UI_LOCK_FILE, "w", encoding="utf-8") as lockf:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
            if is_ui_healthy(port):
                return True, url
            log_fh = open(UI_LOG_FILE, "a", encoding="utf-8")
            try:
                subprocess.Popen(
                    [sys.executable, RUNNER_SCRIPT, "ui", "--port", str(port), "--no-open"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log_fh,
                    start_new_session=True,
                    close_fds=True,
                )
            finally:
                log_fh.close()
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if is_ui_healthy(port):
                    return True, url
                time.sleep(0.1)
    except Exception:
        return False, url
    return is_ui_healthy(port), url


def cmd_ui(args: argparse.Namespace) -> int:
    pid_file = ui_pid_file_for_port(args.port)
    os.makedirs(os.path.dirname(pid_file), exist_ok=True)
    server = ReusableThreadingHTTPServer(("127.0.0.1", args.port), make_handler())
    with open(pid_file, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    url = f"http://127.0.0.1:{args.port}"
    print(f"Claude Agent Live Monitor running at: {url}", flush=True)
    # Keep --no-open accepted for v2 callers. Only print the URL; the OS default
    # browser may be Chrome, which this runner must never start automatically.
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            if os.path.isfile(pid_file) and open(pid_file, encoding="utf-8").read().strip() == str(os.getpid()):
                os.remove(pid_file)
        except OSError:
            pass
    return 0


def cmd_ui_stop(args: argparse.Namespace) -> int:
    pid_file = ui_pid_file_for_port(args.port)
    if not os.path.isfile(pid_file):
        print(f"No UI PID file found for port {args.port}.")
        return 0
    try:
        pid = int(open(pid_file, encoding="utf-8").read().strip())
    except Exception:
        print(f"Invalid PID file: {pid_file}", file=sys.stderr)
        return 1
    if not is_pid_alive(pid):
        try:
            os.remove(pid_file)
        except OSError:
            pass
        print(f"UI server (pid={pid}) is not running; cleaned stale PID file.")
        return 0
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + 3.0
    while time.time() < deadline and is_pid_alive(pid):
        time.sleep(0.1)
    if is_pid_alive(pid):
        os.kill(pid, signal.SIGKILL)
    try:
        os.remove(pid_file)
    except OSError:
        pass
    print(f"Stopped claude-agent UI server on port {args.port} (pid={pid}).")
    return 0
