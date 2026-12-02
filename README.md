# CC Delegate (`cc-delegate`)

Brain-and-Hands delegation plugin for Antigravity + local Claude Code (`v3.1.0`): Antigravity owns requirements, architecture contracts, micro-slicing, and 4-tier quality acceptance; local Claude Code executes using its full local ecosystem of plugins, skills, subagents, and tools.

## Key Capabilities

- **Async MCP + Compact Receipts (`mcp/server.mjs`)**: 7 eager tools (`cc_start`, `cc_receipt`, `cc_run`, `cc_status`, `cc_stop`, `cc_diff`, `cc_rework`) avoid 180s MCP timeouts and keep parent-agent token usage bounded (`receipt.json <= 2800B`). Each receipt's `tool_usage` reports which tools and skills the executor actually called and whether the skills named in the `skills` field were loaded.
- **Receipt-bound Feedback**: `cc_rework` requires the `receipt_id` from the reviewed `cc_receipt` result and resumes the same session under the existing contract. Each execution produces a new ID; stale feedback is rejected, and older receipts without an ID remain readable.
- **4-Layer Anti-Gaming Harness (`skills/cc-delegate/scripts/claude-agent`)**:
  1. Task contracts (`--criteria`, `--scope`, `--verify`, `--skills`).
  2. Zero-token watchdog (`idle=600s`, `tool=600s`, unlimited wall-clock, `.jsonl` liveness check, 5-repeat error thrash + 3-strike permission denial fast-fail).
  3. Deterministic post-run gate (`EMPTY_DIFF`, `OUT_OF_SCOPE`, `STRAY_FILES`, `TEST_TAMPERING`, `STUB_OR_TODO`, independent `--verify` execution, 1-round auto-repair on non-tampering failures, fresh-context read-only review above 200 diff lines).
  4. Dual-threshold Brain acceptance (correctness, architecture/cohesion, readability/elegance, evolution safety).
- **Native Transcript Dashboard & Context-Synced Intervention (`sidecars/monitor/main.mjs`, `skills/cc-delegate/assets/dashboard.html`)**:
  - Parses single-session `~/.claude/projects/*/<session_id>.jsonl` + lazy `subagents/agent-*.jsonl` directly (thinking blocks, inline `Edit` red/green diffs, `Bash` output, nested subagent trees, Markdown replies).
  - Fixed-viewport split panes, narrow-sidebar `#task-switcher`, smart stick-to-bottom auto-follow with floating jump button.
  - Bottom intervention bar (`POST /api/intervene` / `claude-agent steer`) syncs `human_interventions` back into `receipt.json` so Antigravity acceptance never loses context.

## Resumable Collaboration (Technical Preview)

Opt in to turn-boundary design questions and same-session Brain answers. The final diff and independent checks cover all rounds; waiting is not failure or acceptance. Fresh views add bounded local delivery observations, recovery reasons and answer eligibility; none is a Brain acknowledgement. Team intent and native observations are separate: collaborative Team dispatch is unsupported until a reliable writer-lifecycle adapter exists. MCP keeps seven tools by default; an explicitly enabled preview adds `cc_answer`. See [setup, usage, states and limitations](docs/collaboration-preview.md).

This path has local fixture coverage plus one real CC→CC smoke on 2026-11-27. That smoke exercised a real question, answer and same-session continuation, then failed on a completion-parser defect that is now fixed and covered by a regression test; the live path has not been re-run since. Real Antigravity wire behavior, automatic wake-up and cost savings are not verified. No host configuration is changed automatically.

## Installation

```bash
git clone https://github.com/ko321/cc-delegate.git ~/.gemini/config/plugins/cc-delegate
ln -sf ~/.gemini/config/plugins/cc-delegate/skills/cc-delegate/scripts/claude-agent ~/.local/bin/claude-agent
agy plugin enable cc-delegate
```

## Verification

```bash
python3 tests/verify_v3.py
python3 tests/verify_collaboration.py
python3 tests/verify_diff_adapters.py
node tests/verify_dashboard.mjs
node --check sidecars/monitor/main.mjs
node --check mcp/server.mjs
node --check hooks/session-start.mjs
```
