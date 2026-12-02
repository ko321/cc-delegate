"""Reserve, execute, and read opt-in collaboration rounds through the runner."""

import fcntl
import json
import os
import stat
import subprocess
import sys
import threading
import time

from .collaboration import (
    GUIDANCE, SCHEMA, CollaborationError, check_checkpoint, check_run_directory,
    collaboration_view, immutable_options, load_collaboration, new_collaboration,
    pinned_baseline, prepare_answer, save_collaboration, valid_session, worker_handoff,
)
from .collaboration_evidence import begin_round, mark, observe_tools, writers_unverified
from .common import (
    DIFF_LIMIT, MODE_TO_PERM, RUNNER_SCRIPT, RunCancelled, atomic_write_text, compact_json, load_state,
    open_regular_text, redact_data, redact_secrets, requested_task, run_lock, write_state,
)
from .execution import run_once
from .gate import adversarial_review, compact_receipt, run_deterministic_gate, should_run_adversarial_review
from .git_ops import baseline_changes, collect_git_summary, delivery_stat, git_output
from .lifecycle import archive_artifacts
from .monitor import StreamMonitor, build_prompt, merge_tool_usage, tool_usage_view
from .skill_names import prescribed_skills

LEASE = "collaboration.lock"
ACTIVE = {"dispatching", "running"}


def open_lease(run_dir, *, create=False):
    flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW | (os.O_CREAT if create else 0)
    fd = os.open(os.path.join(run_dir, LEASE), flags, 0o600)
    f = os.fdopen(fd, "r+b")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        f.close()
        raise CollaborationError("Invalid collaboration owner lock", 500)
    return f


def owner_active(run_dir):
    try:
        with open_lease(run_dir) as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def effective_record(run_dir, record):
    state = load_state(os.path.join(run_dir, "state.json"))
    if state.get("collaboration_run_id") == record["run_id"] and state.get("status") == "stopped":
        return {**record, "status": "stopped", "question": None}
    return record


def read_view(run_dir, *, with_receipt=False, with_state=False):
    # A legacy read should not create locks or probe Git.
    if not load_collaboration(run_dir):
        return None
    with run_lock(run_dir):
        record = effective_record(run_dir, load_collaboration(run_dir))
        active = owner_active(run_dir)
        view = collaboration_view(record, running=active)
        if with_receipt and view["status"] in {"ready_for_review", "failed"}:
            try:
                with open_regular_text(os.path.join(run_dir, "receipt.json")) as file:
                    receipt = json.loads(file.read(4096))
                if receipt.get("run_id") == view["run_id"]:
                    view["receipt"] = redact_data(receipt)
            except (OSError, ValueError, AttributeError):
                pass
        if with_state:
            view["run_state"] = redact_data(load_state(os.path.join(run_dir, "state.json")))
        return view


def fresh_run_state(run_dir):
    view = read_view(run_dir, with_receipt=True, with_state=True)
    if view is None:
        return None
    state, receipt = view.pop("run_state"), view.pop("receipt", {})
    state.update(status=view["status"], collaboration=view, gate_verdict=receipt.get("gate_verdict"),
                 verify_results=receipt.get("verify_results", []), flags=receipt.get("flags", []),
                 review_summary=receipt.get("review_summary", ""), review_recommended=False)
    return state


