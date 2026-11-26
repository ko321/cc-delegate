---
name: cc-delegate
description: Use when Antigravity needs to delegate substantial local coding, refactoring, test or build fixes, or cross-model code review to Claude Code, or when the user mentions claude-agent. Triggers include 写代码, 实现功能, 重构, 写单测, 跑测试, 修报错, and 交叉 review.
compatibility: Requires local Claude Code CLI 2.1+, Node.js 20+, Python 3.12+, and macOS or Linux. Git is recommended for diff acceptance.
metadata:
  version: "3.1.0"
  category: productivity
---

# Brain-and-Hands Delegation (`cc-delegate`)

Antigravity owns design, task breakdown, and final acceptance. Local Claude Code implements or reviews within the agreed workspace. Keep trivial edits, Q&A, design, and service queries in Antigravity. Do not replace `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`.

## Route C workflow

1. **Contract.** Check `git status`, choose a task slug and a real workspace `cwd` (never `/`), and specify `criteria` (observable acceptance checks), `scope` (allowed relative paths), and `verify` (local shell commands the harness runs independently after Claude). Use `worktree: true` for concurrent edits to the same repo.
2. **Start.** Use `cc:cc_start` for work expected to exceed two minutes. Its acknowledgement is not a completion signal. Use `cc:cc_run` for quick work or read-only reviews; choose `mode: "auto"` for implementation and `mode: "review"` for read-only review. Actively route to installed `oh-my-claudecode` capabilities when they add leverage instead of bare single-thread prompts:
   - Multi-file independent edits: `omc: "ultrawork"`
   - Feature + unit tests: `omc: "tdd"` or `agent: "oh-my-claudecode:test-engineer"`
   - Bug diagnosis / CI fix: `agent: "oh-my-claudecode:debugger"` or `omc: "fix-ci"`
   - Structural cleanup / readability / modularization: `agent: "oh-my-claudecode:code-simplifier"`
   - Deep read-only review (`mode: "review"`): `agent: "oh-my-claudecode:code-reviewer"` or `agent: "oh-my-claudecode:security-reviewer"`
   - Frontend / visual craft: `agent: "oh-my-claudecode:designer"`
   - Omit `omc`/`agent` for tiny single-file fixes. The runner automatically instructs Claude to skip redundant brainstorming/planning/nested-review rituals handled by Antigravity.
3. **Monitor.** Use `cc:cc_status` or 「Claude 监控」 for the current action and watchdog state. The zero-token watchdog detects stalls and repeated tool failures without another model call. Use `cc:cc_stop` to interrupt a run.
4. **Apply the gate.** The deterministic anti-gaming gate checks the diff and runs each `verify` command independently. Never skip, weaken, comment out, or delete existing tests, or leave stubs. Repairable failures can trigger one automatic `--resume` repair by default (`autoFixMax: 1`); tampering and thrashing escalate without repair. With `autoReview` enabled (the `cc_start` default), a passing or warning implementation diff over 200 changed lines gets a fresh-context, read-only adversarial review.
5. **Accept.** Collect `cc:cc_receipt` and inspect `cc:cc_diff` against the contract. Check command exit codes and anti-gaming flags; resolve `WARN` findings and escalate `FAIL` or `ESCALATE` with evidence. Neither a green test nor a `PASS` receipt replaces diff review. When `human_intervened` is `true`, the `human_interventions` entries are the user's latest direct adjustments and take precedence over any conflicting earlier acceptance criteria.
6. **Inspect and steer.** The 「Claude 监控」 dashboard's default `对话流` tab renders the session transcript natively (user prompts, thinking, tool calls, diffs, nested subagents). Its bottom intervention bar posts a follow-up question when idle (`claude --resume` equivalent) or interrupts and corrects a running task; each intervention is persisted in `receipt.json` under `human_interventions`, so acceptance never loses the context. CLI fallback: `claude-agent transcript <task>` and `claude-agent steer <task> [--interrupt] <prompt>`.

## Boundaries

- Inherit the model and effort configured in `~/.claude/settings.json`. Never add `model` or `effort` to MCP calls or schemas. Only forward `--model` or `--effort` when the CLI caller explicitly supplied that flag; never add either to the fresh review call.
- Run authorized local workspace checks only. No destructive commands, force-pushes, or production writes. Keep watchdog retry settings distinct from the one-round auto-fix budget; do not loop on an escalated receipt.

## Examples

**Implement and verify a cache change:** Call `cc:cc_start` with the actual repository path for `cwd`:

```json
{
  "task": "cache-eviction",
  "cwd": "/path/to/repo",
  "mode": "auto",
  "prompt": "Implement LRU eviction and cover eviction order with a unit test.",
  "criteria": ["Reading a key makes it the most recently used entry"],
  "scope": ["src/cache/", "tests/test_cache.py"],
  "verify": ["python -m pytest tests/test_cache.py"]
}
```

Follow with `cc:cc_receipt` and `cc:cc_diff` for `cache-eviction`. If MCP is unavailable, use the CLI from the repository:

```bash
claude-agent run --task cache-eviction --cwd "$PWD" --mode auto --detach --quiet-stream --no-ui \
  --scope src/cache/ --scope tests/test_cache.py \
  --criteria 'Reading a key makes it the most recently used entry' \
  --verify 'python -m pytest tests/test_cache.py' \
  'Implement LRU eviction and cover eviction order with a unit test.'
claude-agent receipt cache-eviction
claude-agent diff cache-eviction
```

**Quick read-only review:** Call `cc:cc_run` with `mode: "review"` and the actual `cwd`; ask for regression findings with file paths and line numbers, without changing files.

## Troubleshooting

- **Receipt not ready:** Check `cc:cc_status` or `claude-agent tail <task> -f`; the receipt is written after verification and any review finish.
- **Stalled (exit 124):** Inspect the last substantive action and diff before resuming. Idle and tool watchdogs default to 600 seconds; watchdog retries default to zero.
- **Verification failed:** Read the failing command, exit code, and output tail in the receipt. Do not rerun with a weaker command or accept a changed test solely because it passes.
- **No native sidebar:** Use `claude-agent ui --no-open` and open its loopback URL manually. If the receipt or transcript endpoints return 404 after an upgrade, restart the standalone server with `claude-agent ui-stop` followed by `claude-agent ui --no-open` (use the same `--port` if customized).
