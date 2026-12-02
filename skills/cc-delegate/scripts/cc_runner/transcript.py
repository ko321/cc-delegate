"""Native Claude session transcript parsing with symlink-safe fallback."""

from collections import deque
from contextlib import ExitStack
import json
import os
import re

from .common import (
    AGENT_ID, CLAUDE_PROJECTS_ROOT, HUMAN_INTERVENTION, RUNS_ROOT, SESSION_ID,
    compact_json, load_interventions, open_regular_text, redact_data, redact_secrets,
    requested_task, short_path, summarize_tool_call, transcript_directory,
)


def transcript_rows(file):
    for line in file:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue  # A live transcript can have a partial final line.
        if isinstance(row, dict):
            yield row


def transcript_preview(value, limit):
    text = redact_secrets(value if isinstance(value, str) else compact_json(value))
    raw = text.encode("utf-8", "backslashreplace")
    return text if len(raw) <= limit else raw[:limit - 3].decode("utf-8", "ignore") + "…"


def transcript_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block["text"] for block in content if isinstance(block, dict)
                         and block.get("type") == "text" and isinstance(block.get("text"), str))
    return ""


def transcript_tool(block, cwd):
    name, inp = block.get("name"), block.get("input")
    if not isinstance(name, str):
        return None
    inp = inp if isinstance(inp, dict) else {}
    tool = {"id": block["id"], "name": name, "summary": summarize_tool_call(name, inp, cwd),
            "completed": False, "is_error": False}

    def edit_fields(edit):
        return {key: transcript_preview(edit.get(key) or "", 8192) for key in ("old_string", "new_string")}

    if name in ("Edit", "MultiEdit", "Write"):
        tool["file_path"] = short_path(inp.get("file_path") or "", cwd)
    if name == "Edit":
        tool.update(edit_fields(inp))
    elif name == "MultiEdit":
        edits = inp.get("edits")
        tool["edits"] = [edit_fields(edit) for edit in edits if isinstance(edit, dict)] if isinstance(edits, list) else []
    elif name == "Write":
        content = inp.get("content")
        content = content if isinstance(content, str) else ""
        tool.update(content_preview=transcript_preview(content, 4096), line_count=len(content.splitlines()))
    elif name == "Bash":
        tool.update(command=transcript_preview(inp.get("command") or "", 8192),
                    description=transcript_preview(inp.get("description") or "", 1024), output="")
    elif name in ("Agent", "Task"):
        tool.update(subagent_type=inp.get("subagent_type") or "", description=inp.get("description") or "",
                    agent_id="", subagent_available=False, result_preview="")
    else:
        tool.update(input_preview=transcript_preview(inp, 1024), result_preview="")
    return redact_data(tool)


def native_transcript_items(file, cwd, recorded_prompts, agents):
    items, tools = deque(), {}
    truncated = False
    for row in transcript_rows(file):
        role = row.get("type")
        message = row.get("message")
        if role not in ("user", "assistant") or not isinstance(message, dict) or (role == "user" and row.get("isMeta")):
            continue
        content = message.get("content")
        blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        text = transcript_text(content)
        ts = redact_data(row.get("timestamp"))
        if role == "user":
            result = row.get("toolUseResult")
            for block in blocks:
                tool_id = block.get("tool_use_id")
                if block.get("type") != "tool_result" or not isinstance(tool_id, str) or tool_id not in tools:
                    continue
                tool = tools[tool_id]
                tool.update(completed=True, is_error=bool(block.get("is_error")))
                output = transcript_text(block.get("content"))
                if tool["name"] == "Bash":
                    if not output and isinstance(result, dict):
                        output = "\n".join(result[k] for k in ("stdout", "stderr") if isinstance(result.get(k), str))
                    tool["output"] = transcript_preview(output, 8192)
                elif tool["name"] in ("Agent", "Task"):
                    aid = result.get("agentId") if isinstance(result, dict) else None
                    if isinstance(aid, str) and AGENT_ID.fullmatch(aid):
                        tool.update(agent_id=aid, subagent_available=aid in agents)
                    tool["result_preview"] = transcript_preview(output, 2048)
                elif "result_preview" in tool:
                    tool["result_preview"] = transcript_preview(output, 1536)
            if not text:
                continue
            clean = redact_secrets(text)
            origin = "human_intervention" if clean.lstrip().startswith(HUMAN_INTERVENTION) or clean.strip() in recorded_prompts else "dispatched"
            # The runner may prepend the delegated execution contract on resume.
            if f"\n\n{HUMAN_INTERVENTION}\n" in clean:
                origin = "human_intervention"
            item = {"kind": "user_prompt", "ts": ts, "origin": origin, "text": transcript_preview(clean, 65536)}
        else:
            item = {"kind": "assistant_turn", "ts": ts, "text": transcript_preview(text, 65536), "thinking": [], "tools": []}
            for block in blocks:
                if block.get("type") == "thinking":
                    item["thinking"].append({"text": transcript_preview(block.get("thinking") or "", 16384),
                                             "duration_ms": row.get("thinkingDurationMs")})
                elif block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                    if tool := transcript_tool(block, cwd):
                        tools[block["id"]] = tool
                        item["tools"].append(tool)
            if not (item["text"] or item["thinking"] or item["tools"]):
                continue
        items.append(item)
        if len(items) > 250:
            truncated = True
            for tool in items.popleft().get("tools", []):
                # Claude tool IDs are unique in a session.
                tools.pop(tool["id"], None)
    return list(items), truncated