def reserve_round(run_dir, task, record, *, detach):
    """Caller holds run_lock. Reservation precedes launch; the lease is inherited by the owner."""
    with open_lease(run_dir, create=True) as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CollaborationError("The preceding round still owns the task") from exc
        begin_round(record, detach=detach)
        save_collaboration(run_dir, record)
        archive_artifacts(run_dir, "diff.patch", "receipt.json")
        child = None
        if detach:
            child = subprocess.Popen(
                [sys.executable, RUNNER_SCRIPT, "_collaboration-worker", "--runs-root", os.path.dirname(run_dir),
                 "--run-id", record["run_id"], "--lease-fd", str(lease.fileno()), "--", task],
                start_new_session=True, pass_fds=(lease.fileno(),), stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            threading.Thread(target=child.wait, daemon=True).start()
        now = time.time()
        options = record["options"]
        state = {
            "task": task, "status": "running", "mode": options["mode"], "cwd": record["checkout"]["cwd"],
            "started_at": now, "updated_at": now, "session_id": record["session_id"], "model": options["model"],
            "runner_pid": child.pid if child else os.getpid(), "pid": None, "last_action": "Starting collaboration round",
            "turns": 0, "usage": None, "cost_usd": None, "collaboration_run_id": record["run_id"],
            "collaboration": collaboration_view(record, running=True, check_workspace=False),
        }
        write_state(os.path.join(run_dir, "state.json"), state)
        return child, os.dup(lease.fileno()) if child is None else None


def dispatch_prompt(child, prompt, run_dir, run_id):
    # Lock through the pipe close so the worker cannot launch on partial/uncertain input.
    with run_lock(run_dir):
        record = load_collaboration(run_dir)
        if record["run_id"] != run_id or record["status"] != "dispatching":
            child.stdin.close()
            raise CollaborationError("Round is no longer pending")
        try:
            data = prompt.encode("utf-8")
            with child.stdin:
                if child.stdin.write(data) != len(data):
                    raise OSError("Short input write")
        except (OSError, UnicodeError, ValueError) as exc:
            mark(record, "owner_input", "failed")
            record.update(status="interrupted", question=None)
            save_collaboration(run_dir, record)
            raise CollaborationError("Answer or start was recorded, but delivery is uncertain; inspect status", 503) from exc
        mark(record, "owner_input", "written")
        save_collaboration(run_dir, record)


def start_collaboration(args, cwd, task, run_dir, raw_prompt):
    if args._detached or args.resume is not None or args.worktree is not None or args.new or args.retries:
        raise CollaborationError("Start collaboration with a fresh task in an existing Git checkout; no resume, worktree or retry flags", 400)
    if not raw_prompt.strip():
        raise CollaborationError("Expected a collaboration task prompt", 400)
    check_run_directory(run_dir)
    with run_lock(run_dir):
        if load_collaboration(run_dir) or os.path.lexists(os.path.join(run_dir, "state.json")):
            raise CollaborationError("Use a fresh task slug for collaboration")
        record = new_collaboration(cwd, immutable_options(args))
        child, fd = reserve_round(run_dir, task, record, detach=args.detach)
    if child:
        dispatch_prompt(child, raw_prompt, run_dir, record["run_id"])
        print(compact_json(redact_data({"ok": True, "task": task, "status": "dispatching", "run_dir": run_dir,
                                        "pid": child.pid, "collaboration": read_view(run_dir)})), flush=True)
        return 0
    with os.fdopen(fd, "r+b") as lease:
        return execute_round(run_dir, record["run_id"], raw_prompt, lease)


def answer_collaboration(task, runs_root, payload):
    run_dir = task_directory(task, runs_root)
    with run_lock(run_dir):
        record = load_collaboration(run_dir)
        if not record:
            raise CollaborationError("No collaboration task found", 404)
        record = effective_record(run_dir, record)
        prepared = prepare_answer(record, payload)
        child = None
        if prepared is not None:
            record, prompt = prepared
            child, _ = reserve_round(run_dir, task, record, detach=True)
    if child:
        dispatch_prompt(child, prompt, run_dir, record["run_id"])
    return {"ok": True, **read_view(run_dir)}


def stop_round_locked(run_dir, state):
    """Persist a stop before allowing another answer; only the runner stops its child."""
    record = load_collaboration(run_dir)
    if not record:
        return False
    # Publish cancellation to the running monitor first. A reader also interprets
    # this state as stopped if the stopper dies before replacing collaboration.json.
    active = owner_active(run_dir)
    state.update(status="stopped", updated_at=time.time(), in_flight_tools={}, exit_code=None if active else 130,
                 collaboration_run_id=record["run_id"])
    record.update(status="stopped", question=None)
    state["collaboration"] = collaboration_view(record, check_workspace=False)
    write_state(os.path.join(run_dir, "state.json"), state)
    save_collaboration(run_dir, record)
    return True


class CollaborationMonitor(StreamMonitor):
    def __init__(self, state, run_dir, record):
        self.record = record
        self.native_session = ""
        self.output = None
        self.result_count = 0
        self.invalid_wire = False
        self.observed_tools = {}
        opts = record["options"]
        super().__init__(state, os.path.join(run_dir, "events.jsonl"), os.path.join(run_dir, "state.json"),
                         quiet_text=opts["quiet_text"], quiet_stream=opts["quiet_stream"] or bool(record["session_id"]))

    def observe(self, phase, outcome, **updates):
        with run_lock(self.run_dir):
            current = effective_record(self.run_dir, load_collaboration(self.run_dir))
            if current["run_id"] != self.record["run_id"] or self.cancelled():
                return
            current.update(updates)
            mark(current, phase, outcome)
            save_collaboration(self.run_dir, current)
            self.record.clear()
            self.record.update(current)
            self.state["collaboration"] = collaboration_view(current, running=True, check_workspace=False)

    def observe_native_input(self, outcome):
        self.observe("native_input", outcome)

    def observe_execution(self, obj):
        with run_lock(self.run_dir):
            current = effective_record(self.run_dir, load_collaboration(self.run_dir))
            if current["run_id"] != self.record["run_id"] or self.cancelled():
                return
            if observe_tools(current, obj, self.observed_tools):
                save_collaboration(self.run_dir, current)
                self.record.clear()
                self.record.update(current)

    def process_line(self, raw_line):
        try:
            obj = json.loads(raw_line)
        except json.JSONDecodeError:
            return super().process_line(raw_line)
        except (ValueError, RecursionError):
            self.invalid_wire = True
            self.thrash_reason = "Collaboration stream JSON exceeds supported limits"
            return
        if not isinstance(obj, dict):
            return
        top_level = obj.get("parent_tool_use_id") is None
        kind, sid = obj.get("type"), obj.get("session_id")
        if self.native_session and sid == self.native_session and kind in {"assistant", "user"}:
            self.observe_execution(obj)
        if top_level and kind == "system" and obj.get("subtype") == "init":
            expected = self.record["session_id"]
            cwd = obj.get("cwd")
            if (not valid_session(sid) or expected and sid != expected or not isinstance(cwd, str)
                    or os.path.realpath(cwd) != self.record["checkout"]["cwd"]):
                self.invalid_wire = True
                return
            self.native_session = sid
            self.observe("native_init", "observed", status="running", session_id=sid)
        if kind == "result":
            if not top_level:
                return
            self.result_count += 1
            if (self.native_session and sid == self.native_session and obj.get("subtype") == "success"
                    and obj.get("is_error") is False and not obj.get("permission_denials")):
                self.output = obj.get("structured_output")
        if not top_level or not valid_session(sid) or sid != self.native_session:
            obj.pop("session_id", None)
        try:
            super().process_line(json.dumps(obj))
        except (TypeError, AttributeError, ValueError, RecursionError):
            self.invalid_wire = True
            self.thrash_reason = "Invalid collaboration stream event"


def worker_command(record):
    opts = record["options"]
    # Use the same unchanged native permission modes as the regular runner.
    cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
           "--forward-subagent-text", "--permission-mode", "dontAsk" if opts["dont_ask"] else MODE_TO_PERM[opts["mode"]],
           "--json-schema", SCHEMA]
    for flag, value in (("resume", record["session_id"]), ("agent", opts["agent"]),
                        ("allowedTools", opts["allowed_tools"]), ("model", opts["model"]), ("effort", opts["effort"])):
        if value:
            cmd.extend([f"--{flag}", value])
    return cmd


