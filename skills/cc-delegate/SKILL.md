---
name: cc-delegate
description: Proactively delegate coding, feature implementation, refactoring, unit test writing/running/fixing, lint/build fixes, and cross-model code review to the local CLI runner (cc_run MCP / claude-agent) while Antigravity leads design, planning, and final diff acceptance. Use proactively whenever user asks to implement features, refactor code, write/run/fix tests, fix build or lint errors, or says "写代码 / 实现功能 / 重构 / 写单测 / 跑测试 / 修单测 / 修报错 / 跑 lint / 交叉 review", or mentions claude-agent / Claude Code. Do NOT use for trivial 1-2 line edits, pure Q&A, Argos/TEA/ERA/RDS/Lark queries, or instead of /swarm, /teamwork, /boost, or /plan.
compatibility: Requires local claude CLI >= 2.1, Node >= 20, Python 3.12+, macOS/Linux
metadata:
  version: "2.0.0"
  category: productivity
---

# Brain-and-Hands Delegation (`cc-delegate`)

Use Antigravity as the **Brain** (design, planning, task splitting, final `git diff` acceptance) and local Claude Code (`cc_run` MCP or `claude-agent` CLI) as the **Hands** (coding, running tests/linters/builds, fixing test failures, cross-model diff review).

This plugin is completely additive and **never replaces or alters** `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`.

---

## Core Rules

1. **NEVER pass `--model` or `--effort` unless the user explicitly asks.**
   Always inherit the user's own model and Magpie proxy from `~/.claude/settings.json`.
2. **Always pass a valid workspace `cwd`.**
   Never run from `/`; OMC hooks require a real project/workspace directory.
3. **Default to `mode: "auto"` for implementation & tests; `mode: "review"` for read-only review.**
   - User explicitly authorized running local workspace test/lint/build commands automatically under `auto`.
   - Still forbid destructive or remote mutations (`git push --force`, `rm -rf`, production DB/service writes).
4. **Open-ended access to ALL local Claude Code capabilities.**
   `claude-agent` inherits the user's full local ecosystem (all plugins, slash commands, `~/.claude/skills/*`, subagents, LSP/MCP tools — including `oh-my-claudecode`, `superpowers`, `mattpocock-skills`, `andrej-karpathy-skills`, etc.). Never treat examples as a closed list. Decide per task whether to:
   - Pass `omc: "<any-workflow>"`, `agent: "<any-agent>"`, or invoke any Claude Code skill/slash command in the prompt *(non-exhaustive examples only: `tdd`, `execute`, `fix-ci`, `debug`, `blast-radius`, `verify`, `karpathy-guidelines`, `oh-my-claudecode:test-engineer`, `oh-my-claudecode:verifier`)*;
   - Let Claude Code's own harness dynamically pick the best matching skill/plugin/tool; or
   - Omit heavy orchestration on small single-file tasks to minimize proxy latency.
5. **Resumable milestones + live native monitoring.**
   - Default watchdog: `idleTimeout=600s` (10 min with active child-process & session `.jsonl` liveness check), `toolTimeout=600s`, `maxTime=0` (unlimited total time), `retries=0` (never silently respawn behind the user's back).
   - Reuse the same `task` slug with `resume: true` so Claude preserves context across steps.
   - Update Antigravity's `update_steps` and `update_focus`. Live progress, colored inline Git Diff, and one-click Stop are always available in Antigravity's right-sidebar **「Claude 监控」** panel (or via `claude-agent tail <task> -f` / `claude-agent ui`).
6. **Stop-iterating rule (Quality Gate).**
   Allow at most **2** `--resume` fix rounds per milestone if tests or diff checks keep failing. After 2 failed rounds, stop delegating and either finish directly in Antigravity or escalate to the user with exact failure evidence.

---

## Standard Workflow

1. **Plan First (Antigravity)**: Align design/constraints (`/grill-me`, `codebase-design`, `/plan`), check `git status`, and set `worktree: true` if running concurrent tasks on the same repo.
2. **Delegate via MCP (Primary) or `claude-agent` CLI (Fallback)**:
   - **MCP (`cc_run`)**: zero shell-escaping, returns a `<= 4KB` structured summary directly:
     ```json
     {
       "task": "feature-step-1",
       "cwd": "/path/to/repo",
       "mode": "auto",
       "prompt": "Implement Step 1 per PLAN.md: scope, allowed files, and test command to run"
     }
     ```
     Other MCP tools: `cc_status`, `cc_diff`, `cc_stop`.
   - **CLI Fallback**:
     ```bash
     claude-agent run --task "feature-step-1" --cwd "/path/to/repo" --mode auto \
       "Implement Step 1 per PLAN.md: scope, allowed files, and test command to run"
     ```
3. **Final Acceptance (Antigravity)**: Inspect `cc_diff` (or `git diff`) and reported test results; do not redundantly re-run heavy tests that already passed unless the diff looks suspicious.

---

## Examples

### Example 1: Implement Feature & Run Unit Tests
User says: *"实现一个缓存淘汰模块并跑通单测"*
Actions:
1. Antigravity confirms design, module boundaries, and target test command.
2. Call `cc_run` with `{ task: "cache-eviction", cwd: REPO, mode: "auto", omc: "tdd", prompt: "Implement LRU eviction in src/cache.py and verify with pytest tests/test_cache.py" }`.
3. Call `cc_diff` / inspect `git diff` + test summary, report acceptance to user.
Result: Feature implemented and unit-tested with live visibility in 「Claude 监控」.

### Example 2: Fix Failing Tests / Lint
User says: *"帮我修一下这几个挂掉的单测和 lint"*
Actions:
1. Call `cc_run` with `{ task: "fix-tests", cwd: REPO, mode: "auto", omc: "fix-ci", prompt: "Fix failing tests in tests/test_api.py and lint issues; run pytest and ruff check" }`.
2. Review diff (at most 2 `resume: true` correction rounds if needed).
Result: Tests and linter green; diff verified.

### Example 3: Read-Only Cross-Model Diff Review
User says: *"让 Claude 交叉 review 一下我当前的改动"*
Actions:
1. Call `cc_run` with `{ task: "diff-review", cwd: REPO, mode: "review", prompt: "Review current git diff for bugs, edge cases, and regressions with file paths and line numbers" }`.
Result: Findings summarized cleanly without modifying workspace files.

---

## Troubleshooting

- **Error: Exit code `124` (`stalled`)**
  - **Cause**: Both LLM stream output AND liveness checks (no active child processes and no `.jsonl` update) stayed idle past 600s.
  - **Solution**: Inspect `cc_diff` (`git status`/`git diff`). Offer to resume (`resume: true`) or advise the user to switch models in `~/.claude/settings.json` if the upstream proxy repeatedly hangs.

- **Error: Command rejected under `mode: "auto"`**
  - **Cause**: Attempted command fell outside workspace safety bounds or hit a local deny rule.
  - **Solution**: Inspect error details in `claude-agent tail <task>`, narrow the command to local workspace checks, or run the safe check from Antigravity.

- **Error: Concurrent session file conflicts in same repository**
  - **Cause**: Two Antigravity sessions editing the same working tree simultaneously.
  - **Solution**: Pass `worktree: true` to `cc_run` / `--worktree` to `claude-agent run`.

- **Error: CLI auth or proxy unreachable**
  - **Cause**: Local Claude CLI auth expired or Magpie endpoint down.
  - **Solution**: Run `claude doctor` to verify CLI and proxy health.
