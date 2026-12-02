"""Resuming a finished session: stop, and continue it with a human intervention (steer)."""

import argparse
import json
import os
import sys
import time
from uuid import uuid4

from .common import (
    ACTIVE_STATUSES, BRAIN_REVIEW, HUMAN_INTERVENTION, RUNS_ROOT, SESSION_ID, append_event, atomic_write_text,
    compact_json, has_current_receipt, intervention_fields, is_pid_alive, last_event_seq, load_interventions,
    load_reworks, load_state, redact_data, redact_secrets, requested_task, rework_fields, run_is_active, run_lock,
    valid_receipt_id, write_state,
)
from .collaboration import has_collaboration
from .lifecycle import reserve_detached_run, resume_contract
from .skill_names import prescribed_skills
from .transcript import transcript_error


class StopConflict(Exception):
    pass


def stop_task(task: str, *, runs_root=None, started_at=None, request_only=False) -> dict:
    run_dir = os.path.join(runs_root or RUNS_ROOT, task)
    state_path = os.path.join(run_dir, "state.json")
    if not os.path.isdir(run_dir):
        raise FileNotFoundError(task)
    with run_lock(run_dir):
        state = load_state(state_path)
        if not state:
            raise FileNotFoundError(task)
        if started_at is not None and state.get("started_at") != started_at:
            raise StopConflict("Task was replaced by a newer run")
        if has_collaboration(run_dir):
            from .collaboration_run import stop_round_locked
            stop_round_locked(run_dir, state)
        elif request_only and state.get("status") not in ACTIVE_STATUSES | {"stopped"}:
            raise StopConflict("Task is no longer running")
        if state.get("status") != "stopped":
            events_path = os.path.join(run_dir, "events.jsonl")
            state.update(status="stopped", updated_at=time.time(), in_flight_tools={},
                         exit_code=None if run_is_active(state) else 130)
            write_state(state_path, state)
            append_event(events_path, state, last_event_seq(events_path) + 1, "stopped", "⏹ Task stopped")

    # Never signal a PID from disk. The owning runner observes the stop state
    # and terminates its own child, then clears the published PID.
    deadline = time.monotonic() + (0 if request_only else 4)
    while time.monotonic() < deadline and run_is_active(state):
        time.sleep(0.05)
        current = load_state(state_path)
        if current.get("started_at") != state.get("started_at"):
            break
        state = current
    return {"ok": True, "task": task, "status": "stopped"}


def _task_running():
    return {**transcript_error("任务仍在执行中；请先停止或选择「打断并纠正」", 409), "code": "TASK_RUNNING"}


def resume_task(task, prompt, *, history, prefix, mode, runs_root=RUNS_ROOT, interrupt=False, read_only=False,
                guard=None, extra=None) -> dict:
    """Validate the run, then append feedback and reserve its original session under the lock."""
    try:
        task = requested_task(task)
    except ValueError as exc:
        return transcript_error(str(exc), 400)
    if type(interrupt) is not bool:
        return transcript_error("Expected a boolean interrupt", 400)
    if type(read_only) is not bool:
        return transcript_error("Expected a boolean read_only", 400)
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= 8000:
        return transcript_error("Expected a non-empty prompt of at most 8000 characters", 400)
    prompt = prompt.strip()
    run_dir = os.path.join(os.path.abspath(runs_root), task)
    state_path = os.path.join(run_dir, "state.json")
    if not os.path.isdir(run_dir) or os.path.islink(run_dir):
        return transcript_error("Run not found", 404)

    try:
        with run_lock(run_dir):
            if has_collaboration(run_dir):
                return transcript_error("Collaboration tasks require the directed Brain answer interface", 409)
            prior = load_state(state_path)
            if not prior:
                return transcript_error("Run not found", 404)
            active = run_is_active(prior)
            if active and not interrupt:
                return _task_running()
            sid, cwd = prior.get("session_id"), prior.get("cwd")
            if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                return transcript_error("Run has no valid session_id", 400)
            if not isinstance(cwd, str) or not os.path.isabs(cwd) or os.path.realpath(cwd) == "/" or not os.path.isdir(cwd):
                return transcript_error("Run has no valid cwd", 400)
            started_at = prior.get("started_at")
        if active:
            stop_task(task, runs_root=runs_root, started_at=started_at, request_only=True)
            deadline = time.monotonic() + 6
            while True:
                current = load_state(state_path)
                if current.get("started_at") != started_at:
                    raise StopConflict("Task was replaced by a newer run")
                pids = {st.get(key) for st in (prior, current) for key in ("runner_pid", "pid")}
                if not any(is_pid_alive(pid) for pid in pids):
                    break
                if time.monotonic() >= deadline:
                    return transcript_error("Timed out waiting for the task to stop", 409)
                time.sleep(0.05)

        with run_lock(run_dir):
            state = load_state(state_path)
            if not state or state.get("started_at") != started_at or state.get("session_id") != sid:
                raise StopConflict("Task was replaced by a newer run")
            if run_is_active(state):
                return _task_running()
            history_path = os.path.join(run_dir, f"{history}.json")
            rework = history == "reworks"
            try:
                existing = load_reworks(run_dir, strict=True) if rework else load_interventions(run_dir)
            except ValueError as exc:
                return transcript_error(str(exc), 409)
            if guard is not None:
                refused = guard(state, run_dir, len(existing))
                if refused is not None:
                    return refused
            # An explicit read-only steer is an explanatory question: it resumes
            # in review mode, never inherits the coding gate or the original
            # verification commands, and never widens write permissions.
            run_mode = "review" if read_only else state.get("mode") or "code"
            options = ["run", "--no-ui", "--detach", "--quiet-stream", f"--task={task}", f"--cwd={cwd}",
                       f"--mode={run_mode}", f"--resume={sid}"]
            for key in ("auto_fix_max", "review_threshold"):
                if type(state.get(key)) is int:
                    options.append(f"--{key.replace('_', '-')}={state[key]}")
            if state.get("auto_review") is True:
                options.append("--auto-review")
            # A steering resume must inherit, never widen, the original tool permissions.
            if state.get("dont_ask") is True and not read_only:
                options.append("--dont-ask")
            if type(state.get("allowed_tools")) is str and state["allowed_tools"].strip():
                options.append(f"--allowed-tools={state['allowed_tools'].strip()}")
            # control imports this module to re-export these names, so the parser is resolved here.
            from .control import build_parser
            args = build_parser().parse_args(options)
            for key, value in resume_contract(run_dir, state).items():
                setattr(args, key, value)
            if read_only:
                args.verify = []
            # The stored contract is read back without validation; a bad name must be refused
            # here, before a history entry is written or an executor is reserved.
            try:
                args.skills = prescribed_skills(args.skills)
            except ValueError as exc:
                return transcript_error(f"Stored contract has an {exc}; edit contract.json or start a new task", 409)
            feedback = redact_secrets(prompt)
            records = [*existing, {"id": uuid4().hex, "ts": time.time(), "mode": mode,
                                   "prompt": feedback, "session_id": sid,
                                   **({"round": len(existing) + 1} if rework else {})}]
            reserved = {**(extra or intervention_fields)(records), "is_rework": rework,
                        "explanatory": read_only or state.get("explanatory") is True,
                        "rework_evidence": state.get("rework_evidence") or {"flags": state.get("flags", [])}}
            atomic_write_text(history_path, compact_json(redact_data(records)))
            try:
                pid = reserve_detached_run(args, cwd, task, run_dir, f"{prefix}\n{feedback if rework else prompt}",
                                           state, reserved)
            except OSError:
                if existing:
                    atomic_write_text(history_path, compact_json(existing))
                else:
                    os.unlink(history_path)
                raise
        return {"ok": True, "task": task, "mode": mode, "pid": pid, "session_id": sid,
                f"{history}_count": len(records)}
    except StopConflict as exc:
        return transcript_error(str(exc), 409)
    except FileNotFoundError:
        return transcript_error("Run not found", 404)
    except (OSError, ValueError):
        return transcript_error("Unable to resume task", 500)


