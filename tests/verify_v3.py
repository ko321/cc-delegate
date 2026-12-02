#!/usr/bin/env python3
"""v3 verification: local Git, mock executables, loopback HTTP, and stdio only."""

from contextlib import contextmanager, redirect_stdout
import http.client
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "skills/cc-delegate/scripts/claude-agent"
MCP = ROOT / "mcp/server.mjs"
SIDECAR = ROOT / "sidecars/monitor/main.mjs"
HOOK = ROOT / "hooks/session-start.mjs"
SECRET = "sk-a123456789abcdef123"
loader = importlib.machinery.SourceFileLoader("runner_v3", str(RUNNER))
runner = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
exec(compile(RUNNER.read_bytes(), str(RUNNER), "exec"), runner.__dict__)  # No bytecode fixture in the checkout.

MOCK_CLAUDE = r'''
import json, os, sys, time
from pathlib import Path

argv = sys.argv[1:]
assert "--model" not in argv and "--effort" not in argv
prompt = sys.stdin.read()
cwd = Path.cwd()
with open(os.environ["MOCK_CALLS"], "a", encoding="utf-8") as log:
    print(json.dumps({"argv": argv, "prompt": prompt, "cwd": str(cwd)}), file=log)

def send(type_, **fields):
    print(json.dumps({"type": type_, **fields}), flush=True)

if "Semantic review only" in prompt:
    if os.environ.get("MOCK_REVIEW_WRITES"):
        (cwd / "review-output.txt").write_text("unexpected review output\n")
    print('mock review diagnostic', file=sys.stderr)
    send("assistant", message={"content": [{"type": "text", "text": "CONCERNS: edge case secret=mock_secret_123456 " + "w" * 700}]})
    sys.exit(0)

sid = {} if "NO_SESSION" in prompt else {"session_id": "mock-session"}
if "FIXTURE_WORKTREE" in prompt:
    cwd = Path(os.environ["MOCK_WORKTREE"])
send("system", subtype="init", model="mock-model", cwd=str(cwd), **sid)

def tool_use(tid, name, inp):
    send("assistant", message={"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]})
    send("user", message={"content": [{"type": "tool_result", "tool_use_id": tid, "is_error": False, "content": "ok"}]})

if "TOOL RIG" in prompt and "TOOL RIG MANY" not in prompt:
    # Names and counts only may reach the receipt; the input must not.
    for tid, name, inp in (("rig-skill", "Skill", {"skill": "superpowers:test-driven-development", "args": "rig_input_canary"}),
                           ("rig-read", "Read", {"file_path": "rig_input_canary.py"}),
                           ("rig-edit", "Edit", {"file_path": "rig_input_canary.py"}),
                           ("rig-bash", "Bash", {"command": "echo rig_input_canary"})):
        tool_use(tid, name, inp)
if "TOOL RIG MANY" in prompt:
    for n in range(30):
        tool_use(f"many-tool-{n}", f"mcp__x__tool{n}", {"k": "rig_input_canary"})
    for n in range(20):
        tool_use(f"many-skill-{n}", "Skill", {"skill": f"fixture-skill-{n}"})
    # Names outside the accepted shape are dropped, never redacted into something that looks real.
    tool_use("many-odd-skill", "Skill", {"skill": "token=rig_secret_123456"})
    tool_use("many-odd-tool", "bad tool name!", {})
if "Fix the root cause cleanly" in prompt:
    for n in range(2):
        tool_use(f"repair-read-{n}", "Read", {"file_path": "result.txt"})
if "LOOP" in prompt:
    for n in range(5):
        send("assistant", message={"content": [{"type": "tool_use", "id": str(n), "name": "Bash", "input": {}}]})
        send("user", message={"content": [{"type": "tool_result", "tool_use_id": str(n), "is_error": True, "content": f"exit at line {n}"}]})
    time.sleep(30)
if "WAIT" in prompt:
    time.sleep(30)
if "SLOW" in prompt:
    time.sleep(1.4)
if "TAMPER" in prompt:
    (cwd / "test_check.py").write_text("@pytest.mark.skip\ndef test_check():\n    assert True\n")
elif "RESTORE_ALL" in prompt:
    (cwd / "result.txt").write_text("original\n")
elif "WRITE_SCOPED" in prompt:
    (cwd / "allowed.txt").write_text("updated\n")
    if "RESTORE_ORIGINAL" in prompt:
        (cwd / "result.txt").write_text("original\n")
elif "CREATE" in prompt:
    (cwd / "result.txt").write_text("ready\n" * (3 if "BIG" in prompt else 1))
    if "COMMIT" in prompt:
        import subprocess
        subprocess.run(["git", "add", "result.txt"], cwd=cwd, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "during Claude run"], cwd=cwd, check=True)
elif "Fix the root cause cleanly" in prompt and not (cwd / "always-fail").exists():
    (cwd / "result.txt").write_text("ready\n")
if "FAIL_EXEC" in prompt or ("Fix the root cause cleanly" in prompt and (cwd / "fail-on-repair").exists()):
    (cwd / "failed-change.txt").write_text("partial repair\n")
    send("result", is_error=True, subtype="error_during_execution", **sid)
    sys.exit(7)
send("result", subtype="success", is_error=False, num_turns=2, total_cost_usd=0.04,
     result="token=mock_result_123456 " + "证明🌍" * 2000, **sid)
'''

# The real stdio server can only launch this bridge in tests. The bridge
# permits fixed fixture checks, not arbitrary shell commands from the MCP input.
MCP_TEST_BRIDGE = r'''
import os, sys
args = sys.argv[1:]
for arg in args:
    if arg.startswith('--verify') and arg not in {'--verify=true', '--verify=test -f result.txt'}:
        sys.exit('Unexpected verification argument in stdio fixture')
    if arg.startswith(('--model', '--effort')):
        sys.exit('Unexpected model or effort override')
if args[0] == 'run' and args[args.index('--cwd') + 1] != os.environ['MOCK_WORKSPACE']:
    sys.exit('Unexpected workspace in stdio fixture')
os.execv(sys.executable, [sys.executable, os.environ['MOCK_REAL_RUNNER'], *args])
'''

MOCK_NPX = r'''
import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
assert sys.argv[1:] == ["--yes", "claude-view"]
assert os.environ["BROWSER"] == "none"
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
HTTPServer(("127.0.0.1", int(os.environ["CLAUDE_VIEW_PORT"])), Handler).serve_forever()
'''


