# Collaboration Reference (`cc-delegate`)

Read this guide when a delegated task may need a design answer from the Brain before it can finish, when answering a pending question, or when a collaborative task did not reach `ready_for_review`.

## 1. When to use collaborative mode

Use it only when both are true:

- One unresolved design fact would otherwise force the worker to guess (a default value, an interface choice, an intended behavior).
- The Brain can answer from repository evidence in a few sentences.

Keep ordinary `cc_start` for everything else. Collaborative mode adds a round trip; it is not a general conversation channel.

## 2. Start

Requirements: a fresh task slug, the root of a clean committed Git checkout, and the preview enabled in the host MCP configuration. Submodules, `--resume`, `--worktree`, `--retries` and legacy session imports are rejected.

```json
{
  "task": "optional-default",
  "cwd": "/path/to/clean-checkout",
  "collaborative": true,
  "prompt": "Add the optional field within the existing interface. If the intended default is not established by the cited callers, ask one specific design question rather than guessing.",
  "skills": ["tdd"],
  "scope": ["src/", "tests/"],
  "criteria": ["Existing callers retain their documented behavior"],
  "verify": ["python3 -m unittest discover -s tests"]
}
```

The worker may end its turn with `needs_input` and one question (up to 1200 characters) with up to four evidence references, or with `completed`. Both may carry evidence references. The runner validates the structured result; model prose and subagent results never create a handoff.

## 3. Answer

Read `cc_receipt`. When `status` is `waiting_input` and `answer_allowed` is true, answer with the IDs from that receipt:

```json
{
  "task": "optional-default",
  "task_id": "<collaboration.task_id>",
  "run_id": "<collaboration.run_id>",
  "question_id": "<collaboration.question.id>",
  "contract_revision": 1,
  "answer": "Preserve the documented old default when the field is omitted. The callers at the cited anchors depend on that behavior."
}
```

- The answer reserves and dispatches the continuation in the same native session. Do not send a second start or resume.
- The answer is design information only, up to 4000 characters. It cannot change cwd, scope, verification, permissions, tools, model or effort.
- An identical replay returns the current state and starts nothing. A different answer for the same question, a stale `run_id`, or a stopped task is rejected.
- The worker is never granted the answer tool. The IDs correlate a reply; they do not authenticate the caller.

## 4. Read the result

| Field | Meaning |
| :--- | :--- |
| `status` | `waiting_input`, `ready_for_review`, `failed`, `interrupted`, `conflict` or `stopped`. |
| `verification` | `passed`, `failed`, `not_run` or `stale`. `not_run` is not a pass. |
| `answer_allowed` | Fresh local eligibility to answer the current question. Not permission and not proof the session can resume. |
| `recovery.reason` | Why the task is in its current state; see the table below. |
| `delivery_evidence` | Per-phase local facts: reservation, stdin writes, native init, result validation, artifact check, verification, publication. |

`ready_for_review` means the deterministic gate accepted the cumulative diff of all rounds. It is not Brain acceptance: apply the 4-tier checklist to `cc_diff`.

## 5. Recovery reasons

| Reason | Next step |
| :--- | :--- |
| `none` | Answer the question, wait, or review the completed task. |
| `dispatch_uncertain` / `input_uncertain` | Inspect the reservation and partial diff. Never resend automatically. |
| `owner_lost` / `execution_interrupted` | Inspect existing work before an explicitly authorized new task. |
| `native_result_invalid` | No reliable handoff was produced. Inspect partial work. |
| `artifact_drift` | The checkout changed outside the checkpoint. Do not accept old evidence or replace the baseline. |
| `verification_failed` / `gate_failed` | Inspect the failed checks. No automatic repair is dispatched. |
| `writers_unverified` | Background or Team writers cannot be proved quiescent; the gate was skipped. Inspect the partial diff. |
| `stopped` | The question is closed. Inspect existing evidence only. |
| `freshness_unavailable` | The authoritative record could not be read. Inspect locally; do not infer from cached state. |
| `unknown` | Older evidence is unavailable. Do not infer delivery facts. |

## 6. Limits

- **No Team.** `omc: "team"`, `/oh-my-claudecode:team` and Ralph requests are rejected before dispatch. There is no reliable writer-lifecycle adapter, so a Team cannot be proved finished.
- **No automatic repair or retry.** A failed round needs inspection.
- **No Brain acknowledgement.** `brain_consumption` and `brain_acceptance` stay `unknown`. Reading a receipt is not acceptance.
- **No exactly-once.** A reservation saved before a crash is not a delivery promise.
- **Drift detection is not a sandbox.** It covers tracked bytes and visible untracked files. New untracked `.omc/` hook state is ignored; any other untracked file counts as drift.
- **Cost is an estimate.** `cost_usd` comes from the CLI, excludes Brain and review cost, and may be cumulative on resume.

## 7. CLI fallback

```bash
claude-agent run --collaborative --detach --no-ui --quiet-stream \
  --task optional-default --cwd /path/to/clean-checkout \
  --scope src/ --scope tests/ \
  --verify 'python3 -m unittest discover -s tests' \
  'Scoped Context Packet and task instructions'
claude-agent collaboration-status --with-receipt -- optional-default
# The answer object is the same as above without the task field, fed through stdin:
claude-agent answer -- optional-default < answer.json
claude-agent diff optional-default
claude-agent stop optional-default
```

Remove local answer files through the normal workflow. The runner stores only a digest of each answer.
