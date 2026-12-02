"""StreamMonitor: streaming parser and watchdog state manager for a run."""

import json
import os
import re
import time

from .common import (
    NOISY_STDERR_PATTERNS, append_event, atomic_write_text, last_event_seq, load_state,
    redact_data, redact_secrets, run_lock, short_path, summarize_tool_call, truncate, write_state,
)
from .skill_names import USAGE_LIMITS, bare_skill, leaf, prescribed_skills, reportable_name, unique_by_leaf


class StreamMonitor:
    """Stateful parser + watchdog state manager for a single claude-agent run."""

    def __init__(self, state_dict: dict, events_path: str, state_path: str, quiet_text: bool = False,
                 quiet_stream: bool = False):
        self.state = state_dict
        self.events_path = events_path
        self.state_path = state_path
        self.quiet_text = quiet_text
        self.quiet_stream = quiet_stream
        self.run_dir = os.path.dirname(state_path)
        self.seq = last_event_seq(events_path)
        self.text_buf = ""
        self.last_terminal_out = time.time()
        self.reset_attempt()

    def reset_attempt(self) -> None:
        self.seen_tool_ids = set()
        self.active_block_tools = {}
        self.tool_calls = {}
        self.error_signature = None
        self.error_count = 0
        self.permission_denied_count = 0
        self.pending_edits = set()
        self.edit_failures = {}
        self.thrash_reason = ""
        self.result_error = False
        self.reported_cwd = None
        # Per-attempt tool observations; merged into state after each attempt.
        self.tool_counts = {}
        self.skill_calls = []
        self.subagent_calls = []
        self.omitted_tools = 0
        self.named_tool_ids = {}

    def observe_tool_use(self, name, inp, tool_id="") -> None:
        """Count names only. Tool inputs and outputs are never retained here."""
        if not reportable_name(name):
            self.omitted_tools += 1
            return
        entry = self.tool_counts.setdefault(name, {"calls": 0, "errors": 0})
        entry["calls"] += 1
        key = "skill" if name == "Skill" else "subagent_type" if name in ("Agent", "Task") else None
        value = inp.get(key) if key and isinstance(inp, dict) else None
        if key and value is not None and not reportable_name(value):
            self.omitted_tools += 1
        if reportable_name(value):
            target = self.skill_calls if key == "skill" else self.subagent_calls
            field = "name" if key == "skill" else "type"
            record = next((item for item in target if item[field] == value), None)
            if record is None:
                record = {field: value, "calls": 0, "errors": 0}
                target.append(record)
            record["calls"] += 1
            if tool_id:
                self.named_tool_ids[tool_id] = record

    def observe_tool_results(self, results, ids=()) -> None:
        # Every result releases its id, success or not, so a long run keeps no entry per call and
        # a reused id is charged to the call that made it most recently.
        for (tool, _path, is_error, _text), tool_id in zip(results, ids):
            record = self.named_tool_ids.pop(tool_id, None)
            if not is_error:
                continue
            if entry := self.tool_counts.get(tool):
                entry["errors"] += 1
            if record:
                record["errors"] += 1

    def record_tool_results(self, results: list[tuple[str, str, bool, str]]) -> None:
        had_error = clean_progress = False
        for tool, path, is_error, text in results:
            if not is_error:
                if path and tool in ("Edit", "Write", "MultiEdit"):
                    self.pending_edits.add(os.path.normpath(path))
                else:
                    clean_progress = True
                self.error_signature, self.error_count = None, 0
                self.permission_denied_count = 0
                continue
            had_error = True
            if re.search(r"permission.{0,30}(?:denied|rejected|blocked)|requires approval|"
                         r"auto mode classifier|not allowed.{0,30}permission", text, re.IGNORECASE):
                self.permission_denied_count += 1
                if self.permission_denied_count >= 3 and not self.thrash_reason:
                    self.thrash_reason = (f"{tool} blocked by permissions 3 times in a row "
                                          "(ensure --mode auto or allow command)")
            else:
                self.permission_denied_count = 0
            first_line = text.strip().partition("\n")[0]
            signature = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?", "", first_line)
            signature = (tool, " ".join(re.sub(r"\d+", "", signature).split())[:80])
            self.error_count = self.error_count + 1 if signature == self.error_signature else 1
            self.error_signature = signature
            if self.error_count >= 5 and not self.thrash_reason:
                self.thrash_reason = f"{tool} returned the same error 5 times in a row: {signature[1]}"
        if had_error:
            for name in sorted(self.pending_edits):
                self.edit_failures[name] = self.edit_failures.get(name, 0) + 1
                if self.edit_failures[name] >= 8 and not self.thrash_reason:
                    self.thrash_reason = f"8 edits to {name} followed by errors without clean progress"
            self.pending_edits.clear()
        elif clean_progress:
            self.edit_failures.clear()
            self.pending_edits.clear()

    def check_thrash(self) -> str:
        return self.thrash_reason

    def cancelled(self) -> bool:
        # Writers check under the run lock so a stale process cannot resurrect
        # a stopped run or interfere with a new invocation of the task.
        stored = load_state(self.state_path)
        return bool(stored) and (
            stored.get("status") == "stopped" or stored.get("started_at") != self.state["started_at"]
        )

    def write_state(self) -> None:
        self.state["updated_at"] = time.time()
        write_state(self.state_path, self.state)

    def save_state(self) -> bool:
        with run_lock(self.run_dir):
            if self.cancelled():
                return False
            self.write_state()
            return True

    def clear_child_pid(self) -> bool:
        self.state["pid"] = None
        with run_lock(self.run_dir):
            stored = load_state(self.state_path)
            if stored.get("started_at") != self.state["started_at"]:
                return False
            if stored.get("status") == "stopped":
                write_state(self.state_path, {**stored, "pid": None})
                return False
            self.write_state()
            return True

    def emit(self, kind: str, summary: str, detail: str = "", level: str = "info",
             subagent: bool = False, print_line: bool = True) -> None:
        with run_lock(self.run_dir):
            if self.cancelled():
                return
            self.seq += 1
            entry = append_event(self.events_path, self.state, self.seq, kind, summary, detail, level, subagent)
        if print_line:
            self.last_terminal_out = entry["ts"]
            if not self.quiet_stream:
                sub_tag = " [sub]" if subagent else ""
                print(f"[{entry['offset']}]{sub_tag} {entry['summary']}", flush=True)

    def flush_text(self, subagent: bool = False, force: bool = False) -> None:
        if not self.text_buf:
            return
        # Keep incomplete lines until the next delta/block end so a secret
        # split across stream chunks can still be recognized.
        if force:
            text_chunk, self.text_buf = self.text_buf, ""
        else:
            text_chunk, newline, self.text_buf = self.text_buf.rpartition("\n")
            if not newline:
                return
        text_chunk = redact_secrets(text_chunk.strip())
        if text_chunk:
            self.emit(
                "text",
                f"💬 {truncate(text_chunk, 120)}",
                detail=text_chunk if len(text_chunk) > 120 else "",
                subagent=subagent,
                print_line=not self.quiet_text,
            )

    def touch_substantive(self, now: float) -> None:
        self.state["last_substantive_at"] = now

    def process_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        now = time.time()
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            # Non-JSON line on stdout (ignore known diagnostics, log others safely)
            if any(p in line for p in NOISY_STDERR_PATTERNS):
                return
            self.emit("raw", f"ℹ️ {truncate(line, 120)}", detail=line, level="info")
            return

        if not isinstance(obj, dict):
            return

        typ = obj.get("type")
        subagent = obj.get("parent_tool_use_id") is not None

        sid = obj.get("session_id")
        if sid and sid != self.state.get("session_id") and (
            not self.state.get("session_id") or typ == "result" or (typ == "system" and obj.get("subtype") == "init")
        ):
            with run_lock(self.run_dir):
                if not self.cancelled():
                    self.state["session_id"] = sid
                    atomic_write_text(os.path.join(self.run_dir, "last_session_id"), sid)
                    self.write_state()

        if typ == "system":
            subtype = obj.get("subtype")
            if subtype == "init":
                if not subagent:
                    self.reported_cwd = obj.get("cwd")
                if obj.get("model"):
                    self.state["model"] = obj["model"]
                self.touch_substantive(now)
                self.emit(
                    "init",
                    f"🚀 Session ready | model={self.state.get('model') or 'default'} | sid={self.state.get('session_id') or '-'}",
                )
            elif subtype == "hook_response" and obj.get("outcome") == "error":
                self.emit(
                    "hook",
                    f"⚠️ Hook error: {obj.get('hook_name', '')}",
                    detail=obj.get("stderr") or obj.get("output") or "",
                    level="warn",
                )
            return

        if typ == "stream_event":
            ev = obj.get("event") or {}
            ev_type = ev.get("type")
            if ev_type == "ping":
                # CRITICAL: Upstream proxies may emit pings while stalled; do NOT reset last_substantive_at!
                self.state["ping_count"] = self.state.get("ping_count", 0) + 1
                self.state["last_ping_at"] = now
                return

            self.touch_substantive(now)
            if ev_type == "message_start":
                if not subagent:
                    self.state["turns"] = self.state.get("turns", 0) + 1
                self.state["status"] = "tool_running" if self.state.get("in_flight_tools") else "waiting_model"
                msg = ev.get("message") or {}
                if msg.get("model") and not self.state.get("model"):
                    self.state["model"] = msg["model"]
            elif ev_type == "content_block_start":
                blk = ev.get("content_block") or {}
                idx = ev.get("index")
                if blk.get("type") == "tool_use":
                    tid = blk.get("id") or f"idx-{idx}"
                    tname = blk.get("name") or "tool"
                    if idx is not None:
                        self.active_block_tools[idx] = (tid, tname)
                    self.state.setdefault("in_flight_tools", {})[tid] = tname
                    self.state["status"] = "tool_running"
                    self.state["last_action"] = f"正在调用 {tname}..."
            elif ev_type == "content_block_delta":
                delta = ev.get("delta") or {}
                dtype = delta.get("type")
                if dtype == "text_delta":
                    self.text_buf += delta.get("text") or ""
                    self.flush_text(subagent=subagent, force=False)
                elif dtype == "thinking_delta":
                    self.state["last_action"] = "模型思考中..."
            elif ev_type == "content_block_stop":
                self.flush_text(subagent=subagent, force=True)
            return

        if typ == "assistant":
            self.touch_substantive(now)
            self.flush_text(subagent=subagent, force=True)
            msg = obj.get("message") or {}
            if msg.get("model") and not self.state.get("model"):
                self.state["model"] = msg["model"]
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_use":
                    tid = blk.get("id") or ""
                    tname = blk.get("name") or "tool"
                    tinp = blk.get("input") or {}
                    if tid:
                        self.state.setdefault("in_flight_tools", {})[tid] = tname
                        path = short_path(tinp.get("file_path") or "", self.state.get("cwd") or "") if isinstance(tinp, dict) else ""
                        self.tool_calls[tid] = (tname, path)
                    self.state["status"] = "tool_running"
                    self.observe_tool_use(tname, tinp, tid)
                    summary = summarize_tool_call(tname, tinp, self.state.get("cwd") or "")
                    self.state["last_action"] = summary
                    if tid not in self.seen_tool_ids:
                        if tid:
                            self.seen_tool_ids.add(tid)
                        detail = redact_secrets(json.dumps(tinp, ensure_ascii=False, indent=2)) if tinp else ""
                        self.emit("tool_use", summary, detail=detail, subagent=subagent)
            return

        if typ == "user":
            self.touch_substantive(now)
            msg = obj.get("message") or {}
            tool_results = []
            result_ids = []
            for blk in msg.get("content") or []:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "tool_result":
                    tuid = blk.get("tool_use_id") or ""
                    result_ids.append(tuid)
                    tuid = blk.get("tool_use_id") or ""
                    tname = self.state.get("in_flight_tools", {}).pop(tuid, "tool")
                    tname, path = self.tool_calls.pop(tuid, (tname, ""))
                    is_err = bool(blk.get("is_error"))
                    content = blk.get("content")
                    if isinstance(content, list):
                        txt = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                    else:
                        txt = str(content or "")
                    txt = redact_secrets(txt)
                    tool_results.append((tname, path, is_err, txt))
                    if is_err:
                        self.emit(
                            "tool_result",
                            f"❌ {tname} failed: {truncate(txt, 100)}",
                            detail=txt[:2000],
                            level="error",
                            subagent=subagent,
                        )
                    else:
                        self.emit(
                            "tool_result",
                            f"✓ {tname} completed",
                            detail=txt[:1200] if len(txt) > 80 else "",
                            subagent=subagent,
                            print_line=False,
                        )
            self.record_tool_results(tool_results)
            self.observe_tool_results(tool_results, result_ids)
            self.state["status"] = "tool_running" if self.state.get("in_flight_tools") else "waiting_model"
            return

        if typ == "result":
            self.touch_substantive(now)
            self.flush_text(subagent=subagent, force=True)
            self.state["in_flight_tools"] = {}
            if obj.get("total_cost_usd") is not None:
                self.state["cost_usd"] = obj["total_cost_usd"]
            if obj.get("usage") is not None:
                self.state["usage"] = obj["usage"]
            if obj.get("num_turns") is not None:
                self.state["turns"] = obj["num_turns"]
            res_text = redact_secrets(obj.get("result") or "")
            self.state["final_summary"] = res_text
            subtype = obj.get("subtype") or "done"
            is_err = bool(obj.get("is_error"))
            self.result_error = is_err
            level = "error" if is_err else "info"
            icon = "❌" if is_err else "✅"
            self.state["last_action"] = "执行出错" if is_err else "任务已完成"
            self.emit(
                "result",
                f"{icon} Result ({subtype}) | turns={self.state.get('turns', 0)}",
                detail=res_text,
                level=level,
            )


