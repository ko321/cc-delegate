---
name: cc-delegate
description: Delegate non-trivial local coding, refactoring, unit test writing or fixing, lint/build fixes, and cross-model code review to local Claude Code via cc MCP or claude-agent while Antigravity leads architecture, context engineering, and 4-tier quality acceptance. Use when user asks to implement features, refactor, fix tests or CI, or says 写代码, 实现功能, 重构, 写单测, 跑测试, 修报错, or 交叉 review. Do not use for trivial 1-2 line edits, pure Q&A, service queries, or instead of /swarm, /teamwork, /boost, or /plan.
compatibility: Requires local Claude Code CLI 2.1+, Node.js 20+, Python 3.12+, and macOS or Linux. Git is recommended for diff acceptance.
metadata:
  version: "3.1.0"
  category: productivity
  mcp-server: cc
---

# Brain-and-Hands Delegation (`cc-delegate`)

Antigravity (strong Brain) amplifies local Claude Code (cost-effective Hands + full local ecosystem) through **context engineering, skill orchestration, and deterministic verification**, aiming for higher quality than either agent alone.

For the **Context Packet template**, **full local skill/plugin routing guide**, **4-tier quality checklist**, and **`CLAUDE.md` compounding rule**, read `references/orchestration-guide.md`.

## Workflow

1. **Scout and slice (Brain).** Inspect target files and repo `CLAUDE.md` first. Split large work into independently verifiable **1-3 file micro-slices** and confirm direction after each slice. Build a compact Context Packet (exact file anchors, target interface/invariants, prescribed local skills, `criteria`, `scope`, and independent `verify`).
2. **Start.** Call `cc:cc_start` for work over two minutes (acknowledgement is not completion) or `cc:cc_run` for quick tasks and read-only reviews. Use `mode: "auto"` for implementation and `mode: "review"` for read-only review. Actively prescribe relevant local plugins and `~/.claude/skills/*` per `references/orchestration-guide.md` rather than bare prompting.
3. **Monitor and steer.** Track progress via `cc:cc_status` or 「Claude 监控」 (`对话流` tab). Users can send follow-ups or interrupt-and-correct from the bottom bar (CLI: `claude-agent steer TASK [--interrupt] PROMPT`); every intervention syncs into `receipt.json` under `human_interventions`.
4. **Deterministic gate.** The runner independently runs `verify`, scans for `TEST_TAMPERING`, `EMPTY_DIFF`, `OUT_OF_SCOPE`, `STRAY_FILES`, and `STUB_OR_TODO`, auto-repairs repairable failures once (`autoFixMax: 1`), and runs a fresh-context read-only review above 200 diff lines (`autoReview: true`).
5. **4-tier accept and compound.** Read `cc:cc_receipt` and `cc:cc_diff`. Honor `human_interventions` over earlier conflicting criteria. Verify all 4 tiers in `references/orchestration-guide.md` (correctness, architecture/cohesion, readability, evolution safety); if passing code is messy, run a targeted `simplify` / `ai-slop-cleaner` pass under the same `verify` checks. Distill recurring repo gotchas into repo `CLAUDE.md`.

## Boundaries

- Inherit model and effort from `~/.claude/settings.json`. Never add `model` or `effort` to MCP calls or schemas; forward CLI `--model` or `--effort` only when explicitly supplied by caller.
- Local workspace checks only. No destructive commands, force-pushes, production writes, or headless Chrome launches during automated tests. Never replace `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`.

## Examples

**Micro-slice feature with contract (`cc:cc_start`):**

```json
{
  "task": "cache-eviction",
  "cwd": "/path/to/repo",
  "mode": "auto",
  "prompt": "Use tdd + karpathy-guidelines. Anchors: src/cache/store.py:12-60. Add LRU eviction keeping O(1) get/set without changing CacheStore.__init__ signature.",
  "criteria": ["Reading a key refreshes recency", "Eviction removes least-recently-used key when capacity exceeded"],
  "scope": ["src/cache/", "tests/test_cache.py"],
  "verify": ["python -m pytest tests/test_cache.py"]
}
```

CLI fallback:

```bash
claude-agent run --task cache-eviction --cwd "$PWD" --mode auto --detach --quiet-stream --no-ui \
  --scope src/cache/ --scope tests/test_cache.py \
  --criteria "Reading a key refreshes recency" \
  --verify "python -m pytest tests/test_cache.py" \
  "Use tdd + karpathy-guidelines. Implement LRU eviction in src/cache/store.py."
claude-agent receipt cache-eviction
claude-agent diff cache-eviction
```

**Quick read-only review:** Call `cc:cc_run` with `mode: "review"` and actual `cwd`; ask for regression and architecture findings with file paths and line numbers.

## Troubleshooting

- **Receipt not ready:** Check `cc:cc_status` or `claude-agent tail TASK -f`; receipts are written after verification finishes.
- **Stalled (exit 124) or thrashing (exit 126):** Inspect `cc:cc_receipt` and `cc:cc_diff` before resuming; 3 consecutive permission denials or 5 identical errors trigger fast-fail.
- **Verification failed:** Inspect failing command, exit code, and output tail in receipt. Never weaken tests to turn CI green.
- **No native sidebar:** Run `claude-agent ui --no-open` and open `http://127.0.0.1:8765/`. After upgrades, restart with `claude-agent ui-stop` then `claude-agent ui --no-open`.
