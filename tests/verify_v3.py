#!/usr/bin/env python3
"""v3 verification: local Git, mock executables, loopback HTTP, and stdio only."""

import http.client
import importlib.machinery
import importlib.util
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

    def cli(self, *args):
        return subprocess.run([sys.executable, str(RUNNER), *args], env=self.env, cwd=self.cwd,
                              capture_output=True, text=True, timeout=15)

    def run_task(self, task, prompt, *args, rc=0):
        p = self.cli("run", "--task", task, "--no-ui", "--quiet-stream", *args, prompt)
        self.assertEqual(p.returncode, rc, p.stderr or p.stdout)
        return json.loads(p.stdout)

    def read(self, task, name):
        return json.loads((self.runs / task / name).read_text(encoding="utf-8"))

    def seen(self):
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines()]

    def wait_receipt(self, task):
        for _ in range(150):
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
        self.assertEqual((args.mode, args.model, args.effort), ("code", None, None))
        self.assertEqual((getattr(args, "verify", False), getattr(args, "scope", False), getattr(args, "criteria", False)), (None, None, None))
        self.assertEqual((args.auto_fix_max, args.review_threshold), (1, 200))
        self.assertFalse(args.detach or args.quiet_stream or args.auto_review)
        self.assertIn("stubs", runner.build_prompt("hi", "code", None))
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
        data = self.run_task("review", "CREATE BIG", "--auto-review", "--review-threshold", "2", "--criteria", "Deliver result.txt",
                             "--verify", "test -f result.txt", "--model", "explicit-model", "--effort", "low")
        self.assertEqual(data["gate_verdict"], "warn")
        self.assertTrue(data["review_summary"].startswith("CONCERNS:") and len(data["review_summary"]) <= 650)
        self.assertNotIn("mock_secret_123456", data["review_summary"])
        _, main, review = self.seen()
        self.assertIn("--model", main["argv"])
        self.assertIn("--effort", main["argv"])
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
        self.assertEqual(ack["claude_view_url"], "http://127.0.0.1:47892")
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
        command = "touch verify-started; sleep 3; touch verify-finished"
        self.run_task("stop-verify", "CREATE", "--detach", "--verify", command)
        for _ in range(100):
            if (self.cwd / "verify-started").exists():
                break
            time.sleep(0.03)
        self.assertTrue((self.cwd / "verify-started").exists())
        self.assertEqual(self.cli("stop", "stop-verify").returncode, 0)
        self.assertEqual(self.wait_receipt("stop-verify")["status"], "stopped")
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

    def test_standalone_view_endpoints_and_cli(self):
        self.run_task("api", "CREATE")
        self.reject_credentials_in_mock_view()
        self.assertEqual(self.cli("receipt", "missing").returncode, 1)
        ui_port, view_port = free_port(), free_port()
        while view_port == ui_port:
            view_port = free_port()
        with subprocess.Popen([sys.executable, RUNNER, "ui", "--port", str(ui_port), "--no-open"],
                              env=self.env, stdout=subprocess.PIPE, text=True) as proc:
            def request(method, path, data=None, **headers):
                with_conn = http.client.HTTPConnection("127.0.0.1", ui_port, timeout=12)
                try:
                    if data is not None:
                        headers["Content-Type"] = "application/json"
                    with_conn.request(method, path, None if data is None else json.dumps(data), headers)
                    with with_conn.getresponse() as resp:
                        return resp.status, resp.read()
                finally:
                    with_conn.close()
            try:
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
                for marker in ("/preload.js", "claude-view", "claude --resume", "验收门禁与当前状态", "精简事件流"):
                    with self.subTest(marker=marker):
                        self.assertIn(marker, html)
                self.assertEqual(request("GET", "/api/receipt?task=missing")[0], 404)
                self.assertEqual(request("GET", "/api/receipt?task=..")[0], 400)
                self.assertEqual(request("GET", "/api/receipt?task=api", Host="invalid.example")[0], 403)
                self.assertEqual(request("POST", "/api/view/start", {"port": view_port}, Host="invalid.example")[0], 403)
                self.assertEqual(request("POST", "/api/view/start", Origin="https://invalid.example")[0], 403)
                rc, body = request("GET", "/api/receipt?task=api")
                self.assertEqual((rc, json.loads(body)["task"]), (200, "api"))
                started = self.read("api", "state.json")["started_at"]
                for path in ("/api/receipt", "/api/diff", "/api/events"):
                    self.assertEqual(request("GET", f"{path}?task=api&started_at=1")[0], 409)
                    self.assertEqual(request("GET", f"{path}?task=api&started_at={started}")[0], 200)
                path = f"/api/view/status?port={view_port}"
                rc, body = request("GET", path)
                self.assertEqual((rc, json.loads(body)["running"]), (200, False))
                self.assertEqual(request("GET", "/api/view/status?port=70000")[0], 400)
                rc, body = request("POST", "/api/view/start", {"port": view_port})
                self.assertEqual((rc, json.loads(body)["running"]), (200, True))
                self.assertTrue((self.base / f"claude_view_{view_port}.pid").exists())
                self.assertTrue((self.base / "claude_view.log").exists())
                status = json.loads(self.cli("view-status", "--port", str(view_port)).stdout)
                self.assertTrue(status["running"] and status["managed"] and status["pid"] > 0)
                again = json.loads(self.cli("view-start", "--port", str(view_port)).stdout)
                self.assertTrue(again["already_running"])
                rc, body = request("POST", "/api/view/stop", {"port": view_port})
                self.assertEqual((rc, json.loads(body)["running"]), (200, False))
                self.assertFalse(json.loads(request("GET", path)[1])["running"])
                self.assertFalse((self.base / f"claude_view_{view_port}.pid").exists())
            finally:
                self.cli("view-stop", "--port", str(view_port))
                proc.send_signal(2)  # SIGINT lets the legacy UI remove its PID file.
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
  diff_lines:expected.diff_lines, review_summary:expected.review_summary, review_recommended:false}});