def evaluate_round(monitor, record, prompt):
    cwd, opts = record["checkout"]["cwd"], record["options"]
    verification, checked = "not_run", None
    empty = {"flags": [], "verify_results": [], "files_changed": [], "diff_lines": {"total": 0}, "diff": ""}
    try:
        check_checkpoint(record)
        # The stored options are trusted by shape only. A name the validator refuses must stop
        # here, before an executor starts, as a failed round with a receipt rather than a hang.
        try:
            opts["skills"] = prescribed_skills(opts["skills"])
        except ValueError as exc:
            raise CollaborationError(f"Stored collaboration options have an {exc}", 422) from exc
        prompt = build_prompt(prompt, opts["mode"], opts["omc"], opts["criteria"], opts["scope"], opts["verify"],
                             skills=opts["skills"])
        _, outcome = run_once(worker_command(record), f"{prompt}\n\n{GUIDANCE}", cwd, monitor,
                              opts["idle_timeout"], opts["tool_timeout"], opts["max_time"], opts["heartbeat"])
        # run_once resets the per-attempt counts, so fold them in before anything else runs.
        monitor.state["tool_usage"] = tool_usage_view(merge_tool_usage(monitor), omc=opts["omc"], skills=opts["skills"])
        if outcome == "stopped" or monitor.cancelled():
            raise RunCancelled
        if outcome in {"stalled", "max_time"}:
            return "interrupted", None, verification, "fail", empty, "", None
        if outcome != "ok" or monitor.result_count != 1 or monitor.invalid_wire or not monitor.native_session:
            monitor.observe("structured_result", "invalid")
            raise CollaborationError("Claude Code did not finish a single valid collaboration turn", 422)
        question = worker_handoff(monitor.output)
        monitor.observe("structured_result", "validated")
        if writers_unverified(record):
            raise CollaborationError("Background/Team writers cannot be verified as quiescent; inspect partial work", 422)
        checked = check_checkpoint(record, compare_content=False)
        if question:
            files, _, _, lines, diff = baseline_changes(cwd, pinned_baseline(record))
            check_checkpoint({**record, "checkpoint": checked})
            return "waiting_input", question, verification, None, {**empty, "files_changed": files, "diff_lines": lines, "diff": diff}, "", checked
        verdict, gate = run_deterministic_gate(cwd, pinned_baseline(record), opts["mode"], opts["scope"], opts["verify"],
                                               monitor, external_checkpoint=True)
        if opts["verify"]:
            results = gate["verify_results"]
            verification = "passed" if len(results) == len(opts["verify"]) and all(r["passed"] for r in results) else "failed"
        check_checkpoint({**record, "checkpoint": checked})
        review = ""
        if should_run_adversarial_review(verdict, opts["mode"], gate["diff_lines"]["total"], opts["review_threshold"], opts["auto_review"]):
            review = adversarial_review(cwd, opts["criteria"], gate, monitor)
            check_checkpoint({**record, "checkpoint": checked})
            if verdict == "pass" and review.startswith("CONCERNS:"):
                verdict = "warn"
        status = "ready_for_review" if verdict in {"pass", "warn"} and verification != "failed" else "failed"
        return status, None, verification, verdict, gate, review, checked
    except RunCancelled:
        return "stopped", None, "not_run", "fail", empty, "", None
    except CollaborationError as exc:
        monitor.emit("error", str(exc), level="error")
        status = "conflict" if exc.http_status == 409 else "failed"
        return status, None, "stale" if verification != "not_run" else "not_run", "fail", empty, "", None
    except (OSError, subprocess.TimeoutExpired):
        monitor.emit("error", "Unable to execute or verify collaboration round", level="error")
        return "failed", None, "not_run", "fail", empty, "", None