def steer_task(task: str, prompt: str, *, interrupt: bool = False, read_only: bool = False,
               runs_root: str = RUNS_ROOT) -> dict:
    # The history record's mode tells a follow-up from an interrupt-and-correct.
    return resume_task(task, prompt, history="interventions", prefix=HUMAN_INTERVENTION, runs_root=runs_root,
                       interrupt=interrupt, read_only=read_only, mode="interrupt" if interrupt else "followup")


def rework_task(task: str, prompt: str, *, receipt_id: str | None = None, max_rounds: int = 3,
                runs_root: str = RUNS_ROOT) -> dict:
    if not valid_receipt_id(receipt_id):
        return transcript_error("Expected receipt_id from the reviewed receipt (CLI: --receipt-id)", 400)
    if type(max_rounds) is not int or max_rounds < 1:
        return transcript_error("Expected max_rounds to be an integer of at least 1", 400)

    def guard(state, run_dir, count):
        if not has_current_receipt(state, run_dir, receipt_id):
            return transcript_error("No matching current receipt: read cc_receipt and review it before sending work back", 409)
        if state.get("explanatory") is True:
            return transcript_error("This receipt is for a human read-only follow-up; start a new task to revise code", 409)
        previous_count = state.get("rework_count")
        if type(previous_count) is int and count < previous_count:
            return transcript_error("Rework history is missing rounds", 409)
        if count >= max_rounds:
            return {**transcript_error("rework limit reached: accept the result or start a new task", 409),
                    "max_rounds": max_rounds, "rework_count": count}
        return None

    def extra(records):
        return {**rework_fields(records), "rework_count": len(records)}

    result = resume_task(task, prompt, history="reworks", prefix=BRAIN_REVIEW, runs_root=runs_root,
                         guard=guard, extra=extra, mode="rework")
    return {**result, "round": result["reworks_count"]} if result.get("ok") else result


def cmd_rework(args: argparse.Namespace) -> int:
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    try:
        max_rounds = int(args.max_rounds)
    except ValueError:
        max_rounds = None
    result = rework_task(args.task, prompt, receipt_id=args.receipt_id, max_rounds=max_rounds, runs_root=args.runs_root)
    print(compact_json(result))
    return 0 if result["ok"] else 1


def cmd_steer(args: argparse.Namespace) -> int:
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    result = steer_task(args.task, prompt, interrupt=args.interrupt, read_only=args.read_only, runs_root=args.runs_root)
    print(compact_json(result))
    return 0 if result["ok"] else 1


def cmd_tail(args: argparse.Namespace) -> int:
    task = args.task
    ev_path = os.path.join(RUNS_ROOT, task, "events.jsonl")
    if not os.path.isfile(ev_path):
        print(f"No events found for task: {task}", file=sys.stderr)
        return 1

    def print_entry(line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            e = json.loads(line)
            sub = " [sub]" if e.get("subagent") else ""
            print(f"[{e.get('offset', '+00:00')}]{sub} {e.get('summary', '')}", flush=True)
        except Exception:
            print(line, flush=True)

    with open(ev_path, encoding="utf-8") as f:
        for line in f:
            print_entry(line)
        if args.follow:
            try:
                while True:
                    line = f.readline()
                    if line:
                        print_entry(line)
                    else:
                        time.sleep(0.4)
            except KeyboardInterrupt:
                return 0
    return 0
