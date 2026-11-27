# Brain-and-Hands Delegation (`cc-delegate`)

Antigravity owns requirements, architecture, and acceptance. Use the `cc-delegate` skill to delegate substantial local coding, refactoring, and test/lint fixes to Claude Code, even if the user does not name it.

- **1. Architectural Contract First:** Before delegating non-trivial work, inspect repo conventions (`CLAUDE.md` if present) and specify **module boundaries, target files, size/modularity constraints**, `criteria`, `scope`, and independent `verify` commands — never hand over a vague feature prompt without structural boundaries.
  **Micro-Slice Delegation:** Split non-trivial work into independently verifiable tasks of 1-3 files each. Review the diff and confirm direction before launching the next slice; never delegate a large multi-module rewrite in one call.
- **2. Specialized OMC Routing:** For tasks over two minutes use `cc_start` (CLI: `claude-agent run --detach`); reserve synchronous `cc_run` for quick tasks and read-only reviews. Route to OMC v5.8.7 skills and agents instead of bare single-thread prompts:
  - Multi-file implementation: `omc: "execute"`; independent parallel edits within a slice: `omc: "team"`.
  - Test-first development: `omc: "tdd"`; CI fixes: `omc: "fix-ci"`; acceptance evidence: `omc: "verify"`.
  - Cleanup: `omc: "ai-slop-cleaner"` or `agent: "oh-my-claudecode:code-simplifier"`.
  - Diagnosis, review, and frontend: use the matching `oh-my-claudecode` agent (`debugger`, `security-reviewer` / `code-reviewer`, or `designer`).
- **3. Dual-Threshold Acceptance:** Inspect `cc_receipt` + `cc_diff` for BOTH (a) functional correctness & green gate (`human_interventions` overrides earlier criteria when `human_intervened: true`) AND (b) structural cleanliness/readability — if a passing diff leaves monoliths, duplication, or leaky abstractions, run a targeted `oh-my-claudecode:code-simplifier` pass under test protection. Escalate unresolved failures or tampering; never weaken tests.
- **4. Boundaries & Scope:** Stay in Antigravity for trivial edits, Q&A, design, service queries, or explicit direct execution. Never replace `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`. Local workspace only; no destructive/remote writes. Inherit `~/.claude/settings.json`; never add `model` or `effort` to MCP calls/schemas, and only forward CLI `--model`/`--effort` if explicitly supplied by caller.
