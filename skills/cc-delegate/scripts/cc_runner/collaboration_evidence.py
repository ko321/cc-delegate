"""Private, bounded local observations; never a Brain acknowledgement."""

from copy import deepcopy
import json
import math
import re
import shlex
import time

LIMIT = 4096
HISTORY_LIMIT = 8
ID = re.compile(r"[0-9a-f]{32}")
PHASES = {
    "reservation": {"recorded"},
    "owner_input": {"written", "failed", "unknown", "not_applicable"},
    "native_input": {"written", "failed", "unknown"},
    "native_init": {"observed"},
    "structured_result": {"validated", "invalid"},
    "artifact_check": {"matched", "drifted"},
    "verification": {"not_run", "passed", "failed", "stale"},
    "publication": {"published"},
    "writers": {"unverified"},
}
CATEGORIES = ("skill", "subagent", "native_team", "omc_team", "background_writer")
COUNT_LIMIT = 1_000_000
TOOL_LIMIT = 64
TOOL_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


def empty_observed():
    return {**{kind: {"calls": 0, "results": 0, "errors": 0} for kind in CATEGORIES}, "omitted_events": 0}


def validate_observed(value):
    if not isinstance(value, dict) or set(value) != {*CATEGORIES, "omitted_events"}:
        raise ValueError
    if type(value["omitted_events"]) is not int or not 0 <= value["omitted_events"] <= COUNT_LIMIT:
        raise ValueError
    for kind in CATEGORIES:
        counts = value[kind]
        if (not isinstance(counts, dict) or set(counts) != {"calls", "results", "errors"}
                or any(type(n) is not int or not 0 <= n <= COUNT_LIMIT for n in counts.values())
                or not counts["errors"] <= counts["results"] <= counts["calls"]):
            raise ValueError


