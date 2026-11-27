#!/usr/bin/env python3
"""v3 verification: local Git, mock executables, loopback HTTP, and stdio only."""

from contextlib import redirect_stdout
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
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
    print('mock review diagnostic', file=sys.stderr)
    send("assistant", message={"content": [{"type": "text", "text": "CONCERNS: edge case secret=mock_secret_123456 " + "w" * 700}]})
    sys.exit(0)

sid = {} if "NO_SESSION" in prompt else {"session_id": "mock-session"}
if "FIXTURE_WORKTREE" in prompt:
    cwd = Path(os.environ["MOCK_WORKTREE"])
send("system", subtype="init", model="mock-model", cwd=str(cwd), **sid)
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
  human_intervened:true, human_interventions:expected.human_interventions}});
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
        for required in ("cc_start", "cc_receipt", "cc_diff", "--model", "--effort", "## Examples", "## Troubleshooting",
                         "claude-agent steer", "human_interventions", "references/orchestration-guide.md"):
            self.assertIn(required, body)
        self.assertNotIn("claude-view", body)
        ref_doc = (ROOT / "skills/cc-delegate/references/orchestration-guide.md").read_text(encoding="utf-8")
        self.assertIn("Context Packet", ref_doc)
        self.assertIn("CLAUDE.md", ref_doc)
        hook_source = HOOK.read_text(encoding="utf-8")
        self.assertIn("v3.1.0", hook_source)
        rules = (ROOT / "rules/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("human_interventions", rules)
        self.assertLessEqual(len(rules.splitlines()), 12)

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
        self.assertEqual(set(names), {"cc_start", "cc_receipt", "cc_run", "cc_status", "cc_stop", "cc_diff"})
        for schema in names.values():
            self.assertFalse({"model", "effort"} & schema.get("properties", {}).keys())
        self.assertTrue(names["cc_start"]["properties"]["autoReview"]["default"])
        self.assertTrue(self.call("cc_start", prompt="CREATE")["isError"])
        pending_dir = self.runs / "long-action"
        pending_dir.mkdir(parents=True)
        (pending_dir / "state.json").write_text(json.dumps({"status": "running", "last_action": "\\\"" * 4000}))
        pending_text = self.call("cc_receipt", task="long-action")["content"][0]["text"]
        self.assertFalse(json.loads(pending_text)["ready"])
        self.assertLessEqual(len(pending_text), 3072)
        self.git("init", "-q")
        start = time.monotonic()
        ack = self.call("cc_start", cwd=str(self.cwd), prompt="CREATE BIG SLOW", task="mcp-async", criteria=["deliver"],
                        verify=["test -f result.txt"], scope=["result.txt"], reviewThreshold=2, model="ignored", effort="ignored")
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(json.loads(ack["content"][0]["text"])["status"], "running")
        pending = json.loads(self.call("cc_receipt", task="mcp-async")["content"][0]["text"])
        self.assertEqual((pending["ready"], pending["task"]), (False, "mcp-async"))
        self.wait_receipt("mcp-async")
        receipt_text = self.call("cc_receipt", task="mcp-async")["content"][0]["text"]
        self.assertLessEqual(len(receipt_text), 3072)
        self.assertTrue(json.loads(receipt_text)["review_summary"].startswith("CONCERNS:"))
        status = json.loads(self.call("cc_status", task="mcp-async")["content"][0]["text"])["runs"][0]
        self.assertEqual((status["gateVerdict"], status["flagsCount"], status["autoFixUsed"], status["verifyPassed"]), ("warn", 0, 0, True))
        self.assertEqual(status["diffLines"]["total"], 3)
        diff = json.loads(self.call("cc_diff", task="mcp-async")["content"][0]["text"])
        self.assertIn("+ready", diff["gitDiff"])
        (self.cwd / "result.txt").unlink()
        result = self.call("cc_run", cwd=str(self.cwd), task="mcp-sync", prompt="CREATE", verify=["true"] * 35,
                           criteria=["criterion"], scope=["result.txt"], autoReview=False)
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertLessEqual(len(text.encode()), 4096)
        body = json.loads(text)
        self.assertEqual((body["status"], body["gateVerdict"], body["diffLines"]["total"]), ("done", "pass", 1))
        self.assertTrue(body["verifyResults"][0]["passed"])
        for seen in self.seen():
            self.assertNotIn("--model", seen["argv"])
            self.assertNotIn("--effort", seen["argv"])
        self.call("cc_start", cwd=str(self.cwd), prompt="WAIT", task="mcp-stop")
        try:
            stop = json.loads(self.call("cc_stop", task="mcp-stop")["content"][0]["text"])
            self.assertTrue(stop["ok"])
            self.assertEqual(self.wait_receipt("mcp-stop")["status"], "stopped")
        finally:
            self.cli("stop", "mcp-stop")


if __name__ == "__main__":
    unittest.main(verbosity=2)
