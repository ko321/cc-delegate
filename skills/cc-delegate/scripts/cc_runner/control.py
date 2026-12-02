"""Task control, inspection, and CLI assembly: status/diff/receipt and the parser."""

import argparse
import json
import os
import sys
from contextlib import nullcontext

from .common import (
    ACTIVE_STATUSES, RECEIPT_STATE_FIELDS, RUNS_ROOT, VIEW_PORT,
    compact_json, has_current_receipt, is_pid_alive, load_state, open_regular_text, redact_data,
    requested_task, run_lock, sanitize_task_name, valid_receipt_id,
)
from .collaboration import has_collaboration
from .collaboration_evidence import unavailable_collaboration
from .git_ops import task_diff
from .lifecycle import cmd_run
from .resume import StopConflict, cmd_rework, cmd_steer, cmd_tail, rework_task, steer_task, stop_task
from .transcript import load_transcript


def load_all_runs() -> list[dict]:
    runs = []
    if not os.path.isdir(RUNS_ROOT):
        return runs
    for name in os.listdir(RUNS_ROOT):
        st_file = os.path.join(RUNS_ROOT, name, "state.json")
        data = load_state(st_file)
        if not data:
            continue
        if data.get("status") in ACTIVE_STATUSES and not any(
            is_pid_alive(data.get(key)) for key in ("pid", "runner_pid")
        ):
            data["status"] = "unknown"
        run_dir = os.path.join(RUNS_ROOT, name)
        if has_collaboration(run_dir):
            from .collaboration_run import fresh_run_state
            try:
                fresh = fresh_run_state(run_dir)
                if not fresh:
                    raise ValueError("Missing collaboration view")
                data = fresh
            except (OSError, ValueError):
                data.update(status="unknown", gate_verdict=None, verify_results=[], flags=[], review_summary="",
                            collaboration=unavailable_collaboration(data.get("collaboration")))
        receipt = {} if has_collaboration(run_dir) else load_state(os.path.join(run_dir, "receipt.json"))
        for key in RECEIPT_STATE_FIELDS:
            if key in receipt:
                data.setdefault(key, receipt[key])
        runs.append(data)
    runs.sort(key=lambda r: r.get("updated_at") or r.get("started_at") or 0, reverse=True)
    return runs


def cmd_status(_: argparse.Namespace) -> int:
    runs = load_all_runs()
    if not runs:
        print("No claude-agent runs found.")
        return 0
    print(f"{'TASK':24} {'STATUS':13} {'MODE':8} {'TURNS':5} {'PINGS':5} {'SESSION_ID':36} {'MODEL'}")
    print("-" * 115)
    for r in runs:
        print(
            f"{(r.get('task') or '')[:24]:24} "
            f"{(r.get('status') or '')[:13]:13} "
            f"{(r.get('mode') or '')[:8]:8} "
            f"{str(r.get('turns', 0)):5} "
            f"{str(r.get('ping_count', 0)):5} "
            f"{(r.get('session_id') or '-')[:36]:36} "
            f"{r.get('model') or 'default'}"
        )
    return 0


def cmd_transcript(args: argparse.Namespace) -> int:
    result = load_transcript(args.task, args.agent, runs_root=args.runs_root)
    print(compact_json(result))
    return 0 if result["ok"] else 1


def cmd_stop(args: argparse.Namespace) -> int:
    try:
        stop_task(args.task)
    except FileNotFoundError:
        print(f"No run found for task: {args.task}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Unable to stop {args.task}: {exc}", file=sys.stderr)
        return 1
    print(f"Stopped task: {args.task}")
    return 0


