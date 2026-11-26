# Brain-and-Hands Delegation (`cc-delegate`)

Antigravity owns requirements, design, and acceptance. Use the `cc-delegate` skill to delegate substantial local coding, refactoring, and test/lint fixes to Claude Code, even if the user does not name it.

- **Over two minutes:** use `cc_start` (CLI fallback: `claude-agent run --detach`). Provide `criteria`, `scope`, and independent `verify` commands (CLI: `--criteria`, `--scope`, `--verify`); track progress with `cc_status` and collect `cc_receipt`. Reserve synchronous `cc_run` for quick tasks and read-only reviews.
- **Before acceptance:** inspect `cc_diff` against the criteria and read the gate verdict and verification results. If `cc_receipt` shows `human_intervened: true`, the `human_interventions` entries reflect the user's latest direct adjustments and take precedence over any conflicting earlier acceptance criteria. Escalate unresolved failures or tampering; keep existing tests intact and require complete implementations.
- **Stay in Antigravity** for trivial edits, Q&A, design, service queries, or when the user asks for direct execution. Never replace `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`.
- **Boundaries:** local workspace only; no destructive or remote writes. Inherit `~/.claude/settings.json`. Never add `model` or `effort` to MCP calls or schemas; forward `--model` or `--effort` only when explicitly supplied by the CLI caller.
