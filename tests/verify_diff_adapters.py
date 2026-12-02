#!/usr/bin/env python3
"""M0 diff-adapter convergence contract: mcp/server.mjs cc_diff and the sidecar
getDiff export must forward the runner core's `task-diff --runs-root ROOT -- TASK`
JSON instead of reading diff.patch or running git themselves. Uses real Node stdio,
a real copied runner, temp HOME/Git fixtures, and synthetic canary secrets only.
Red until the Python core ships the task-diff subcommand; never leaks either way."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "skills/cc-delegate/scripts/claude-agent"
MCP = ROOT / "mcp/server.mjs"
SIDECAR = ROOT / "sidecars/monitor/main.mjs"

# Synthetic canaries: uppercase letters mark them as fixtures while both still
# match the core redaction patterns (sk- tokens and key=value secrets).
CANARY_TOKEN = "sk-SYNTHETICCANARY99"
CANARY_VALUE = "syntheticcanaryvalue99"
PATCH = f"""diff --git a/app.py b/app.py
index 1111111..2222222 100644
--- a/app.py
+++ b/app.py
@@ -1,2 +1,3 @@
 line one
+token = "{CANARY_VALUE}"
+auth = "{CANARY_TOKEN}"
 line two
"""
BENIGN = "line one"

SDK_STUB = """
export class Response { constructor(body, options) { Object.assign(this, {body, ...options}); } }
export class SidecarApp {
  page() {}
  api(path, handler, method) { globalThis.routes.set(`${method} ${path}`, handler); }
  run() {}
}
"""

SIDECAR_DRIVER = """
const monitor = await import(process.env.FIXTURE_MAIN);
const result = await monitor.getDiff(process.env.FIXTURE_TASK, process.env.FIXTURE_RUNS);
process.stdout.write(JSON.stringify({ result: result === undefined ? null : result }));
"""


class DiffAdapters(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cc-diff-adapters-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.cwd = self.tmp / "workspace"
        self.home = self.tmp / "home"
        for folder in (self.cwd, self.home):
            folder.mkdir()
        self.runs = self.home / ".gemini/antigravity/sidecar_data/cc-delegate/runs"
        self.env = dict(os.environ, HOME=str(self.home),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
            cwd=self.cwd, env=self.env, text=True).strip()

    def write_run(self, task, **state):
        folder = self.runs / task
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "state.json").write_text(json.dumps({"task": task, "cwd": str(self.cwd), **state}))
        return folder

    def mcp_cc_diff(self, task, **options):
        return self.mcp_call("cc_diff", task=task, **options)

    def mcp_call(self, tool, **arguments):
        # Real production stdio server with the real runner at its normal relative path.
        tree = self.tmp / "mcp-fixture"
        server = tree / MCP.relative_to(ROOT)
        bridge = tree / RUNNER.relative_to(ROOT)
        if not server.exists():
            server.parent.mkdir(parents=True)
            bridge.parent.mkdir(parents=True)
            server.write_bytes(MCP.read_bytes())
            bridge.write_bytes(RUNNER.read_bytes())
            shutil.copytree(RUNNER.parent / 'cc_runner', bridge.parent / 'cc_runner')
            bridge.chmod(0o700)
        requests = [
            {"jsonrpc": "2.0", "method": "initialize", "id": 1, "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "tools/call", "id": 2,
             "params": {"name": tool, "arguments": arguments}},
        ]
        res = subprocess.run(["node", server], input="".join(json.dumps(r) + "\n" for r in requests),
                             env=self.env, cwd=self.cwd, capture_output=True, text=True, timeout=20, check=True)
        replies = {reply["id"]: reply for reply in map(json.loads, res.stdout.splitlines())}
        return replies[2]["result"]

    def sidecar_get_diff(self, task):
        # Shipped module with a minimal SDK boundary double; the copied runner is real.
        tree = self.tmp / "sidecar-fixture"
        main = tree / SIDECAR.relative_to(ROOT)
        bridge = tree / RUNNER.relative_to(ROOT)
        sdk = main.parent / "node_modules/sidecar_sdk"
        driver = self.tmp / "sidecar-driver.mjs"
        if not main.exists():
            sdk.mkdir(parents=True)
            (sdk / "package.json").write_text('{"type":"module","exports":"./index.js"}')
            (sdk / "index.js").write_text(SDK_STUB)
            main.write_bytes(SIDECAR.read_bytes())
            bridge.parent.mkdir(parents=True)
            bridge.write_bytes(RUNNER.read_bytes())
            shutil.copytree(RUNNER.parent / 'cc_runner', bridge.parent / 'cc_runner')
            bridge.chmod(0o700)
            driver.write_text(SIDECAR_DRIVER)
        env = dict(self.env, CC_DELEGATE_SIDECAR_TEST="1", FIXTURE_MAIN=main.as_uri(),
                   FIXTURE_TASK=task, FIXTURE_RUNS=str(self.runs))
        res = subprocess.run(["node", driver], env=env, cwd=self.cwd,
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        return json.loads(res.stdout)["result"]

    def assert_redacted_payload(self, text):
        self.assertIn(BENIGN, text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn(CANARY_TOKEN, text)
        self.assertNotIn(CANARY_VALUE, text)
        self.assertNotIn("usage:", text)  # Raw exec stderr must never be relayed.

    def persisted_fixture(self):
        self.write_run("diff-persisted", status="done",
                       git_status=f" M app.py  # {CANARY_TOKEN}",
                       git_diff_stat="app.py | 2 ++")
        (self.runs / "diff-persisted/diff.patch").write_text(PATCH)

    def test_adapter_sources_do_not_read_raw_patch_or_run_git(self):
        for source in (MCP.read_text(encoding="utf-8"), SIDECAR.read_text(encoding="utf-8")):
            self.assertNotIn("diff.patch", source)
            self.assertNotRegex(source, r"execFileSync\(\s*['\"]git['\"]")

    def test_mcp_persisted_patch_is_core_redacted(self):
        self.persisted_fixture()
        result = self.mcp_cc_diff("diff-persisted")
        self.assertFalse(result.get("isError"), result)
        text = result["content"][0]["text"]
        payload = json.loads(text)
        self.assertEqual(payload["task"], "diff-persisted")
        for key in ("gitStatus", "gitDiffStat", "gitDiff"):
            self.assertIn(key, payload)
        self.assert_redacted_payload(text)
        self.assertLessEqual(len(payload["gitDiff"]), 6000)
        self.assertLessEqual(len(payload["gitStatus"]), 1200)

    def test_sidecar_persisted_patch_is_core_redacted(self):
        self.persisted_fixture()
        result = self.sidecar_get_diff("diff-persisted")
        self.assertIsNotNone(result, "run exists; core must answer through the adapter")
        self.assertNotIn("error", result, result)
        for key in ("git_status", "git_diff_stat", "git_diff"):
            self.assertIn(key, result)
        self.assert_redacted_payload(json.dumps(result))

    def test_live_git_fallback_is_core_redacted(self):
        # No diff.patch and a valid workspace cwd: the live fallback path must be
        # computed and redacted inside the core, never by adapter-side git calls.
        self.git("init", "-q")
        (self.cwd / "app.py").write_text("line one\nline two\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "baseline")
        (self.cwd / "app.py").write_text(f'line one\ntoken = "{CANARY_VALUE}"\nauth = "{CANARY_TOKEN}"\nline two\n')
        self.write_run("diff-live", status="running")

        result = self.mcp_cc_diff("diff-live")
        self.assertFalse(result.get("isError"), result)
        self.assert_redacted_payload(result["content"][0]["text"])

        sidecar = self.sidecar_get_diff("diff-live")
        self.assertIsNotNone(sidecar)
        self.assertNotIn("error", sidecar, sidecar)
        self.assert_redacted_payload(json.dumps(sidecar))

    def test_mcp_diff_cannot_pair_an_old_receipt_with_a_new_round(self):
        task = "diff-reused"

        def publish(ident, content, began):
            receipt = {"task": task, "receipt_id": ident, "status": "done", "exit_code": 0,
                       "session_id": "fixture-session", "started_at": began}
            folder = self.write_run(task, **{k: v for k, v in receipt.items() if k != "task"}, diff_recorded=True)
            (folder / "receipt.json").write_text(json.dumps(receipt))
            (folder / "diff.patch").write_text(content)

        publish("a" * 32, "+from first round\n", 100)
        reviewed = json.loads(self.mcp_call("cc_receipt", task=task)["content"][0]["text"])
        first = self.mcp_cc_diff(task, receipt_id=reviewed["receipt_id"])
        self.assertFalse(first.get("isError"), first)
        data = json.loads(first["content"][0]["text"])
        self.assertEqual((data.get("receipt_id"), data["gitDiff"]), ("a" * 32, "+from first round\n"))

        publish("b" * 32, "+from second round\n", 200)
        stale = self.mcp_cc_diff(task, receipt_id=reviewed["receipt_id"])
        self.assertTrue(stale.get("isError"), stale)
        denied = json.loads(stale["content"][0]["text"])
        self.assertEqual(denied["http_status"], 409)
        self.assertNotIn("gitDiff", denied)
        self.assertNotIn("b" * 32, stale["content"][0]["text"])
        for invalid in (None, "", "a" * 32 + "\n", 7):
            with self.subTest(receipt_id=invalid):
                malformed = self.mcp_cc_diff(task, receipt_id=invalid)
                self.assertTrue(malformed.get("isError"), malformed)
                self.assertEqual(json.loads(malformed["content"][0]["text"])["http_status"], 400)
        second = json.loads(self.mcp_cc_diff(task, receipt_id="b" * 32)["content"][0]["text"])
        self.assertEqual((second["receipt_id"], second["gitDiff"]), ("b" * 32, "+from second round\n"))
        legacy = json.loads(self.mcp_cc_diff(task)["content"][0]["text"])
        self.assertNotIn("receipt_id", legacy)
        self.assertEqual(legacy["gitDiff"], second["gitDiff"])

    def test_recorded_diff_missing_cannot_be_replaced_with_live_diff(self):
        self.git("init", "-q")
        (self.cwd / "app.py").write_text("before\n")
        self.git("add", "app.py")
        self.git("commit", "-qm", "baseline")
        (self.cwd / "app.py").write_text("later workspace change\n")
        folder = self.write_run("diff-recorded", status="done", diff_recorded=True)
        result = self.mcp_cc_diff("diff-recorded")
        self.assertTrue(result.get("isError"), result)
        self.assertIn("Recorded delivery diff is unavailable", result["content"][0]["text"])
        self.assertEqual(self.sidecar_get_diff("diff-recorded"), {"error": "Recorded delivery diff is unavailable"})
        (folder / "diff.patch").write_text("")
        self.assertEqual(json.loads(self.mcp_cc_diff("diff-recorded")["content"][0]["text"])["gitDiff"], "")
        self.assertEqual(self.sidecar_get_diff("diff-recorded")["git_diff"], "")

    def test_missing_invalid_and_missing_cwd_shapes(self):
        self.write_run("diff-no-cwd", status="done", cwd=str(self.tmp / "does-not-exist"),
                       git_status="", git_diff_stat="")

        missing = self.mcp_cc_diff("missing-task")
        self.assertTrue(missing.get("isError"), missing)
        self.assertIn("Run not found: missing-task", missing["content"][0]["text"])

        invalid = self.mcp_cc_diff("..")
        self.assertTrue(invalid.get("isError"), invalid)
        self.assertIn("Missing required parameter: task", invalid["content"][0]["text"])

        no_cwd = self.mcp_cc_diff("diff-no-cwd")
        self.assertFalse(no_cwd.get("isError"), no_cwd)
        payload = json.loads(no_cwd["content"][0]["text"])
        for key in ("gitStatus", "gitDiffStat", "gitDiff"):
            self.assertIn(key, payload)

        self.assertIsNone(self.sidecar_get_diff("missing-task"), "missing run must stay null")
        self.assertEqual(self.sidecar_get_diff(".."), {"error": "Missing task"})
        sidecar_no_cwd = self.sidecar_get_diff("diff-no-cwd")
        self.assertIsNotNone(sidecar_no_cwd)
        for key in ("git_status", "git_diff_stat", "git_diff"):
            self.assertIn(key, sidecar_no_cwd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
