#!/usr/bin/env python3
"""Automated verification suite for cc-delegate v2.0.0 (zero browser/Chrome launches)."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER_PATH = os.path.join(PLUGIN_DIR, "skills", "cc-delegate", "scripts", "claude-agent")
DASHBOARD_PATH = os.path.join(PLUGIN_DIR, "skills", "cc-delegate", "assets", "dashboard.html")
SIDECAR_MAIN = os.path.join(PLUGIN_DIR, "sidecars", "monitor", "main.mjs")
MCP_SERVER = os.path.join(PLUGIN_DIR, "mcp", "server.mjs")
HOOK_SCRIPT = os.path.join(PLUGIN_DIR, "hooks", "session-start.mjs")
RUNS_ROOT = os.path.expanduser("~/.gemini/antigravity/sidecar_data/cc-delegate/runs")


def load_runner_module():
    loader = importlib.machinery.SourceFileLoader("claude_agent_v2", RUNNER_PATH)
    spec = importlib.util.spec_from_loader("claude_agent_v2", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_syntax():
    subprocess.run(["python3", "-m", "py_compile", RUNNER_PATH], check=True)
    for js in (SIDECAR_MAIN, MCP_SERVER, HOOK_SCRIPT):
        subprocess.run(["node", "--check", js], check=True)
    print("[PASS] syntax checks (py_compile + node --check)")


def test_defaults_and_redaction(mod):
    args = mod.build_parser().parse_args(["run", "--cwd", PLUGIN_DIR, "hello"])
    assert args.idle_timeout == 600, args.idle_timeout
    assert args.tool_timeout == 600, args.tool_timeout
    assert args.max_time == 0, args.max_time
    assert args.retries == 0, args.retries
    assert args.heartbeat == 30, args.heartbeat

    redacted = mod.redact_secrets("Authorization: Bearer abcdefghijklmnopqrstuv sk-1234567890abcdef token=my_secret_value_1234")
    assert "sk-1234567890abcdef" not in redacted, redacted
    assert "abcdefghijklmnopqrstuv" not in redacted, redacted
    assert "my_secret_value_1234" not in redacted, redacted
    assert "[REDACTED]" in redacted, redacted

    alive, reason = mod.check_claude_liveness(os.getpid(), PLUGIN_DIR, "nonexistent-session", 60)
    assert isinstance(alive, bool) and isinstance(reason, str)
    print("[PASS] defaults (600/600/0/0/30), redact_secrets, check_claude_liveness")


def create_fixture_run(task: str):
    run_dir = os.path.join(RUNS_ROOT, task)
    os.makedirs(run_dir, exist_ok=True)
    now = time.time()
    state = {
        "task": task,
        "status": "running",
        "mode": "auto",
        "permission_mode": "auto",
        "cwd": PLUGIN_DIR,
        "model": "test-model",
        "session_id": "test-sid-1234",
        "started_at": now - 10,
        "updated_at": now,
        "last_substantive_at": now - 2,
        "last_ping_at": None,
        "ping_count": 3,
        "idle_timeout": 600,
        "tool_timeout": 600,
        "max_time": 0,
        "turns": 2,
        "retries_used": 0,
        "in_flight_tools": {},
        "last_action": "✏️ 修改 skills/cc-delegate/scripts/claude-agent",
        "cost_usd": 0.0123,
        "exit_code": None,
        "git_status": " M skills/cc-delegate/scripts/claude-agent",
        "git_diff_stat": " 1 file changed, 5 insertions(+)",
        "final_summary": "",
        "pid": None,
        "runner_pid": os.getpid(),
    }
    with open(os.path.join(run_dir, "state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f)
    events = [
        {"seq": 1, "ts": now - 8, "offset": "+00:02", "turn": 1, "kind": "init", "level": "info", "subagent": False, "summary": "🚀 Session ready", "detail": ""},
        {"seq": 2, "ts": now - 5, "offset": "+00:05", "turn": 1, "kind": "heartbeat", "level": "info", "subagent": False, "summary": "💓 Alive", "detail": ""},
        {"seq": 3, "ts": now - 2, "offset": "+00:08", "turn": 2, "kind": "tool_use", "level": "info", "subagent": False, "summary": "✏️ 修改 skills/cc-delegate/scripts/claude-agent", "detail": "{}"},
    ]
    with open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    with open(os.path.join(run_dir, "diff.patch"), "w", encoding="utf-8") as f:
        f.write("diff --git a/foo.py b/foo.py\n@@ -1 +1 @@\n-old\n+new\n")
    return run_dir


def test_ui_and_cli_endpoints(task: str):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    port = 18997
    proc = subprocess.Popen([RUNNER_PATH, "ui", "--port", str(port), "--no-open"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(25):
            try:
                with opener.open(f"http://127.0.0.1:{port}/", timeout=1) as r:
                    html = r.read().decode("utf-8")
                    assert r.status == 200 and "当前正在做什么" in html and "/preload.js" in html
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("Standalone UI server did not become healthy")

        # Loopback Host header enforcement
        req_bad = urllib.request.Request(f"http://127.0.0.1:{port}/api/runs", headers={"Host": "evil.example.com"})
        try:
            opener.open(req_bad, timeout=2)
            raise AssertionError("Expected 403 for non-loopback Host")
        except urllib.error.HTTPError as err:
            assert err.code == 403, err.code

        with opener.open(f"http://127.0.0.1:{port}/api/events?task={task}&since=1", timeout=2) as r:
            evs = json.loads(r.read().decode("utf-8"))
            assert [e["seq"] for e in evs] == [2, 3], evs

        with opener.open(f"http://127.0.0.1:{port}/api/diff?task={task}", timeout=2) as r:
            diff_data = json.loads(r.read().decode("utf-8"))
            assert "+new" in diff_data["git_diff"], diff_data

        req_stop = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/stop",
            data=json.dumps({"task": task}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req_stop, timeout=5) as r:
            stop_res = json.loads(r.read().decode("utf-8"))
            assert stop_res.get("ok") is True and stop_res.get("status") == "stopped", stop_res
    finally:
        proc.terminate()
        proc.wait(timeout=5)
    print("[PASS] standalone UI, Host 403, cursor /api/events, /api/diff, POST /api/stop")


def test_sidecar_module(task: str):
    env = {**os.environ, "CC_DELEGATE_SIDECAR_TEST": "1"}
    script = f"""
