# Orchestration Reference (`cc-delegate`)

Read this guide when designing a non-trivial delegation slice, selecting Claude Code skills/plugins, or performing 4-tier acceptance.

## 1. Context Packet Template (Amplifying Cost-Effective Models)

Do not forward vague requirements and let the execution model wander the codebase. Scout first in Antigravity, then send a compact, high-signal Context Packet:

```markdown
Goal: [1-2 sentence concrete outcome for this 1-3 file slice]
Non-Goals: [explicitly out-of-scope refactors or features]
File Anchors:
- path/to/file.py (L40-L95): [current behavior / seam to extend]
- path/to/test.py (L10-L50): [existing test style & fixtures]
Architecture & Invariants:
- [deep module boundary, public signature to preserve, error/security invariant]
Prescribed Skills / Tools:
- [e.g. tdd, karpathy-guidelines, code-design-guide, systematic-debugging, simplify]
Verification:
- [exact local commands; also passed via --verify]
```

## 2. Full Claude Code Ecosystem Routing (Open-Ended)

Claude Code inherits **all** enabled plugins (`oh-my-claudecode`, `superpowers`, `andrej-karpathy-skills`, `mattpocock-skills`, `ralph-skills`, etc.), all `~/.claude/skills/*`, subagents, and LSP/MCP tools. Never treat this table as closed — pick whatever raises quality most for the slice:

| Task Need | High-Leverage Skills / Workflows |
| :--- | :--- |
| Architecture & deep modules | `code-design-guide`, `code-structure`, `domain-modeling`, `mattpocock-skills`, `karpathy-guidelines` |
| Feature + test-first rigor | `omc: "tdd"`, `superpowers:test-driven-development`, `omc: "verify"`, `superpowers:verification-before-completion` |
| Multi-file / parallel slice | `omc: "execute"`, `omc: "team"`, `superpowers:dispatching-parallel-agents` |
| Root-cause bug / CI fix | `superpowers:systematic-debugging`, `debugger`, `omc: "fix-ci"`, `omc: "blast-radius"` |
| Structural cleanup / elegance | `simplify`, `code-simplifier`, `omc: "ai-slop-cleaner"` |
| Codebase intel & deep review | `code-review-graph`, `graphify`, `code-reviewer`, `code-review-skill`, `security-reviewer` |
| Frontend & visual craft | `web-design-engineer`, `cc-design` (forbid headless Chrome in automated tests) |

**Model inheritance note:** Prefer naming skills in the prompt or using `--omc` rather than passing `--agent` definitions whose frontmatter hardcodes a model (such as `model: opus`), so `~/.claude/settings.json` is always respected.

## 3. 4-Tier Quality Acceptance Checklist

Passing tests are only the 60/100 floor. Inspect `cc:cc_receipt` and `cc:cc_diff` across all four tiers before accepting:

1. **Correctness & Robustness:** All `criteria` met; `human_interventions` respected over earlier conflicting criteria; edge cases (nulls, concurrency, timeouts, permissions) handled; independent `verify` green; zero `TEST_TAMPERING`.
2. **Architecture & Cohesion:** Deep modules (narrow interfaces hiding internal complexity), single responsibility, acyclic dependencies, extensible without scatter-shot patching.
3. **Readability & Elegance:** Intent-revealing names, shallow nesting and early returns (no god functions), zero copy-paste bloat, comments explain invariants/"why" (not what), matches repo conventions.
4. **Evolution Safety:** Tests assert behavioral contracts (not brittle internals), backwards compatibility preserved, no silent technical debt introduced.

If a slice passes Tier 1 but fails Tiers 2-4, **do not accept as-is** — dispatch one focused `simplify` / `ai-slop-cleaner` refinement pass with the same `verify` commands.

## 4. `CLAUDE.md` Feedback Compounding Loop

Whenever an execution model hits a repo-specific gotcha during a slice (test env vars, lint command quirks, naming/layering rule, forbidden pattern), distill 1-2 crisp lines into that repository's `CLAUDE.md` after acceptance so every future delegated agent avoids the trap automatically.
