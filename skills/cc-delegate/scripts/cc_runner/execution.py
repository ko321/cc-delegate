"""Single-attempt execution: process supervision, liveness probing, and run_once."""

from contextlib import contextmanager
import glob
import os
import queue
import signal
import subprocess
import threading
import time

from .common import NOISY_STDERR_PATTERNS, is_pid_alive, run_lock, truncate
from .monitor import StreamMonitor


def kill_process_group(proc: subprocess.Popen) -> None:
    # The child was started with start_new_session=True. Keep it unreaped
    # during termination so its PID cannot be reused for a different group.
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
        return

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline:
            os.killpg(pgid, 0)
            time.sleep(0.05)
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # macOS can report EPERM for a group with only a terminated, unreaped leader.
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def check_claude_liveness(pid: int | None, cwd: str, session_id: str, recent_secs: int = 120,
                          in_flight: bool = False) -> tuple[bool, str]:
    """Probe whether Claude Code is still actively working before declaring a stall."""
    # Persistent MCP/LSP child processes outlive any single tool call, so they only
    # prove liveness while a tool is actually executing. When waiting on the LLM
    # (no in-flight tool) only the session transcript's mtime is evidence.
    if in_flight and pid and is_pid_alive(pid):
        try:
            res = subprocess.run(
                ["pgrep", "-P", str(pid)],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout.strip():
                return True, "检测到子进程仍在运行"
        except Exception:
            pass
    if session_id:
        now = time.time()
        pattern = os.path.expanduser(f"~/.claude/projects/*/{session_id}.jsonl")
        for path in glob.glob(pattern):
            try:
                age = now - os.path.getmtime(path)
                if age <= recent_secs:
                    return True, f"会话记录 {int(age)}s 前有更新"
            except OSError:
                pass
    return False, ""


@contextmanager
def owned_child(cmd, cwd, monitor):
    """Any supervision exception must terminate and reap only our child."""
    proc = None
    try:
        with run_lock(monitor.run_dir):
            if not monitor.cancelled():
                proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                        bufsize=1, start_new_session=True)
                monitor.state["pid"] = proc.pid
                monitor.write_state()
        yield proc
    finally:
        if proc is not None:
            # Don't poll/reap before signaling: retain our process identity.
            if proc.returncode is None:
                kill_process_group(proc)
            proc.wait()
            monitor.clear_child_pid()


def run_once(cmd: list[str], prompt_text: str, cwd: str, monitor: StreamMonitor,
             idle_timeout: int, tool_timeout: int, max_time: int, heartbeat: int) -> tuple[int, str]:
    """Run Claude once and return its exit code and watchdog outcome."""
    attempt_start = time.time()
    monitor.reset_attempt()
    monitor.touch_substantive(attempt_start)
    monitor.last_terminal_out = attempt_start
    with owned_child(cmd, cwd, monitor) as proc:
        if proc is None:
            return 130, "stopped"
        return supervise_child(proc, prompt_text, cwd, monitor, idle_timeout, tool_timeout,
                               max_time, heartbeat, attempt_start)