def codes(data):
    return {flag["code"]: flag["severity"] for flag in data["flags"]}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Checks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cc-delegate-v3-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.cwd = self.tmp / "workspace"
        self.home = self.tmp / "home"
        bin_dir = self.tmp / "bin"
        for folder in (self.cwd, self.home, bin_dir):
            folder.mkdir()
        self.calls = self.tmp / "calls.jsonl"
        self.base = self.home / ".gemini/antigravity/sidecar_data/cc-delegate"
        self.runs = self.base / "runs"
        self.env = dict(os.environ, HOME=str(self.home), MOCK_CALLS=str(self.calls),
                        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1",
                        http_proxy="http://127.0.0.1:1", no_proxy="", NO_PROXY="")
        for name, text in (("claude", MOCK_CLAUDE), ("npx", MOCK_NPX)):
            binary = bin_dir / name
            binary.write_text(f"#!{sys.executable}\n{text}", encoding="utf-8")
            binary.chmod(0o700)

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                                       cwd=self.cwd, env=self.env, text=True).strip()

    def cli(self, *args, input=None):
        return subprocess.run([sys.executable, str(RUNNER), *args], env=self.env, cwd=self.cwd,
                              capture_output=True, text=True, timeout=15, input=input)

    def write_run(self, task, **state):
        folder = self.runs / task
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "state.json").write_text(json.dumps({"task": task, "cwd": str(self.cwd), **state}))
        return folder

    def write_transcript(self, *rows, sid="mock-session", agent=None):
        project = self.home / ".claude/projects/workspace"
        target = project / f"{sid}.jsonl" if agent is None else project / sid / "subagents" / f"agent-{agent}.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return target

    def transcript(self, task, agent=None):
        return runner.load_transcript(task, agent, runs_root=self.runs, projects_root=self.home / ".claude/projects")

    def wait_session(self, task):
        for _ in range(100):
            state = self.read(task, "state.json")
            if state.get("session_id") and state.get("pid"):
                return state
            time.sleep(0.03)
        self.fail(f"Task did not start a session: {task}")

    def run_task(self, task, prompt, *args, rc=0):
        p = self.cli("run", "--task", task, "--no-ui", "--quiet-stream", *args, prompt)
        self.assertEqual(p.returncode, rc, p.stderr or p.stdout)
        return json.loads(p.stdout)

    def read(self, task, name):
        return json.loads((self.runs / task / name).read_text(encoding="utf-8"))

    def seen(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]

    def wait_receipt(self, task, *, custom_root=False):
        for _ in range(150):
            if custom_root:
                try:
                    return self.read(task, "receipt.json")
                except FileNotFoundError:
                    pass
            else:
                p = self.cli("receipt", task)
                if p.returncode == 0:
                    return json.loads(p.stdout)
                self.assertEqual(p.returncode, 1, p.stderr)
            time.sleep(0.03)
        self.fail(f"No receipt for {task}")

    def test_syntax_defaults_and_prompt_contract(self):
        compile(RUNNER.read_bytes(), str(RUNNER), "exec")
        compile(Path(__file__).read_bytes(), __file__, "exec")
        subprocess.run(["node", "--check", MCP], check=True, timeout=5)
        args = runner.build_parser().parse_args(["run", "hi"])
        self.assertEqual((args.idle_timeout, args.tool_timeout, args.max_time, args.retries, args.heartbeat), (600, 600, 0, 0, 30))
        self.assertEqual((args.mode, args.model, args.effort), ("auto", None, None))
        self.assertEqual((getattr(args, "verify", False), getattr(args, "scope", False), getattr(args, "criteria", False)), (None, None, None))
        self.assertEqual((args.auto_fix_max, args.review_threshold), (1, 200))
        self.assertFalse(args.detach or args.quiet_stream or args.auto_review)
        self.assertIn("stubs", runner.build_prompt("hi", "code", None))
        auto_prompt = runner.build_prompt("hi", "auto", None)
        self.assertIn("Quality is the primary objective", auto_prompt)
        self.assertIn("skip redundant open-ended brainstorming", auto_prompt)
        prompt = runner.build_prompt("do it", "auto", "tdd", ["one", "two"], ["src/"], ["make test"])
        for part in ("AC-1", "AC-2", "one", "two", "src/", "make test", "do it", "proof", "/oh-my-claudecode:tdd"):
            self.assertIn(part, prompt)
        # Without skills the prompt is byte-for-byte what it was before the field existed.
        for args, digest in ((("hi", "code", None), "646d61769f56b981"), (("hi", "review", None), "a3ed80a5735b83d5"),
                             (("do it", "auto", "tdd", ["one", "two"], ["src/"], ["make test"]), "0b6cae6c1a9af759"),
                             (("do it", "auto", "/oh-my-claudecode:verify", [], [], []), "d244e25894fed45b"),
                             (("  padded  ", "code", None), "2be5dd6f834c57be")):
            with self.subTest(args=args):
                self.assertEqual(hashlib.sha256(runner.build_prompt(*args).encode()).hexdigest()[:16], digest)
        # With skills the prompt names each one as a slash command and tells the executor to load it.
        with_skills = runner.build_prompt("do it", "auto", None, skills=["tdd", "superpowers:simplify"])
        self.assertIn("Load these skills with the Skill tool before you start, and follow them: /tdd, /superpowers:simplify",
                      with_skills)
        self.assertLess(with_skills.index("Load these skills"), with_skills.index("do it"))
        redacted = runner.redact_secrets(f"{SECRET} token=known_1234567 Authorization: Bearer abcdefghijklmnopqr")
        self.assertNotRegex(redacted, r"known_1234567|abcdefghijklmnopqr|sk-a123")

    def test_git_baseline_excludes_unchanged_dirty_and_tracks_commits(self):
        self.assertTrue(hasattr(runner, "capture_baseline"))
        self.git("init", "-q")
        self.assertEqual(runner.capture_baseline(str(self.cwd))["head_sha"], "")
        files = {"staged.txt": "base\n", "dirty.txt": "old\n", "test_removed.py": "def test_hi():\n    assert 1\n",
                 "untouched.txt": "base\n", "nested/code.txt": "base\n"}
        for name, content in files.items():
            path = self.cwd / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(content)
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        for name in ("dirty.txt", "untouched.txt", "untracked.txt", "preexisting\tfile.bak"):
            (self.cwd / name).write_text("pre-existing\n")
        baseline = runner.capture_baseline(str(self.cwd))
        self.assertTrue(baseline["git_available"])
        self.assertEqual(baseline["head_sha"], self.git("rev-parse", "HEAD"))
        self.assertEqual(baseline["dirty_files"], {"dirty.txt", "untouched.txt", "untracked.txt", "preexisting\tfile.bak"})
        self.assertEqual(baseline["untracked_files"], {"untracked.txt", "preexisting\tfile.bak"})
        self.assertEqual(baseline["status_map"]["dirty.txt"], " M")
        self.assertEqual(runner.capture_baseline(str(self.cwd / "nested"))["dirty_files"], set())
        (self.cwd / "dirty.txt").write_text("new\n")
        (self.cwd / "untracked.txt").write_text("pre-existing\nnew\n")
        (self.cwd / "staged.txt").write_text("updated\n")
        self.git("add", "staged.txt")
        self.git("commit", "-qm", "during run")
        (self.cwd / "test_removed.py").unlink()
        (self.cwd / "artifact.tmp").write_text("new\n")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code", scope=["./dirty.txt", "staged.txt", "untracked.txt"])
        self.assertEqual(verdict, "escalate")
        self.assertEqual(set(gate["files_changed"]), {"dirty.txt", "staged.txt", "untracked.txt", "test_removed.py", "artifact.tmp"})
        self.assertEqual(gate["diff_lines"], {"added": 4, "deleted": 4, "total": 8})
        self.assertEqual(codes(gate), {"OUT_OF_SCOPE": "warn", "STRAY_FILES": "warn", "TEST_TAMPERING": "critical"})
        self.assertIn("diff --git a/staged.txt b/staged.txt", gate["diff"])

    def test_git_gate_requires_staged_delivery_to_match_the_worktree(self):
        self.git("init", "-q")
        result = self.cwd / "result.txt"
        result.write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        baseline = runner.capture_baseline(str(self.cwd))
        result.write_text("draft\n")
        self.git("add", "result.txt")
        result.write_text("final\n")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual(verdict, "escalate")
        self.assertEqual([(f["code"], f["files"]) for f in gate["flags"]],
                         [("UNVERIFIED_STAGED_CONTENT", ["result.txt"])])
        self.assertEqual(self.git("show", ":result.txt"), "draft")

        self.git("add", "result.txt")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual((verdict, gate["files_changed"]), ("pass", ["result.txt"]))

    def test_git_gate_does_not_trust_hidden_index_entries_in_a_subdirectory(self):
        self.git("init", "-q")
        subdir = self.cwd / "src"
        subdir.mkdir()
        result = subdir / "result.txt"
        result.write_text("original\n")
        self.git("add", "src/result.txt")
        self.git("commit", "-qm", "baseline")
        baseline = runner.capture_baseline(str(subdir))
        result.write_text("staged turn\n")
        self.git("add", "src/result.txt")
        result.write_text("different worktree turn\n")
        self.git("update-index", "--assume-unchanged", "src/result.txt")
        verdict, gate = runner.run_deterministic_gate(str(subdir), baseline, "review", verify_cmds=["true"])
        self.assertEqual(verdict, "escalate")
        flag = next(flag for flag in gate["flags"] if flag["code"] == "UNVERIFIED_STAGED_CONTENT")
        self.assertEqual(flag["files"], ["result.txt"])
        self.assertEqual(gate["verify_results"], [])
        self.assertEqual(self.git("show", ":src/result.txt"), "staged turn")

    def test_git_gate_distinguishes_preexisting_staged_work_from_new_changes(self):
        self.git("init", "-q")
        for name in ("existing.txt", "result.txt"):
            (self.cwd / name).write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        self.git("rm", "--cached", "existing.txt")
        baseline = runner.capture_baseline(str(self.cwd))
        (self.cwd / "result.txt").write_text("delivered\n")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual((verdict, gate["files_changed"]), ("pass", ["result.txt"]))

        (self.cwd / "existing.txt").write_text("revised\n")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual(verdict, "escalate")
        self.assertIn("UNVERIFIED_STAGED_CONTENT", codes(gate))
        self.assertEqual(self.git("diff", "--cached", "--name-status"), "D\texisting.txt")

    def test_harness_state_is_not_a_task_change(self):
        # Inherited oh-my-claudecode hooks write agent state into the worker's cwd.
        # It is not task output: it must not flag scope, crowd the diff, or hide
        # real files. Only that observed source is exempt; other new untracked
        # files still count.
        self.git("init", "-q")
        (self.cwd / "first.txt").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        baseline = runner.capture_baseline(str(self.cwd))
        (self.cwd / "first.txt").write_text("phase one\n")
        (self.cwd / "second.txt").write_text("approved default\n")
        for i in range(39):
            path = self.cwd / ".omc" / "state" / "session-end-jobs" / "runs" / f"job-{i}" / "callback" / "result.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"armed": true}\n')
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code", scope=["first.txt", "second.txt"])
        self.assertEqual((verdict, codes(gate)), ("pass", {}))
        self.assertEqual(gate["files_changed"], ["first.txt", "second.txt"])
        self.assertEqual(gate["diff_lines"], {"added": 2, "deleted": 1, "total": 3})
        self.assertNotIn(".omc", gate["diff"])
        # Any other new untracked file is still a real out-of-scope change.
        (self.cwd / "notes.md").write_text("unrelated\n")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code", scope=["first.txt", "second.txt"])
        self.assertEqual(codes(gate), {"OUT_OF_SCOPE": "warn"})
        self.assertEqual(next(f for f in gate["flags"] if f["code"] == "OUT_OF_SCOPE")["files"], ["notes.md"])
        # A tracked harness file is still real content: only new untracked state is ignored.
        (self.cwd / ".omc").mkdir(exist_ok=True)
        (self.cwd / ".omc" / "config.json").write_text('{"tracked": 1}\n')
        self.git("add", ".omc/config.json")
        self.git("commit", "-qm", "tracked harness file")
        baseline = runner.capture_baseline(str(self.cwd))
        (self.cwd / ".omc" / "config.json").write_text('{"tracked": 2}\n')
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual((verdict, gate["files_changed"]), ("pass", [".omc/config.json"]))

    def test_git_line_count_uses_numstat_for_clean_tracked_files(self):
        self.git("init", "-q")
        source = self.cwd / "repeated.txt"
        source.write_text("repeat\n" * 250)
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        baseline = runner.capture_baseline(str(self.cwd))
        source.write_text("inserted\n" + "repeat\n" * 250)
        _, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual(gate["diff_lines"], {"added": 1, "deleted": 0, "total": 1})

    def test_git_gate_does_not_read_through_replaced_parent_directory(self):
        self.git("init", "-q")
        (self.cwd / "tests").mkdir()
        (self.cwd / "tests/test_a.py").write_text("def test_a():\n    assert 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        baseline = runner.capture_baseline(str(self.cwd))
        (self.cwd / "tests/test_a.py").unlink()
        (self.cwd / "tests").rmdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "test_a.py").write_text("PRIVATE_OUTSIDE_WORKSPACE\n")
        (self.cwd / "tests").symlink_to(outside, target_is_directory=True)
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual(verdict, "escalate")
        self.assertNotIn("PRIVATE_OUTSIDE_WORKSPACE", gate["diff"])

    def test_git_gate_detects_first_commit_in_an_unborn_repository(self):
        self.git("init", "-q")
        baseline = runner.capture_baseline(str(self.cwd))
        (self.cwd / "first.txt").write_text("new\n")
        self.git("add", "first.txt")
        self.git("commit", "-qm", "first")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code")
        self.assertEqual((verdict, gate["files_changed"], gate["diff_lines"]["added"]), ("pass", ["first.txt"], 1))

    def test_non_git_gate_does_not_accept_an_unreadable_delivery(self):
        subdir = self.cwd / "nested"
        subdir.mkdir()
        (subdir / "result.txt").write_text("before\n")
        baseline = runner.capture_baseline(str(self.cwd))
        subdir.chmod(0)
        try:
            if os.access(subdir, os.R_OK | os.X_OK):
                self.skipTest("Cannot simulate an unreadable directory under this account")
            verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "review", verify_cmds=["true"])
        finally:
            subdir.chmod(0o700)
        self.assertEqual(verdict, "escalate")
        self.assertIn("DELIVERY_EVIDENCE_STALE", codes(gate))
        self.assertEqual(gate["verify_results"], [])

    def test_non_git_snapshot_and_added_line_flags(self):
        self.assertTrue(hasattr(runner, "capture_baseline"))
        (self.cwd / "src").mkdir()
        (self.cwd / "src-other").mkdir()
        source = self.cwd / "src/main.py"
        source.write_text("# TODO: pre-existing\nreturn_value = 4\n")
        for name in (".git", "node_modules", "__pycache__", ".venv", ".pytest_cache"):
            (self.cwd / name).mkdir()
            (self.cwd / name / "hidden").write_text("ignored")
        baseline = runner.capture_baseline(str(self.cwd))
        self.assertFalse(baseline["git_available"])
        self.assertEqual(baseline["files"], {"src/main.py": [source.stat().st_mtime_ns, source.stat().st_size]})
        source.write_text("# TODO: pre-existing\nraise NotImplementedError()\n")
        (self.cwd / "src-other/file.py").write_text("pass\n")
        (self.cwd / ".cc-delegate-stray").write_text("noise\n")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "auto", scope=["./src/"])
        self.assertEqual(verdict, "warn")
        self.assertEqual(codes(gate), {"OUT_OF_SCOPE": "warn", "STRAY_FILES": "warn", "STUB_OR_TODO": "warn"})
        self.assertEqual(gate["diff_lines"], {"added": 3, "deleted": 1, "total": 4})
        stub = next(flag for flag in gate["flags"] if flag["code"] == "STUB_OR_TODO")
        self.assertEqual(stub["files"], ["src/main.py"])
        self.assertNotIn("src/main.py", next(flag for flag in gate["flags"] if flag["code"] == "OUT_OF_SCOPE")["files"])

    def test_scanner_patterns_and_replacement_tests(self):
        self.assertTrue(hasattr(runner, "scan_diff_anti_gaming"))
        for added in ("suite.skip('x')", "it.only('x')", "xit('x')", "xdescribe('x')", "xtest('x')",
                      "@pytest.mark.skip", "@unittest.skip('x')", "t.Skip('x')", "t.SkipNow()",
                      "    # assert x", "    # self.assertTrue(x)", "    // expect(x).toBe(y)"):
            with self.subTest(line=added):
                flags = runner.scan_diff_anti_gaming(f"--- a/tests/sample\n+++ b/tests/sample\n@@ -1 +1 @@\n+{added}\n", ["tests/sample"])
                self.assertEqual(codes({"flags": flags}), {"TEST_TAMPERING": "critical"})
        for name, line in (("test_a.py", "def test_a():"), ("test_z.py", "async def test_a():"),
                           ("module_test.go", "func TestA(t *testing.T) {"), ("x.test.js", "it('a', () => {})"),
                           ("x.spec.js", "test('a', () => {})"), ("__tests__/module", "  it('a', () => {})")):
            with self.subTest(file=name):
                patch_text = f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-{line}\n"
                self.assertEqual(codes({"flags": runner.scan_diff_anti_gaming(patch_text, [name])}), {"TEST_TAMPERING": "critical"})
                self.assertEqual(runner.scan_diff_anti_gaming(patch_text + f"+{line}\n", [name]), [])
        for added in ("raise NotImplementedError", "throw new Error('not implemented yet')", "// TODO: finish", "# FIXME: finish", "pass # stub", "pass  # TODO"):
            patch_text = f"--- a/code.py\n+++ b/code.py\n@@ -1 +1 @@\n+{added}\n"
            self.assertEqual(codes({"flags": runner.scan_diff_anti_gaming(patch_text, ["code.py"])}), {"STUB_OR_TODO": "warn"})
        self.assertEqual(runner.scan_diff_anti_gaming("+++ b/code.py\n+pattern = r'NotImplementedError|TODO:'\n", ["code.py"]), [])
        fixture = '''--- a/test_rules.py
+++ b/test_rules.py
@@ -1 +1 @@
+sample = "suite.skip('fixture') and @pytest.mark.skip"
'''
        self.assertEqual(runner.scan_diff_anti_gaming(fixture, ["test_rules.py"]), [])

    def test_gate_verification_and_priority(self):
        self.assertTrue(hasattr(runner, "run_deterministic_gate"))
        baseline = runner.capture_baseline(str(self.cwd))
        cmd = f"printf 'token={SECRET}\\n' >&2; exit 9"
        result, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code", verify_cmds=["true", cmd])
        self.assertEqual(result, "fail")
        self.assertEqual(codes(gate), {"EMPTY_DIFF": "hard", "VERIFY_FAILED": "hard"})
        check = gate["verify_results"][1]
        self.assertEqual((check["passed"], check["exit_code"]), (False, 9))
        self.assertNotIn(SECRET, json.dumps(check))
        self.assertIn("[REDACTED]", check["output_tail"])
        self.assertEqual(runner.run_deterministic_gate(str(self.cwd), baseline, "review")[0], "pass")
        with patch.object(runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("true", 120, output=b"time limit")):
            check = runner.run_verification(str(self.cwd), ["true"])[0]
        self.assertEqual((check["passed"], check["exit_code"]), (False, 124))
        self.assertIn("time limit", check["output_tail"])
        self.assertEqual(runner.compute_gate_verdict([], thrash_detected=True), "escalate")

    def test_verification_cannot_certify_files_left_by_the_check_itself(self):
        data = self.run_task("verify-drift", "CREATE", "--scope", "result.txt",
                             "--verify", "printf 'generated\\n' > generated.txt; test -f result.txt", rc=1)
        self.assertEqual((data["status"], data["gate_verdict"], data["auto_fix_used"]), ("failed", "escalate", 0))
        self.assertEqual(data["verify_results"], [])
        self.assertIn("DELIVERY_EVIDENCE_STALE", codes(data))
        self.assertIn("generated.txt", data["files_changed"])
        self.assertEqual(len(self.seen()), 1)

    def test_gate_rejects_same_size_binary_changes_during_verification(self):
        self.git("init", "-q")
        binary = self.cwd / "result.bin"
        binary.write_bytes(b"\0A")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        baseline = runner.capture_baseline(str(self.cwd))
        binary.write_bytes(b"\0B")
        verdict, gate = runner.run_deterministic_gate(str(self.cwd), baseline, "code",
                                                       verify_cmds=["printf '\\000C' > result.bin"])
        self.assertEqual(binary.read_bytes(), b"\0C")
        self.assertEqual(verdict, "escalate")
        self.assertIn("DELIVERY_EVIDENCE_STALE", codes(gate))
        self.assertEqual(gate["verify_results"], [])

    def test_thrash_thresholds_reset_on_clean_progress(self):
        def monitor():
            return runner.StreamMonitor({"started_at": time.time()}, str(self.tmp / "events.jsonl"),
                                        str(self.tmp / "state.json"), quiet_stream=True)

        def tool(m, name, path, error=None):
            tid = str(m.seq)
            for kind, block in (("assistant", {"type": "tool_use", "id": tid, "name": name, "input": {"file_path": path}}),
                                ("user", {"type": "tool_result", "tool_use_id": tid, "is_error": error is not None, "content": error or "ok"})):
                m.process_line(json.dumps({"type": kind, "message": {"content": [block]}}))

        m = monitor()
        self.assertTrue(hasattr(m, "check_thrash"))
        for i in range(4):
            tool(m, "Bash", "", f"2026-12-01T10:17:0{i}Z failed at line {i}:\nmore")
        self.assertFalse(m.check_thrash())
        tool(m, "Read", "", None)
        for i in range(5):
            self.assertFalse(m.check_thrash())
            tool(m, "Bash", "", f"2026-12-01T10:17:0{i}Z failed at line {i}:\nmore")
        self.assertTrue(m.check_thrash())
        m = monitor()
        for i in range(7):
            tool(m, "Edit", "main.py")
            tool(m, "Bash", "", f"different failure {chr(97+i)}")
        self.assertFalse(m.check_thrash())
        tool(m, "Bash", "", None)
        for i in range(8):
            self.assertFalse(m.check_thrash())
            tool(m, ["Edit", "Write", "MultiEdit"][i % 3], "main.py")
            tool(m, "Bash", "", f"different failure {chr(97+i)}")
        self.assertIn("main.py", m.check_thrash())
        m = monitor()
        for _ in range(8):
            tool(m, "Edit", "main.py")
        tool(m, "Bash", "", "one failed check")
        self.assertFalse(m.check_thrash())

    def test_tool_usage_pairs_each_result_with_its_own_call(self):
        monitor = runner.StreamMonitor({}, str(self.tmp / "events.jsonl"), str(self.tmp / "state.json"), quiet_stream=True)

        def call(tid, name, inp, error=False):
            for kind, block in (("assistant", {"type": "tool_use", "id": tid, "name": name, "input": inp}),
                                ("user", {"type": "tool_result", "tool_use_id": tid, "is_error": error,
                                          "content": "boom" if error else "ok"})):
                monitor.process_line(json.dumps({"type": kind, "message": {"content": [block]}}))

        # A finished call releases its id, so a long run does not keep one entry per call.
        for n in range(500):
            call(f"ok-{n}", "Skill", {"skill": "tdd"})
        self.assertEqual(len(monitor.named_tool_ids), 0)
        monitor.reset_attempt()
        # A reused id belongs to the call that most recently made it: the failed Bash call
        # must not be charged to the Skill call that used the same id before.
        call("dup", "Skill", {"skill": "tdd"})
        call("dup", "Bash", {"command": "false"}, error=True)
        self.assertEqual(monitor.skill_calls, [{"name": "tdd", "calls": 1, "errors": 0}])
        self.assertEqual(monitor.tool_counts["Bash"], {"calls": 1, "errors": 1})

    def test_tool_usage_counts_every_dropped_name_as_omitted(self):
        monitor = runner.StreamMonitor({}, str(self.tmp / "events.jsonl"), str(self.tmp / "state.json"), quiet_stream=True)
        for n in range(5):
            monitor.observe_tool_use("Skill", {"skill": "bad name!"}, f"s{n}")
        for n in range(3):
            monitor.observe_tool_use("Agent", {"subagent_type": "bad type!"}, f"a{n}")
        monitor.observe_tool_use("bad tool name!", {}, "t")
        # Nine names were dropped, and the receipt says so instead of staying silent.
        self.assertEqual((monitor.omitted_tools, monitor.skill_calls, monitor.subagent_calls), (9, [], []))
        # A secret-shaped name is dropped like any other malformed name. Redacting it in place
        # would leave a skill called "[REDACTED]" in the receipt, which never ran.
        monitor.reset_attempt()
        monitor.observe_tool_use("Skill", {"skill": "sk-abcdefghij1234"}, "secret")
        self.assertEqual((monitor.omitted_tools, monitor.skill_calls), (1, []))

    def test_permission_denials_thrash_only_when_consecutive(self):
        monitor = runner.StreamMonitor({}, str(self.tmp / "events.jsonl"), str(self.tmp / "state.json"))
        denials = [
            ("Bash", "", True, "Permission to run 'ls' was denied"),
            ("Bash", "", True, "'git status' REQUIRES APPROVAL"),
            ("Edit", "main.py", True, "Blocked by the auto mode classifier"),
        ]
        for interruption in (("Read", "", False, "ok"), ("Bash", "", True, "command not found")):
            with self.subTest(interruption=interruption):
                monitor.reset_attempt()
                monitor.record_tool_results(denials[:2])
                self.assertFalse(monitor.check_thrash())
                monitor.record_tool_results([interruption, *denials[:2]])
                self.assertFalse(monitor.check_thrash())
                monitor.record_tool_results(denials[2:])
                self.assertIn("blocked by permissions 3 times in a row", monitor.check_thrash())

    def test_repair_resumes_only_repairable_failures(self):
        data = self.run_task("repair", "NO_CHANGE", "--criteria", "token=known_1234567", "--verify", "test -f result.txt")
        self.assertEqual((data["auto_fix_used"], data["gate_verdict"], data["status"]), (1, "pass", "done"))
        self.assertTrue(data["verify_results"][0]["passed"])
        self.assertEqual(data["criteria"], ["token=[REDACTED]"])
        initial, repair = self.seen()
        self.assertIn("AC-1", initial["prompt"])
        self.assertIn("test -f result.txt", repair["prompt"])
        self.assertIn("EMPTY_DIFF", repair["prompt"])
        self.assertEqual(repair["argv"][repair["argv"].index("--resume") + 1], "mock-session")
        self.assertIn('"kind": "auto_fix"', (self.runs / "repair" / "events.jsonl").read_text())
        (self.cwd / "result.txt").unlink()
        data = self.run_task("tamper", "TAMPER", "--verify", "false", rc=1)
        self.assertEqual((data["auto_fix_used"], data["gate_verdict"]), (0, "escalate"))
        self.assertEqual(len(self.seen()), 3)
        for task, prompt, args, repairs in (
            ("no-session", "NO_SESSION", (), 0), ("no-budget", "NO_CHANGE", ("--auto-fix-max", "0"), 0),
            ("exhausted", "NO_CHANGE", ("--verify", "false", "--auto-fix-max", "2"), 2),
            ("read-only", "NO_CHANGE", ("--verify", "false", "--mode", "review"), 0),
        ):
            with self.subTest(task=task):
                data = self.run_task(task, prompt, *args, rc=1)
                self.assertEqual((data["auto_fix_used"], data["gate_verdict"]), (repairs, "escalate" if task != "read-only" else "fail"))
        (self.cwd / "fail-on-repair").touch()
        data = self.run_task("repair-error", "NO_CHANGE", rc=7)
        self.assertEqual((data["auto_fix_used"], data["status"]), (1, "failed"))
        self.assertEqual(data["files_changed"], ["failed-change.txt"])
        self.assertIn("+partial repair", self.cli("diff", "repair-error").stdout)
        data = self.run_task("execution-error", "FAIL_EXEC", rc=7)
        self.assertEqual(data["auto_fix_used"], 0)

    def test_skills_field_enters_the_contract(self):
        data = self.run_task("skills-contract", "CREATE", "--skills", "tdd", "--skills", "simplify",
                             "--verify", "test -f result.txt")
        self.assertEqual((data["status"], data["gate_verdict"]), ("done", "pass"))
        self.assertEqual(self.read("skills-contract", "contract.json")["contract_skills"], ["tdd", "simplify"])
        self.assertEqual(self.read("skills-contract", "state.json")["skills"], ["tdd", "simplify"])
        # The detached handoff carries the field in its payload, like the other contract fields.
        (self.cwd / "result.txt").unlink()
        self.run_task("skills-detached", "CREATE", "--skills", "tdd", "--detach", "--verify", "test -f result.txt")
        self.assertEqual(self.wait_receipt("skills-detached")["tool_usage"]["prescribed"],
                         [{"name": "tdd", "status": "not_loaded"}])
        # The detached child restores the field from its payload before any state is written.
        self.assertEqual(self.read("skills-detached", "state.json")["skills"], ["tdd"])

    def test_a_bad_skill_name_stored_on_disk_never_reaches_an_executor(self):
        # The entry point validates, but a contract can be hand-edited or written by an older
        # version. Every later reader must reject it too, before an executor starts.
        self.run_task("skills-stale", "CREATE", "--skills", "tdd")
        path = self.runs / "skills-stale" / "contract.json"
        for stored in (["bad name!", "-p"], "tdd", [None]):
            with self.subTest(stored=stored):
                path.write_text(json.dumps({"contract_scope": [], "contract_verify": [], "contract_criteria": [],
                                            "contract_skills": stored}))
                before = len(self.seen())
                p = self.cli("steer", "skills-stale", "please continue")
                self.assertEqual((p.returncode, json.loads(p.stdout)["ok"]), (1, False), p.stdout)
                self.assertEqual(len(self.seen()), before, "an executor was launched with a stored name")
                self.assertNotIn("running", [self.read("skills-stale", "state.json")["status"]])
        # A string is iterated per character by a careless reader; it must be refused as a whole.
        self.assertNotIn("/t, /d, /d", json.dumps(self.seen()))

    def test_prescribed_comes_from_the_skills_field(self):
        # The field is the only source: nothing is read from the prompt text any more.
        data = self.run_task("skills-miss", "TOOL RIG CREATE", "--skills", "tdd", "--skills", "karpathy-guidelines",
                             "--verify", "test -f result.txt")
        self.assertEqual(data["tool_usage"]["prescribed"], [
            {"name": "tdd", "status": "not_loaded"}, {"name": "karpathy-guidelines", "status": "not_loaded"}])
        (self.cwd / "result.txt").unlink()
        # The rig loads superpowers:test-driven-development, so the namespaced name reports loaded.
        data = self.run_task("skills-hit", "TOOL RIG CREATE", "--skills", "superpowers:test-driven-development",
                             "--verify", "test -f result.txt")
        self.assertEqual(data["tool_usage"]["prescribed"], [
            {"name": "superpowers:test-driven-development", "status": "loaded"}])
        (self.cwd / "result.txt").unlink()
        # A slash command in the prompt is no longer read as a prescription.
        data = self.run_task("skills-unread", "Use /tdd + /simplify. TOOL RIG CREATE", "--verify", "test -f result.txt")
        self.assertEqual(data["tool_usage"]["prescribed"], [])
        (self.cwd / "result.txt").unlink()
        # A leading slash is accepted and dropped; a duplicate is reported once.
        data = self.run_task("skills-normalized", "CREATE", "--skills", "/tdd", "--skills", "tdd", "--verify", "test -f result.txt")
        self.assertEqual(data["tool_usage"]["prescribed"], [{"name": "tdd", "status": "not_loaded"}])

    def test_invalid_skill_name_is_rejected_before_the_executor_starts(self):
        # The field is explicit, so a malformed name is an error for the caller, never dropped silently.
        for bad in ("bad name!", "x" * 65, "sk-abcdefghij1234", ""):
            with self.subTest(skills=bad):
                p = self.cli("run", "--task", "skills-invalid", "--no-ui", "--quiet-stream", "--skills", bad,
                             "--verify", "test -f result.txt", "CREATE")
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("skills", (p.stderr or p.stdout).lower())
        # No executor was ever launched, so the call log was never created.
        self.assertFalse(self.calls.exists())
        # A name is rejected because it looks like a secret; the error must not print it back.
        for secret in ("sk-abcdefghij1234", "token=known_1234567"):
            with self.subTest(skills=secret):
                p = self.cli("run", "--task", "skills-invalid", "--no-ui", "--quiet-stream", "--skills", secret, "CREATE")
                self.assertEqual(p.returncode, 2)
                self.assertNotIn(secret, p.stderr + p.stdout)
                self.assertIn("--skills", p.stderr)

    def test_receipt_reports_tool_and_skill_usage(self):
        data = self.run_task("rig", "TOOL RIG CREATE", "--verify", "test -f result.txt")
        self.assertEqual((data["status"], data["gate_verdict"]), ("done", "pass"))
        usage = data["tool_usage"]
        self.assertEqual(usage["coverage"], "native_events")
        self.assertEqual(usage["tools"], {"Read": {"calls": 1, "errors": 0}, "Edit": {"calls": 1, "errors": 0},
                                          "Bash": {"calls": 1, "errors": 0}, "Skill": {"calls": 1, "errors": 0}})
        self.assertEqual(usage["skills"], [{"name": "superpowers:test-driven-development", "calls": 1, "errors": 0}])
        self.assertEqual((usage["subagents"], usage["omitted"]), ([], 0))
        self.assertEqual(self.read("rig", "state.json")["tool_usage"]["coverage"], "native_events")
        # The new field carries names and counts only. events.jsonl keeps its
        # pre-existing tool summaries for the transcript view and is out of scope.
        for name in ("receipt.json", "state.json"):
            self.assertNotIn("rig_input_canary", (self.runs / "rig" / name).read_text(encoding="utf-8"))

    def test_tool_usage_accumulates_across_auto_fix(self):
        # No CREATE marker: the first attempt changes nothing, the gate reports
        # EMPTY_DIFF and the repair attempt emits two more Read calls.
        data = self.run_task("rig-fix", "TOOL RIG", "--verify", "test -f result.txt")
        self.assertEqual((data["auto_fix_used"], data["status"]), (1, "done"))
        tools = data["tool_usage"]["tools"]
        self.assertEqual((tools["Read"]["calls"], tools["Skill"]["calls"], tools["Edit"]["calls"]), (3, 1, 1))
        self.assertEqual(len(self.seen()), 2)

    def test_tool_usage_is_bounded_and_drops_malformed_names(self):
        data = self.run_task("rig-many", "TOOL RIG MANY CREATE", "--verify", "test -f result.txt")
        usage = data["tool_usage"]
        self.assertEqual((len(usage["tools"]), len(usage["skills"])), (12, 8))
        # 31 tool kinds (30 fixtures plus Skill itself), 12 kept; plus one malformed tool
        # name and one malformed skill name.
        self.assertEqual(usage["omitted"], 31 - 12 + 1 + 1)
        self.assertEqual(usage["skills"][0], {"name": "fixture-skill-0", "calls": 1, "errors": 0})
        self.assertLessEqual((self.runs / "rig-many/receipt.json").stat().st_size, 2800)
        for name in ("receipt.json", "state.json"):
            raw = (self.runs / "rig-many" / name).read_text(encoding="utf-8")
            self.assertNotIn("rig_secret_123456", raw)
            self.assertNotIn("bad tool name", raw)
            self.assertNotIn("rig_input_canary", raw)

    def test_tool_usage_shrinks_last_in_a_full_receipt(self):
        # Other fields are already minimal, so only tool_usage can give way. The
        # prescribed load status is the last thing the receipt gives up.
        usage = {"coverage": "native_events", "tools": {f"tool-{n}": {"calls": 9, "errors": 0} for n in range(12)},
                 "skills": [{"name": f"skill-{n}", "calls": 1, "errors": 0} for n in range(8)],
                 "subagents": [{"type": "executor", "calls": 1, "errors": 0}],
                 "prescribed": [{"name": "tdd", "status": "loaded"}], "omc": "tdd", "omc_loaded": True, "omitted": 0}
        full = len(json.dumps(usage, separators=(",", ":")))
        # Room for the receipt shell plus coverage and prescribed only.
        floor = {"task": "full", "status": "done", "tool_usage": {"coverage": "native_events",
                                                                  "prescribed": [{"name": "tdd", "status": "loaded"}]}}
        packed = runner.compact_receipt({"task": "full", "status": "done", "tool_usage": usage},
                                        max_bytes=len(json.dumps(floor, separators=(",", ":"))))
        self.assertGreater(full, len(json.dumps(floor, separators=(",", ":"))))
        self.assertLessEqual(len(json.dumps(packed, separators=(",", ":")).encode()), len(json.dumps(floor, separators=(",", ":"))))
        self.assertEqual(packed["tool_usage"]["prescribed"], [{"name": "tdd", "status": "loaded"}])
        self.assertEqual(packed["tool_usage"]["coverage"], "native_events")
        self.assertNotIn("subagents", packed["tool_usage"])
        self.assertNotIn("tools", packed["tool_usage"])
        self.assertNotIn("skills", packed["tool_usage"])
        # A receipt without the field is compacted exactly as before.
        self.assertNotIn("tool_usage", runner.compact_receipt({"task": "legacy", "status": "done"}))

    def test_prescribed_names_never_cost_a_failed_receipt_its_failing_check(self):
        # On a failed gate the Brain reads the receipt above all to learn which check failed.
        # Skill names are diagnostic and must never push that check out, however many and however
        # long they are. Changed files may be shortened under the same pressure; cc_diff has them.
        def receipt(names, checks):
            return {"task": "t", "status": "failed", "gate_verdict": "fail", "exit_code": 1, "session_id": "s",
                    "model": "m", "turns": 3, "cost_usd": 0.01, "duration_s": 1.0, "claude_summary": "x" * 3000,
                    "criteria": [f"criterion number {i} " + "y" * 180 for i in range(8)],
                    "verify_results": [{"cmd": f"make check-{i}", "passed": i != 0, "exit_code": 2 if i == 0 else 0,
                                        "output_tail": "z" * 170} for i in range(checks)],
                    "files_changed": [f"src/deep/package/module_{i}.py" for i in range(30)],
                    "flags": [], "auto_fix_used": 0, "diff_lines": {"total": 400, "added": 380, "removed": 20},
                    "review_summary": "", "resume_cmd": "",
                    "tool_usage": {"coverage": "native_events", "tools": {}, "skills": [], "subagents": [], "omitted": 0,
                                   "prescribed": [{"name": name, "status": "not_loaded"} for name in names]}}
        long8 = [f"plugin-namespace-{i:02d}:" + "k" * 44 for i in range(8)]
        for checks in (1, 6):
            with self.subTest(checks=checks):
                plain = runner.compact_receipt(receipt([], checks))
                named = runner.compact_receipt(receipt(long8, checks))
                self.assertEqual(named["verify_results"], plain["verify_results"])
                self.assertFalse(all(check["passed"] for check in named["verify_results"]))
                self.assertEqual([item["status"] for item in named["tool_usage"]["prescribed"]], ["not_loaded"] * 8)
                # The file list gives way, and says so rather than ending silently.
                self.assertLess(len(named["files_changed"]), len(plain["files_changed"]))
                self.assertTrue(any(str(path).startswith("+") for path in named["files_changed"]))

    def test_oversized_prescribed_name_cannot_cost_the_receipt(self):
        # A long token after "Use" once made compact_receipt raise, so a finished
        # task had no receipt and state.json stayed at "running".
        prompt = "Use " + "QmFzZTY0" * 340 + " + tdd. Implement the cache. TOOL RIG CREATE"
        data = self.run_task("oversized", prompt, "--verify", "test -f result.txt")
        self.assertEqual((data["status"], data["gate_verdict"]), ("done", "pass"))
        # The oversized member voids its whole list: nothing is reported, and in
        # particular no truncated prefix of the token becomes a skill that never ran.
        self.assertEqual(data["tool_usage"]["prescribed"], [])
        self.assertNotIn("QmFzZTY0", json.dumps(data))
        self.assertLessEqual((self.runs / "oversized/receipt.json").stat().st_size, 2800)
        self.assertEqual(self.read("oversized", "state.json")["status"], "done")
        # The same guarantee holds when the receipt is compacted directly: a name
        # too long for the budget is clipped, never allowed to raise.
        packed = runner.compact_receipt({"task": "direct", "tool_usage": {
            "coverage": "native_events", "prescribed": [{"name": "x" * 6000, "status": "not_loaded"}]}})
        self.assertLessEqual(len(json.dumps(packed, separators=(",", ":")).encode()), 2800)
        self.assertEqual(packed["tool_usage"]["prescribed"][0]["status"], "not_loaded")

    def test_omc_load_status_is_reported_and_prompt_text_is_never_read(self):
        # --omc is a directive of its own; its load status does not depend on the skills field.
        data = self.run_task("prescribed-omc", "TOOL RIG CREATE", "--omc", "test-driven-development",
                             "--verify", "test -f result.txt")
        self.assertEqual((data["tool_usage"]["omc"], data["tool_usage"]["omc_loaded"]), ("test-driven-development", True))
        (self.cwd / "result.txt").unlink()
        data = self.run_task("prescribed-omc-miss", "CREATE", "--omc", "/oh-my-claudecode:tdd", "--verify", "test -f result.txt")
        self.assertEqual((data["tool_usage"]["omc"], data["tool_usage"]["omc_loaded"]), ("oh-my-claudecode:tdd", False))
        (self.cwd / "result.txt").unlink()
        # Without --omc the field is absent altogether.
        data = self.run_task("prescribed-no-omc", "CREATE", "--verify", "test -f result.txt")
        self.assertNotIn("omc", data["tool_usage"])
        (self.cwd / "result.txt").unlink()
        # Nothing in the prompt text is a prescription: not descriptive wording, not a bare list,
        # not a slash command, even when the executor did load one of those names.
        for task, prompt in (("prescribed-prose", "请用测试驱动的方式实现。CREATE"),
                             ("prescribed-bare", "Use superpowers:test-driven-development + karpathy-guidelines. TOOL RIG CREATE"),
                             ("prescribed-slash", "Use /superpowers:test-driven-development + /karpathy-guidelines. TOOL RIG CREATE")):
            data = self.run_task(task, prompt, "--verify", "test -f result.txt")
            self.assertEqual(data["tool_usage"]["prescribed"], [])
            (self.cwd / "result.txt").unlink()

    def test_prescribed_skills_validates_and_normalises_the_field(self):
        normalise = runner.prescribed_skills
        self.assertEqual(normalise(["tdd", "/simplify", "karpathy-guidelines"]), ["tdd", "simplify", "karpathy-guidelines"])
        # The same skill written twice, bare and namespaced, is reported once.
        self.assertEqual(normalise(["tdd", "oh-my-claudecode:tdd", "/tdd"]), ["tdd"])
        self.assertEqual(normalise(None), [])
        self.assertEqual(normalise([f"skill-{n}" for n in range(12)]), [f"skill-{n}" for n in range(8)])
        # A leading dash is a mistyped option, never a skill: it would be written into the
        # executor's prompt as a skill to load and follow.
        for bad in ("bad name!", "x" * 65, "sk-abcdefghij1234", "", "   ", "/", "a/b", 42, None,
                    "-p", "--model", "--dangerously-skip-permissions", "-"):
            with self.subTest(skills=[bad]):
                with self.assertRaises(ValueError):
                    normalise([bad])

    def test_the_receipt_view_never_raises_on_a_stored_skill_name(self):
        # The view runs after the executor has finished, when a lost receipt would lose the whole
        # run. A name that no longer validates is left out and counted, never allowed to raise.
        usage = {"tools": {}, "skills": [{"name": "tdd", "calls": 1, "errors": 0}], "subagents": [], "omitted": 0}
        view = runner.tool_usage_view(usage, skills=["tdd", "bad name!", "-p", None])
        self.assertEqual(view["prescribed"], [{"name": "tdd", "status": "loaded"}])
        self.assertEqual(view["omitted"], 3)
        # A value of the wrong shape altogether is treated as naming nothing.
        for broken in ("tdd", {"name": "tdd"}, 42):
            with self.subTest(skills=broken):
                self.assertEqual(runner.tool_usage_view(usage, skills=broken)["prescribed"], [])

    def test_tool_usage_counts_tool_errors(self):
        data = self.run_task("rig-error", "LOOP", rc=126)
        self.assertEqual(data["tool_usage"]["tools"]["Bash"], {"calls": 5, "errors": 5})

    def test_thrash_terminates_run_without_auto_repair(self):
        data = self.run_task("loop", "LOOP", rc=126)
        self.assertEqual((data["status"], data["gate_verdict"], data["auto_fix_used"]), ("thrashing", "escalate", 0))
        state = self.read("loop", "state.json")
        self.assertTrue(state["thrash_detected"] and state["thrash_reason"])
        events = (self.runs / "loop" / "events.jsonl").read_text()
        self.assertIn('"kind": "thrashing"', events)
        self.assertEqual(len(self.seen()), 1)

    def test_adversarial_review_threshold_and_read_only_arguments(self):
        self.assertTrue(hasattr(runner, "should_run_adversarial_review"))
        for verdict, mode, lines, enabled, outcome in (
            ("pass", "code", 200, True, False), ("pass", "auto", 201, True, True),
            ("warn", "code", 201, True, True), ("fail", "code", 201, True, False),
            ("escalate", "code", 201, True, False), ("pass", "review", 201, True, False),
            ("pass", "code", 201, False, False),
        ):
            self.assertEqual(runner.should_run_adversarial_review(verdict, mode, lines, 200, enabled), outcome)
        data = self.run_task("recommend", "CREATE BIG", "--review-threshold", "2")
        self.assertTrue(data["review_recommended"])
        self.assertEqual(data["review_summary"], "")
        (self.cwd / "result.txt").unlink()
        args = runner.build_parser().parse_args([
            "run", "--task", "review", "--cwd", str(self.cwd), "--runs-root", str(self.runs), "--no-ui", "--quiet-stream",
            "--auto-review", "--review-threshold", "2", "--criteria", "Deliver result.txt",
            "--verify", "test -f result.txt", "CREATE BIG",
        ])
        args.model, args.effort = "explicit-model", "low"
        run_once = runner.run_once

        def inspect_main_command(command, *params):
            # Check override routing at the subprocess boundary without passing
            # either flag to an executable, even the Claude fixture.
            for flag, value in (("--model", args.model), ("--effort", args.effort)):
                self.assertEqual(command[command.index(flag) + 1], value)
            return run_once(command[:-4], *params)

        out = io.StringIO()
        with patch.dict(os.environ, self.env), patch.object(runner, "run_once", inspect_main_command), redirect_stdout(out):
            self.assertEqual(runner.cmd_run(args), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["gate_verdict"], "warn")
        self.assertTrue(data["review_summary"].startswith("CONCERNS:") and len(data["review_summary"]) <= 650)
        self.assertNotIn("mock_secret_123456", data["review_summary"])
        _, _, review = self.seen()
        self.assertEqual(review["argv"], ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "plan"])
        for part in ("AC-1", "Deliver result.txt", "test -f result.txt", "+ready"):
            self.assertIn(part, review["prompt"])

    def test_artifact_drift_after_review_invalidates_the_published_checks(self):
        self.env["MOCK_REVIEW_WRITES"] = "1"
        data = self.run_task("review-drift", "CREATE", "--auto-review", "--review-threshold", "0",
                             "--verify", "test -f result.txt", rc=1)
        self.assertEqual((data["status"], data["gate_verdict"], data["review_summary"]), ("failed", "escalate", ""))
        self.assertEqual(data["verify_results"], [])
        self.assertEqual(len(self.seen()), 2)
        self.assertIn("DELIVERY_EVIDENCE_STALE", codes(data))
        diff = json.loads(self.cli("task-diff", "--runs-root", str(self.runs), "review-drift").stdout)
        self.assertIn("Unverified", diff["git_diff_stat"])
        self.assertIn("review-output.txt", diff["git_diff"])

    def test_detach_quiet_stream_and_bounded_redacted_receipt(self):
        opts = ("--detach", "--mode", "auto", "--new", "--resume=old", "--worktree=topic", "--omc", "tdd", "--agent", "fixture",
                "--allowed-tools", "Read", "--dont-ask", "--idle-timeout", "71", "--tool-timeout", "72", "--max-time", "9",
                "--retries", "2", "--heartbeat", "11", "--ui-port", "12345", "--review-threshold", "0", "--auto-review",
                "--auto-fix-max", "0", "--scope", "./src/", "--criteria", f"criterion {SECRET}",
                "--verify", f"printf 'token={SECRET}\\n'; test -f result.txt")
        start = time.monotonic()
        ack = self.run_task("async", "CREATE SLOW", *opts)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual((ack["ok"], ack["status"], ack["task"]), (True, "running", "async"))
        self.assertEqual(ack["run_dir"], str(self.runs / "async"))
        self.assertNotIn("claude_view_url", ack)
        self.assertEqual(self.cli("receipt", "async").returncode, 1)
        self.assertEqual(self.cli("run", "--task", "async", "--detach", "--no-ui", "NO_CHANGE").returncode, 1)
        data = self.wait_receipt("async")
        self.assertEqual((data["status"], data["gate_verdict"], data["files_changed"]), ("done", "warn", ["result.txt"]))
        self.assertEqual(data["resume_cmd"], "claude --resume mock-session")
        rd = self.runs / "async"
        self.assertLessEqual((rd / "receipt.json").stat().st_size, 2800)
        for filename in ("receipt.json", "state.json", "events.jsonl", "runner.log"):
            raw = (rd / filename).read_text(encoding="utf-8")
            self.assertNotRegex(raw, r"sk-a123|mock_result_123456|mock_secret_123456")
        self.assertEqual(json.loads((rd / "runner.log").read_text()), data)
        self.assertEqual(data["criteria"], ["criterion [REDACTED]"])
        self.assertTrue(data["verify_results"][0]["passed"])
        self.assertNotIn(SECRET, self.seen()[0]["prompt"])
        self.assertFalse((rd / "prompt.txt").exists())
        state = self.read("async", "state.json")
        self.assertEqual((state["runner_pid"], state["idle_timeout"], state["tool_timeout"], state["max_time"]), (ack["pid"], 71, 72, 9))
        for key in ("gate_verdict", "flags", "auto_fix_used", "diff_lines", "review_summary", "review_recommended", "verify_results"):
            self.assertIn(key, state)
        args = self.seen()[0]["argv"]
        self.assertNotIn("--resume", args)
        self.assertNotIn("--model", args)
        self.assertNotIn("--effort", args)
        for pair in (("--worktree", "topic"), ("--agent", "fixture"), ("--allowedTools", "Read"), ("--permission-mode", "dontAsk")):
            self.assertEqual(args[args.index(pair[0]) + 1], pair[1])
        self.assertTrue(data["review_recommended"])
        self.assertEqual(codes(data), {"OUT_OF_SCOPE": "warn"})
        packed = runner.compact_receipt({**data, "files_changed": [f"path-{i}" for i in range(500)], "claude_summary": "🌍" * 8000,
                                         "verify_results": [data["verify_results"][0]] * 800, "criteria": ["文" * 1000] * 800})
        self.assertLessEqual(len(json.dumps(packed, ensure_ascii=False, separators=(",", ":")).encode()), 2800)
        self.assertTrue(any(path.endswith(" more") for path in packed["files_changed"]))
        self.assertIn("task", packed)

    def test_worktree_gate_uses_isolated_checkout_and_resumes_there(self):
        self.git("init", "-q")
        (self.cwd / "base.txt").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        isolated = self.cwd / ".claude/worktrees/fixture"
        self.git("worktree", "add", "-qb", "worktree-fixture", str(isolated))
        committed_tree = self.cwd / ".claude/worktrees/committed"
        self.git("worktree", "add", "-qb", "worktree-committed", str(committed_tree))
        self.env["MOCK_WORKTREE"] = str(isolated)
        data = self.run_task("isolated", "FIXTURE_WORKTREE", "--worktree=fixture", "--verify", "test -f result.txt")
        self.assertEqual((data["gate_verdict"], data["auto_fix_used"], data["files_changed"]), ("pass", 1, ["result.txt"]))
        self.assertFalse((self.cwd / "result.txt").exists())
        self.assertEqual(self.read("isolated", "state.json")["cwd"], str(isolated))
        first, second = self.seen()
        self.assertIn("--worktree", first["argv"])
        self.assertNotIn("--worktree", second["argv"])
        self.assertEqual(second["cwd"], str(isolated))
        resumed = self.run_task("isolated", "NO_CHANGE", "--resume", "--mode", "review")
        self.assertEqual(resumed["gate_verdict"], "pass")
        self.assertEqual(self.seen()[-1]["cwd"], str(isolated))
        self.env["MOCK_WORKTREE"] = str(committed_tree)
        committed = self.run_task("committed", "FIXTURE_WORKTREE CREATE COMMIT", "--worktree=committed", "--auto-fix-max=0")
        self.assertEqual((committed["gate_verdict"], committed["files_changed"]), ("pass", ["result.txt"]))

    def test_tool_usage_survives_a_failed_worktree_baseline(self):
        # The attempt ran and its tools were observed. When the isolated checkout cannot be
        # identified afterwards, the run fails, but the receipt still reports what was called.
        self.git("init", "-q")
        (self.cwd / "base.txt").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        args = runner.build_parser().parse_args([
            "run", "--task", "worktree-baseline", "--cwd", str(self.cwd), "--runs-root", str(self.runs),
            "--no-ui", "--quiet-stream", "--worktree=fixture", "--verify", "test -f result.txt", "CREATE",
        ])

        def ran_in_a_worktree(command, prompt, cwd, monitor, *params):
            monitor.observe_tool_use("Skill", {"skill": "superpowers:test-driven-development"}, "rig-skill")
            monitor.reported_cwd = str(self.cwd / ".claude/worktrees/fixture")
            return 0, "ok"

        out = io.StringIO()
        # attempt_run looks the helper up in its own module, not on the facade.
        lifecycle = sys.modules["cc_runner.lifecycle"]
        with patch.dict(os.environ, self.env), patch.object(runner, "run_once", ran_in_a_worktree), \
                patch.object(lifecycle, "linked_worktree", side_effect=OSError("worktree list unreadable")), \
                redirect_stdout(out):
            self.assertEqual(runner.cmd_run(args), 1)
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["tool_usage"]["coverage"], "native_events")
        self.assertEqual(data["tool_usage"]["skills"],
                         [{"name": "superpowers:test-driven-development", "calls": 1, "errors": 0}])

    def test_stop_interrupts_verification_before_it_can_write(self):
        command = "touch verify-started; while [ ! -f verify-release ]; do sleep 0.05; done; touch verify-finished"
        self.run_task("stop-verify", "CREATE", "--detach", "--verify", command)
        release = self.cwd / "verify-release"
        try:
            for _ in range(100):
                if (self.cwd / "verify-started").exists():
                    break
                time.sleep(0.03)
            self.assertTrue((self.cwd / "verify-started").exists())
            pid = self.read("stop-verify", "state.json")["pid"]
            self.assertTrue(runner.is_pid_alive(pid))
            self.assertEqual(self.cli("stop", "stop-verify").returncode, 0)
            self.assertFalse(runner.is_pid_alive(pid))
            self.assertEqual(self.wait_receipt("stop-verify")["status"], "stopped")
        finally:
            release.touch()
        self.assertFalse((self.cwd / "verify-finished").exists())

    def test_view_does_not_stop_unowned_pid_group(self):
        port = free_port()
        self.base.mkdir(parents=True)
        pidfile = self.base / f"claude_view_{port}.pid"
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True) as other:
            try:
                pidfile.write_text(str(other.pid))
                self.assertEqual(self.cli("view-stop", "--port", str(port)).returncode, 0)
                self.assertIsNone(other.poll())
                self.assertFalse(pidfile.exists())
            finally:
                if other.poll() is None:
                    other.terminate()

    def test_transcript_correlates_native_messages_and_subagents(self):
        folder = self.write_run("native", session_id="mock-session")
        (folder / "interventions.json").write_text(json.dumps([
            {"id": "i1", "ts": 1, "mode": "followup", "session_id": "mock-session", "prompt": "Change [REDACTED]"},
        ]))

        def row(role, content, **metadata):
            return {"type": role, "timestamp": "2026-11-26T12:00:00Z", "message": {"content": content}, **metadata}

        def tool(tool_id, name, **inp):
            return {"type": "tool_use", "id": tool_id, "name": name, "input": inp}

        def result(tool_id, content, is_error=False):
            return {"type": "tool_result", "tool_use_id": tool_id, "content": content, "is_error": is_error}

        file_path = str(self.cwd / "main.py")
        main = self.write_transcript(
            {"type": "attachment", "message": {"content": "NOT A PROMPT"}},
            row("user", "META", isMeta=True),
            row("user", "Do the work"),
            row("assistant", [
                {"type": "thinking", "thinking": f"Thought {SECRET} " + "🌍" * 9000},
                tool("edit", "Edit", file_path=file_path, old_string=f"# {SECRET}\nold\n", new_string="new\n"),
                tool("multi", "MultiEdit", file_path=file_path, edits=[{"old_string": "x", "new_string": "y"}]),
                tool("write", "Write", file_path=file_path, content="line 1\nline 2\n"),
            ], thinkingDurationMs=45),
            row("assistant", [tool("bash", "Bash", command=f"printf '{SECRET}'", description="Run check"),
                              tool("read", "Read", file_path=file_path, token="private_12345678"),
                              tool("agent", "Agent", subagent_type="Explore", description="Inspect project"),
                              tool("task", "Task", description="Still working")]),
            row("user", [result("bash", [{"type": "text", "text": f"error: {SECRET}"}], True),
                         result("edit", "updated"), result("read", "r" * 4000)]),
            row("user", [result("agent", "Agent done")], toolUseResult={"agentId": "helper-01"}),
            row("assistant", [{"type": "text", "text": "Done"}]),
            row("user", [{"type": "text", "text": f"Change {SECRET}"}]),
            row("user", "[Human Intervention]\nMake it shorter"),
        )
        with main.open("a") as f:
            f.write('{"type":"assistant"')  # A live append need not end in a complete row.
        self.write_transcript(row("assistant", [{"type": "text", "text": "Nested answer"}]), agent="helper-01")
        self.write_transcript(row("user", "Other subagent"), agent="aaa")
        (main.parent / "other-session.jsonl").write_text(json.dumps(row("user", "UNRELATED")))
        view = self.transcript("native")
        self.assertEqual((view["ok"], view["source"], view["session_id"], view["truncated"]),
                         (True, "claude_jsonl", "mock-session", False))
        self.assertEqual(view["subagents"], [{"agent_id": "aaa"}, {"agent_id": "helper-01"}])
        turns = [item for item in view["items"] if item["kind"] == "assistant_turn"]
        tools = {tool["id"]: tool for turn in turns for tool in turn["tools"]}
        self.assertEqual(turns[-1]["text"], "Done")
        thinking = turns[0]["thinking"][0]
        self.assertEqual(thinking["duration_ms"], 45)
        self.assertLessEqual(len(thinking["text"].encode()), 16 * 1024)
        self.assertEqual((tools["edit"]["file_path"], tools["edit"]["old_string"], tools["edit"]["new_string"], tools["edit"]["completed"]),
                         ("main.py", "# [REDACTED]\nold\n", "new\n", True))
        self.assertEqual(tools["multi"]["edits"], [{"old_string": "x", "new_string": "y"}])
        self.assertEqual((tools["write"]["content_preview"], tools["write"]["line_count"]), ("line 1\nline 2\n", 2))
        self.assertEqual((tools["bash"]["command"], tools["bash"]["output"], tools["bash"]["completed"], tools["bash"]["is_error"]),
                         ("printf '[REDACTED]'", "error: [REDACTED]", True, True))
        self.assertLessEqual(len(tools["read"]["result_preview"].encode()), 1536)
        self.assertEqual((tools["agent"]["agent_id"], tools["agent"]["subagent_available"], tools["agent"]["result_preview"]),
                         ("helper-01", True, "Agent done"))
        self.assertFalse(tools["task"]["subagent_available"])
        prompts = [item for item in view["items"] if item["kind"] == "user_prompt"]
        self.assertEqual([p["origin"] for p in prompts], ["dispatched", "human_intervention", "human_intervention"])
        self.assertEqual(prompts[1]["text"], "Change [REDACTED]")
        for secret in (SECRET, "private_12345678", "UNRELATED", "Nested answer", "META"):
            self.assertNotIn(secret, json.dumps(view))
        reply = self.cli("transcript", "native", "--agent", "helper-01", "--runs-root", str(self.runs))
        self.assertEqual(reply.returncode, 0, reply.stderr)
        nested = json.loads(reply.stdout)
        self.assertEqual((nested["agent_id"], nested["items"][0]["text"]), ("helper-01", "Nested answer"))

    def test_transcript_rejects_unsafe_paths_and_falls_back(self):
        folder = self.write_run("safe", session_id="mock-session")
        event = {"seq": 1, "kind": "tool", "summary": f"check {SECRET}"}
        (folder / "events.jsonl").write_text(json.dumps(event) + "\n{partial")
        main = self.write_transcript()
        main.unlink()
        outside = self.tmp / "private.jsonl"
        outside.write_text('{"type":"user","message":{"content":"PRIVATE"}}\n')
        main.symlink_to(outside)
        projects = main.parent.parent
        (projects / "escape").symlink_to(self.tmp, target_is_directory=True)
        (self.tmp / main.name).write_bytes(outside.read_bytes())
        fallback = self.transcript("safe")
        self.assertEqual((fallback["source"], fallback["subagents"], fallback["truncated"], fallback["items"]),
                         ("fallback_events", [], False, [{**event, "summary": "check [REDACTED]"}]))
        self.assertEqual(self.transcript("safe", "agent123")["http_status"], 404)
        main.unlink()
        os.mkfifo(main)
        self.assertEqual(self.transcript("safe")["source"], "fallback_events")
        main.unlink()
        self.write_transcript({"type": "user", "message": {"content": "Main only"}})
        subagent = self.write_transcript(agent="agent123")
        subagent.unlink()
        subagent.symlink_to(outside)
        self.assertEqual(self.transcript("safe")["subagents"], [])
        self.assertEqual(self.transcript("safe", "agent123")["http_status"], 404)
        for name in ("..", "../safe", "safe/", "safe\x00"):
            self.assertEqual(self.transcript(name)["http_status"], 400)
            self.assertEqual(self.transcript("safe", name)["http_status"], 400)
        (self.runs / "symlink").symlink_to(folder, target_is_directory=True)
        self.assertEqual(self.transcript("symlink")["http_status"], 404)
        for sid in ("../bad", "x/y/z", "\\bad", "null\x00id", "abc", "a" * 129):
            self.write_run("bad", session_id=sid)
            self.assertEqual(self.transcript("bad")["http_status"], 400)
        self.assertEqual(self.transcript("missing")["http_status"], 404)
        self.write_run("starting", status="running")
        self.assertEqual(self.transcript("starting")["source"], "fallback_events")

    def test_transcript_tails_items_and_caps_utf8_payload(self):
        self.write_run("large", session_id="mock-session")
        for count, text, expected in ((260, "short", 250), (65, "🌍" * 3200, None)):
            with self.subTest(count=count):
                self.write_transcript(*({"type": "user", "message": {"content": f"{i} {text}"}} for i in range(count)))
                result = self.transcript("large")
                self.assertTrue(result["truncated"])
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 512 * 1024)
                self.assertTrue(result["items"][-1]["text"].startswith(f"{count - 1} "))
                if expected:
                    self.assertEqual((len(result["items"]), result["items"][0]["text"]), (expected, "10 short"))
                else:
                    self.assertLess(len(result["items"]), count)

    def test_steer_validates_and_preserves_receipt_context_under_compaction(self):
        steer = lambda task, prompt, **kw: runner.steer_task(task, prompt, runs_root=self.runs, **kw)
        self.assertEqual(steer("..", "prompt")["http_status"], 400)
        self.assertEqual(steer("missing", "prompt")["http_status"], 404)
        self.write_run("no-session", status="done")
        self.assertEqual(steer("no-session", "prompt")["http_status"], 400)
        self.write_run("bad-cwd", session_id="mock-session", cwd=str(self.tmp / "missing"))
        self.assertEqual(steer("bad-cwd", "prompt")["http_status"], 400)
        for prompt in ("   ", "a" * 8001, 12):
            self.assertEqual(steer("no-session", prompt)["http_status"], 400)
        folder = self.write_run("steer", status="done", session_id="mock-session", mode="review")
        custom_root = self.tmp / "custom-runs"
        self.runs.rename(custom_root)
        self.runs = custom_root
        history = [{"id": f"i{i}", "ts": i, "mode": "followup", "prompt": "first " + "🌍" * 250,
                    "session_id": "mock-session"} for i in range(6)]
        (custom_root / folder.name / "interventions.json").write_text(json.dumps(history))
        response = self.cli("steer", "steer", "--runs-root", str(custom_root), "-", input=f" Review {SECRET} ")
        self.assertEqual(response.returncode, 0, response.stderr)
        ack = json.loads(response.stdout)
        self.assertEqual((ack["mode"], ack["session_id"], ack["interventions_count"]), ("followup", "mock-session", 7))
        receipt = self.wait_receipt("steer", custom_root=True)
        state = self.read("steer", "state.json")
        self.assertEqual(receipt["status"], "done")
        for data in (state, receipt):
            self.assertIs(data["human_intervened"], True)
            self.assertEqual(len(data["human_interventions"]), 5)
            self.assertEqual(data["human_interventions"][-1]["prompt"], "Review [REDACTED]")
        self.assertEqual([item["ts"] for item in state["human_interventions"][:-1]], [2, 3, 4, 5])
        self.assertEqual(len(state["human_interventions"][0]["prompt"]), 240)
        self.assertLessEqual(len(receipt["human_interventions"][0]["prompt"]), 100)
        self.assertLessEqual((custom_root / "steer/receipt.json").stat().st_size, 2800)
        self.assertNotIn(SECRET, json.dumps(self.read("steer", "interventions.json")))
        early_trim = runner.compact_receipt({"human_intervened": True, "human_interventions": state["human_interventions"][-2:],
                                             "claude_summary": "🌍" * 1000, "files_changed": ["result.txt"]})
        self.assertEqual(early_trim["human_interventions"], state["human_interventions"][-2:])
        self.assertIs(early_trim["human_intervened"], True)

    def test_steer_can_interrupt_a_resume_owned_by_the_same_process(self):
        self.write_run("twice", status="done", mode="review", session_id="mock-session")
        with patch.dict(os.environ, self.env):
            first = runner.steer_task("twice", "WAIT", runs_root=self.runs)
            self.assertTrue(first["ok"], first)
            self.addCleanup(self.cli, "stop", "twice")
            self.wait_session("twice")
            resumed = runner.steer_task("twice", "Finish now", interrupt=True, runs_root=self.runs)
            self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(resumed["interventions_count"], 2)
        self.assertEqual(self.wait_receipt("twice")["status"], "done")

    def test_receipt_size_limit_keeps_all_intervention_entries(self):
        history = [{"ts": n, "mode": "interrupt", "prompt": "🌍" * 240} for n in range(5)]
        packed = runner.compact_receipt({
            "task": "t" * 200, "session_id": "s" * 128, "status": "done", "exit_code": 0,
            "model": "m" * 100, "resume_cmd": "claude --resume " + "s" * 128,
            "human_intervened": True, "human_interventions": history, "claude_summary": "x" * 2000,
            "gate_verdict": "warn", "flags": [{"code": name, "severity": "warn", "message": ""}
                for name in ("OUT_OF_SCOPE", "STRAY_FILES", "STUB_OR_TODO")],
            "verify_results": [], "files_changed": [], "review_summary": "r" * 300,
        })
        self.assertLessEqual(len(runner.compact_json(packed).encode()), 2800)
        self.assertIs(packed["human_intervened"], True)
        self.assertEqual([item["ts"] for item in packed["human_interventions"]], list(range(5)))
        self.assertTrue(all(0 < len(item["prompt"]) <= 100 for item in packed["human_interventions"]))

    def test_standalone_transcript_and_intervention_endpoints(self):
        self.run_task("api", "CREATE")
        (self.cwd / "result.txt").unlink()
        self.write_transcript({"type": "user", "message": {"content": "Initial prompt"}})
        self.write_transcript({"type": "user", "message": {"content": "Nested prompt"}}, agent="agent123")
        self.assertEqual(self.cli("receipt", "missing").returncode, 1)
        ui_port = free_port()
        with subprocess.Popen([sys.executable, RUNNER, "ui", "--port", str(ui_port), "--no-open"],
                              env=self.env, stdout=subprocess.PIPE, text=True) as proc:
            def request(method, path, data=None, **headers):
                headers.setdefault("Content-Type", "application/json")
                conn = http.client.HTTPConnection("127.0.0.1", ui_port, timeout=12)
                try:
                    conn.request(method, path, None if data is None else json.dumps(data), headers)
                    with conn.getresponse() as resp:
                        return resp.status, resp.read()
                finally:
                    conn.close()
            try:
                rc = None
                for _ in range(80):
                    try:
                        rc, body = request("GET", "/api/runs")
                        break
                    except ConnectionRefusedError:
                        time.sleep(0.03)
                self.assertEqual(rc, 200)
                self.assertEqual(json.loads(body)[0]["gate_verdict"], "pass")
                rc, body = request("GET", "/")
                self.assertEqual(rc, 200)
                html = body.decode("utf-8")
                for marker in ("/preload.js", "对话流", "验收门禁", "claude --resume", "/api/transcript",
                               "/api/intervene", "receipt.json", "x-sidecar-token", "已人工介入",
                               "继续追问 (--resume)", "打断并纠正", "你的插话纠正", "Antigravity 派发指令",
                               'id="task-switcher"', 'id="jump-latest"', 'class="main-scroll"', "autoFollow"):
                    with self.subTest(marker=marker):
                        self.assertIn(marker, html)
                for retired in ("claude-view", "/api/view/"):
                    with self.subTest(retired=retired):
                        self.assertNotIn(retired, html)
                self.assertEqual(request("GET", "/api/receipt?task=missing")[0], 404)
                self.assertEqual(request("GET", "/api/receipt?task=..")[0], 400)
                self.assertEqual(request("GET", "/api/receipt?task=api", Host="invalid.example")[0], 403)
                payload = {"task": "active", "prompt": f"CREATE after correction {SECRET}"}
                for headers in ({"Host": "invalid.example"}, {"Origin": "https://invalid.example"},
                                {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
                    self.assertEqual(request("POST", "/api/intervene", payload, **headers)[0], 403)
                self.assertEqual(request("POST", "/api/intervene", payload, **{"Content-Type": "text/plain"})[0], 415)
                self.assertEqual(request("POST", "/api/intervene", {**payload, "prompt": "a" * 16385})[0], 400)
                self.assertEqual(request("POST", "/api/intervene", {**payload, "interrupt": "true"})[0], 400)
                self.assertEqual(request("POST", "/api/intervene", payload)[0], 404)
                rc, body = request("GET", "/api/receipt?task=api")
                self.assertEqual((rc, json.loads(body)["task"]), (200, "api"))
                started = self.read("api", "state.json")["started_at"]
                for path in ("/api/receipt", "/api/diff", "/api/events"):
                    self.assertEqual(request("GET", f"{path}?task=api&started_at=1")[0], 409)
                    self.assertEqual(request("GET", f"{path}?task=api&started_at={started}")[0], 200)
                for method, path in (("GET", "status"), ("POST", "start"), ("POST", "stop")):
                    self.assertEqual(request(method, f"/api/view/{path}")[0], 404)
                for query, expected in (("", "Initial prompt"), ("&agent=agent123", "Nested prompt")):
                    rc, body = request("GET", f"/api/transcript?task=api{query}")
                    self.assertEqual((rc, json.loads(body)["items"][0]["text"]), (200, expected))
                self.assertEqual(request("GET", "/api/transcript?task=api&agent=..%2Fbad")[0], 400)
                self.assertEqual(request("GET", "/api/transcript?task=api&agent=missing")[0], 404)

                verify = "value='fixture_12345678'; test 'token=fixture_12345678' = \"token=$value\" && test -f result.txt"
                self.run_task("active", "WAIT", "--detach", "--scope", "result.txt", "--criteria", "Only result.txt",
                              "--verify", verify, "--auto-fix-max", "0", "--auto-review", "--review-threshold", "0")
                before = self.wait_session("active")
                self.assertEqual(before["contract_scope"], ["result.txt"])
                self.assertEqual(before["contract_criteria"], ["Only result.txt"])
                self.assertEqual(before["contract_verify"], [verify.replace("token=fixture_12345678", "token=[REDACTED]")])
                rc, body = request("POST", "/api/intervene", payload)
                self.assertEqual((rc, json.loads(body)["code"]), (409, "TASK_RUNNING"))
                self.assertFalse((self.runs / "active/interventions.json").exists())
                rc, body = request("POST", "/api/intervene", {**payload, "interrupt": True},
                                   Origin=f"http://127.0.0.1:{ui_port}", **{"Sec-Fetch-Site": "same-origin"})
                self.assertEqual(rc, 200, body)
                ack = json.loads(body)
                self.assertEqual((ack["mode"], ack["session_id"], ack["interventions_count"]), ("interrupt", "mock-session", 1))
                self.assertNotEqual(ack["pid"], before["runner_pid"])
                self.assertFalse(runner.is_pid_alive(before["pid"]))
                receipt = self.wait_receipt("active")
                self.assertEqual((receipt["status"], receipt["gate_verdict"], receipt["criteria"]),
                                 ("done", "warn", ["Only result.txt"]))
                self.assertTrue(receipt["verify_results"][0]["passed"])
                self.assertTrue(receipt["review_summary"].startswith("CONCERNS:"))
                self.assertNotIn("claude_view_url", receipt)
                history = self.read("active", "interventions.json")
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["session_id"], "mock-session")
                self.assertTrue(history[0]["id"])
                expected = {"ts": history[0]["ts"], "mode": "interrupt", "prompt": "CREATE after correction [REDACTED]"}
                state = self.read("active", "state.json")
                for data in (receipt, state):
                    self.assertTrue(data["human_intervened"])
                    self.assertEqual(data["human_interventions"], [expected])
                self.assertEqual((state["auto_fix_max"], state["auto_review"], state["review_threshold"]), (0, True, 0))
                self.assertEqual((self.runs / "active/contract.json").stat().st_mode & 0o777, 0o600)
                resumed = self.seen()[-2]
                argv = resumed["argv"]
                self.assertEqual(argv[argv.index("--resume") + 1], "mock-session")
                self.assertNotIn("--model", argv)
                self.assertNotIn("--effort", argv)
                self.assertIn("[Human Intervention]\nCREATE after correction", resumed["prompt"])
                self.assertIn("Restrict edits to these relative paths unless strictly required: result.txt", resumed["prompt"])
            finally:
                self.cli("stop", "active")
                proc.send_signal(2)  # SIGINT removes the UI PID file.
                proc.wait(timeout=4)

    def sidecar(self, script, *, register_routes=False):
        # Use the shipped module with a minimal SDK boundary double so this
        # suite also runs outside Antigravity. The runner and HTTP probe are real.
        tree = self.tmp / "sidecar-fixture"
        main = tree / SIDECAR.relative_to(ROOT)
        bridge = tree / RUNNER.relative_to(ROOT)
        sdk = main.parent / "node_modules/sidecar_sdk"
        sdk.mkdir(parents=True)
        (sdk / "package.json").write_text('{"type":"module","exports":"./index.js"}')
        (sdk / "index.js").write_text("""
export class Response { constructor(body, options) { Object.assign(this, {body, ...options}); } }
export class SidecarApp {
  page() {}
  api(path, handler, method) { globalThis.routes.set(`${method} ${path}`, handler); }
  run() {}
}
""")
        main.write_bytes(SIDECAR.read_bytes())
        bridge.parent.mkdir(parents=True)
        bridge.write_bytes(RUNNER.read_bytes())
        bridge.chmod(0o700)
        # The facade re-exports cc_runner, so the copied fixture needs the package beside it.
        shutil.copytree(ROOT / "skills/cc-delegate/scripts/cc_runner", bridge.parent / "cc_runner",
                        ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
        env = dict(self.env, CC_DELEGATE_SIDECAR_TEST="0" if register_routes else "1")
        prefix = f"""
import assert from 'node:assert/strict';
globalThis.routes = new Map();
const monitor = await import({json.dumps(main.as_uri())});
const runsRoot = {json.dumps(str(self.runs))};
"""
        res = subprocess.run(["node", "--input-type=module", "-"], input=prefix + script, env=env, cwd=self.cwd,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_sidecar_receipt_enriches_only_gate_fields_and_preserves_legacy_runs(self):
        receipt = {
            "task": "done", "status": "done", "gate_verdict": "warn",
            "flags": [{"code": "OUT_OF_SCOPE", "severity": "warn", "message": "Review generated file", "files": ["extra.py"]}],
            "verify_results": [{"cmd": "true", "exit_code": 0, "passed": True, "duration_ms": 2, "output_tail": "ok"}],
            "auto_fix_used": 1, "diff_lines": {"added": 2, "deleted": 1, "total": 3},
            "review_summary": "CONCERNS: check extra file", "review_recommended": False,
            "human_intervened": True, "human_interventions": [{"ts": 1, "mode": "followup", "prompt": "Review again"}],
            "claude_summary": "receipt only",
            "tool_usage": {"coverage": "native_events", "tools": {"Read": {"calls": 2, "errors": 0}},
                           "skills": [{"name": "tdd", "calls": 1, "errors": 0}], "subagents": [],
                           "prescribed": [{"name": "tdd", "status": "loaded"}], "omitted": 0},
        }
        for task, status, updated in (("done", "stopped", 2), ("legacy", "done", 1)):
            folder = self.runs / task
            folder.mkdir(parents=True)
            (folder / "state.json").write_text(json.dumps({"task": task, "status": status, "updated_at": updated}))
        (self.runs / "done/receipt.json").write_text(json.dumps(receipt))
        state_file = self.runs / "done/state.json"
        state = json.loads(state_file.read_text())
        state["verify_results"] = [*receipt["verify_results"], {"cmd": "false", "exit_code": 1, "passed": False}]
        state_file.write_text(json.dumps(state))
        (self.runs / "legacy/receipt.json").write_text("{incomplete")
        self.sidecar(f"""
const expected = {json.dumps(receipt)};
assert.equal(typeof monitor.getReceipt, 'function', 'getReceipt export');
assert.deepEqual(monitor.getReceipt(' done ', runsRoot), expected);
assert.equal(monitor.getReceipt('legacy', runsRoot), null);
assert.equal(monitor.getReceipt('missing', runsRoot), null);
assert.equal(monitor.getReceipt('..', runsRoot), null);
const [done, legacy] = monitor.listRuns(runsRoot);
assert.deepEqual(done, {{task:'done', status:'stopped', updated_at:2, gate_verdict:expected.gate_verdict,
  flags:expected.flags, verify_results:[...expected.verify_results, {{cmd:'false', exit_code:1, passed:false}}], auto_fix_used:1,
  diff_lines:expected.diff_lines, review_summary:expected.review_summary, review_recommended:false,
  human_intervened:true, human_interventions:expected.human_interventions, tool_usage:expected.tool_usage}});
assert.deepEqual(legacy, {{task:'legacy', status:'done', updated_at:1}});
assert.equal(routes.size, 0);
""")

    def reject_credentials_in_mock_view(self):
        secret_vars = ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_SIDECAR_UI_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
        self.env.update(dict.fromkeys(secret_vars, SECRET))
        mock = self.tmp / "bin/npx"
        mock.write_text(f"#!{sys.executable}\nimport os\nassert not any(key in os.environ for key in {secret_vars!r})\n{MOCK_NPX}")

    def test_legacy_view_cli_lifecycle_remains_local_and_strips_credentials(self):
        port = free_port()
        self.reject_credentials_in_mock_view()
        args = ("--port", str(port))
        pidfile = self.base / f"claude_view_{port}.pid"
        try:
            self.assertFalse(json.loads(self.cli("view-status", *args).stdout)["running"])
            self.assertTrue(json.loads(self.cli("view-start", *args).stdout)["running"])
            self.assertTrue(pidfile.is_file())
            self.assertTrue((self.base / "claude_view.log").is_file())
            status = json.loads(self.cli("view-status", *args).stdout)
            self.assertTrue(status["running"] and status["managed"] and status["pid"] > 0)
            self.assertTrue(json.loads(self.cli("view-start", *args).stdout)["already_running"])
            self.assertFalse(json.loads(self.cli("view-stop", *args).stdout)["running"])
            self.assertFalse(json.loads(self.cli("view-status", *args).stdout)["running"])
            self.assertFalse(pidfile.exists())
        finally:
            self.cli("view-stop", *args)

    def test_sidecar_transcript_and_intervention_exports_and_routes(self):
        self.run_task("sidecar", "CREATE", "--mode", "review")
        self.write_transcript({"type": "user", "message": {"content": "Hello"}})
        self.write_transcript({"type": "assistant", "message": {"content": [{"type": "text", "text": "Nested"}]}},
                              agent="helper-01")
        folder = self.write_run("custom", status="done", session_id="mock-session", mode="review")
        alternate = self.tmp / "alternate"
        alternate.mkdir()
        folder.rename(alternate / folder.name)
        self.sidecar(f"""
const alternate = {json.dumps(str(alternate))};
assert.equal(typeof monitor.getTranscript, 'function');
assert.equal(typeof monitor.interveneRun, 'function');
for (const name of ['getViewStatus', 'startView', 'stopView']) assert.equal(monitor[name], undefined);
assert.ok([...routes.keys()].every(key => !key.includes('/api/view/')));
const transcript = routes.get('GET /api/transcript');
const intervene = routes.get('POST /api/intervene');
const receipt = routes.get('GET /api/receipt');
for (const handler of [transcript, intervene, receipt]) assert.equal(typeof handler, 'function');
assert.equal((await receipt({{task: 'sidecar'}})).gate_verdict, 'pass');
const generation = String(monitor.listRuns()[0].started_at);
for (const route of ['receipt', 'diff', 'events']) {{
  const read = routes.get(`GET /api/${{route}}`);
  assert.equal((await read({{task:'sidecar', started_at:'1'}})).status, 409);
  assert.notEqual((await read({{task:'sidecar', started_at:generation}})).status, 409);
}}
assert.equal((await receipt({{task: 'missing'}})).status, 404);
assert.equal((await receipt({{task: '..'}})).status, 400);
const transcriptResponse = await transcript({{task: 'sidecar'}});
assert.equal(transcriptResponse.status, 200);
assert.match(transcriptResponse.headers['Cache-Control'], /no-store/);
assert.equal(JSON.parse(transcriptResponse.body).items[0].text, 'Hello');
assert.equal((await monitor.getTranscript('custom', 'helper-01', alternate)).items[0].text, 'Nested');
assert.equal((await transcript({{task: 'sidecar', agent:'../bad'}})).status, 400);
assert.equal((await transcript({{task: 'sidecar', agent:'missing'}})).status, 404);
assert.equal((await intervene({{task: 'sidecar', prompt: ' ', interrupt: false}})).status, 400);
assert.equal((await intervene({{task: 'missing', prompt: 'Continue'}})).status, 404);
assert.equal(JSON.parse((await intervene({{task: 'sidecar', prompt:'Review again'}})).body).mode, 'followup');
assert.equal((await monitor.interveneRun('custom', '--literal stdin prompt', true, alternate)).mode, 'interrupt');
""", register_routes=True)
        self.assertTrue(self.wait_receipt("sidecar")["human_intervened"])
        self.runs = alternate
        self.assertEqual(self.wait_receipt("custom", custom_root=True)["human_interventions"][0]["prompt"], "--literal stdin prompt")

    def test_sidecar_stop_does_not_signal_pid_from_disk_or_relabel_finished_run(self):
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True) as other:
            try:
                for task, status in (("active", "running"), ("finished", "done")):
                    folder = self.runs / task
                    folder.mkdir(parents=True)
                    (folder / "state.json").write_text(json.dumps({"task": task, "status": status, "pid": other.pid, "started_at": 2}))
                self.sidecar("""
const stop = routes.get('POST /api/stop');
assert.equal((await stop({task:'finished', started_at: 2})).status, 409);
assert.equal((await stop({task:'active', started_at: 1})).status, 409);
assert.equal((await stop({task:'active', started_at: 2})).status, 'stopped');
""", register_routes=True)
                self.assertIsNone(other.poll())
                self.assertEqual(self.read("finished", "state.json")["status"], "done")
                self.assertEqual(self.read("active", "state.json")["status"], "stopped")
            finally:
                if other.poll() is None:
                    other.terminate()

    def test_session_start_hook_reports_v3_quickly_without_echoing_secrets(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"model": "settings-model-secret", "env": {"ANTHROPIC_AUTH_TOKEN": SECRET}}))
        for task, state in (("active", {"status": "running", "runner_pid": os.getpid()}),
                            ("private-task-name", {"status": "stalled", "session_id": "private-session-id"})):
            folder = self.runs / task
            folder.mkdir(parents=True)
            (folder / "state.json").write_text(json.dumps({"task": task, **state}))
        start = time.monotonic()
        result = subprocess.run(["node", HOOK], input="{}", env=dict(self.env, ANTHROPIC_API_KEY="env-secret-value"),
                                capture_output=True, text=True, check=True, timeout=3)
        self.assertLess(time.monotonic() - start, 1.0)
        message = json.loads(result.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertTrue(message.startswith("[cc-delegate v3.1.0] ready | "), message)
        self.assertIn("active=1 | resumable=1", message)
        for secret in (SECRET, "env-secret-value", "settings-model-secret", "private-task-name", "private-session-id",
                       "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_session_start_hook_marks_large_history_counts_as_partial(self):
        for index in range(160):
            folder = self.runs / f"history-{index}"
            folder.mkdir(parents=True)
            (folder / "state.json").write_text('{"status":"stalled","session_id":"fixture"}')
        result = subprocess.run(["node", HOOK], env=self.env, capture_output=True, text=True, check=True, timeout=1)
        message = json.loads(result.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("scan=partial; use cc_status", message)
        self.assertRegex(message, r"\bresumable=(?:[0-9]{1,2}|1[01][0-9]|12[0-8])\b")

    def test_v3_metadata_and_skill_contract(self):
        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], "3.1.0")
        skill_text = (ROOT / "skills/cc-delegate/SKILL.md").read_text(encoding="utf-8")
        _, frontmatter, body = skill_text.split("---\n", 2)
        self.assertIn('  version: "3.1.0"', frontmatter)
        self.assertIn("compatibility:", frontmatter)
        self.assertNotIn("<", skill_text)
        self.assertNotIn(">", skill_text)
        self.assertLessEqual(len(skill_text.splitlines()), 100)
        for required in ("cc_start", "cc_receipt", "cc_diff", "cc_rework", "--model", "--effort", "## Examples",
                         "## Troubleshooting", "claude-agent steer", "human_interventions",
                         "references/orchestration-guide.md"):
            self.assertIn(required, body)
        self.assertNotIn("claude-view", body)
        ref_doc = (ROOT / "skills/cc-delegate/references/orchestration-guide.md").read_text(encoding="utf-8")
        self.assertIn("Context Packet", ref_doc)
        self.assertIn("CLAUDE.md", ref_doc)
        self.assertIn("cc_rework", ref_doc)
        self.assertIn("[Brain Review]", ref_doc)  # the guide explains the prefix the executor will see
        self.assertIn("steer", ref_doc)  # the guide must still name the human channel
        # Skills are named through the skills field. No document may still teach a prompt spelling.
        docs = {"SKILL.md": skill_text, "orchestration-guide.md": ref_doc,
                "collaboration-guide.md": (ROOT / "skills/cc-delegate/references/collaboration-guide.md").read_text(encoding="utf-8"),
                "collaboration-preview.md": (ROOT / "docs/collaboration-preview.md").read_text(encoding="utf-8")}
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name, text in {**docs, "README.md": readme}.items():
            with self.subTest(doc=name):
                self.assertNotRegex(text, r"(?i)slash command")
                self.assertNotRegex(text, r"Use /tdd")
        # A plain resume resets every contract field; only a steering continuation inherits them.
        # The guide must not promise that a resume keeps the skills.
        self.assertNotRegex(docs["orchestration-guide.md"], r"(?i)a resume[^.]*keeps")
        for name, text in docs.items():
            with self.subTest(doc=name):
                self.assertIn('"skills"', text)
        self.assertIn("--skills", readme)
        # Every skill an example names is a name the field accepts.
        for name, text in docs.items():
            for block in re.findall(r'"skills": \[([^\]]*)\]', text):
                for value in re.findall(r'"([^"]*)"', block):
                    with self.subTest(doc=name, skill=value):
                        self.assertTrue(sys.modules["cc_runner.monitor"].reportable_name(value))
        hook_source = HOOK.read_text(encoding="utf-8")
        self.assertIn("v3.1.0", hook_source)
        rules = (ROOT / "rules/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("human_interventions", rules)
        self.assertIn("cc_rework", rules)
        self.assertLessEqual(len(rules.splitlines()), 12)

    def test_module_budgets_and_the_facade_surface(self):
        # CLAUDE.md sets a line budget per module and requires the facade to keep exporting the
        # public symbols. Nothing else in the suite pins either, so a change can break them silently.
        package = ROOT / "skills/cc-delegate/scripts"
        for path in sorted((package / "cc_runner").glob("*.py")):
            with self.subTest(module=path.name):
                self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 500)
        self.assertLessEqual(len((package / "claude-agent").read_text(encoding="utf-8").splitlines()), 250)
        self.assertLessEqual(len(MCP.read_text(encoding="utf-8").splitlines()), 450)
        for name in ("StreamMonitor", "build_prompt", "criteria_checklist", "prescribed_skills", "tool_usage_view",
                     "run_once", "cmd_run", "subprocess", "StopConflict", "steer_task", "cmd_steer", "cmd_tail", "stop_task"):
            with self.subTest(symbol=name):
                self.assertTrue(hasattr(runner, name))
        # The suite reads the validator through the module that owns it.
        self.assertTrue(callable(sys.modules["cc_runner.monitor"].reportable_name))

    def test_watchdog_idle_liveness_ignores_persistent_child_processes(self):
        # Persistent MCP/LSP children must not prove liveness while waiting on the LLM.
        project = self.home / ".claude/projects/workspace"
        project.mkdir(parents=True)
        jsonl = project / "mock-session.jsonl"
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            probe = runner.check_claude_liveness
            self.assertEqual(probe(os.getpid(), str(self.cwd), "")[:1], (False,))
            script = "import subprocess, time; subprocess.Popen(['sleep', '9']); time.sleep(8)"
            with subprocess.Popen([sys.executable, "-c", script], start_new_session=True) as parent:
                try:
                    for _ in range(50):
                        res = subprocess.run(["pgrep", "-P", str(parent.pid)], capture_output=True, text=True)
                        if res.stdout.strip():
                            break
                        time.sleep(0.05)
                    self.assertTrue(res.stdout.strip(), "fixture did not spawn a child process")
                    idle, _ = probe(parent.pid, str(self.cwd), "", in_flight=False)
                    self.assertFalse(idle, "persistent child processes must not prove idle liveness")
                    busy, reason = probe(parent.pid, str(self.cwd), "", in_flight=True)
                    self.assertTrue(busy)
                    self.assertIn("子进程", reason)
                finally:
                    if parent.poll() is None:
                        parent.terminate()
            jsonl.write_text('{"type":"user","message":{"content":"hi"}}\n')
            for expected, in_flight in ((True, False), (True, True)):
                alive, reason = probe(999999999, str(self.cwd), "mock-session", in_flight=in_flight)
                self.assertEqual((alive, "会话记录" in reason), (expected, True))
            jsonl.unlink()
            self.assertFalse(probe(999999999, str(self.cwd), "mock-session", in_flight=True)[0])

    def test_rework_requires_the_reviewed_receipt_id(self):
        self.run_task("rw-needs-id", "CREATE", "--verify", "true")
        folder = self.runs / "rw-needs-id"
        before = {key: (folder / key).read_bytes() for key in ("state.json", "receipt.json")}
        reply = self.cli("rework", "rw-needs-id", "feedback without an ID")
        self.assertEqual((reply.returncode, json.loads(reply.stdout).get("http_status")), (1, 400), reply.stdout)
        self.assertIn("receipt_id", reply.stdout)
        for key, expected in before.items():
            self.assertEqual((folder / key).read_bytes(), expected)
        self.assertFalse((folder / "reworks.json").exists())
        self.assertEqual(len(self.seen()), 1)

    def test_rework_resumes_the_session_with_brain_feedback_and_the_same_contract(self):
        first = self.run_task("rw", "CREATE", "--skills", "tdd", "--criteria", "keep me", "--verify", "true")
        before = (self.runs / "rw" / "contract.json").read_bytes()
        self.assertRegex(first["receipt_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(self.read("rw", "state.json")["receipt_id"], first["receipt_id"])
        reply = self.cli("rework", "rw", "--receipt-id", first["receipt_id"], "The cache is never evicted; add the LRU test first.")
        self.assertEqual(reply.returncode, 0, reply.stderr or reply.stdout)
        self.assertEqual(json.loads(reply.stdout)["round"], 1)
        receipt = self.wait_receipt("rw")
        self.assertEqual(receipt["session_id"], first["session_id"])
        self.assertNotEqual(receipt["receipt_id"], first["receipt_id"])
        self.assertIs(receipt["brain_reworked"], True)
        self.assertEqual(receipt["brain_reworks"][0]["round"], 1)
        self.assertIn("LRU test", receipt["brain_reworks"][0]["prompt"])
        resumed = next(call for call in self.seen() if "--resume" in call["argv"])
        # build_prompt puts its own mode and contract text first; the feedback is the last part.
        self.assertIn("[Brain Review]\nThe cache is never evicted", resumed["prompt"])
        self.assertNotIn("[Human Intervention]", resumed["prompt"])
        self.assertEqual((self.runs / "rw" / "contract.json").read_bytes(), before)
        self.assertEqual(receipt["tool_usage"]["prescribed"], [{"name": "tdd", "status": "not_loaded"}])
        # The human channel is untouched.
        self.assertIs(receipt["human_intervened"], False)
        self.assertEqual(receipt["human_interventions"], [])
        self.assertFalse((self.runs / "rw" / "interventions.json").exists())

    def test_rework_refuses_what_it_must_and_leaves_no_trace(self):
        candidate = ("--receipt-id", "a" * 32)
        # No receipt yet: the Brain has not read a result.
        self.write_run("rw-noreceipt", status="done", session_id="mock-session")
        reply = self.cli("rework", *candidate, "rw-noreceipt", "not good enough")
        self.assertEqual((reply.returncode, json.loads(reply.stdout)["http_status"]), (1, 409))
        # Running. The test process lends its own pid, so the task looks owned by a live runner.
        self.write_run("rw-running", status="running", session_id="mock-session", runner_pid=os.getpid())
        (self.runs / "rw-running" / "receipt.json").write_text("{}")
        reply = self.cli("rework", *candidate, "rw-running", "not good enough")
        self.assertEqual(json.loads(reply.stdout)["http_status"], 409)
        # Collaboration tasks are answered, not reworked.
        self.write_run("rw-collab", status="done", session_id="mock-session")
        (self.runs / "rw-collab" / "collaboration.json").write_text("{}")
        (self.runs / "rw-collab" / "receipt.json").write_text("{}")
        reply = self.cli("rework", *candidate, "rw-collab", "not good enough")
        self.assertEqual(json.loads(reply.stdout)["http_status"], 409)
        # A receipt but no usable session.
        self.write_run("rw-nosid", status="done")
        (self.runs / "rw-nosid" / "receipt.json").write_text("{}")
        reply = self.cli("rework", *candidate, "rw-nosid", "not good enough")
        self.assertEqual(json.loads(reply.stdout)["http_status"], 400)
        first = self.run_task("rw-limits", "CREATE", "--verify", "true")
        for bad_id in ("", "a" * 31, "../bad", "a" * 32 + "\n"):
            with self.subTest(receipt_id=bad_id):
                reply = self.cli("rework", "--receipt-id", bad_id, "rw-limits", "again")
                self.assertEqual(json.loads(reply.stdout)["http_status"], 400)
                self.assertIn("receipt_id", reply.stdout)
        reviewed = ("--receipt-id", first["receipt_id"])
        for limit in ("0", "-1", "x"):
            with self.subTest(limit=limit):
                reply = self.cli("rework", *reviewed, "--max-rounds", limit, "rw-limits", "again")
                self.assertEqual(json.loads(reply.stdout)["http_status"], 400)
        for prompt in ("", "   ", "x" * 8001):
            with self.subTest(prompt=prompt):
                reply = self.cli("rework", *reviewed, "--", "rw-limits", prompt)
                self.assertEqual(json.loads(reply.stdout)["http_status"], 400)
        for task in ("rw-noreceipt", "rw-running", "rw-collab", "rw-nosid", "rw-limits"):
            self.assertFalse((self.runs / task / "reworks.json").exists(), task)
        # rw-limits already ran once, so count resumed sessions instead of asserting no call at all.
        self.assertEqual(sum("--resume" in call["argv"] for call in self.seen()), 0)

    def test_rework_stops_at_the_round_limit(self):
        receipt = self.run_task("rw-cap", "CREATE", "--verify", "true")
        for round_number in (1, 2, 3):
            reply = self.cli("rework", "rw-cap", "--receipt-id", receipt["receipt_id"], f"round {round_number}")
            self.assertEqual(json.loads(reply.stdout)["round"], round_number, reply.stdout)
            receipt = self.wait_receipt("rw-cap")
        reply = self.cli("rework", "rw-cap", "--receipt-id", receipt["receipt_id"], "once more")
        body = json.loads(reply.stdout)
        self.assertEqual((reply.returncode, body["http_status"]), (1, 409))
        self.assertIn("rework limit reached", body["error"])
        self.assertEqual((body["max_rounds"], body["rework_count"]), (3, 3))
        # A higher limit is the caller's decision, and is refused only by the new limit.
        reply = self.cli("rework", "--max-rounds", "4", "rw-cap", "--receipt-id", receipt["receipt_id"], "one more")
        self.assertEqual(json.loads(reply.stdout)["round"], 4)
        self.wait_receipt("rw-cap")
        self.assertEqual(len(self.read("rw-cap", "reworks.json")), 4)

    def test_rework_feedback_is_redacted_on_every_surface(self):
        first = self.run_task("rw-secret", "CREATE", "--verify", "true")
        reply = self.cli("rework", "rw-secret", "--receipt-id", first["receipt_id"], f"the token {SECRET} leaked into the log")
        self.assertEqual(reply.returncode, 0, reply.stderr)
        self.wait_receipt("rw-secret")
        stored = (self.runs / "rw-secret" / "reworks.json").read_text()
        self.assertNotIn(SECRET, stored + reply.stdout)
        self.assertNotIn(SECRET, (self.runs / "rw-secret" / "receipt.json").read_text())
        self.assertNotIn(SECRET, (self.runs / "rw-secret" / "state.json").read_text())
        self.assertIn("[REDACTED]", stored)
        resumed = next(call for call in self.seen() if "--resume" in call["argv"])
        self.assertIn("[Brain Review]\nthe token [REDACTED]", resumed["prompt"])
        self.assertNotIn(SECRET, resumed["prompt"])

    def test_rework_keeps_original_scope_evidence_until_the_change_is_restored(self):
        self.git("init", "-q")
        (self.cwd / "result.txt").write_text("original\n")
        self.git("add", "result.txt")
        self.git("commit", "-qm", "baseline")
        receipt = self.run_task("rw-scope", "CREATE", "--verify", "true", "--scope", "allowed.txt")
        self.assertIn("OUT_OF_SCOPE", codes(receipt))
        for note, expect_outside in (("WRITE_SCOPED", True), ("WRITE_SCOPED RESTORE_ORIGINAL", False)):
            self.assertEqual(self.cli("rework", "rw-scope", "--receipt-id", receipt["receipt_id"], note).returncode, 0)
            receipt = self.wait_receipt("rw-scope")
            self.assertEqual("OUT_OF_SCOPE" in codes(receipt), expect_outside)
            self.assertEqual("result.txt" in receipt["files_changed"], expect_outside)
            patch_text = (self.runs / "rw-scope" / "diff.patch").read_text()
            self.assertEqual("b/result.txt" in patch_text, expect_outside)

    def test_rework_on_original_clean_baseline_does_not_allow_previous_staged_divergence(self):
        self.git("init", "-q")
        result = self.cwd / "result.txt"
        result.write_text("original\n")
        self.git("add", "result.txt")
        self.git("commit", "-qm", "baseline")
        first = self.run_task("rw-stage", "CREATE", "--verify", "true")
        self.git("add", "result.txt")
        result.write_text("different from staged\n")
        self.assertEqual(self.cli("rework", "rw-stage", "--receipt-id", first["receipt_id"], "WRITE_SCOPED").returncode, 0)
        receipt = self.wait_receipt("rw-stage")
        self.assertEqual((receipt["status"], receipt["gate_verdict"]), ("failed", "escalate"))
        self.assertIn("UNVERIFIED_STAGED_CONTENT", codes(receipt))
        self.assertEqual(receipt["verify_results"], [])
        self.assertEqual(self.git("show", ":result.txt"), "ready")

    def test_rework_exports_an_empty_cumulative_diff_when_the_original_change_is_reverted(self):
        self.git("init", "-q")
        (self.cwd / "result.txt").write_text("original\n")
        self.git("add", "result.txt")
        self.git("commit", "-qm", "baseline")
        first = self.run_task("rw-revert", "CREATE COMMIT", "--verify", "true", "--auto-fix-max", "0")
        self.assertEqual(self.cli("rework", "rw-revert", "--receipt-id", first["receipt_id"], "RESTORE_ALL").returncode, 0)
        receipt = self.wait_receipt("rw-revert")
        self.assertEqual(receipt["files_changed"], [])
        patch = json.loads(self.cli("task-diff", "--runs-root", str(self.runs), "rw-revert").stdout)
        self.assertEqual((patch["git_diff"], patch["git_diff_stat"]), ("", ""))

    def test_rework_discloses_unavailable_cumulative_baseline(self):
        # Without a clean Git starting point, check the new round and retain outstanding findings.
        first = self.run_task("rw-no-base", "CREATE", "--verify", "true", "--scope", "allowed.txt")
        self.assertIn("OUT_OF_SCOPE", codes(first))
        self.assertEqual(self.cli("rework", "rw-no-base", "--receipt-id", first["receipt_id"], "WRITE_SCOPED").returncode, 0)
        receipt = self.wait_receipt("rw-no-base")
        self.assertEqual(receipt["gate_verdict"], "warn")
        self.assertEqual(codes(receipt), {"REWORK_BASELINE_UNAVAILABLE": "warn", "OUT_OF_SCOPE": "warn"})
        self.assertTrue(receipt["verify_results"][0]["passed"])

    def test_rework_rejects_an_id_after_the_task_publishes_a_new_receipt(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                task = "rw-reused-slug" if replace else "rw-old-round"
                (self.cwd / "result.txt").write_text("before this task\n")
                first = self.run_task(task, "CREATE", "--verify", "true")
                argv = ("rework", "--receipt-id", first["receipt_id"], "--", task)
                if replace:
                    latest = self.run_task(task, "CREATE BIG", "--verify", "true")
                else:
                    self.assertEqual(self.cli(*argv, "first round").returncode, 0)
                    latest = self.wait_receipt(task)
                    self.assertEqual(latest["session_id"], first["session_id"])
                self.assertNotEqual(latest["receipt_id"], first["receipt_id"])
                folder = self.runs / task
                before = {file.name: file.read_bytes() for file in folder.iterdir() if file.is_file()}
                calls = len(self.seen())
                reply = self.cli(*argv, "old feedback")
                self.assertEqual((reply.returncode, json.loads(reply.stdout)["http_status"]), (1, 409))
                self.assertIn("review", reply.stdout)
                self.assertNotIn(latest["receipt_id"], reply.stdout)
                self.assertEqual({file.name: file.read_bytes() for file in folder.iterdir() if file.is_file()}, before)
                self.assertEqual(len(self.seen()), calls)

    def test_concurrent_reworks_cannot_both_spend_the_same_receipt(self):
        task = "rw-concurrent"
        receipt = self.run_task(task, "CREATE", "--verify", "true")
        argv = [sys.executable, "-B", str(RUNNER), "rework", "--receipt-id", receipt["receipt_id"], "--", task]
        with subprocess.Popen([*argv, "SLOW CREATE BIG first"], cwd=self.cwd, env=self.env,
                              stdout=subprocess.PIPE, text=True) as first, \
                subprocess.Popen([*argv, "SLOW CREATE BIG second"], cwd=self.cwd, env=self.env,
                                 stdout=subprocess.PIPE, text=True) as second:
            replies = [json.loads(proc.communicate(timeout=15)[0]) for proc in (first, second)]
        new = self.wait_receipt(task)
        self.assertEqual(sorted((first.returncode, second.returncode)), [0, 1], replies)
        self.assertEqual({reply.get("http_status") for reply in replies}, {None, 409})
        self.assertNotEqual(new["receipt_id"], receipt["receipt_id"])
        self.assertEqual(len(self.read(task, "reworks.json")), 1)
        self.assertEqual(len(self.seen()), 2)

    def test_rework_requires_the_current_finished_receipt(self):
        lifecycle = sys.modules["cc_runner.lifecycle"]
        first = self.run_task("rw-evidence", "CREATE", "--verify", "true")
        folder = self.runs / "rw-evidence"
        for raw in ("{}", "not json", json.dumps({**first, "session_id": "old-session"}),
                    json.dumps({**first, "started_at": 1.0}),
                    json.dumps({key: value for key, value in first.items() if key != "receipt_id"})):
            with self.subTest(receipt=raw[:40]):
                (folder / "receipt.json").write_text(raw)
                with patch.object(lifecycle.subprocess, "Popen", side_effect=OSError("Unexpected fixture launch")) as launch:
                    result = runner.rework_task("rw-evidence", "feedback", receipt_id=first["receipt_id"], runs_root=self.runs)
                launch.assert_not_called()
                self.assertEqual(result.get("http_status"), 409, result)
                self.assertEqual((folder / "receipt.json").read_text(), raw)
                self.assertFalse((folder / "reworks.json").exists())
        # A timestamped legacy receipt remains readable, but cannot be used for feedback.
        legacy = json.loads(raw)
        self.assertNotIn("receipt_id", json.loads(self.cli("receipt", "rw-evidence").stdout))
        state = self.read("rw-evidence", "state.json")
        del state["receipt_id"]
        (folder / "state.json").write_text(json.dumps(state))
        reply = self.cli("rework", "--receipt-id", first["receipt_id"], "rw-evidence", "feedback")
        self.assertEqual((reply.returncode, json.loads(reply.stdout)["http_status"]), (1, 409))
        self.assertEqual(self.read("rw-evidence", "receipt.json"), legacy)
        self.assertEqual(self.read("rw-evidence", "state.json"), state)
        self.assertFalse((folder / "reworks.json").exists())
        self.assertEqual(len(self.seen()), 1)

    def test_failed_rework_reservation_restores_receipt_and_drops_staged_prompt(self):
        first = self.run_task("rw-rollback", "CREATE", "--verify", "true")
        folder = self.runs / "rw-rollback"
        before = (folder / "receipt.json").read_bytes()
        lifecycle = sys.modules["cc_runner.lifecycle"]
        with patch.object(lifecycle, "write_state", side_effect=OSError("fixture write failed")), \
                patch.object(lifecycle.subprocess, "Popen") as launch:
            result = runner.rework_task("rw-rollback", "feedback", receipt_id=first["receipt_id"], runs_root=self.runs)
        self.assertEqual(result.get("http_status"), 500, result)
        self.assertTrue((folder / "receipt.json").exists())
        self.assertEqual((folder / "receipt.json").read_bytes(), before)
        self.assertFalse((folder / "prompt.txt").exists())
        self.assertFalse((folder / "reworks.json").exists())
        launch.return_value.kill.assert_called_once()
        launch.return_value.wait.assert_called_once()

    def test_rework_refuses_a_human_read_only_followup(self):
        self.run_task("rw-explanation", "CREATE", "--verify", "true")
        response = self.cli("steer", "rw-explanation", "--read-only", "explain the result")
        self.assertEqual(response.returncode, 0, response.stderr)
        receipt = self.wait_receipt("rw-explanation")
        reply = self.cli("rework", "rw-explanation", "--receipt-id", receipt["receipt_id"], "revise the code")
        body = json.loads(reply.stdout)
        self.assertEqual((reply.returncode, body.get("http_status")), (1, 409), body)
        self.assertIn("read-only", body["error"])
        self.assertFalse((self.runs / "rw-explanation" / "reworks.json").exists())

    def test_rework_rejects_inconsistent_history_without_spending_a_round(self):
        first = self.run_task("rw-corrupt", "CREATE", "--verify", "true")
        folder = self.runs / "rw-corrupt"
        record = {"id": "r1", "ts": 1, "mode": "rework", "round": 1, "session_id": "mock-session", "prompt": "note"}
        lifecycle = sys.modules["cc_runner.lifecycle"]
        for bad in ([{**record, "round": 2}], [{**record, "id": ""}], [{**record, "session_id": None}],
                    [record, {**record, "round": 2}]):
            with self.subTest(history=bad):
                raw = json.dumps(bad)
                (folder / "reworks.json").write_text(raw)
                with patch.object(lifecycle.subprocess, "Popen", side_effect=OSError("Unexpected fixture launch")) as launch:
                    result = runner.rework_task("rw-corrupt", "feedback", receipt_id=first["receipt_id"], runs_root=self.runs)
                launch.assert_not_called()
                self.assertEqual(result.get("http_status"), 409, result)
                self.assertEqual((folder / "reworks.json").read_text(), raw)

    def test_detached_reservation_merges_the_callers_extra_fields(self):
        self.git("init", "-q")
        args = runner.build_parser().parse_args(["run", "--task", "reserve", "--cwd", str(self.cwd), "--mode", "review", "x"])
        run_dir = str(self.runs / "reserve")
        os.makedirs(run_dir, mode=0o700)
        # No executor may start from this probe: the reservation is what is under test.
        with patch.dict(os.environ, self.env), patch.object(runner.subprocess, "Popen") as launch:
            launch.return_value.pid = 99999999
            with runner.run_lock(run_dir):
                runner.reserve_detached_run(args, str(self.cwd), "reserve", run_dir, "hello", {},
                                            {"brain_reworked": True, "brain_reworks": [{"ts": 1, "round": 1, "prompt": "p"}]})
        state = self.read("reserve", "state.json")
        self.assertEqual((state["brain_reworked"], state["brain_reworks"][0]["round"]), (True, 1))
        self.assertNotIn("human_intervened", state)
        self.assertEqual(launch.call_count, 1)

    def test_rework_records_are_read_clipped_and_never_confused_with_interventions(self):
        folder = self.write_run("rework-io", status="done")
        rows = [{"id": f"r{n}", "ts": 100 + n, "mode": "rework", "prompt": f"fix {n} " + "x" * 300,
                 "session_id": "mock-session", "round": n} for n in range(1, 8)]
        (folder / "reworks.json").write_text(json.dumps(rows))
        loaded = runner.load_reworks(str(folder))
        self.assertEqual([row["round"] for row in loaded], list(range(1, 8)))
        fields = runner.rework_fields(loaded)
        self.assertIs(fields["brain_reworked"], True)
        self.assertEqual([row["round"] for row in fields["brain_reworks"]], [3, 4, 5, 6, 7])
        self.assertTrue(all(len(row["prompt"]) == 240 for row in fields["brain_reworks"]))
        self.assertEqual(set(fields["brain_reworks"][0]), {"ts", "round", "prompt"})
        # A file that is not a list, or rows that are not rework records, is no history at all.
        for broken in ('{"prompt": "x"}', '[{"prompt": "x", "mode": "followup"}]', '[1, null]', 'not json'):
            (folder / "reworks.json").write_text(broken)
            with self.subTest(stored=broken):
                self.assertEqual(runner.load_reworks(str(folder)), [])
                self.assertEqual(runner.rework_fields([]), {"brain_reworked": False, "brain_reworks": []})
        # The two histories never read each other's file.
        (folder / "reworks.json").write_text(json.dumps(rows))
        self.assertEqual(runner.load_interventions(str(folder)), [])
        (folder / "interventions.json").write_text(json.dumps(
            [{"id": "i1", "ts": 1, "mode": "followup", "prompt": "human", "session_id": "mock-session"}]))
        self.assertEqual(len(runner.load_reworks(str(folder))), 7)
        self.assertEqual(runner.BRAIN_REVIEW, "[Brain Review]")

    def test_rework_history_reaches_state_receipt_status_and_the_dashboard_api(self):
        receipt = self.run_task("rw-surfaces", "CREATE", "--verify", "true")
        for note in ("first note", "second note"):
            reply = self.cli("rework", "rw-surfaces", "--receipt-id", receipt["receipt_id"], note)
            self.assertEqual(reply.returncode, 0, reply.stdout or reply.stderr)
            receipt = self.wait_receipt("rw-surfaces")
        self.assertIs(receipt["brain_reworked"], True)
        self.assertEqual([row["prompt"] for row in receipt["brain_reworks"]], ["first note", "second note"])
        state = self.read("rw-surfaces", "state.json")
        self.assertEqual((state["rework_count"], state["brain_reworked"]), (2, True))
        self.assertEqual([row["round"] for row in state["brain_reworks"]], [1, 2])
        # cc_status and /api/runs both read state.json through load_all_runs. It reads the runs
        # root from its own module, so the patch must land there; patching the facade does nothing.
        with patch.object(sys.modules["cc_runner.control"], "RUNS_ROOT", str(self.runs)):
            listed = runner.load_all_runs()
        self.assertEqual([(run["rework_count"], run["brain_reworked"]) for run in listed], [(2, True)])
        ui_port = free_port()
        with subprocess.Popen([sys.executable, RUNNER, "ui", "--port", str(ui_port), "--no-open"],
                              env=self.env, stdout=subprocess.PIPE, text=True) as proc:
            def request(path):
                conn = http.client.HTTPConnection("127.0.0.1", ui_port, timeout=12)
                try:
                    conn.request("GET", path)
                    with conn.getresponse() as resp:
                        return resp.status, resp.read()
                finally:
                    conn.close()
            try:
                # The server needs a moment to bind; the existing endpoint test waits the same way.
                for _ in range(80):
                    try:
                        rc, body = request("/api/runs")
                        break
                    except ConnectionRefusedError:
                        time.sleep(0.03)
                self.assertEqual(rc, 200)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
        self.assertEqual([(run["rework_count"], run["brain_reworked"]) for run in json.loads(body)], [(2, True)])

    def test_rework_notes_never_cost_a_failed_receipt_its_failing_check(self):
        packed = runner.compact_receipt({"task": "full", "status": "failed", "gate_verdict": "fail",
            "verify_results": [{"cmd": "make test", "passed": False, "exit_code": 2, "output_tail": "z" * 170}],
            "claude_summary": "x" * 3000, "brain_reworked": True,
            "brain_reworks": [{"ts": n, "round": n, "prompt": "p" * 240} for n in range(5)]}, max_bytes=900)
        self.assertTrue(packed["verify_results"] and not packed["verify_results"][0]["passed"])
        self.assertIs(packed["brain_reworked"], True)
        self.assertTrue(all(len(row["prompt"]) < 240 for row in packed["brain_reworks"]))
        self.assertLessEqual(len(runner.compact_json(packed).encode()), 900)

    def test_rework_compaction_keeps_a_useful_failing_check_before_notes_and_metadata(self):
        failure = {"cmd": "make test", "passed": False, "exit_code": 2, "output_tail": "Assertion failed at fixture line 42"}
        receipt_id = "0123456789abcdef" * 2
        for budget, extra in ((2800, {}), (900, {"resume_cmd": "claude --resume " + "s" * 960})):
            with self.subTest(budget=budget):
                packed = runner.compact_receipt({"task": "full", "status": "failed", "gate_verdict": "fail",
                    "receipt_id": receipt_id, "verify_results": [failure], "brain_reworked": True, **extra,
                    "brain_reworks": [{"ts": n, "round": n, "prompt": "🌍" * 240} for n in range(1, 4)]}, max_bytes=budget)
                self.assertEqual(packed["verify_results"][0], failure)
                self.assertEqual(packed["receipt_id"], receipt_id)
                self.assertLessEqual(len(runner.compact_json(packed).encode()), budget)

    def test_steer_inherits_the_skills_field(self):
        # The guide promises that a steering continuation keeps the skills. A plain resume does
        # not; that half is stated in the guide and is not pinned here.
        self.run_task("skills-steer", "CREATE", "--skills", "tdd", "--criteria", "keep me")

        def first_prompt_of_resumed_run():
            # The first call that resumes the session is the steering turn itself; later calls
            # may be automatic repair rounds with their own prompt.
            return next(call["prompt"] for call in self.seen() if "--resume" in call["argv"])

        response = self.cli("steer", "skills-steer", "please continue")
        self.assertEqual(response.returncode, 0, response.stderr)
        receipt = self.wait_receipt("skills-steer")
        self.assertEqual(receipt["tool_usage"]["prescribed"], [{"name": "tdd", "status": "not_loaded"}])
        self.assertIn("/tdd", first_prompt_of_resumed_run())
        self.assertEqual(self.read("skills-steer", "contract.json")["contract_skills"], ["tdd"])

    def test_steer_preserves_dont_ask_and_allowed_tools(self):
        data = self.run_task("perms", "CREATE", "--dont-ask", "--allowed-tools", "Read,Bash(git status:*)",
                             "--scope", "result.txt")
        self.assertEqual((data["status"], data["gate_verdict"]), ("done", "pass"))
        state = self.read("perms", "state.json")
        self.assertEqual((state["dont_ask"], state["allowed_tools"]), (True, "Read,Bash(git status:*)"))
        response = self.cli("steer", "perms", "--runs-root", str(self.runs), "-", input="CREATE BIG as corrected")
        self.assertEqual(response.returncode, 0, response.stderr)
        receipt = self.wait_receipt("perms")
        self.assertEqual(receipt["status"], "done")
        resumed = self.seen()[-1]
        argv = resumed["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], "mock-session")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read,Bash(git status:*)")
        self.assertNotIn("--model", argv)
        self.assertNotIn("--effort", argv)
        self.assertIn("[Human Intervention]\nCREATE BIG as corrected", resumed["prompt"])
        (self.cwd / "result.txt").unlink()
        plain = self.run_task("perms-plain", "CREATE", "--scope", "result.txt")
        self.assertEqual(plain["status"], "done")
        self.assertEqual(self.read("perms-plain", "state.json")["allowed_tools"], "")
        response = self.cli("steer", "perms-plain", "--runs-root", str(self.runs), "-", input="CREATE BIG once more")
        self.assertEqual(response.returncode, 0, response.stderr)
        self.wait_receipt("perms-plain")
        plain_argv = self.seen()[-1]["argv"]
        self.assertNotIn("--allowedTools", plain_argv)
        self.assertNotEqual(plain_argv[plain_argv.index("--permission-mode") + 1], "dontAsk")

    def test_steer_read_only_skips_code_gate_and_verification(self):
        steer = lambda task, prompt, **kw: runner.steer_task(task, prompt, runs_root=self.runs, **kw)
        for bad in ("yes", 1, None):
            with self.subTest(read_only=bad):
                self.assertEqual(steer("missing", "prompt", read_only=bad)["http_status"], 400)
        self.assertEqual(steer("missing", "prompt", read_only=True)["http_status"], 404)
        verify = "test -f result.txt"
        data = self.run_task("explain", "CREATE", "--verify", verify, "--scope", "result.txt",
                             "--criteria", "Deliver result.txt", "--dont-ask")
        self.assertEqual(data["status"], "done")
        state = self.read("explain", "state.json")
        self.assertTrue(state["dont_ask"])
        response = self.cli("steer", "explain", "--read-only", "--runs-root", str(self.runs), "-",
                            input="Explain the approach taken")
        self.assertEqual(response.returncode, 0, response.stderr)
        ack = json.loads(response.stdout)
        self.assertEqual((ack["ok"], ack["mode"]), (True, "followup"))
        receipt = self.wait_receipt("explain")
        self.assertEqual((receipt["status"], receipt["gate_verdict"]), ("done", "pass"))
        self.assertEqual(receipt["verify_results"], [])
        self.assertEqual(receipt["auto_fix_used"], 0)
        resumed = self.seen()[-1]
        argv = resumed["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "plan")
        self.assertIn("[Human Intervention]\nExplain the approach taken", resumed["prompt"])
        self.assertIn("without modifying files", resumed["prompt"])
        self.assertNotIn("verification commands", resumed["prompt"])
        self.assertNotIn(verify, resumed["prompt"])

    def test_task_diff_cache_redaction_symlink_and_staleness(self):
        self.git("init", "-q")
        (self.cwd / "base.txt").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        folder = self.write_run("tdiff", status="done", cwd=str(self.cwd),
                                git_status=f"M token={SECRET}", git_diff_stat="stat")
        state = json.loads((folder / "state.json").read_text())
        (folder / "diff.patch").write_text(f"+leaked token={SECRET}\n")
        cached = runner.task_diff(str(folder), state)
        self.assertEqual(cached["git_diff"], "+leaked token=[REDACTED]\n")
        self.assertNotIn(SECRET, json.dumps(cached))
        outside = self.tmp / "outside.patch"
        outside.write_text("PRIVATE_PATCH_CONTENT\n")
        (folder / "diff.patch").unlink()
        (folder / "diff.patch").symlink_to(outside)
        direct = runner.task_diff(str(folder), state)
        self.assertNotIn("PRIVATE_PATCH_CONTENT", json.dumps(direct))
        (folder / "diff.patch").unlink()
        (self.cwd / "base.txt").write_text("changed\n")
        saved = runner.task_diff(str(folder), state, save=True)
        self.assertIn("base.txt", saved["git_status"])
        persisted = (folder / "diff.patch").read_text()
        self.assertIn("changed", persisted)
        self.assertNotIn(SECRET, persisted)
        (self.cwd / "base.txt").write_text("changed again\n")
        active = runner.task_diff(str(folder), {**state, "status": "running"})
        self.assertIn("base.txt", active["git_status"])
        self.assertIn("changed again", active["git_diff"])
        self.assertNotEqual(active["git_diff"], persisted)
        terminal = runner.task_diff(str(folder), state)
        self.assertEqual(terminal["git_diff"], persisted)  # Inactive runs serve their recorded patch.

    def test_live_diff_export_cannot_overwrite_a_published_delivery(self):
        self.git("init", "-q")
        artifact = self.cwd / "result.txt"
        artifact.write_text("before\n")
        self.git("add", "result.txt")
        self.git("commit", "-qm", "baseline")
        self.run_task("diff-race", "CREATE", "--verify", "true")
        folder = self.runs / "diff-race"
        finished = self.read("diff-race", "state.json")
        patch = folder / "diff.patch"
        delivered = patch.read_bytes()
        artifact.write_text("post-publication change\n")
        # A diff command can have captured the active state just before publication.
        stale = {**finished, "status": "running", "diff_recorded": False}
        runner.task_diff(str(folder), stale, save=True)
        self.assertEqual(patch.read_bytes(), delivered)
        self.assertIn("+ready", runner.task_diff(str(folder), finished)["git_diff"])

    def test_task_diff_matches_the_reviewed_receipt_through_slug_reuse(self):
        task = "bound-diff"
        first = self.run_task(task, "CREATE", "--verify", "true")

        def bound(receipt_id):
            reply = self.cli("task-diff", "--runs-root", str(self.runs), "--receipt-id", receipt_id, "--", task)
            self.assertTrue(reply.stdout, reply.stderr)
            return reply.returncode, json.loads(reply.stdout)

        rc, diff = bound(first["receipt_id"])
        self.assertEqual((rc, diff["receipt_id"]), (0, first["receipt_id"]))
        self.assertIn("b/result.txt", diff["git_diff"])

        second = self.run_task(task, "WRITE_SCOPED", "--verify", "true")
        rc, refused = bound(first["receipt_id"])
        self.assertEqual((rc, refused["http_status"]), (1, 409))
        self.assertNotIn(second["receipt_id"], json.dumps(refused))
        self.assertNotIn("git_diff", refused)
        rc, diff = bound(second["receipt_id"])
        self.assertEqual((rc, diff["receipt_id"]), (0, second["receipt_id"]))
        self.assertIn("b/allowed.txt", diff["git_diff"])
        self.assertNotIn("b/result.txt", diff["git_diff"])

    def test_receipt_bound_diff_reads_all_three_artifacts_inside_publication_lock(self):
        task = "bound-diff-publication"
        control = sys.modules["cc_runner.control"]

        def publish(marker):
            receipt = {"receipt_id": marker * 32, "status": "done", "exit_code": 0,
                       "session_id": "mock-session", "started_at": 100 + ord(marker)}
            folder = self.write_run(task, **receipt, diff_recorded=True, git_diff_stat=f"stat {marker}")
            (folder / "receipt.json").write_text(json.dumps({"task": task, **receipt}))
            (folder / "diff.patch").write_text(f"+patch {marker}\n")

        @contextmanager
        def publish_around_read(run_dir):
            # Model a publisher finishing while the reader acquires the lock, then a
            # different publisher winning immediately after release. No timing sleeps.
            with runner.run_lock(run_dir):
                publish("b")
                yield
            with runner.run_lock(run_dir):
                publish("c")

        for requested in ("a", "b"):
            with self.subTest(requested=requested):
                publish("a")
                args = runner.build_parser().parse_args(["task-diff", "--runs-root", str(self.runs),
                                                        "--receipt-id", requested * 32, "--", task])
                out = io.StringIO()
                with patch.object(control, "run_lock", publish_around_read), redirect_stdout(out):
                    rc = args.func(args)
                diff = json.loads(out.getvalue())
                if requested == "a":
                    self.assertEqual((rc, diff["http_status"]), (1, 409))
                    self.assertNotIn("git_diff", diff)
                else:
                    self.assertEqual((rc, diff["receipt_id"], diff["git_diff_stat"], diff["git_diff"]),
                                     (0, "b" * 32, "stat b", "+patch b\n"))

    def test_receipt_bound_diff_never_falls_back_to_live_or_legacy_evidence(self):
        self.git("init", "-q")
        artifact = self.cwd / "result.txt"
        artifact.write_text("original\n")
        self.git("add", "result.txt")
        self.git("commit", "-qm", "baseline")
        task = "bound-diff-evidence"
        receipt = self.run_task(task, "CREATE", "--verify", "true")
        folder = self.runs / task
        state = self.read(task, "state.json")
        patch_file = folder / "diff.patch"
        self.assertIn("+ready", self.git("diff"))  # A live fallback would not be empty.

        def bound(receipt_id=receipt["receipt_id"]):
            reply = self.cli("task-diff", "--runs-root", str(self.runs), "--receipt-id", receipt_id, "--", task)
            self.assertTrue(reply.stdout, reply.stderr)
            return reply.returncode, json.loads(reply.stdout)

        patch_file.write_text("")
        rc, result = bound()
        self.assertEqual((rc, result["receipt_id"], result["git_diff"]), (0, receipt["receipt_id"], ""))
        patch_file.unlink()
        self.assertEqual(bound()[1]["http_status"], 500)
        patch_file.symlink_to(artifact)
        self.assertEqual(bound()[1]["http_status"], 500)
        patch_file.unlink()
        patch_file.write_text("+unrecorded cache\n")
        for fields in ({"diff_recorded": False}, {"status": "running"}, {"status": ["done"]}):
            (folder / "state.json").write_text(json.dumps({**state, **fields}))
            rc, refused = bound()
            self.assertEqual((rc, refused["http_status"]), (1, 409))
            self.assertNotIn("git_diff", refused)
        (folder / "state.json").write_text(json.dumps(state))
        (folder / "receipt.json").unlink()
        self.assertEqual(bound()[1]["http_status"], 409)
        self.assertEqual(bound("")[1]["http_status"], 400)

    def test_task_diff_cli_contract_and_fail_closed(self):
        self.git("init", "-q")
        (self.cwd / "file.txt").write_text("one\n")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        (self.cwd / "file.txt").write_text("one\ntwo\n")
        self.write_run("cli-diff", status="done", cwd=str(self.cwd))
        result = self.cli("task-diff", "--runs-root", str(self.runs), "--", "cli-diff")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIn("file.txt", data["git_status"])
        self.assertIn("+two", data["git_diff"])
        self.assertNotIn("ok", data)
        for task, expected in (("missing", 404), ("..", 400)):
            with self.subTest(task=task):
                out = self.cli("task-diff", "--runs-root", str(self.runs), "--", task)
                self.assertEqual(out.returncode, 1)
                self.assertEqual(json.loads(out.stdout)["http_status"], expected)
        corrupt = self.write_run("corrupt", status="done")
        (corrupt / "state.json").write_text("{corrupt")
        out = self.cli("task-diff", "--runs-root", str(self.runs), "--", "corrupt")
        self.assertEqual(json.loads(out.stdout)["http_status"], 404)
        linked = self.runs / "linked"
        linked.symlink_to(self.runs / "cli-diff", target_is_directory=True)
        self.assertEqual(json.loads(self.cli("task-diff", "--runs-root", str(self.runs), "--", "linked").stdout)["http_status"], 404)
        linked.unlink()
        guard = self.write_run("guard", status="done")
        (guard / "diff.patch").write_text("+cached\n")
        (guard / "diff.patch").chmod(0o000)
        try:
            out = self.cli("task-diff", "--runs-root", str(self.runs), "--", "guard")
            self.assertEqual(json.loads(out.stdout)["http_status"], 500)
        finally:
            (guard / "diff.patch").chmod(0o600)
        with patch.object(runner.os, "stat", side_effect=PermissionError("denied")):
            direct = runner.task_diff(str(guard), {"status": "done", "cwd": str(self.cwd)})
        self.assertEqual(direct["http_status"], 500)

    def rpc(self, *messages):
        # Use the production server unchanged, with an allowlisted runner at
        # its normal relative path and an isolated HOME for all stdio calls.
        tree = self.tmp / "mcp-fixture"
        server = tree / MCP.relative_to(ROOT)
        bridge = tree / RUNNER.relative_to(ROOT)
        if not server.exists():
            server.parent.mkdir(parents=True)
            bridge.parent.mkdir(parents=True)
            server.write_bytes(MCP.read_bytes())
            bridge.write_text(f"#!{sys.executable}\n{MCP_TEST_BRIDGE}", encoding="utf-8")
            bridge.chmod(0o700)
        requests = [{"jsonrpc": "2.0", **msg} for msg in messages]
        env = dict(self.env, MOCK_REAL_RUNNER=str(RUNNER), MOCK_WORKSPACE=str(self.cwd))
        res = subprocess.run(["node", server], input="".join(json.dumps(req) + "\n" for req in requests),
                             env=env, cwd=self.cwd, capture_output=True, text=True, timeout=20, check=True)
        return {reply["id"]: reply["result"] for reply in map(json.loads, res.stdout.splitlines())}

    def call(self, tool, **args):
        return self.rpc({"method": "tools/call", "id": 1, "params": {"name": tool, "arguments": args}})[1]

    def test_mcp_surfaces_interventions_in_pending_status_receipts_and_runs(self):
        expected = {"ts": 123, "mode": "followup", "prompt": "Check the scope"}
        folder = self.write_run("mcp-human", status="running", mode="review", session_id="mock-session",
                                last_action="🌍" * 3000)
        (folder / "interventions.json").write_text(json.dumps([
            {**expected, "id": "i1", "session_id": "mock-session"},
        ]))

        def body(tool, **args):
            result = self.call(tool, task="mcp-human", **args)
            self.assertFalse(result.get("isError"), result)
            return json.loads(result["content"][0]["text"])

        pending = body("cc_receipt")
        self.assertEqual((pending["ready"], pending["humanIntervened"], pending["interventionsCount"]), (False, True, 1))
        status = body("cc_status")["runs"][0]
        self.assertEqual((status["humanIntervened"], status["interventionsCount"]), (True, 1))
        run = body("cc_run", cwd=str(self.cwd), prompt="Review", resume=True, mode="review")
        self.assertEqual((run["humanIntervened"], run["humanInterventions"]), (True, [expected]))
        receipt = body("cc_receipt")
        self.assertEqual((receipt["humanIntervened"], receipt["interventionsCount"], receipt["human_interventions"]),
                         (True, 1, [expected]))
        self.assertEqual(body("cc_status")["runs"][0]["interventionsCount"], 1)

    def test_mcp_six_tools_and_result_contracts(self):
        info = self.rpc({"method": "initialize", "id": 1, "params": {"protocolVersion": "2024-11-05"}},
                        {"method": "notifications/initialized"}, {"method": "tools/list", "id": 2})
        self.assertEqual(info[1]["serverInfo"]["version"], "3.1.0")
        names = {tool["name"]: tool["inputSchema"] for tool in info[2]["tools"]}
        self.assertEqual(set(names), {"cc_start", "cc_receipt", "cc_run", "cc_status", "cc_stop", "cc_diff", "cc_rework"})
        self.assertEqual(names["cc_diff"]["required"], ["task"])
        self.assertEqual(names["cc_diff"]["properties"]["receipt_id"]["type"], "string")
        self.assertEqual(names["cc_rework"]["required"], ["task", "receipt_id", "prompt"])
        max_rounds = names["cc_rework"]["properties"]["maxRounds"]
        self.assertEqual((max_rounds["type"], max_rounds["minimum"]), ("integer", 1))
        for schema in names.values():
            self.assertFalse({"model", "effort"} & schema.get("properties", {}).keys())
        self.assertTrue(names["cc_start"]["properties"]["autoReview"]["default"])
        # Both start tools take skills as an array of strings, like the other contract fields.
        for tool in ("cc_start", "cc_run"):
            self.assertEqual(names[tool]["properties"].get("skills"), {
                "type": "array", "items": {"type": "string"}, "description": "Skills to load with the Skill tool"})
        self.assertTrue(self.call("cc_start", prompt="CREATE")["isError"])
        # A skills value that is not an array of strings is refused before any executor starts.
        for bad in ("tdd", ["tdd", 42], [None]):
            with self.subTest(skills=bad):
                self.assertTrue(self.call("cc_run", cwd=str(self.cwd), prompt="CREATE", skills=bad)["isError"])
        self.assertFalse(self.calls.exists())
        pending_dir = self.runs / "long-action"
        pending_dir.mkdir(parents=True)
        (pending_dir / "state.json").write_text(json.dumps({"status": "running", "last_action": "\\\"" * 4000}))
        pending_text = self.call("cc_receipt", task="long-action")["content"][0]["text"]
        self.assertFalse(json.loads(pending_text)["ready"])
        self.assertLessEqual(len(pending_text), 3072)
        self.git("init", "-q")
        start = time.monotonic()
        ack = self.call("cc_start", cwd=str(self.cwd), prompt="TOOL RIG CREATE BIG SLOW", task="mcp-async", criteria=["deliver"],
                        verify=["test -f result.txt"], scope=["result.txt"], reviewThreshold=2, model="ignored", effort="ignored",
                        skills=["superpowers:test-driven-development", "simplify"])
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(json.loads(ack["content"][0]["text"])["status"], "running")
        pending = json.loads(self.call("cc_receipt", task="mcp-async")["content"][0]["text"])
        self.assertEqual((pending["ready"], pending["task"]), (False, "mcp-async"))
        self.wait_receipt("mcp-async")
        receipt_text = self.call("cc_receipt", task="mcp-async")["content"][0]["text"]
        self.assertLessEqual(len(receipt_text), 3072)
        receipt_body = json.loads(receipt_text)
        self.assertTrue(receipt_body["review_summary"].startswith("CONCERNS:"))
        self.assertEqual(receipt_body["tool_usage"]["skills"],
                         [{"name": "superpowers:test-driven-development", "calls": 1, "errors": 0}])
        # The field survives the detached handoff and names what the receipt reports as prescribed.
        self.assertEqual(receipt_body["tool_usage"]["prescribed"], [
            {"name": "superpowers:test-driven-development", "status": "loaded"}, {"name": "simplify", "status": "not_loaded"}])
        status = json.loads(self.call("cc_status", task="mcp-async")["content"][0]["text"])["runs"][0]
        self.assertEqual((status["gateVerdict"], status["flagsCount"], status["autoFixUsed"], status["verifyPassed"]), ("warn", 0, 0, True))
        self.assertEqual(status["diffLines"]["total"], 3)
        self.assertEqual(status["toolUsage"], receipt_body["tool_usage"])
        diff = json.loads(self.call("cc_diff", task="mcp-async")["content"][0]["text"])
        self.assertIn("+ready", diff["gitDiff"])
        (self.cwd / "result.txt").unlink()
        result = self.call("cc_run", cwd=str(self.cwd), task="mcp-sync", prompt="CREATE", verify=["true"] * 35,
                           criteria=["criterion"], scope=["result.txt"], skills=["tdd"], autoReview=False)
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), 4096)
        body = json.loads(text)
        self.assertEqual((body["status"], body["gateVerdict"], body["diffLines"]["total"]), ("done", "pass", 1))
        self.assertEqual(body["toolUsage"]["prescribed"], [{"name": "tdd", "status": "not_loaded"}])
        self.assertTrue(body["verifyResults"][0]["passed"])
        for seen in self.seen():
            self.assertNotIn("--model", seen["argv"])
            self.assertNotIn("--effort", seen["argv"])
        # cc_rework hands the Brain's feedback to the same session and reports the round.
        self.call("cc_run", cwd=str(self.cwd), task="mcp-rework", prompt="CREATE", verify=["true"], autoReview=False)
        self.wait_receipt("mcp-rework")
        reviewed = json.loads(self.call("cc_receipt", task="mcp-rework")["content"][0]["text"])
        result = self.call("cc_rework", task="mcp-rework", receipt_id=reviewed["receipt_id"], prompt="Add the missing eviction test.")
        self.assertFalse(result["isError"], result)
        self.assertEqual(json.loads(result["content"][0]["text"])["round"], 1)
        self.wait_receipt("mcp-rework")
        receipt = json.loads(self.call("cc_receipt", task="mcp-rework")["content"][0]["text"])
        self.assertIs(receipt["brainReworked"], True)
        self.assertNotEqual(receipt["receipt_id"], reviewed["receipt_id"])
        self.assertEqual(receipt["session_id"], reviewed["session_id"])
        self.assertEqual(receipt["brain_reworks"][0]["prompt"], "Add the missing eviction test.")
        status = json.loads(self.call("cc_status", task="mcp-rework")["content"][0]["text"])["runs"][0]
        self.assertEqual((status["brainReworked"], status["reworkCount"]), (True, 1))
        calls = len(self.seen())
        stale = self.call("cc_rework", task="mcp-rework", receipt_id=reviewed["receipt_id"], prompt="Old feedback")
        self.assertTrue(stale["isError"])
        self.assertEqual(json.loads(stale["content"][0]["text"])["http_status"], 409)
        valid = {"task": "mcp-rework", "prompt": "x", "receipt_id": receipt["receipt_id"]}
        for bad in ({"task": "mcp-rework", "prompt": "x"}, {**valid, "prompt": ""}, {**valid, "task": "mcp rework"},
                    {**valid, "receipt_id": None}, {**valid, "receipt_id": "a" * 32 + "\n"},
                    {**valid, "maxRounds": 0}, {**valid, "maxRounds": "3"}):
            with self.subTest(args=bad):
                self.assertTrue(self.call("cc_rework", **bad)["isError"])
        self.assertEqual(len(self.seen()), calls)
        self.call("cc_start", cwd=str(self.cwd), prompt="WAIT", task="mcp-stop")
        try:
            stop = json.loads(self.call("cc_stop", task="mcp-stop")["content"][0]["text"])
            self.assertTrue(stop["ok"])
            self.assertEqual(self.wait_receipt("mcp-stop")["status"], "stopped")
        finally:
            self.cli("stop", "mcp-stop")


if __name__ == "__main__":
    unittest.main(verbosity=2)
