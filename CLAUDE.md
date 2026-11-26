# CLAUDE.md — `cc-delegate` Engineering Constitution

## Architecture & Module Boundaries
- `skills/cc-delegate/scripts/claude-agent`: Thin executable CLI entrypoint + public facade (`<= 250` lines). Re-exports public symbols from `cc_runner/` so symlink invocations, CLI runs, and `tests/verify_v3.py` dynamic loader stay 100% compatible.
- `skills/cc-delegate/scripts/cc_runner/`: Cohesive Python 3.12 stdlib-only modules (`<= 500` lines each):
  - `common.py`: constants, redaction, validation, atomic I/O, locking, state/event/intervention persistence.
  - `git_ops.py`: git/non-git baseline snapshots, diffs, worktree detection, change accounting.
  - `gate.py`: anti-gaming diff scanner, independent verification runner, verdict calculation, repair prompt, adversarial review, receipt byte compaction.
  - `monitor.py`: `StreamMonitor`, thrash detector, process-group termination, liveness probe, `build_prompt`, `run_once`.
  - `transcript.py`: single-session native `~/.claude/projects/*/<sid>.jsonl` + `subagents/agent-*.jsonl` parser & fallback.
  - `lifecycle.py`: run orchestration (`cmd_run`, detach/reserve), status/tail/stop/diff/receipt, context-synced `steer_task`.
  - `server.py`: loopback HTTP handler, standalone UI lifecycle, legacy `view-*` cleanup helpers.
- `mcp/server.mjs`: Zero-dep Node ESM stdio MCP server (`<= 450` lines).
- `sidecars/monitor/main.mjs`: Antigravity Sidecar server using `sidecar_sdk` + Node built-ins (`<= 300` lines).
- `hooks/session-start.mjs`: Fast `<50ms` SessionStart hook injecting counts only, zero secrets.
- `skills/cc-delegate/assets/dashboard.html`: Self-contained Onyx dark UI (responsive narrow sidebar + desktop).

## Hard Invariants
1. **Zero external dependencies**: Python 3.12 stdlib only; Node built-ins only (plus `sidecar_sdk` in `sidecars/`).
2. **Never override `--model` or `--effort`** unless explicitly supplied by CLI caller; never expose `model`/`effort` in MCP schemas.
3. **Never launch Chrome, Playwright, or headless browsers** in code or tests.
4. **Security & hygiene**: redact secrets (`redact_secrets` / `redact_data`) on every persisted/returned surface; validate task/session/agent IDs strictly against traversal; loopback HTTP checks must bypass env proxy (`ProxyHandler({})`); keep Host/Origin CSRF checks intact.
5. **Preserve public API compatibility**: keep all CLI subcommands, defaults (`600/600/0/0/30`), and symbols imported/monkeypatched by `tests/verify_v3.py` (including `runner.subprocess` and `patch.object(runner, "run_once", ...)`).

## Verification
```bash
python3 tests/verify_v3.py
node --check sidecars/monitor/main.mjs mcp/server.mjs hooks/session-start.mjs
```
