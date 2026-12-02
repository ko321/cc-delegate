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
- [names passed through the `skills` field, e.g. "tdd", "karpathy-guidelines"; tools are named in the prompt]
Verification:
- [exact local commands; also passed via --verify]
```

### Naming skills so the receipt can report them

The receipt's `tool_usage.prescribed` lists the skills you named and whether the executor loaded each one. It is computed from the `skills` field, never from the prompt text:

```json
"skills": ["tdd", "karpathy-guidelines"]
```

The field does three things. It becomes one instruction at the top of the executor's prompt (`Load these skills with the Skill tool before you start, and follow them: /tdd, /karpathy-guidelines`), it is written into the task contract, and it is what `prescribed` reports back. A skill written only in the prompt text is not reported, because prose cannot be told apart from an ordinary sentence (`Use tdd + karpathy-guidelines` and `Use git + github here` have the same shape).

A steering continuation (`steer`) inherits the field. A plain resume (`resume: true`, `run --resume`) does not: like `criteria`, `scope` and `verify`, it starts from an empty contract and uses only what you pass again. Pass `skills` again on every resume, or the executor runs without the instruction and the receipt reports an empty `prescribed`.

A name is a bare skill name or a namespaced one (`superpowers:systematic-debugging`); a leading slash is accepted and dropped. Names are matched by their last segment, so `tdd` and `oh-my-claudecode:tdd` are the same skill. At most 8 are kept. A malformed name (a space, more than 64 characters, or text that redaction would rewrite) is rejected with an error before any executor starts, so a typo fails where it was written.

`omc` and `omc_loaded` come from the `--omc` flag alone and need no entry in `skills`.

### Reading `tool_usage`

| Field | Meaning |
| :--- | :--- |
| `coverage` | `native_events` when the native event stream was observed; `unknown` for receipts written before this field existed |
| `tools` | Calls and errors per tool, most-used first, at most 12 kinds |
| `skills` | Skills the `Skill` tool loaded, with call and error counts |
| `subagents` | Subagent types started through `Agent` or `Task` |
| `prescribed` | Each skill named in the `skills` field, `loaded` or `not_loaded` |
| `omc`, `omc_loaded` | The `--omc` directive and whether it loaded |
| `omitted` | Entries left out: tool kinds beyond the limit, and any tool, skill or subagent name that is malformed or would be redacted. Such a name is dropped, never shown redacted. |

A skill matches by its last name segment, so `tdd` and `oh-my-claudecode:tdd` are the same skill. Counts follow the native stream as written. The field holds names and counts only, never tool inputs or outputs.

`loaded` means the `Skill` tool ran. It does not mean the executor followed the skill, that the skill helped, or that the result is better. A `not_loaded` is a reason to look at the prescription, not a failed gate: the gate verdict does not change.

## 2. Full Claude Code Ecosystem Routing (Open-Ended)

Claude Code inherits **all** enabled plugins (`oh-my-claudecode`, `superpowers`, `andrej-karpathy-skills`, `mattpocock-skills`, `ralph-skills`, etc.), all `~/.claude/skills/*`, subagents, and LSP/MCP tools. Never treat this table as closed — pick whatever raises quality most for the slice:

| Task Need | High-Leverage Skills / Workflows |
| :--- | :--- |
| Architecture & deep modules | `code-design-guide`, `code-structure`, `domain-modeling`, `mattpocock-skills`, `karpathy-guidelines` |
| Feature + test-first rigor | `omc: "tdd"`, `superpowers:test-driven-development`, `omc: "verify"`, `superpowers:verification-before-completion` |
| Multi-file / parallel slice | `omc: "execute"`, `superpowers:dispatching-parallel-agents`. `omc: "team"` only for ordinary tasks; collaborative tasks reject Team before dispatch |
| Root-cause bug / CI fix | `superpowers:systematic-debugging`, `debugger`, `omc: "fix-ci"`, `omc: "blast-radius"` |
| Structural cleanup / elegance | `simplify`, `code-simplifier`, `omc: "ai-slop-cleaner"` |
| Codebase intel & deep review | `code-review-graph`, `graphify`, `code-reviewer`, `code-review-skill`, `security-reviewer` |
| Frontend & visual craft | `web-design-engineer`, `cc-design` (forbid headless Chrome in automated tests) |

**Model inheritance note:** Prefer the `skills` field or using `--omc` rather than passing `--agent` definitions whose frontmatter hardcodes a model (such as `model: opus`), so `~/.claude/settings.json` is always respected.

## 3. 4-Tier Quality Acceptance Checklist

Passing tests are only the 60/100 floor. For a completed ordinary task, read `cc:cc_receipt`, then call `cc:cc_diff` with `{task, receipt_id}` using that receipt's ID. A stale-ID conflict means the task moved on: read the current receipt and review its own diff. A task-only diff is for progress or legacy inspection, not proof that the patch matches a receipt. For collaborative tasks, follow `references/collaboration-guide.md`.

Apply all four tiers before accepting:

1. **Correctness & Robustness:** All `criteria` met; `human_interventions` respected over earlier conflicting criteria; edge cases (nulls, concurrency, timeouts, permissions) handled; independent `verify` green; zero `TEST_TAMPERING`.
2. **Architecture & Cohesion:** Deep modules (narrow interfaces hiding internal complexity), single responsibility, acyclic dependencies, extensible without scatter-shot patching.
3. **Readability & Elegance:** Intent-revealing names, shallow nesting and early returns (no god functions), zero copy-paste bloat, comments explain invariants/"why" (not what), matches repo conventions.
4. **Evolution Safety:** Tests assert behavioral contracts (not brittle internals), backwards compatibility preserved, no silent technical debt introduced.

**When a tier fails:** for a completed, non-collaborative task, send `{task, receipt_id, prompt}` to `cc:cc_rework`. Copy `receipt_id` from the exact `cc:cc_receipt` you reviewed. In CLI use `claude-agent rework TASK --receipt-id ID PROMPT`. Name the file, line and expected behavior; for a Tier 2–4 issue ask for a focused `simplify` / `ai-slop-cleaner` pass. The executor resumes its **same session** and produces a new receipt with a new ID.

- **A stale ID returns 409 without sending feedback.** Read and review the current receipt before deciding whether to send new feedback. Older receipts without an ID remain readable but cannot be reworked; start a new task if changes are still needed.
- **Read the evidence before accepting.** `UNVERIFIED_STAGED_CONTENT` means the runner could not verify that newly staged content matches the worktree. `DELIVERY_EVIDENCE_STALE` means the runner discarded checks and review from a changed or unreadable delivery. Inspect the diff as diagnostic evidence, not as verified delivery.

- **The contract does not change.** A rework reuses the current task's `criteria`, `scope`, `verify` and `skills`. An explanatory receipt from `steer --read-only` is not a coding receipt: do not rework it. Start a new task to revise code or change the standard.
- **Review cumulative changes when available.** Rework uses the task's original clean Git baseline if it can still be identified. `REWORK_BASELINE_UNAVAILABLE` means only the new round's diff was checked; inspect the earlier evidence too. Earlier structural findings are not cleared without a cumulative comparison.
- **The executor sees `[Brain Review]` followed by your feedback**, not `[Human Intervention]`. The two histories are stored and reported apart: `brain_reworks` is yours, `human_interventions` is a person's, and a human's note still outranks yours.
- **`steer` is the human channel.** Do not use it to deliver review feedback; it would be recorded as something a person said.
- **Default limit is 3 rounds.** At `rework limit reached`, read `rework_count`, then accept the result or start a new task. Raising `maxRounds` is possible but rarely better than a fresh, better-specified slice.

## 4. `CLAUDE.md` Feedback Compounding Loop

Whenever an execution model hits a repo-specific gotcha during a slice (test env vars, lint command quirks, naming/layering rule, forbidden pattern), distill 1-2 crisp lines into that repository's `CLAUDE.md` after acceptance so every future delegated agent avoids the trap automatically.
