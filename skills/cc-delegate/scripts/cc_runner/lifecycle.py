"""Run orchestration: cmd_run, detach/reserve, contracts, and receipts."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from uuid import uuid4

from .common import (
    DIFF_LIMIT, MODE_TO_PERM, RECEIPT_STATE_FIELDS, RUNNER_SCRIPT, RunCancelled,
    atomic_write_text, compact_json, fmt_offset, intervention_fields, load_interventions, load_reworks,
    load_state, open_regular_text, redact_data, redact_secrets, rework_fields, run_is_active, run_lock,
    sanitize_task_name, write_state,
)
from .execution import run_once as execution_run_once
from .gate import (
    adversarial_review, check_delivery, compact_receipt, compute_gate_verdict, repair_prompt, rework_fallback_flags,
    run_deterministic_gate, scan_diff_anti_gaming, should_run_adversarial_review, structural_flags,
)
from .git_ops import baseline_from_anchor, capture_baseline, baseline_changes, clean_git_anchor, delivery_diff, is_test_file, linked_worktree
from .collaboration import CollaborationError, has_collaboration
from .monitor import StreamMonitor, build_prompt, merge_tool_usage, tool_usage_view
from .skill_names import prescribed_skills


def archive_artifacts(run_dir: str, *names: str) -> None:
    suffix = time.time_ns()
    for name in names:
        path = os.path.join(run_dir, name)
        if os.path.isfile(path):
            os.rename(path, f"{path}.{suffix}")


def contract_fields(args):
    return {f"contract_{key}": getattr(args, key) or [] for key in ("scope", "verify", "criteria", "skills")}


def resume_contract(run_dir, state):
    # State/API views stay redacted. The owner-only file preserves any original
    # verification arguments that redaction would otherwise change on resume.
    try:
        with open_regular_text(os.path.join(run_dir, "contract.json")) as file:
            saved = json.load(file)
    except (OSError, ValueError):
        saved = {}
    return {key: saved.get(f"contract_{key}", state.get(f"contract_{key}", state.get("criteria", []) if key == "criteria" else []))
            for key in ("scope", "verify", "criteria", "skills")}


def reserve_detached_run(args, cwd, task, run_dir, raw_prompt, prior, extra_fields):
    # Caller owns run_lock. Share the run --detach handoff with steer and rework so a
    # history append and task reservation cannot race a second launch. The caller decides
    # which history the reserved state carries: a human's or the Brain's.
    if has_collaboration(run_dir):
        raise CollaborationError("Use the collaboration answer interface, not legacy resume")
    prompt_path = os.path.join(run_dir, "prompt.txt")
    cmd = [sys.executable, RUNNER_SCRIPT, "run", "--_detached", "--prompt-file", prompt_path,
           "--task", task, "--cwd", cwd, "--runs-root", os.path.dirname(run_dir)]
    for name in ("mode", "auto_fix_max", "review_threshold", "idle_timeout", "tool_timeout", "max_time", "retries",
                 "heartbeat", "resume", "worktree", "omc", "agent", "allowed_tools", "ui_port", "model", "effort"):
        value = getattr(args, name)
        if value is not None:
            cmd.append(f"--{name.replace('_', '-')}={value}")
    for name in ("auto_review", "quiet_stream", "quiet_text", "new", "dont_ask", "no_ui"):
        if getattr(args, name):
            cmd.append(f"--{name.replace('_', '-')}")
    # Keep the prompt and raw verification inputs out of process arguments.
    payload = {"prompt": raw_prompt, **{key: getattr(args, key) for key in ("verify", "scope", "criteria", "skills")},
               "previous_workspace": [prior.get("worktree_cwd"), prior.get("session_id")]}
    atomic_write_text(prompt_path, compact_json(payload))
    receipt_path = os.path.join(run_dir, "receipt.json")
    saved_receipt = f"{receipt_path}.{time.time_ns()}"
    child = None
    try:
        with open(os.path.join(run_dir, "runner.log"), "w", encoding="utf-8") as log:
            child = subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        if os.path.isfile(receipt_path):
            os.rename(receipt_path, saved_receipt)
        now = time.time()
        state = {"task": task, "status": "running", "mode": args.mode, "cwd": cwd, "reserved": True,
                 "updated_at": now, "started_at": now, "runner_pid": child.pid, "last_action": "正在启动...",
                 **contract_fields(args), **extra_fields}
        if args.resume and not args.new:
            state["session_id"] = prior.get("session_id", "") if args.resume == "__AUTO__" else args.resume
        write_state(os.path.join(run_dir, "state.json"), state)
    except OSError:
        # The child cannot claim the reservation while we hold run_lock.
        if child is not None:
            child.kill()
            child.wait()
        if os.path.lexists(saved_receipt):
            os.replace(saved_receipt, receipt_path)
        os.unlink(prompt_path)
        raise
    # The standalone server outlives its workers. Reap our own child so a
    # subsequent interrupt does not mistake a zombie for a live runner.
    threading.Thread(target=child.wait, daemon=True).start()
    return child.pid


def detach_run(args, cwd: str, task: str, run_dir: str, raw_prompt: str) -> int:
    with run_lock(run_dir):
        prior = load_state(os.path.join(run_dir, "state.json"))
        if run_is_active(prior):
            print(f"Error: task is already active: {redact_secrets(task)}", file=sys.stderr)
            return 1
        pid = reserve_detached_run(args, cwd, task, run_dir, raw_prompt, prior,
                                   intervention_fields(load_interventions(run_dir)))
    print(compact_json(redact_data({"ok": True, "task": task, "pid": pid, "status": "running", "run_dir": run_dir})), flush=True)
    return 0


def cmd_run(args: argparse.Namespace, run_once_fn=None) -> int:
    # run_once_fn indirection keeps patch.object(facade, 'run_once') effective.
    run_once_fn = run_once_fn or execution_run_once
    cwd = os.path.abspath(args.cwd)
    if not os.path.isdir(cwd):
        print(f"Error: --cwd does not exist: {cwd}", file=sys.stderr)
        return 2
    # Reject a malformed skill name before any executor starts, and keep the normalised names.
    try:
        args.skills = prescribed_skills(args.skills)
    except ValueError as exc:
        print(f"Error: --skills: {exc}", file=sys.stderr)
        return 2

    if (not getattr(args, "collaborative", False) and args.task
            and has_collaboration(os.path.join(os.path.abspath(args.runs_root), args.task))):
        print(compact_json({"error": "Use answer for collaboration continuation; choose a new task slug for legacy runs", "http_status": 409}), flush=True)
        return 1

    if args._detached:
        raw_prompt = ""  # The task reservation is checked before consuming its payload.
    elif args.prompt_file:
        with open(args.prompt_file, encoding="utf-8") as f:
            raw_prompt = f.read()
    elif args.prompt == "-" or (args.prompt is None and not sys.stdin.isatty()):
        raw_prompt = sys.stdin.read()
    elif args.prompt:
        raw_prompt = args.prompt
    else:
        print("Error: provide a prompt, --prompt-file, or stdin", file=sys.stderr)
        return 2

    task = args.task or sanitize_task_name("")
    run_dir = os.path.join(os.path.abspath(args.runs_root), task)
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    try:
        if getattr(args, "collaborative", False):
            from .collaboration_run import start_collaboration
            return start_collaboration(args, cwd, task, run_dir, raw_prompt)
        if has_collaboration(run_dir):
            raise CollaborationError("Use answer for collaboration continuation; choose a new task slug for legacy runs")
    except CollaborationError as exc:
        print(compact_json({"error": str(exc), "http_status": exc.http_status}), flush=True)
        return 1
    if args.detach and not args._detached:
        return detach_run(args, cwd, task, run_dir, raw_prompt)
    state_path = os.path.join(run_dir, "state.json")
    events_path = os.path.join(run_dir, "events.jsonl")
    sid_path = os.path.join(run_dir, "last_session_id")
    receipt_path = os.path.join(run_dir, "receipt.json")

    perm_mode = "dontAsk" if args.dont_ask else MODE_TO_PERM[args.mode]
    worktree_option = args.worktree
    now = time.time()
    state_dict = {
        "task": task,
        "status": "running",
        "mode": args.mode,
        "permission_mode": perm_mode,
        "cwd": cwd,
        "model": args.model or "",
        "session_id": "",
        "started_at": now,
        "receipt_id": uuid4().hex,
        "updated_at": now,
        "last_substantive_at": now,
        "last_ping_at": None,
        "ping_count": 0,
        "idle_timeout": args.idle_timeout,
        "tool_timeout": args.tool_timeout,
        "max_time": args.max_time,
        "turns": 0,
        "retries_used": 0,
        "in_flight_tools": {},
        "last_action": "正在启动...",
        "cost_usd": None,
        "usage": None,
        "exit_code": None,
        "git_status": "",
        "git_diff_stat": "",
        "final_summary": "",
        "pid": None,
        "runner_pid": os.getpid(),
        "criteria": args.criteria or [],
        "dont_ask": bool(args.dont_ask),
        "allowed_tools": args.allowed_tools or "",
        "skills": args.skills or [],
        "tool_usage": None,
    }

    patch_path = os.path.join(run_dir, "diff.patch")
    with run_lock(run_dir):
        if has_collaboration(run_dir):
            print(compact_json({"error": "Collaboration task cannot be restarted through run", "http_status": 409}))
            return 1
        prior = load_state(state_path)
        previous_worktree, previous_sid = prior.get("worktree_cwd"), prior.get("session_id")
        owns_reservation = args._detached and prior.get("reserved") and prior.get("runner_pid") == os.getpid()
        if args._detached and not owns_reservation:
            return 130
        if owns_reservation:
            with open(args.prompt_file, encoding="utf-8") as file:
                payload = json.load(file)
            os.unlink(args.prompt_file)
            raw_prompt = payload["prompt"]
            previous_worktree, previous_sid = payload["previous_workspace"]
            for key in ("verify", "scope", "criteria", "skills"):
                setattr(args, key, payload[key])
            state_dict["criteria"] = args.criteria or []
            state_dict["skills"] = args.skills or []
        if run_is_active(prior) and not owns_reservation:
            print(f"Error: task is already active: {redact_secrets(task)}", file=sys.stderr)
            return 1
        was_stopped = owns_reservation and prior.get("status") == "stopped"
        resume_sid: str | None = None
        if args.resume is not None and not args.new:
            if args.resume == "__AUTO__":
                if os.path.exists(sid_path):
                    with open(sid_path, encoding="utf-8") as f:
                        resume_sid = f.read().strip() or None
            else:
                resume_sid = args.resume.strip() or None
        state_dict["session_id"] = resume_sid or ""
        if resume_sid and resume_sid == previous_sid and previous_worktree:
            if existing := linked_worktree(cwd, previous_worktree):
                cwd = existing
                state_dict.update(cwd=cwd, worktree_cwd=cwd)
                worktree_option = None
        contract = contract_fields(args)
        atomic_write_text(os.path.join(run_dir, "contract.json"), compact_json(contract))
        reworks = load_reworks(run_dir)
        evidence = prior.get("rework_evidence") if owns_reservation else None
        evidence = evidence if isinstance(evidence, dict) else None
        is_rework = owns_reservation and prior.get("is_rework") is True
        state_dict.update(contract, auto_fix_max=args.auto_fix_max, auto_review=args.auto_review,
                          review_threshold=args.review_threshold, **intervention_fields(load_interventions(run_dir)),
                          **rework_fields(reworks), rework_count=len(reworks))
        if owns_reservation and prior.get("explanatory") is True:
            state_dict["explanatory"] = True
        # Keep previous artifacts without serving stale receipts for an active run.
        names = ("diff.patch", "receipt.json") if resume_sid or was_stopped else ("diff.patch", "receipt.json", "events.jsonl")
        archive_artifacts(run_dir, *names)
        if resume_sid:
            atomic_write_text(sid_path, resume_sid)
        if was_stopped:
            state_dict.update(status="stopped", exit_code=130)
        monitor = StreamMonitor(state_dict, events_path, state_path, quiet_text=args.quiet_text,
                                quiet_stream=args.quiet_stream)
        monitor.write_state()

    model_disp = args.model or "inherit (~/.claude/settings.json)"
    ui_line = f"claude-agent ui --port {args.ui_port}"
    if not args.no_ui:
        from .server import ensure_ui_running  # Lazy: server imports control, which imports lifecycle.
        ui_ok, ui_url = ensure_ui_running(args.ui_port)
        ui_line = f"{ui_url} (active)" if ui_ok else f"{ui_url} (unavailable; run: claude-agent ui)"
    max_disp = "unlimited" if args.max_time <= 0 else f"{args.max_time}s"
    if not args.quiet_stream:
        print(redact_secrets(f"┌─ claude-agent [{task}] ──────────────────────────────────────────"))
        print(redact_secrets(f"│ cwd: {cwd} | mode: {args.mode} ({perm_mode}) | model: {model_disp}"))
        print(f"│ watchdog: idle={args.idle_timeout}s | tool={args.tool_timeout}s | max={max_disp} | retries={args.retries}")
        if resume_sid:
            print(redact_secrets(f"│ resuming session: {resume_sid}"))
        print(redact_secrets(f"│ live dashboard: {ui_line} | tail: claude-agent tail {task} -f"))
        print("└──────────────────────────────────────────────────────────────────────", flush=True)

    full_prompt = build_prompt(raw_prompt, args.mode, args.omc, args.criteria, args.scope, args.verify, skills=args.skills)

    def build_cmd(cur_resume: str | None) -> list[str]:
        cmd = [
            "claude", "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--forward-subagent-text",
            "--permission-mode", perm_mode,
        ]
        if cur_resume:
            cmd.extend(["--resume", cur_resume])
        if worktree_option is not None:
            if worktree_option:
                cmd.extend(["--worktree", worktree_option])
            else:
                cmd.append("--worktree")
        if args.agent:
            cmd.extend(["--agent", args.agent])
        if args.allowed_tools:
            cmd.extend(["--allowedTools", args.allowed_tools])
        # ONLY forward --model / --effort if explicitly specified by caller!
        if args.model:
            cmd.extend(["--model", args.model])
        if args.effort:
            cmd.extend(["--effort", args.effort])
        return cmd

    def attempt_run(session, prompt):
        nonlocal cwd, baseline, worktree_option
        try:
            rc, outcome = run_once_fn(build_cmd(session), prompt, cwd, monitor, args.idle_timeout, args.tool_timeout,
                                   args.max_time, args.heartbeat)
        except OSError as exc:
            monitor.emit("error", "Unable to start Claude", detail=str(exc), level="error")
            return 1, "failed"
        # The attempt ran, so its observations are kept whatever happens to the worktree below.
        merge_tool_usage(monitor)
        if worktree_option is not None and monitor.reported_cwd:
            try:
                if isolated := linked_worktree(cwd, monitor.reported_cwd):
                    # Claude creates the linked worktree from a clean commit.
                    # Compare to that HEAD, not to the original checkout's dirty files.
                    isolated_baseline = capture_baseline(isolated, clean_worktree=True)
                    # The original commit predates Claude's work, even if the
                    # linked checkout now points at a commit Claude created.
                    isolated_baseline["head_sha"] = baseline["head_sha"]
                    baseline = isolated_baseline
                    cwd, worktree_option = isolated, None
                    monitor.state.update(cwd=cwd, worktree_cwd=cwd)
                    monitor.save_state()
            except (OSError, subprocess.TimeoutExpired) as exc:
                monitor.emit("error", "Unable to identify the Claude worktree", detail=str(exc), level="error")
                return 1, "failed"
        return rc, outcome

    attempt = 0
    cur_resume = resume_sid
    cur_prompt = full_prompt
    auto_fix_used = 0
    review_summary = ""
    gate = {"flags": [], "verify_results": [], "files_changed": [],
            "diff_lines": {"added": 0, "deleted": 0, "total": 0}, "diff": None}
    verdict = "fail"
    cumulative = None
    try:
        baseline = capture_baseline(cwd) if not was_stopped else None
        if is_rework and baseline is not None and evidence:
            cumulative = baseline_from_anchor(cwd, baseline, evidence.get("anchor"))
            baseline = cumulative if cumulative is not None else baseline
    except (OSError, subprocess.TimeoutExpired) as exc:
        monitor.emit("error", "Unable to capture the workspace baseline", detail=str(exc), level="error")
        baseline = None
    retained = evidence.get("flags") if evidence and cumulative is None else []
    incomplete = is_rework and cumulative is None
    final_rc, final_outcome = (130, "stopped") if was_stopped else (1, "failed")

    while baseline is not None:
        rc, outcome = attempt_run(cur_resume, cur_prompt)
        if outcome == "stalled" and attempt < args.retries and monitor.state.get("session_id"):
            attempt += 1
            monitor.state["retries_used"] = attempt
            monitor.state["status"] = "retrying"
            monitor.state["in_flight_tools"] = {}
            if not monitor.save_state():
                final_outcome = "stopped"
                break
            cur_resume = monitor.state["session_id"]
            cur_prompt = (
                "Previous request stalled/timed out. Inspect current workspace and git status, "
                "and continue seamlessly from where you left off to complete the remaining task."
            )
            monitor.emit(
                "retry",
                f"🔄 Auto-resuming stalled session ({attempt}/{args.retries}): {cur_resume}",
                level="warn",
            )
            continue

        final_rc = rc
        final_outcome = outcome
        break

    while final_outcome == "ok" and not monitor.cancelled():
        try:
            verdict, gate = run_deterministic_gate(cwd, baseline, args.mode, args.scope, args.verify, monitor)
        except RunCancelled:
            final_rc, final_outcome = 130, "stopped"
            break
        except (OSError, subprocess.TimeoutExpired) as exc:
            monitor.emit("error", "Unable to evaluate workspace changes", detail=str(exc), level="error")
            final_rc, final_outcome = 1, "failed"
            verdict = "fail"
            break
        if incomplete:
            gate["flags"] = rework_fallback_flags(gate["flags"], retained)
            verdict = compute_gate_verdict(gate["flags"])
        if (verdict != "fail" or args.mode == "review" or auto_fix_used >= args.auto_fix_max
                or not monitor.state.get("session_id") or monitor.cancelled()):
            break
        auto_fix_used += 1
        monitor.emit("auto_fix", f"Attempting self-repair ({auto_fix_used}/{args.auto_fix_max})", level="warn")
        final_rc, final_outcome = attempt_run(monitor.state["session_id"], repair_prompt(gate))

    if monitor.cancelled():
        final_outcome = "stopped"
    if baseline is not None and final_outcome != "ok":
        try:
            changed, deleted, _, lines, diff = baseline_changes(cwd, baseline)
            gate.update(files_changed=changed, diff_lines=lines, diff=diff)
            gate["flags"] = scan_diff_anti_gaming(diff, changed, [path for path in deleted if is_test_file(path)])
            gate["verify_results"] = []  # Earlier checks are not evidence for this final diff.
            verdict = "escalate" if compute_gate_verdict(gate["flags"]) == "escalate" else "fail"
        except (OSError, subprocess.TimeoutExpired) as exc:
            monitor.emit("error", "Unable to capture the final workspace changes", detail=str(exc), level="error")
    if incomplete and final_outcome != "ok":
        gate["flags"] = rework_fallback_flags(gate["flags"], retained)
        if compute_gate_verdict(gate["flags"]) == "escalate":
            verdict = "escalate"
    if final_outcome == "thrashing" or (verdict == "fail" and final_outcome == "ok" and args.mode in ("auto", "code")):
        verdict = "escalate"
    diff_lines = gate["diff_lines"]
    recommend = args.mode in ("auto", "code") and diff_lines["total"] > args.review_threshold
    if (final_outcome == "ok" and not monitor.cancelled()
            and should_run_adversarial_review(verdict, args.mode, diff_lines["total"], args.review_threshold, args.auto_review)):
        try:
            review_summary = adversarial_review(cwd, args.criteria, gate, monitor)
        except RunCancelled:
            final_outcome = "stopped"
        if verdict == "pass" and review_summary.startswith("CONCERNS:"):
            verdict = "warn"

    statuses = {"ok": ("done", 0), "stalled": ("stalled", 124), "max_time": ("timeout", 125),
                "stopped": ("stopped", 130), "thrashing": ("thrashing", 126)}
    with run_lock(run_dir):
        stored = load_state(state_path)
        if stored.get("started_at") != monitor.state["started_at"]:
            return 130
        if not check_delivery(cwd, baseline, gate):
            verdict, review_summary, recommend = "escalate", "", False
        git_st, git_df, patch, recorded = delivery_diff(cwd, gate)
        monitor.state.update(git_status=git_st, git_diff_stat=git_df, gate_verdict=verdict, flags=gate["flags"],
                             verify_results=gate["verify_results"], diff_lines=gate["diff_lines"], auto_fix_used=auto_fix_used,
                             review_summary=review_summary, review_recommended=recommend, diff_recorded=recorded)
        status, exit_code = statuses.get(final_outcome, ("failed", final_rc if final_rc > 0 else 1))
        if final_outcome == "ok" and verdict not in ("pass", "warn"):
            status, exit_code = "failed", 1
        if stored.get("status") == "stopped":
            status, exit_code = "stopped", 130
        st = monitor.state
        anchor = evidence.get("anchor") if evidence else clean_git_anchor(cwd, baseline)
        st["rework_evidence"] = {"anchor": anchor, "flags": structural_flags(retained, gate["flags"])}
        st.update(status=status, exit_code=exit_code, in_flight_tools={}, **intervention_fields(load_interventions(run_dir)),
                  **rework_fields(load_reworks(run_dir)))
        # State and receipt carry the same projected shape; the receipt is the byte-capped copy.
        st["tool_usage"] = tool_usage_view(st["tool_usage"], omc=args.omc, skills=args.skills)
        sid = st.get("session_id") or ""
        receipt = compact_receipt({
            "task": task, "status": status, "exit_code": exit_code, "session_id": sid, "model": st["model"],
            "turns": st["turns"], "cost_usd": st["cost_usd"], "started_at": st["started_at"], "receipt_id": st["receipt_id"],
            "duration_s": round(time.time() - st["started_at"], 2),
            **{key: st[key] for key in RECEIPT_STATE_FIELDS}, "criteria": st["criteria"],
            "tool_usage": st["tool_usage"],
            "files_changed": gate["files_changed"], "claude_summary": st["final_summary"],
            "resume_cmd": f"claude --resume {shlex.quote(sid)}" if sid else "",
        })
        serialized = compact_json(receipt)
        atomic_write_text(patch_path, redact_secrets(patch).encode("utf-8")[:DIFF_LIMIT].decode("utf-8", "ignore"))
        monitor.write_state()
        atomic_write_text(receipt_path, serialized)
    if args.quiet_stream:
        print(serialized, flush=True)
        return exit_code

    git_st, git_df = redact_secrets(git_st), redact_secrets(git_df)
    dur = fmt_offset(monitor.state["started_at"])
    cost_str = f"${monitor.state['cost_usd']:.4f}" if monitor.state.get("cost_usd") is not None else "-"
    print("\n┌─ Run Summary ────────────────────────────────────────────────────────")
    print(f"│ Task: {task} | Status: {monitor.state['status']} | Duration: {dur.lstrip('+')}")
    print(f"│ Model: {monitor.state.get('model') or '-'} | Turns: {monitor.state.get('turns', 0)} | Retries: {monitor.state.get('retries_used', 0)} | Cost: {cost_str}")
    print(f"│ Session ID: {monitor.state.get('session_id') or '-'}")
    if git_st:
        print("│ Git Status:")
        for gl in git_st.splitlines()[:12]:
            print(f"│   {gl}")
    if git_df:
        print("│ Git Diff Stat:")
        for dl in git_df.splitlines()[:12]:
            print(f"│   {dl}")
    print("└──────────────────────────────────────────────────────────────────────", flush=True)

    return exit_code