def criteria_checklist(criteria) -> str:
    return "\n".join(f"AC-{i}: {item}" for i, item in enumerate(criteria or [], 1))


def merge_tool_usage(monitor) -> dict:
    """Fold the finished attempt into state; each attempt restarts from zero."""
    usage = monitor.state.get("tool_usage") or {"tools": {}, "skills": [], "subagents": [], "omitted": 0}
    for name, entry in monitor.tool_counts.items():
        target = usage["tools"].setdefault(name, {"calls": 0, "errors": 0})
        for key in ("calls", "errors"):
            target[key] += entry[key]
    for source, key in (("skill_calls", "name"), ("subagent_calls", "type")):
        records = usage["skills" if key == "name" else "subagents"]
        for item in getattr(monitor, source):
            record = next((row for row in records if row[key] == item[key]), None)
            if record is None:
                record = {key: item[key], "calls": 0, "errors": 0}
                records.append(record)
            for field in ("calls", "errors"):
                record[field] += item[field]
    usage["omitted"] += monitor.omitted_tools
    monitor.state["tool_usage"] = usage
    return usage


def tool_usage_view(usage, *, omc=None, skills=None) -> dict:
    """Bounded names and counts for the receipt; never tool inputs or outputs."""
    if not isinstance(usage, dict):
        return {"coverage": "unknown"}
    tools = sorted(usage["tools"].items(), key=lambda item: (-item[1]["calls"], item[0]))
    kept, dropped = tools[:USAGE_LIMITS["tools"]], tools[USAGE_LIMITS["tools"]:]
    loaded = {leaf(item["name"]) for item in usage["skills"]}
    # This runs after the executor has finished, so a name that no longer validates is left out
    # and counted. Raising here would cost the receipt for the whole run.
    named = [bare_skill(name) for name in skills] if isinstance(skills, list) else []
    prescribed = unique_by_leaf(name for name in named if name is not None)[:USAGE_LIMITS["prescribed"]]
    view = {
        "coverage": "native_events",
        "tools": dict(kept),
        "skills": usage["skills"][:USAGE_LIMITS["skills"]],
        "subagents": usage["subagents"][:USAGE_LIMITS["subagents"]],
        "prescribed": [{"name": name, "status": "loaded" if leaf(name) in loaded else "not_loaded"}
                       for name in prescribed],
        "omitted": usage["omitted"] + len(dropped) + len(named) - len(prescribed),
    }
    if omc and omc.strip():
        view.update(omc=omc.strip().lstrip("/"), omc_loaded=leaf(omc) in loaded)
    return redact_data(view)