def cmd_request_stop(args: argparse.Namespace) -> int:
    # Native sidecar adapter: preserve the public stop command's text output.
    try:
        result = stop_task(requested_task(args.task), runs_root=args.runs_root,
                           started_at=args.started_at, request_only=True)
    except StopConflict as exc:
        result = {"error": str(exc), "http_status": 409}
    except FileNotFoundError:
        result = {"error": "Run not found", "http_status": 404}
    print(compact_json(redact_data(result)))
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    run_dir = os.path.join(RUNS_ROOT, args.task)
    state = load_state(os.path.join(run_dir, "state.json"))
    if not state:
        print(f"No run found for task: {args.task}", file=sys.stderr)
        return 1
    try:
        diff = task_diff(run_dir, state, save=True)
    except OSError as exc:
        print(f"Unable to read diff for {args.task}: {exc}", file=sys.stderr)
        return 1
    if "error" in diff:
        print(f"Unable to read diff for {args.task}: {diff['error']}", file=sys.stderr)
        return 1
    print("\n\n".join(part.rstrip("\n") for part in diff.values() if part) or "(no git changes)")
    return 0


def read_task_diff(run_dir: str, receipt_id: str | None) -> dict:
    # Publication replaces patch, state and receipt separately under this lock.
    with run_lock(run_dir) if receipt_id is not None else nullcontext():
        try:
            with open_regular_text(os.path.join(run_dir, "state.json")) as file:
                state = json.load(file)
        except (FileNotFoundError, ValueError, RecursionError):
            state = None
        except OSError:
            return {"error": "Unable to read the run state", "http_status": 500}
        if not isinstance(state, dict) or not state:
            return {"error": "Run not found", "http_status": 404}
        if receipt_id is None:
            return task_diff(run_dir, state)
        if not has_current_receipt(state, run_dir, receipt_id):
            return {"error": "No matching current receipt: read cc_receipt and review it again", "http_status": 409}
        if state.get("diff_recorded") is not True:
            return {"error": "This receipt has no recorded delivery diff; a live diff is diagnostic only", "http_status": 409}
        result = task_diff(run_dir, state)
        if "error" not in result:
            result["receipt_id"] = state["receipt_id"]
        return result


def cmd_task_diff(args: argparse.Namespace) -> int:
    # Machine-readable facade for adapters: compact JSON only, never text.
    try:
        task = requested_task(args.task)
    except ValueError as exc:
        print(compact_json({"error": str(exc), "http_status": 400}))
        return 1
    if args.receipt_id is not None and not valid_receipt_id(args.receipt_id):
        print(compact_json({"error": "Expected receipt_id from the reviewed receipt (CLI: --receipt-id)", "http_status": 400}))
        return 1
    run_dir = os.path.join(os.path.abspath(args.runs_root), task)
    if not os.path.isdir(run_dir) or os.path.islink(run_dir):
        print(compact_json({"error": "Run not found", "http_status": 404}))
        return 1
    try:
        result = read_task_diff(run_dir, args.receipt_id)
    except OSError:
        result = {"error": "Unable to read the task diff", "http_status": 500}
    print(compact_json(result))
    return 0 if "error" not in result else 1


def load_receipt(task: str) -> dict:
    run_dir = os.path.join(RUNS_ROOT, requested_task(task))
    if has_collaboration(run_dir):
        from .collaboration_run import read_view
        view = read_view(run_dir, with_receipt=True)
        return (view or {}).get("receipt", {})
    return load_state(os.path.join(run_dir, "receipt.json"))


def cmd_receipt(args: argparse.Namespace) -> int:
    receipt = load_receipt(args.task)
    if not receipt:
        return 1
    print(compact_json(receipt))
    return 0