def transcript_error(message, status):
    return {"ok": False, "error": message, "http_status": status}


def load_transcript(task: str, agent_id: str | None = None, *, runs_root: str = RUNS_ROOT,
                    projects_root: str = CLAUDE_PROJECTS_ROOT) -> dict:
    try:
        task = requested_task(task)
    except ValueError as exc:
        return transcript_error(str(exc), 400)
    if agent_id is not None and (not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id)):
        return transcript_error("Invalid agent_id", 400)
    try:
        with transcript_directory(runs_root) as root, transcript_directory(task, root) as directory:
            with open_regular_text("state.json", directory) as file:
                state = json.load(file)
            if not isinstance(state, dict) or not state:
                return transcript_error("Run not found", 404)
            sid = state.get("session_id") or ""
            if sid and (not isinstance(sid, str) or not SESSION_ID.fullmatch(sid)):
                return transcript_error("Invalid session_id", 400)
            view = {"ok": True, "task": task, "source": "fallback_events", "session_id": sid,
                    "agent_id": agent_id or "", "subagents": [], "truncated": False, "items": []}
            prompts = {redact_secrets(item["prompt"]).strip() for item in load_interventions("", directory=directory)
                       if item.get("session_id") == sid}
            if sid:
                read_native_transcript(view, projects_root, state.get("cwd") or "", prompts)
            if view["source"] == "fallback_events":
                if agent_id is not None:
                    return transcript_error("Subagent transcript not found", 404)
                try:
                    with open_regular_text("events.jsonl", directory) as file:
                        items = deque(maxlen=250)
                        for row in transcript_rows(file):
                            if type(row.get("seq")) is int and row["seq"] > 0:
                                view["truncated"] |= len(items) == items.maxlen
                                items.append(redact_data(row))
                        view["items"] = list(items)
                except OSError:
                    pass
    except (OSError, ValueError, RecursionError):
        return transcript_error("Run not found", 404)
    # Exact compact JSON byte count, including commas and the envelope.
    limit = 512 * 1024
    items = view.pop("items")
    size = len(compact_json({**view, "truncated": False, "items": []}).encode())
    while size > limit and view["subagents"]:
        size -= len(compact_json(view["subagents"].pop()).encode()) + 1
        view["truncated"] = True
    # Recount after trimming, since the first element has no leading comma.
    size = len(compact_json({**view, "truncated": False, "items": []}).encode())
    first = len(items)
    for item in reversed(items):
        size += len(compact_json(item).encode()) + (first < len(items))
        if size > limit:
            break
        first -= 1
    view["truncated"] |= first > 0
    view["items"] = items[first:]
    return view


def read_native_transcript(view, projects_root, cwd, prompts):
    sid, agent = view["session_id"], view["agent_id"]
    try:
        with transcript_directory(projects_root) as root:
            for name in sorted(os.listdir(root)):
                with ExitStack() as stack:
                    try:
                        project = stack.enter_context(transcript_directory(name, root))
                        main = stack.enter_context(open_regular_text(f"{sid}.jsonl", project))
                    except OSError:
                        continue
                    agents = set()
                    try:
                        session = stack.enter_context(transcript_directory(sid, project))
                        subdir = stack.enter_context(transcript_directory("subagents", session))
                        for filename in os.listdir(subdir):
                            match = re.fullmatch(r"agent-([a-zA-Z0-9_-]{3,64})\.jsonl", filename)
                            if match:
                                try:
                                    with open_regular_text(filename, subdir):
                                        agents.add(match[1])
                                except OSError:
                                    continue
                        if agent:
                            main = stack.enter_context(open_regular_text(f"agent-{agent}.jsonl", subdir))
                    except OSError:
                        if agent:
                            continue
                    items, truncated = native_transcript_items(main, cwd, prompts, agents)
                    view.update(source="claude_jsonl", subagents=[{"agent_id": aid} for aid in sorted(agents)],
                                items=items, truncated=truncated)
                    return
    except OSError:
        pass