def build_prompt(raw_prompt: str, mode: str, omc: str | None, criteria=None, scope=None, verify=None,
                 skills=None) -> str:
    parts = []
    if omc:
        directive = omc.strip()
        if not directive.startswith("/"):
            directive = f"/oh-my-claudecode:{directive}"
        parts.append(f"Use {directive} workflow for this task.")
    if skills:
        # Named by the caller, so this is an instruction and not a guess read from the prompt text.
        parts.append("Load these skills with the Skill tool before you start, and follow them: "
                     + ", ".join(f"/{name.strip().lstrip('/')}" for name in skills))
    if mode in ("code", "auto"):
        parts.append(
            "[Delegated Execution Mode] Quality is the primary objective — never cut corners to save turns. "
            "Actively leverage any relevant local Claude Code skills, plugins, subagents, and tools "
            "(such as test-driven-development, systematic-debugging, verification-before-completion, "
            "karpathy-guidelines, code-design-guide, code-structure, simplify/ai-slop-cleaner, "
            "web-design-engineer, OMC workflows/agents, and LSP/MCP) whenever they raise architectural clarity, "
            "readability, edge-case rigor, or verification quality. "
            "Upstream already settled requirements and task slicing, so skip redundant open-ended brainstorming, "
            "writing-plans, and using-git-worktrees unless requested. "
            "Follow repo conventions, run relevant tests/checks, and report concrete file changes and test results "
            "without stalling on interactive questions. "
            "Do NOT skip, delete, comment out, or weaken existing tests, and do NOT leave stubs or TODO placeholders."
        )
    elif mode == "review":
        parts.append(
            "[Read-Only Review Mode] Inspect the codebase/diff carefully without modifying files and report concrete findings with file paths and line numbers."
        )
    if criteria:
        parts.append("Acceptance criteria: report exact file changes and proof for each item.\n" + redact_secrets(criteria_checklist(criteria)))
    if scope:
        parts.append("Restrict edits to these relative paths unless strictly required: " + ", ".join(scope))
    if verify:
        parts.append("The harness will run these independent verification commands after your run:\n" + redact_secrets("\n".join(verify)))
    parts.append(raw_prompt.strip())
    return "\n\n".join(parts)
