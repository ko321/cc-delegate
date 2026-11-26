# Brain-and-Hands Delegation (`cc-delegate`)

Antigravity is the **Brain** (requirements, architecture, task breakdown, final `git diff` acceptance); local Claude Code via `cc_run` MCP (or `claude-agent run --mode auto`) is the **Execution Hand** (implementation, refactoring, running/fixing tests, lint/build, cross-review).

- **Proactive Delegation Default**: For non-trivial, execution-heavy, low-risk tasks inside a code repo — implementing features/functions, multi-file refactoring, writing/running/fixing unit tests, fixing lint/typecheck/build failures, or cross-model diff reviews — **proactively load and follow the `cc-delegate` skill** (preferring `cc_run` MCP or `claude-agent run --mode auto`) even if the user did not explicitly mention "Claude Code" or `claude-agent`.
- **Keep Direct in Antigravity**: Trivial 1–2 line edits, pure Q&A/explanations, architecture/design discussions, Argos/TEA/ERA/RDS/Lark queries, or when the user asks Antigravity to edit directly.
- **Strict Boundaries**: Never override `/swarm`, `/teamwork`, `/boost`, `/plan`, or `superpowers`; never pass `--model` or `--effort` unless the user explicitly asks.
