"""Shared constants, redaction, validation, atomic persistence, and locking."""

from contextlib import contextmanager
import fcntl
import json
import os
import re
import stat
import tempfile
import time


class RunCancelled(Exception):
    """Raised when a monitor-supervised operation observes cancellation."""


NOISY_STDERR_PATTERNS = (
    "[claude-code:unrecognized_model]",
)

# Canonical path of the executable facade, derived from this module so child
# re-execution resolves the real facade rather than any cc_runner module.
RUNNER_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "claude-agent")


RUNS_ROOT = os.path.expanduser("~/.gemini/antigravity/sidecar_data/cc-delegate/runs")


CLAUDE_PROJECTS_ROOT = os.path.expanduser("~/.claude/projects")


SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{3,127}")


AGENT_ID = re.compile(r"[a-zA-Z0-9_-]{3,64}")


HUMAN_INTERVENTION = "[Human Intervention]"


BRAIN_REVIEW = "[Brain Review]"


DIFF_LIMIT = 65536


VIEW_PORT = 47892


RECEIPT_STATE_FIELDS = ("gate_verdict", "flags", "verify_results", "auto_fix_used", "diff_lines", "review_summary",
                        "review_recommended", "human_intervened", "human_interventions",
                        "brain_reworked", "brain_reworks")


ACTIVE_STATUSES = {"running", "waiting_model", "tool_running", "retrying"}


UI_LOCK_FILE = "/tmp/claude-agent/ui.lock"


UI_PID_FILE = "/tmp/claude-agent/ui.pid"


UI_LOG_FILE = "/tmp/claude-agent/ui.log"


MODE_TO_PERM = {
    "code": "acceptEdits",
    "auto": "auto",
    "review": "plan",
}


TOOL_ICONS = {
    "Read": "📖",
    "Edit": "✏️",
    "Write": "📝",
    "MultiEdit": "✏️",
    "NotebookEdit": "📓",
    "Bash": "⚡",
    "Grep": "🔍",
    "Glob": "📂",
    "LS": "📁",
    "Task": "🤖",
    "Agent": "🤖",
    "Skill": "🛠️",
    "WebFetch": "🌐",
    "WebSearch": "🌐",
    "TodoWrite": "📋",
}


SECRET_VALUE = re.compile(
    r"(\b(?:api[_-]?key|token|password|secret)(?:\\?['\"])?\s*[:=]\s*(?:\\?['\"])?)"
    r"([A-Za-z0-9._-]{8,})", re.IGNORECASE,
)


SECRET_TOKENS = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|(Bearer\s+)[A-Za-z0-9._-]{16,}",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    text = SECRET_TOKENS.sub(lambda m: (m[1] or "") + "[REDACTED]", text)
    return SECRET_VALUE.sub(lambda m: m[1] + "[REDACTED]", text)


def sanitize_task_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-")
    if cleaned in {".", ".."}:
        raise ValueError("Task cannot be '.' or '..'")
    return cleaned or f"task-{time.strftime('%Y%m%d-%H%M%S')}"


def requested_task(name) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9._-]+", name) or name in {".", ".."}:
        raise ValueError("Expected a task identifier")
    return name


def fmt_offset(started_at: float, now: float | None = None) -> str:
    sec = max(0, int((now if now is not None else time.time()) - started_at))
    return f"+{sec // 60:02d}:{sec % 60:02d}"