def supervise_child(proc, prompt_text, cwd, monitor, idle_timeout, tool_timeout, max_time, heartbeat, attempt_start):
    q: queue.Queue[tuple[str, str | None]] = queue.Queue()

    def send_prompt() -> None:
        result = "failed"
        try:
            with proc.stdin:
                written = proc.stdin.write(prompt_text)
            if written == len(prompt_text):
                result = "written"
        except (OSError, UnicodeError, ValueError):
            pass
        finally:
            q.put(("input", result))

    t_input = threading.Thread(target=send_prompt, daemon=True)
    t_input.start()
    input_outcome = None
    observe_input = getattr(monitor, "observe_native_input", None)

    def reader(stream, tag: str) -> None:
        try:
            with stream:
                for line in stream:
                    q.put((tag, line))
        finally:
            q.put((tag, None))

    t_out = threading.Thread(target=reader, args=(proc.stdout, "out"), daemon=True)
    t_err = threading.Thread(target=reader, args=(proc.stderr, "err"), daemon=True)
    t_out.start()
    t_err.start()

    closed_streams = 0
    last_state_save = time.time()
    outcome = "ok"

    while True:
        try:
            tag, line = q.get(timeout=1.0)
        except queue.Empty:
            line = None
            tag = ""

        now = time.time()
        if tag == "input":
            input_outcome = line
            if observe_input:
                observe_input(line)
                if line != "written":
                    kill_process_group(proc)
                    outcome = "failed"
                    break
        elif line is None and tag:
            closed_streams += 1
        elif line is not None:
            if tag == "out":
                monitor.process_line(line)
            else:
                s = line.strip()
                if s and not any(p in s for p in NOISY_STDERR_PATTERNS):
                    monitor.emit("stderr", f"⚠️ {truncate(s, 110)}", detail=s, level="warn")

        if monitor.cancelled():
            kill_process_group(proc)
            outcome = "stopped"
            break
        if reason := monitor.check_thrash():
            monitor.state.update(thrash_detected=True, thrash_reason=reason)
            monitor.emit("thrashing", f"⚠️ [THRASHING] {reason}", level="error")
            kill_process_group(proc)
            outcome = "thrashing"
            break
        if closed_streams == 2 and proc.poll() is not None:
            if observe_input and input_outcome is None:
                t_input.join(timeout=1.0)
                if not t_input.is_alive():
                    continue  # Its queued input observation must precede success.
                observe_input("unknown")
                outcome = "failed"
            break

        # Check watchdogs
        total_elapsed = now - attempt_start
        if max_time > 0 and total_elapsed > max_time:
            monitor.emit(
                "timeout",
                f"⏱️ [TIMEOUT] Reached max-time {max_time}s; terminating process group",
                level="error",
            )
            kill_process_group(proc)
            outcome = "max_time"
            break

        in_flight = monitor.state.get("in_flight_tools") or {}
        thresh = tool_timeout if in_flight else idle_timeout
        idle_secs = now - monitor.state.get("last_substantive_at", attempt_start)
        if idle_secs > thresh:
            alive, alive_reason = check_claude_liveness(
                proc.pid, cwd, monitor.state.get("session_id") or "", min(thresh, 180), in_flight=bool(in_flight)
            )
            if alive:
                monitor.touch_substantive(now)
                monitor.state["last_action"] = f"Claude 仍在执行中（{alive_reason}）"
                monitor.emit(
                    "heartbeat",
                    f"💓 Alive | Claude 仍在执行中（{alive_reason}），延长等待",
                    print_line=True,
                )
            else:
                pings = monitor.state.get("ping_count", 0)
                reason = f"tool={list(in_flight.values())}" if in_flight else f"model idle ({pings} pings)"
                monitor.emit(
                    "stalled",
                    f"⚠️ [STALLED] No substantive progress for {int(idle_secs)}s > {thresh}s ({reason})",
                    level="error",
                )
                kill_process_group(proc)
                outcome = "stalled"
                break

        if now - monitor.last_terminal_out >= heartbeat:
            wait_desc = (
                f"tool:{next(iter(in_flight.values()))}"
                if in_flight
                else f"model ({monitor.state.get('ping_count', 0)} pings)"
            )
            monitor.emit(
                "heartbeat",
                f"💓 Alive | waiting on {wait_desc} | idle {int(idle_secs)}s/{thresh}s",
                print_line=True,
            )

        if now - last_state_save >= 2.0:
            monitor.save_state()
            last_state_save = now

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    monitor.flush_text(force=True)
    rc = proc.wait()
    if not monitor.clear_child_pid():
        return 130, "stopped"
    if outcome == "ok" and (rc != 0 or monitor.result_error):
        outcome = "failed"
    return rc, outcome
