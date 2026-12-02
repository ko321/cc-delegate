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

For the **Context Packet template**, **full local skill/plugin routing guide**, **4-tier quality checklist**, and **`CLAUDE.md` compounding rule**, read `references/orchestration-guide.md`. For **collaborative design questions**, read `references/collaboration-guide.md`.

## Workflow

1. **Scout and slice (Brain).** Inspect target files and repo `CLAUDE.md` first. Split large work into independently verifiable **1-3 file micro-slices** and confirm direction after each slice. Build a compact Context Packet (exact file anchors, target interface/invariants, prescribed local skills, `criteria`, `scope`, and independent `verify`).
2. **Start.** Call `cc:cc_start` for work over two minutes (acknowledgement is not completion) or `cc:cc_run` for quick tasks and read-only reviews. Use `mode: "auto"` for implementation and `mode: "review"` for read-only review. Actively prescribe relevant local plugins and `~/.claude/skills/*` per `references/orchestration-guide.md` rather than bare prompting. Name skills through the `skills` field, never only in the prompt: the field becomes the executor's load instruction and is what the receipt reports back.
3. **Monitor and steer.** Track progress via `cc:cc_status` or 「Claude 监控」 (`对话流` tab). Users can send follow-ups or interrupt-and-correct from the bottom bar (CLI: `claude-agent steer TASK [--interrupt] PROMPT`); every intervention syncs into `receipt.json` under `human_interventions`.
4. **Deterministic gate.** The runner independently runs `verify`, scans for `TEST_TAMPERING`, `EMPTY_DIFF`, `OUT_OF_SCOPE`, `STRAY_FILES`, and `STUB_OR_TODO`, auto-repairs repairable failures once (`autoFixMax: 1`), and runs a fresh-context read-only review above 200 diff lines (`autoReview: true`). Collaborative tasks never auto-repair or retry: a failed round needs inspection.
5. **4-tier accept and compound.** Read `cc:cc_receipt`, then pass its `receipt_id` to `cc:cc_diff` for ordinary tasks. On a stale ID, read and review the new receipt before judging. Honor `human_interventions` over earlier conflicting criteria. In `tool_usage.prescribed`, `not_loaded` means the executor did not load a skill you named: strengthen the prescription or Context Packet before the next slice. Verify all four tiers per `references/orchestration-guide.md`.
   - **If a tier fails on a completed non-collaborative task:** call `cc:cc_rework` with the `receipt_id` from the receipt you just reviewed and concrete feedback (file, line, expected behavior). It resumes the same session under the same contract. For stale receipts or the 3-round default limit, follow `references/orchestration-guide.md`. `steer` is reserved for humans.
   - **On acceptance:** distill recurring repo gotchas into repo `CLAUDE.md`.

## Collaborative tasks (preview)

Use `collaborative: true` on `cc:cc_start` only when one unresolved design fact would otherwise force a guess, and only in a clean committed Git checkout root. It needs the preview enabled in the host MCP configuration; without it the request is rejected.

- `waiting_input` is a normal handoff, not failure or delivery. Read the question and evidence in `cc:cc_receipt`, then answer with `cc:cc_answer` using the `task_id`, `run_id`, `question_id` and `contract_revision` from that receipt. The answer itself resumes the same worker session; never send a second start or resume.
- Answers carry design information only. They cannot change cwd, scope, verification, permissions, tools, model or effort, and are capped at 4000 characters.
- Check `answer_allowed` and `recovery.reason` before acting. `false` means the question is stale, stopped or conflicted: inspect, do not resend. `ready_for_review` means the gate passed, not that you accepted; apply the 4-tier bar to `cc:cc_diff`.
- Team execution (`omc: "team"`, `/oh-my-claudecode:team`, Ralph) is unsupported for collaborative tasks and is rejected before dispatch. Use inherited execution or ordinary subagents.
- `steer` and `run --resume` cannot replace a pending question. Full states, limits and recovery reasons: `references/collaboration-guide.md`.

## Boundaries

- Inherit model and effort from `~/.claude/settings.json`. Never add `model` or `effort` to MCP calls or schemas; forward CLI `--model` or `--effort` only when explicitly supplied by caller.
- Local workspace checks only. No destructive commands, force-pushes, production writes, or headless Chrome launches during automated tests. Never replace `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`.
- A receipt is evidence for your acceptance, never acceptance itself. `cost_usd` is a CLI estimate that excludes Brain and review cost.
- `tool_usage` proves only that a skill was loaded, never that it was used well or raised quality. It holds names and counts, not tool inputs or outputs.

## Examples

**Micro-slice feature with contract (`cc:cc_start`):**

```json
{
  "task": "cache-eviction",
  "cwd": "/path/to/repo",
  "mode": "auto",
  "prompt": "Anchors: src/cache/store.py:12-60. Add LRU eviction keeping O(1) get/set without changing CacheStore.__init__ signature.",
  "skills": ["tdd", "karpathy-guidelines"],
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
  --skills tdd --skills karpathy-guidelines \
  --verify "python -m pytest tests/test_cache.py" \
  "Implement LRU eviction in src/cache/store.py."
claude-agent receipt cache-eviction
claude-agent diff cache-eviction
```

**Quick read-only review:** Call `cc:cc_run` with `mode: "review"` and actual `cwd`; ask for regression and architecture findings with file paths and line numbers.

**Answer a design question (`cc:cc_answer`):** copy the IDs from the `waiting_input` receipt; never retype or guess them.

```json
{
  "task": "cache-eviction",
  "task_id": "from receipt collaboration.task_id",
  "run_id": "from receipt collaboration.run_id",
  "question_id": "from receipt collaboration.question.id",
  "contract_revision": 1,
  "answer": "Keep the documented old default when the field is omitted; the cited callers depend on it."
}
```

## Troubleshooting

- **Receipt not ready:** Check `cc:cc_status` or `claude-agent tail TASK -f`; receipts are written after verification finishes.
- **Stalled (exit 124) or thrashing (exit 126):** Inspect `cc:cc_receipt` and `cc:cc_diff` before resuming; 3 consecutive permission denials or 5 identical errors trigger fast-fail.
- **Verification failed:** Inspect failing command, exit code, and output tail in receipt. Never weaken tests to turn CI green.
- **`cc:cc_rework` returns `rework limit reached`:** Read `rework_count` in the error; accept the current result or start a new task instead of raising the limit.
- **`answer_allowed` is false or `cc:cc_answer` is rejected:** Read `recovery.reason`. `artifact_drift` means the checkout changed outside the checkpoint; `stopped` closed the question; a stale `run_id` means the round already moved on. Inspect `claude-agent collaboration-status --with-receipt -- TASK`; do not resend or start a replacement task on your own.
- **`writers_unverified`:** The worker started background or Team writers whose quiescence cannot be confirmed. The gate was skipped and only a partial diff exists; inspect it before any new task.
- **No native sidebar:** Run `claude-agent ui --no-open` and open `http://127.0.0.1:8765/`. After upgrades, restart with `claude-agent ui-stop` then `claude-agent ui --no-open`.