assert.deepEqual(legacy, {{task:'legacy', status:'done', updated_at:1}});
assert.equal(routes.size, 0);
""")

    def reject_credentials_in_mock_view(self):
        secret_vars = ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_SIDECAR_UI_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")
        self.env.update(dict.fromkeys(secret_vars, SECRET))
        mock = self.tmp / "bin/npx"
        mock.write_text(f"#!{sys.executable}\nimport os\nassert not any(key in os.environ for key in {secret_vars!r})\n{MOCK_NPX}")

    def test_sidecar_view_checks_loopback_and_routes_delegate_lifecycle(self):
        port = free_port()
        self.run_task("sidecar", "CREATE")
        self.reject_credentials_in_mock_view()
        try:
            self.sidecar(f"""
const port = {port};
const url = `http://127.0.0.1:${{port}}`;
assert.equal(typeof monitor.getViewStatus, 'function', 'getViewStatus export');
const status = routes.get('GET /api/view/status');
const start = routes.get('POST /api/view/start');
const stop = routes.get('POST /api/view/stop');
const receipt = routes.get('GET /api/receipt');
for (const handler of [status, start, stop, receipt]) assert.equal(typeof handler, 'function');
assert.deepEqual(await monitor.getViewStatus(port), {{port, url, running:false, managed:false, pid:null}});
assert.equal((await status({{port: '70000'}})).status, 400);
assert.equal((await start({{port: null}})).status, 400);
assert.equal((await stop({{port: true}})).status, 400);
assert.equal((await receipt({{task: 'sidecar'}})).gate_verdict, 'pass');
const generation = String(monitor.listRuns()[0].started_at);
for (const route of ['receipt', 'diff', 'events']) {{
  const read = routes.get(`GET /api/${{route}}`);
  assert.equal((await read({{task:'sidecar', started_at:'1'}})).status, 409);
  assert.notEqual((await read({{task:'sidecar', started_at:generation}})).status, 409);
}}
assert.equal((await receipt({{task: 'missing'}})).status, 404);
assert.equal((await receipt({{task: '..'}})).status, 400);
assert.equal((await start({{port}})).running, true);
const running = await status({{port: String(port)}});
assert.equal(running.url, url);
assert.ok(running.running && running.managed && running.pid > 0);
assert.equal((await monitor.startView(port)).already_running, true);
assert.equal((await stop({{port}})).running, false);
assert.equal((await monitor.getViewStatus(port)).running, false);
assert.equal((await monitor.stopView(port)).ok, true);
""", register_routes=True)
        finally:
            self.cli("view-stop", "--port", str(port))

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
        self.assertTrue(message.startswith("[cc-delegate v3.0.0] ready | "), message)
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
        self.assertEqual(plugin["version"], "3.0.0")
        _, frontmatter, body = (ROOT / "skills/cc-delegate/SKILL.md").read_text(encoding="utf-8").split("---\n", 2)
        self.assertIn('  version: "3.0.0"', frontmatter)
        self.assertIn("compatibility:", frontmatter)
        for required in ("cc_start", "cc_receipt", "cc_diff", "--model", "--effort", "## Examples", "## Troubleshooting"):
            self.assertIn(required, body)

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

    def test_mcp_six_tools_and_result_contracts(self):
        info = self.rpc({"method": "initialize", "id": 1, "params": {"protocolVersion": "2024-11-05"}},
                        {"method": "notifications/initialized"}, {"method": "tools/list", "id": 2})
        self.assertEqual(info[1]["serverInfo"]["version"], "3.0.0")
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