import * as mod from {json.dumps("file://" + SIDECAR_MAIN)};
const runs = mod.listRuns();
if (!runs.some(r => r.task === {json.dumps(task)})) throw new Error('missing fixture in listRuns');
const evs = mod.getEvents({json.dumps(task)}, 2);
if (evs.length < 1) throw new Error('missing events');
const diff = mod.getDiff({json.dumps(task)});
if (!diff || !diff.git_diff.includes('+new')) throw new Error('missing diff');
const stopRes = mod.stopRun({json.dumps(task)});
if (!stopRes || stopRes.status !== 'stopped') throw new Error('stopRun failed');
console.log('SIDECAR_UNIT_OK');
"""
    res = subprocess.run(["node", "--input-type=module", "-e", script], env=env, capture_output=True, text=True, check=True)
    assert "SIDECAR_UNIT_OK" in res.stdout, res.stdout + res.stderr
    print("[PASS] sidecar main.mjs & sidecar_sdk ESM resolution")


def test_mcp_server(task: str):
    proc = subprocess.Popen([ "node", MCP_SERVER ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "cc_status", "arguments": {"task": task}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "cc_diff", "arguments": {"task": task}}},
        ]
        out, err = proc.communicate("".join(json.dumps(m) + "\n" for m in msgs), timeout=10)
        assert proc.returncode == 0, err
        resps = {r["id"]: r for r in (json.loads(line) for line in out.strip().splitlines() if line.strip()) if "id" in r}
        tool_names = [t["name"] for t in resps[2]["result"]["tools"]]
        assert set(tool_names) == {"cc_run", "cc_status", "cc_stop", "cc_diff"}, tool_names
        status_payload = json.loads(resps[3]["result"]["content"][0]["text"])
        assert len(status_payload["runs"]) == 1 and status_payload["runs"][0]["task"] == task
        diff_payload = json.loads(resps[4]["result"]["content"][0]["text"])
        assert "+new" in diff_payload["gitDiff"]
    finally:
        if proc.poll() is None:
            proc.kill()
    print("[PASS] MCP server stdio JSON-RPC (initialize, tools/list, cc_status, cc_diff)")


def test_hook():
    t0 = time.time()
    res = subprocess.run(["node", HOOK_SCRIPT], input="{}", capture_output=True, text=True, check=True, timeout=3)
    dt = time.time() - t0
    assert dt < 1.0, f"Hook too slow: {dt:.3f}s"
    payload = json.loads(res.stdout)
    msg = payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[cc-delegate] ready" in msg and "sk-" not in msg and "ANTHROPIC_AUTH_TOKEN" not in msg, msg
    print(f"[PASS] SessionStart hook ({int(dt * 1000)}ms): {msg}")


def main():
    mod = load_runner_module()
    test_syntax()
    test_defaults_and_redaction(mod)
    task = f"__verify-v2-{int(time.time())}"
    run_dir = create_fixture_run(task)
    try:
        test_ui_and_cli_endpoints(task)
        test_sidecar_module(task)
        test_mcp_server(task)
        test_hook()
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
    print("ALL_V2_CHECKS_PASSED")


if __name__ == "__main__":
    main()