def execute_round(run_dir, run_id, prompt, lease):
    with run_lock(run_dir):
        record = load_collaboration(run_dir)
        state = load_state(os.path.join(run_dir, "state.json"))
        if (not record or record["run_id"] != run_id or record["status"] != "dispatching"
                or state.get("status") == "stopped" or state.get("runner_pid") != os.getpid()
                or state.get("collaboration_run_id") != run_id or not prompt.strip()):
            return 130
        owner_input = (record.get("round_evidence") or {}).get("current", {}).get("phases", {}).get("owner_input", {}).get("outcome")
        if owner_input not in {"written", "not_applicable"}:
            record.update(status="interrupted", question=None)
            save_collaboration(run_dir, record)
            state.update(status="interrupted", exit_code=130, collaboration=collaboration_view(record, check_workspace=False))
            write_state(os.path.join(run_dir, "state.json"), state)
            return 130
        monitor = CollaborationMonitor(state, run_dir, record)
    result = evaluate_round(monitor, record, prompt)
    status, question, verification, verdict, gate, review, fingerprint = result
    if status in {"failed", "interrupted"} and not gate["diff"]:
        try:
            fingerprint = check_checkpoint(record, compare_content=False)
            files, _, _, lines, diff = baseline_changes(state["cwd"], pinned_baseline(record))
            check_checkpoint({**record, "checkpoint": fingerprint})
            gate.update(files_changed=files, diff_lines=lines, diff=diff)
        except (CollaborationError, OSError, subprocess.TimeoutExpired):
            status, fingerprint = "conflict", None
            if verification != "not_run":
                verification = "stale"
    with run_lock(run_dir):
        current = effective_record(run_dir, load_collaboration(run_dir))
        if current["run_id"] != run_id or current["status"] == "stopped" or monitor.cancelled():
            return 130
        # Verify the artifact did not change between the gate and publication.
        if fingerprint is not None:
            try:
                check_checkpoint({**record, "checkpoint": fingerprint})
            except CollaborationError:
                status, question, verdict = "conflict", None, "fail"
                if verification != "not_run":
                    verification = "stale"
                gate["verify_results"], review = [], ""
        record.clear()
        record.update(current)
        record.update(status=status, question=question, verification=verification)
        mark(record, "verification", verification)
        if fingerprint is not None:
            record["checkpoint"] = fingerprint
            mark(record, "artifact_check", "drifted" if status == "conflict" else "matched")
        view = collaboration_view(record, check_workspace=False)
        ok = status in {"waiting_input", "ready_for_review"}
        state.update(status="done" if status == "ready_for_review" else status, exit_code=0 if ok else 1,
                     pid=None, in_flight_tools={}, collaboration=view, gate_verdict=verdict, flags=gate["flags"],
                     verify_results=gate["verify_results"], diff_lines=gate["diff_lines"], review_summary=review,
                     auto_fix_used=0, last_action={"waiting_input": "Waiting for Brain", "ready_for_review": "Ready for Brain review"}.get(status, status))
        state["diff_recorded"] = bool(gate["diff"]) or status in {"waiting_input", "ready_for_review", "failed"}
        if state["diff_recorded"]:
            state["git_status"] = git_output(state["cwd"], "status", "--short").rstrip()
            state["git_diff_stat"] = delivery_stat(gate, unverified=status == "conflict")
            atomic_write_text(os.path.join(run_dir, "diff.patch"), redact_secrets(gate["diff"]).encode("utf-8", "backslashreplace")[:DIFF_LIMIT].decode("utf-8", "ignore"))
        else:
            state["git_status"], state["git_diff_stat"] = collect_git_summary(state["cwd"])
        payload = {"task": state["task"], "status": state["status"], "run_id": run_id, "session_id": record["session_id"],
                   "task_id": record["task_id"], "contract_revision": record["contract_revision"],
                   "baseline_commit": record["checkout"]["head"], "artifact_fingerprint": record["checkpoint"],
                   "exit_code": state["exit_code"], "model": state["model"], "cost_usd": state["cost_usd"],
                   "turns": state["turns"], "duration_s": round(time.time() - state["started_at"], 2),
                   "gate_verdict": verdict, "verification": verification, "flags": gate["flags"],
                   "verify_results": gate["verify_results"], "diff_lines": gate["diff_lines"], "review_summary": review,
                   "files_changed": gate["files_changed"], "criteria": record["options"]["criteria"],
                   "claude_summary": state.get("final_summary", ""), "auto_fix_used": 0,
                   "tool_usage": state.get("tool_usage") or {"coverage": "unknown"}}
        if status in {"ready_for_review", "failed"}:
            payload = compact_receipt(payload)
            atomic_write_text(os.path.join(run_dir, "receipt.json"), compact_json(payload))
        monitor.write_state()
        mark(record, "publication", "published")
        save_collaboration(run_dir, record)
        lease.close()  # A visible waiting state must be immediately answerable.
    print(compact_json(redact_data(payload)), flush=True)
    return 0 if ok else 1


