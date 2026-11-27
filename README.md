# CC Delegate (`cc-delegate`)

Brain-and-Hands delegation plugin for Antigravity + local Claude Code (`v3.1.0`): Antigravity owns requirements, architecture contracts, micro-slicing, and 4-tier quality acceptance; local Claude Code executes using its full local ecosystem of plugins, skills, subagents, and tools.

## Key Capabilities

- **Async MCP + Compact Receipts (`mcp/server.mjs`)**: 6 eager tools (`cc_start`, `cc_receipt`, `cc_run`, `cc_status`, `cc_stop`, `cc_diff`) avoid 180s MCP timeouts and keep parent-agent token usage bounded (`receipt.json <= 2800B`).
- **4-Layer Anti-Gaming Harness (`skills/cc-delegate/scripts/claude-agent`)**:
  1. Task contracts (`--criteria`, `--scope`, `--verify`).
  2. Zero-token watchdog (`idle=600s`, `tool=600s`, unlimited wall-clock, `.jsonl` liveness check, 5-repeat error thrash + 3-strike permission denial fast-fail).
  3. Deterministic post-run gate (`EMPTY_DIFF`, `OUT_OF_SCOPE`, `STRAY_FILES`, `TEST_TAMPERING`, `STUB_OR_TODO`, independent `--verify` execution, 1-round auto-repair on non-tampering failures, fresh-context read-only review above 200 diff lines).
  4. Dual-threshold Brain acceptance (correctness, architecture/cohesion, readability/elegance, evolution safety).
- **Native Transcript Dashboard & Context-Synced Intervention (`sidecars/monitor/main.mjs`, `skills/cc-delegate/assets/dashboard.html`)**:
  - Parses single-session `~/.claude/projects/*/<session_id>.jsonl` + lazy `subagents/agent-*.jsonl` directly (thinking blocks, inline `Edit` red/green diffs, `Bash` output, nested subagent trees, Markdown replies).
  - Fixed-viewport split panes, narrow-sidebar `#task-switcher`, smart stick-to-bottom auto-follow with floating jump button.
  - Bottom intervention bar (`POST /api/intervene` / `claude-agent steer`) syncs `human_interventions` back into `receipt.json` so Antigravity acceptance never loses context.

## Installation

```bash
git clone https://github.com/ko321/cc-delegate.git ~/.gemini/config/plugins/cc-delegate
ln -sf ~/.gemini/config/plugins/cc-delegate/skills/cc-delegate/scripts/claude-agent ~/.local/bin/claude-agent
agy plugin enable cc-delegate
```

## Verification

```bash
python3 tests/verify_v3.py
node --check sidecars/monitor/main.mjs mcp/server.mjs hooks/session-start.mjs
```
