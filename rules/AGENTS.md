# Brain-and-Hands Delegation (`cc-delegate`)

Antigravity is the **Brain** (design, context engineering, micro-slicing, 4-tier acceptance); local Claude Code is the **Execution Hand** (full local plugins, `~/.claude/skills/*`, subagents, LSP/MCP). The goal is **higher engineering quality than either agent alone** while lowering cost.

- **Proactive Delegation:** Load the `cc-delegate` skill for non-trivial local coding, refactoring, or test/lint/build work (even if the user did not name Claude Code). Keep trivial 1-2 line edits, Q&A, design, and service queries in Antigravity.
- **Micro-Slice & Async First:** Break work into 1-3 file verifiable slices with an explicit Context Packet, `criteria`, `scope`, and independent `verify`. Use `cc_start` (>2 min) + `cc_receipt` + `cc_diff`; reserve `cc_run` for quick tasks/reviews.
- **Accept & Compound:** Use the ordinary receipt's `receipt_id` in `cc_diff` for acceptance and in `cc_rework` if a tier fails. Honor `human_interventions` when `human_intervened: true`. Pass tests + architecture/readability bar before accepting; distill recurring repo lessons into repo `CLAUDE.md`. Leave `steer` to humans.
- **Hard Boundaries:** Never replace `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`. Local workspace only. Inherit `~/.claude/settings.json`; never add `model`/`effort` to MCP, and forward CLI `--model`/`--effort` only when explicitly given.