def task_directory(task, runs_root):
    run_dir = os.path.join(os.path.abspath(runs_root), requested_task(task))
    if not os.path.isdir(run_dir):
        raise CollaborationError("Run not found", 404)
    check_run_directory(run_dir)
    return run_dir


def cmd_collaboration_worker(args):
    run_dir = task_directory(args.task, args.runs_root)
    with os.fdopen(args.lease_fd, "r+b") as lease:
        if not os.path.samestat(os.fstat(lease.fileno()), os.lstat(os.path.join(run_dir, LEASE))):
            return 130
        return execute_round(run_dir, args.run_id, sys.stdin.read(), lease)


def cmd_collaboration(args):
    try:
        if args.subcommand == "answer":
            raw = sys.stdin.buffer.read(32 * 1024 + 1)
            if len(raw) > 32 * 1024:
                raise CollaborationError("Answer payload is too large", 400)
            try:
                payload = json.loads(raw)
            except (ValueError, RecursionError) as exc:
                raise CollaborationError("Expected a JSON answer", 400) from exc
            data = answer_collaboration(args.task, args.runs_root, payload)
        else:
            run_dir = os.path.join(os.path.abspath(args.runs_root), requested_task(args.task))
            data = fresh_run_state(run_dir) if args.run_state else read_view(run_dir, with_receipt=args.with_receipt)
            if data is None:
                raise CollaborationError("No collaboration task found", 404)
    except CollaborationError as exc:
        data = {"error": str(exc), "http_status": exc.http_status}
    except (OSError, ValueError):
        data = {"error": "Collaboration state or dispatch unavailable; inspect status before initiating a new task", "http_status": 503}
    print(compact_json(redact_data(data)))
    return int("error" in data)