def truncate(text: str, limit: int = 110) -> str:
    s = " ".join(redact_secrets(str(text)).split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


def tool_icon(name: str) -> str:
    if name in TOOL_ICONS:
        return TOOL_ICONS[name]
    if name.startswith("mcp__"):
        return "🧩"
    return "🔧"


def short_path(path_str: str, cwd: str = "") -> str:
    if not path_str:
        return ""
    s = str(path_str)
    if cwd:
        prefix = cwd.rstrip(os.sep) + os.sep
        if s.startswith(prefix):
            s = s[len(prefix):]
    return s


def summarize_tool_call(name: str, inp: dict, cwd: str = "") -> str:
    if not isinstance(inp, dict):
        return f"{tool_icon(name)} {name}"
    if name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        target = short_path(inp.get("file_path") or inp.get("notebook_path") or "", cwd)
        verb = {"Read": "读取", "Edit": "修改", "MultiEdit": "修改", "Write": "新建", "NotebookEdit": "编辑"}.get(name, name)
        return f"{tool_icon(name)} {verb} {truncate(target, 95)}"
    if name == "Bash":
        cmd = inp.get("command") or inp.get("description") or ""
        return f"{tool_icon(name)} 执行命令: {truncate(cmd, 95)}"
    if name in ("Grep", "Glob"):
        pat = inp.get("pattern") or ""
        path = short_path(inp.get("path") or "", cwd)
        extra = f" @ {path}" if path else ""
        return f"{tool_icon(name)} 搜索 '{truncate(pat, 55)}'{truncate(extra, 40)}"
    if name in ("Task", "Agent"):
        sub_type = inp.get("subagent_type") or inp.get("role") or ""
        desc = inp.get("description") or inp.get("prompt") or ""
        prefix = f"[{sub_type}] " if sub_type else ""
        return f"{tool_icon(name)} 子代理 {prefix}{truncate(desc, 85)}"
    if name == "Skill":
        sk = inp.get("skill") or ""
        args = inp.get("args") or ""
        return f"{tool_icon(name)} 加载技能 {sk} {truncate(args, 60)}".strip()
    if inp:
        first_k = next(iter(inp))
        return f"{tool_icon(name)} {name} ({first_k}={truncate(inp[first_k], 70)})"
    return f"{tool_icon(name)} {name}"


def atomic_write_text(path: str, text: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(path), delete=False) as f:
        tmp = f.name
        try:
            f.write(text)
            f.close()
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


@contextmanager
def run_lock(run_dir: str):
    with open(os.path.join(run_dir, "run.lock"), "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def read_events(path: str, since: int = 0) -> list[dict]:
    events = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and type(event.get("seq")) is int and event["seq"] > since:
                    events.append(event)
    except FileNotFoundError:
        pass
    return events


@contextmanager
def transcript_directory(path, parent=None):
    flags = os.O_RDONLY | os.O_DIRECTORY
    if parent is not None:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def open_regular_text(name, directory=None):
    # Do not follow symlinks or open a FIFO/device as a transcript or run artifact.
    if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
        raise FileNotFoundError(name)
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    file = os.fdopen(fd, encoding="utf-8", errors="replace")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        file.close()
        raise FileNotFoundError(name)
    return file


def valid_receipt_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def has_current_receipt(state, run_dir, receipt_id) -> bool:
    """Check the published ordinary receipt while the caller holds run_lock."""
    if state.get("receipt_id") != receipt_id:
        return False
    if state.get("status") not in ("done", "failed", "stalled", "timeout", "stopped", "thrashing"):
        return False
    if type(state.get("exit_code")) is not int or type(state.get("started_at")) not in (int, float):
        return False
    try:
        with open_regular_text(os.path.join(run_dir, "receipt.json")) as file:
            receipt = json.load(file)
            fresh = os.fstat(file.fileno()).st_mtime >= state["started_at"]
    except (OSError, ValueError, RecursionError):
        return False
    return (isinstance(receipt, dict) and fresh and receipt.get("task") == os.path.basename(run_dir)
            and receipt.get("receipt_id") == receipt_id
            and all(receipt.get(key) == state.get(key) for key in ("session_id", "status", "exit_code", "started_at")))


def load_interventions(run_dir, *, directory=None) -> list[dict]:
    try:
        with open_regular_text(os.path.join(run_dir, "interventions.json"), directory) as file:
            records = json.load(file)
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(records, list):
        return []
    return [item for item in records if isinstance(item, dict) and isinstance(item.get("prompt"), str)
            and type(item.get("ts")) in (int, float, str) and item.get("mode") in ("interrupt", "followup")]


def intervention_fields(interventions):
    return {"human_intervened": bool(interventions), "human_interventions": [
        {"ts": item["ts"], "mode": item["mode"], "prompt": truncate(item["prompt"], 240)}
        for item in interventions[-5:]
    ]}


def load_reworks(run_dir, *, directory=None, strict=False) -> list[dict]:
    path = os.path.join(run_dir, "reworks.json")
    try:
        with open_regular_text(path, directory) as file:
            records = json.load(file)
    except FileNotFoundError:
        if not strict or not os.path.lexists(path):
            return []
        raise ValueError("Rework history is unreadable") from None
    except (OSError, ValueError, RecursionError):
        if strict:
            raise ValueError("Rework history is unreadable") from None
        return []
    if not isinstance(records, list):
        if strict:
            raise ValueError("Rework history is unreadable")
        return []
    history, ids = [], set()
    for row in records:
        if not isinstance(row, dict) or row.get("mode") != "rework":
            continue  # Human interventions are never rework rounds.
        key, sid, number = row.get("id"), row.get("session_id"), row.get("round")
        if not (isinstance(key, str) and key and key not in ids and isinstance(sid, str) and SESSION_ID.fullmatch(sid)
                and isinstance(row.get("prompt"), str) and type(row.get("ts")) in (int, float, str)
                and type(number) is int and number == len(history) + 1):
            if strict:
                raise ValueError("Rework history has inconsistent rounds")
            return []
        ids.add(key)
        history.append(row)
    return history


def rework_fields(reworks):
    return {"brain_reworked": bool(reworks), "brain_reworks": [
        {"ts": item["ts"], "round": item["round"], "prompt": truncate(item["prompt"], 240)}
        for item in reworks[-5:]
    ]}


def last_event_seq(path: str) -> int:
    # Logs can be large; the writer and stop command only need the last record.
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            pending = b""
            while end:
                start = max(0, end - 8192)
                f.seek(start)
                lines = (f.read(end - start) + pending).split(b"\n")
                pending = lines.pop(0) if start else b""
                for line in reversed(lines):
                    try:
                        seq = json.loads(line).get("seq")
                    except (ValueError, AttributeError):
                        continue
                    if type(seq) is int:
                        return seq
                end = start
    except FileNotFoundError:
        pass
    return 0


def redact_data(value):
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {redact_secrets(key): redact_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    return value


def write_state(path: str, state: dict) -> None:
    atomic_write_text(path, json.dumps(redact_data(state), ensure_ascii=False, indent=2))


def append_event(path: str, state: dict, seq: int, kind: str, summary: str,
                 detail: str = "", level: str = "info", subagent: bool = False) -> dict:
    now = time.time()
    entry = {
        "seq": seq,
        "ts": now,
        "offset": fmt_offset(state.get("started_at") or now, now),
        "turn": state.get("turns", 0),
        "kind": kind,
        "level": level,
        "subagent": subagent,
        "summary": redact_secrets(str(summary)),
        "detail": redact_secrets(str(detail)),
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def is_pid_alive(pid: int | None) -> bool:
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False


def compact_json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace").decode()


def run_is_active(state: dict) -> bool:
    running = state.get("status") in ACTIVE_STATUSES or (state.get("status") == "stopped" and state.get("exit_code") is None)
    return running and any(is_pid_alive(state.get(key)) for key in ("runner_pid", "pid"))