def size(value):
    return len(json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def validate_evidence(record):
    if "round_evidence" not in record:
        return
    block = record["round_evidence"]
    if (not isinstance(block, dict) or set(block) != {"version", "current", "history", "omitted_rounds"}
            or type(block["version"]) is not int or block["version"] != 1
            or type(block["omitted_rounds"]) is not int or block["omitted_rounds"] < 0
            or not isinstance(block["history"], list) or len(block["history"]) > HISTORY_LIMIT
            or size(block) > LIMIT):
        raise ValueError
    seen = set()
    for item in [block["current"], *block["history"]]:
        if (not isinstance(item, dict) or not {"run_id", "phases"} <= item.keys()
                or item.keys() - {"run_id", "phases", "observed"}
                or not isinstance(item["run_id"], str) or not ID.fullmatch(item["run_id"])
                or item["run_id"] in seen or not isinstance(item["phases"], dict)):
            raise ValueError
        seen.add(item["run_id"])
        if "observed" in item:
            validate_observed(item["observed"])
        for phase, fact in item["phases"].items():
            if (phase not in PHASES or not isinstance(fact, dict) or set(fact) != {"outcome", "at"}
                    or not isinstance(fact["outcome"], str) or fact["outcome"] not in PHASES[phase]
                    or type(fact["at"]) not in (int, float) or not math.isfinite(fact["at"]) or fact["at"] < 0):
                raise ValueError
    if block["current"]["run_id"] != record["run_id"]:
        raise ValueError


def bound(block):
    while block["history"] and (len(block["history"]) > HISTORY_LIMIT or size(block) > LIMIT):
        block["history"].pop(0)
        block["omitted_rounds"] += 1
    if size(block) > LIMIT:
        raise ValueError("Current round evidence exceeds its budget")


def begin_round(record, *, detach):
    old = record.get("round_evidence")
    history = [*old["history"], old["current"]] if old else []
    record["round_evidence"] = {"version": 1, "current": {"run_id": record["run_id"], "phases": {}, "observed": empty_observed()},
                                "history": deepcopy(history), "omitted_rounds": old["omitted_rounds"] if old else 0}
    mark(record, "reservation", "recorded")
    mark(record, "owner_input", "unknown" if detach else "not_applicable")
    mark(record, "verification", "not_run")


def mark(record, phase, outcome):
    block = record.get("round_evidence")
    if block is None:  # Missing historical evidence is not reconstructed on read.
        return
    block["current"]["phases"][phase] = {"outcome": outcome, "at": round(time.time(), 3)}
    bound(block)


def delivery_view(record):
    block = record.get("round_evidence")
    return {"current": deepcopy(block["current"]) if block else None,
            "history": deepcopy(block["history"]) if block else [],
            "omitted_rounds": block["omitted_rounds"] if block else 0,
            "brain_consumption": "unknown", "brain_acceptance": "unknown"}


def recovery_view(record, view, *, running):
    current = (record.get("round_evidence") or {}).get("current")
    facts = current["phases"] if current else {}
    outcome = lambda phase: facts.get(phase, {}).get("outcome", "unknown")
    status = view["status"]
    allowed = status == "waiting_input" and bool(view["question"] and view["session_id"]) and not running
    reason = "none"
    actions = ["inspect_partial_diff", "inspect_then_authorized_new_task"]
    if status == "stopped":
        reason = "stopped"
        actions = ["inspect_partial_diff"]
    elif status == "conflict" or view["verification"] == "stale":
        reason = "artifact_drift"
    elif status == "interrupted":
        reason = ("input_uncertain" if outcome("owner_input") == "failed" or outcome("native_input") == "failed"
                  else "owner_lost" if record["status"] in {"running", "dispatching"} and outcome("native_init") == "observed"
                  else "dispatch_uncertain" if outcome("native_input") == "unknown" else "execution_interrupted")
    elif status == "failed":
        reason = ("writers_unverified" if outcome("writers") == "unverified"
                  else "input_uncertain" if outcome("native_input") == "failed" or outcome("owner_input") == "failed"
                  else "verification_failed" if view["verification"] == "failed"
                  else "unknown" if not current else "native_result_invalid" if outcome("structured_result") != "validated"
                  else "gate_failed")
    elif status in {"running", "dispatching"} or status == "waiting_input" and not allowed:
        actions = ["wait", "inspect_partial_diff"]
    elif allowed:
        actions = ["answer_current_question", "inspect_partial_diff"]
    elif status == "ready_for_review":
        actions = ["brain_review"]
    return {"answer_allowed": allowed, "recovery": {"reason": reason, "next_actions": actions, "automatic_replay": False}}


def unavailable_collaboration(view):
    view = view if isinstance(view, dict) else {}
    return {**{key: view[key] for key in ("task_id", "run_id", "session_id", "contract_revision") if key in view},
            "status": "unknown", "verification": "stale", "question": None, "answer_allowed": False,
            "recovery": {"reason": "freshness_unavailable", "next_actions": ["inspect_partial_diff"], "automatic_replay": False},
            "delivery_evidence": {"current": None, "history": [], "omitted_rounds": 0,
                                  "brain_consumption": "unknown", "brain_acceptance": "unknown"},
            "observed_execution": {"coverage": "unknown"},
            "team_readiness": {"capability": "unsupported", "ready": False, "quiescence": "unknown", "reason": "freshness_unavailable"}}


def requests_team(directive):
    first = directive.strip().split(maxsplit=1)[0] if directive.strip() else ""
    return first in {"team", "/team", "oh-my-claudecode:team", "/oh-my-claudecode:team"}


def writers_unverified(record):
    current = (record.get("round_evidence") or {}).get("current") or {}
    return current.get("phases", {}).get("writers", {}).get("outcome") == "unverified"


def execution_view(record):
    current = (record.get("round_evidence") or {}).get("current") or {}
    observed = current.get("observed")
    intent = requests_team(record["options"]["omc"])
    return {
        "execution_intent": {"mode": "inherit", "omc_requested": bool(record["options"]["omc"].strip()), "team_requested": intent},
        "observed_execution": {"run_id": record["run_id"], "coverage": "supported_native_formats_only" if observed else "unknown",
                               **deepcopy(observed or {kind: None for kind in CATEGORIES})},
        "team_readiness": {"capability": "unsupported", "ready": False, "quiescence": "unknown",
                           "reason": "writers_unverified" if writers_unverified(record) else "unsupported" if intent else "not_requested"},
    }


def omc_team_command(command):
    def starts_team(words):
        words = list(words)
        while words:
            head = words[0].rsplit("/", 1)[-1]
            if head in {"env", "command", "exec", "nohup"}:
                words.pop(0)
                while words and words[0].startswith("-"):
                    option = words.pop(0)
                    if option in {"-u", "--unset", "-C", "--chdir"} and words:
                        words.pop(0)
            elif re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*=", words[0]):
                words.pop(0)
            else:
                return head == "omc" and len(words) > 1 and words[1] == "team"
        return False

    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        words = []
        for token in lexer:
            if set(token) <= set(";&|()"):
                if starts_team(words):
                    return True
                words = []
            else:
                words.append(token)
        return starts_team(words)
    except ValueError:
        return bool(re.search(r"\bomc\s+team\b", command))  # Identifiable but unparseable: fail closed.


def tool_categories(name, values):
    kinds = []
    unsafe = False
    if name == "Skill":
        kinds = ["skill"]
        unsafe = isinstance(values.get("skill"), str) and requests_team(values["skill"])
    elif name in {"Agent", "Task"}:
        kinds = ["native_team" if values.get("name") or values.get("team_name") else "subagent"]
        unsafe = kinds == ["native_team"]
    elif name in {"TeamCreate", "TeamDelete"}:
        kinds, unsafe = ["native_team"], True
    elif name == "Bash" and isinstance(values.get("command"), str) and omc_team_command(values["command"]):
        kinds, unsafe = ["omc_team"], True
    if name in {"Agent", "Task", "Bash"} and values.get("run_in_background") is True:
        kinds.append("background_writer")
        unsafe = True
    return kinds, unsafe


def observe_tools(record, obj, tools):
    """Normalize complete native events, not streamed input fragments or prose."""
    current = (record.get("round_evidence") or {}).get("current")
    if not current or "observed" not in current:
        return False
    observed = current["observed"]
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return False
    changed = False
    for block in content:
        if not isinstance(block, dict):
            continue
        if obj.get("type") == "assistant" and block.get("type") == "tool_use":
            name, values, tid = block.get("name"), block.get("input"), block.get("id")
            if not isinstance(values, dict):
                continue
            kinds, unsafe = tool_categories(name, values)
            if unsafe:
                mark(record, "writers", "unverified")
                changed = True
            if obj.get("parent_tool_use_id") is not None and not unsafe:
                continue
            if not kinds or not isinstance(tid, str) or not TOOL_ID.fullmatch(tid) or tid in tools:
                continue
            if len(tools) >= TOOL_LIMIT:
                observed["omitted_events"] = min(COUNT_LIMIT, observed["omitted_events"] + 1)
            else:
                tools[tid] = (kinds, False)
                for kind in kinds:
                    observed[kind]["calls"] = min(COUNT_LIMIT, observed[kind]["calls"] + 1)
            changed = True
        elif obj.get("type") == "user" and block.get("type") == "tool_result":
            tid = block.get("tool_use_id")
            if not isinstance(tid, str) or tid not in tools or type(block.get("is_error", False)) is not bool:
                continue
            kinds, done = tools[tid]
            if done:
                continue
            for kind in kinds:
                observed[kind]["results"] += 1
                observed[kind]["errors"] += int(block.get("is_error", False))
            tools[tid] = (kinds, True)
            changed = True
    if changed:
        bound(record["round_evidence"])
    return changed