def build_parser() -> argparse.ArgumentParser:
    # Lazy: server.py imports this module for its control commands.
    from .server import cmd_ui, cmd_ui_stop, cmd_view, validated_port, view_start, view_status, view_stop
    p = argparse.ArgumentParser(prog="claude-agent", description="Real-time Claude Code delegation runner & monitor")
    sub = p.add_subparsers(dest="subcommand", required=True)

    pr = sub.add_parser("run", help="Run a Claude Code delegated task with streaming progress & watchdog")
    pr.add_argument("prompt", nargs="?", help="Prompt text (or '-' for stdin)")
    pr.add_argument("--prompt-file", help="Read prompt from file")
    pr.add_argument("--task", type=sanitize_task_name, help="Task identifier (used for logs, state, and --resume)")
    pr.add_argument("--cwd", default=os.getcwd(), help="Working directory (must be valid project/workspace)")
    pr.add_argument("--mode", choices=["code", "auto", "review"], default="auto")
    pr.add_argument("--dont-ask", action="store_true", help="Use Claude --permission-mode dontAsk")
    pr.add_argument("--resume", nargs="?", const="__AUTO__", help="Resume previous session (or pass explicit session ID)")
    pr.add_argument("--new", action="store_true", help="Ignore previous saved session for --task")
    pr.add_argument("--worktree", nargs="?", const="", help="Run inside an isolated git worktree")
    pr.add_argument("--omc", help="Prepend OMC workflow directive (e.g. tdd, execute, fix-ci)")
    pr.add_argument("--agent", help="Forward --agent <name> (e.g. oh-my-claudecode:executor)")
    pr.add_argument("--allowed-tools", help="Forward --allowedTools")
    pr.add_argument("--idle-timeout", type=int, default=600, help="Seconds without substantive LLM output before liveness check / stall (default: 600)")
    pr.add_argument("--tool-timeout", type=int, default=600, help="Seconds while a tool is running before liveness check / stall (default: 600)")
    pr.add_argument("--max-time", type=int, default=0, help="Max wall-clock seconds per attempt (0 = unlimited)")
    pr.add_argument("--retries", type=int, default=0, help="Auto-resume attempts after stall (default: 0)")
    pr.add_argument("--heartbeat", type=int, default=30, help="Heartbeat log interval in seconds (default: 30)")
    pr.add_argument("--model", help="Optional model override (omitted by default to respect user settings)")
    pr.add_argument("--effort", help="Optional effort override (omitted by default)")
    pr.add_argument("--quiet-text", action="store_true", help="Suppress streaming text lines, show tools & summary")
    pr.add_argument("--ui-port", type=int, default=8765, help="Port for singleton live dashboard auto-start (default: 8765)")
    pr.add_argument("--no-ui", action="store_true", help="Skip auto-starting the singleton live dashboard")
    pr.add_argument("--verify", action="append", help="Run an independent shell check after Claude (repeatable)")
    pr.add_argument("--scope", action="append", help="Allowed relative path or directory prefix (repeatable)")
    pr.add_argument("--criteria", action="append", help="Acceptance criterion (repeatable)")
    pr.add_argument("--skills", action="append", help="Skill to load with the Skill tool (repeatable)")
    pr.add_argument("--auto-fix-max", type=int, default=1, help="Maximum self-repair rounds for gate failures")
    pr.add_argument("--auto-review", action="store_true", help="Review larger passing changes in a fresh read-only session")
    pr.add_argument("--review-threshold", type=int, default=200, help="Changed lines above which review is recommended")
    pr.add_argument("--quiet-stream", action="store_true", help="Log events to disk and print only a JSON receipt")
    pr.add_argument("--detach", action="store_true", help="Start in the background and print a JSON confirmation")
    pr.add_argument("--collaborative", action="store_true", help="Preview: design questions and same-session continuation in a clean Git checkout")
    pr.add_argument("--_detached", action="store_true", help=argparse.SUPPRESS)
    pr.add_argument("--runs-root", default=RUNS_ROOT, help=argparse.SUPPRESS)
    pr.set_defaults(func=cmd_run)

    transcript = sub.add_parser("transcript", help="Print a delegated session transcript as compact JSON")
    transcript.add_argument("task")
    transcript.add_argument("--agent")
    transcript.add_argument("--runs-root", default=RUNS_ROOT)
    transcript.set_defaults(func=cmd_transcript)

    steer = sub.add_parser("steer", help="Resume a delegated session with a human intervention")
    steer.add_argument("task")
    steer.add_argument("--interrupt", action="store_true")
    steer.add_argument("--read-only", action="store_true",
                       help="Ask an explanatory follow-up in review mode without inheriting verification commands")
    steer.add_argument("--runs-root", default=RUNS_ROOT)
    steer.add_argument("prompt", help="Intervention prompt (or '-' for stdin)")
    steer.set_defaults(func=cmd_steer)

    # The limit stays a string here: a bad value must reach rework_task and come back as JSON, not
    # as argparse's own usage error on stderr.
    rework = sub.add_parser("rework", help="Send a finished task back to the same session with Brain feedback")
    rework.add_argument("--receipt-id", help="Required: the receipt_id from the reviewed receipt")
    rework.add_argument("--max-rounds", default="3", help="Refuse after this many reworks (default: 3)")
    rework.add_argument("--runs-root", default=RUNS_ROOT)
    rework.add_argument("task")
    rework.add_argument("prompt", help="Feedback for the executor (or '-' for stdin)")
    rework.set_defaults(func=cmd_rework)

    receipt = sub.add_parser("receipt", help="Print the compact JSON receipt for a completed task")
    receipt.add_argument("task", type=sanitize_task_name)
    receipt.set_defaults(func=cmd_receipt)

    for name, action in (("view-status", view_status), ("view-start", view_start), ("view-stop", view_stop)):
        command = sub.add_parser(name, help=f"{name.removeprefix('view-').capitalize()} claude-view")
        command.add_argument("--port", type=validated_port, default=VIEW_PORT)
        command.set_defaults(func=cmd_view, view_action=action)

    ps = sub.add_parser("status", help="Show status of all recorded runs")
    ps.set_defaults(func=cmd_status)

    pt = sub.add_parser("tail", help="Inspect formatted timeline events for a task")
    pt.add_argument("task", type=sanitize_task_name, help="Task identifier")
    pt.add_argument("-f", "--follow", action="store_true", help="Follow new events")
    pt.set_defaults(func=cmd_tail)

    for name, func, help_text in (
        ("stop", cmd_stop, "Stop a delegated task"),
        ("diff", cmd_diff, "Show the recorded or live Git diff for a task"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("task", type=sanitize_task_name, help="Task identifier")
        command.set_defaults(func=func)

    stop_request = sub.add_parser("request-stop", help="Request dashboard cancellation and return JSON")
    stop_request.add_argument("--runs-root", required=True)
    stop_request.add_argument("--started-at", type=float)
    stop_request.add_argument("task")
    stop_request.set_defaults(func=cmd_request_stop)

    td = sub.add_parser("task-diff", help="Print the task diff as compact JSON for machine adapters")
    td.add_argument("--runs-root", required=True)
    td.add_argument("--receipt-id", help="Read only the delivery diff for this reviewed receipt_id")
    td.add_argument("task")
    td.set_defaults(func=cmd_task_diff)

    pu = sub.add_parser("ui", help="Launch local Onyx web monitor dashboard")
    pu.add_argument("--port", type=int, default=8765)
    pu.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    pu.set_defaults(func=cmd_ui)

    pus = sub.add_parser("ui-stop", help="Stop background singleton dashboard server")
    pus.add_argument("--port", type=int, default=8765)
    pus.set_defaults(func=cmd_ui_stop)

    from .collaboration_run import cmd_collaboration, cmd_collaboration_worker
    for name in ("answer", "collaboration-status"):
        command = sub.add_parser(name, help="Answer or inspect a collaboration task")
        command.add_argument("task")
        command.add_argument("--runs-root", default=RUNS_ROOT)
        command.add_argument("--with-receipt", action="store_true")
        command.add_argument("--run-state", action="store_true", help=argparse.SUPPRESS)
        command.set_defaults(func=cmd_collaboration)
    worker = sub.add_parser("_collaboration-worker", help=argparse.SUPPRESS)
    worker.add_argument("task")
    worker.add_argument("--runs-root", required=True)
    worker.add_argument("--run-id", required=True)
    worker.add_argument("--lease-fd", type=int, required=True)
    worker.set_defaults(func=cmd_collaboration_worker)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)
