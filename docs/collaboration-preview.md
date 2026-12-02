# Resumable collaboration — technical preview

The optional round protocol lets Claude Code ask a bounded design question, end its turn, and continue the same native session after the originating Antigravity Brain answers. The runner retains the initial Git commit, so the final independent checks and task diff cover all rounds. **The runner does not accept the task for the Brain.**

This is fixture-verified infrastructure, not a verified Antigravity product rollout. A separately authorized CC→CC smoke on 2026-11-27 exercised a real question, answer and same-session continuation, then **failed final handoff validation** because the advertised schema and completion parser disagreed. That defect is fixed and covered by a regression test, but the live path has not been re-run. The originating Brain's MCP access, automatic conversation wake-up and cost savings remain unverified.

## Try the opt-in path

1. Use a **fresh task slug** in an explicitly chosen, clean Git checkout root with an existing commit. Keep that checkout free of concurrent edits. Submodules, switching worktrees, dirty/non-Git starts, legacy session imports and automatic retries are not supported in this preview. Existing non-collaborative tasks keep their original paths.
2. For MCP, the server process must be launched with `CC_DELEGATE_COLLABORATION_PREVIEW=1`. This repository does not install or edit host configuration. Without that variable, the six existing tools and their schemas remain unchanged; `cc_answer` is absent and collaborative start requests are rejected. Have the user enable it through their normal host configuration process if they want a real smoke test.
3. In the **original Antigravity conversation**, supply a Context Packet: task goal, exact source anchors, required interface/invariants, relevant local skills/tools, scope, criteria and authorized verification commands. Start through `cc_start` with `collaborative: true`:

```json
{
  "task": "optional-default-preview",
  "cwd": "/path/to/clean-checkout",
  "collaborative": true,
  "prompt": "Add the optional field within the existing interface. Read the specified callers; if the intended default is not established, ask one specific design question rather than guessing.",
  "skills": ["tdd"],
  "scope": ["src/", "tests/"],
  "criteria": ["Existing callers retain their documented behavior"],
  "verify": ["python3 -m unittest discover -s tests"]
}
```

Use real paths and only commands already authorized for the task. The example is not an instruction to run a model or a verification command in this repository.

4. Read `cc_receipt`. `waiting_input` is a normal handoff, not failure or a completed delivery. It contains the question, short evidence references and correlation IDs under `collaboration`. No final gate or self-repair is run for that turn. If the Brain is idle, return to the originating conversation and ask it to inspect this task's pending receipt. No automatic callback, guessed conversation ID, or replacement Brain is used.
5. The Brain reads the referenced evidence and submits **information only** through `cc_answer`, copying the IDs from the fresh receipt:

```json
{
  "task": "optional-default-preview",
  "task_id": "<task_id from receipt>",
  "run_id": "<run_id from receipt>",
  "contract_revision": 1,
  "question_id": "<question.id from receipt>",
  "answer": "Preserve the documented old default when the field is omitted. The callers at the cited anchors depend on that behavior."
}
```

The answer itself reserves and dispatches continuation. Do not send a second start/resume command. `cwd`, verification, scope, permissions, tools, model and effort cannot be changed by the answer. The worker is not granted the Brain's answer tool. The correlation IDs are not authentication of the Antigravity caller; using the original conversation remains an observable workflow requirement.

6. Read `cc_receipt` again. `ready_for_review` means a successful completed round and an acceptable deterministic gate, **not Brain acceptance**. Read the latest verification state and `cc_diff`, then apply the existing four-tier quality bar. `not_run` does not mean passed. A truncated question/receipt is marked: use `collaboration-status --with-receipt`, the local UI and source references rather than inferring unseen evidence from the compact result.

## CLI fallback

```bash
claude-agent run --collaborative --detach --no-ui --quiet-stream \
  --task optional-default-preview --cwd /path/to/clean-checkout \
  --scope src/ --scope tests/ \
  --verify 'python3 -m unittest discover -s tests' \
  'Scoped Context Packet and task instructions'
claude-agent collaboration-status -- optional-default-preview
# Feed the exact answer object (without the MCP-only task field) through stdin:
claude-agent answer -- optional-default-preview < answer.json
claude-agent collaboration-status --with-receipt -- optional-default-preview
claude-agent diff optional-default-preview
claude-agent stop optional-default-preview
```

Protect and remove local answer files through the user's normal workflow; do not put sensitive values in answers. The runner does not persist raw answer bodies. The answer payload contains `task_id`, `run_id`, `contract_revision`, `question_id` and `answer` only. CLI model/effort are forwarded only when explicitly supplied on the initial start, and that choice is retained across rounds. MCP exposes neither field.

The preview disables automatic repair and retry dispatch: a failed or ambiguous round needs inspection, not blind re-execution. Legacy `run --resume` and `steer` cannot replace a collaborative task. For ordinary tasks, `steer --read-only TASK PROMPT` offers an explanatory follow-up in plan mode without inherited verification commands or the code/EMPTY_DIFF gate; ordinary steering keeps its existing semantics.

## Read the state correctly

| State | Meaning / next action |
|---|---|
| `dispatching` | Reservation recorded; successful consumption is not yet known. |
| `running` | Valid native initialization observed and an owner still holds the execution lease. |
| `waiting_input` | Successful turn ended with one design question; return to the originating Brain. |
| `ready_for_review` | Completed round with gate evidence; the Brain still decides acceptance. |
| `failed` | Invalid output, execution or check failure; inspect evidence. |
| `interrupted` | Owner disappeared or timeout left delivery/processing uncertain; no automatic relaunch. |
| `conflict` | Checkout/commit or content changed outside the saved checkpoint; do not accept stale evidence. |
| `stopped` | Pending question closed and further answers rejected. |

An identical answer replay returns current state and never creates another dispatch. A conflicting, stale or stopped-task answer is rejected. A reservation saved before a crash is **not** an exactly-once delivery promise: if launch/consumption is unknown, stop and inspect the task before an authorized new task. Only the owning runner terminates its child process group; recorded arbitrary PIDs are not signaled.

Fingerprints cover the supported checkout identity, staged index, all supported tracked-file bytes and visible non-ignored untracked files. Assume-unchanged and skip-worktree entries are rejected at every checkpoint, not only at start. Ignored files and external systems are not covered. This is detectable drift, not a hard isolation/sandbox guarantee. Current receipt and progress/status reads check artifact freshness; a previously passing result becomes stale after a detected edit. Existing user files are never automatically rolled back.

The sidebar preserves its current Onyx layout, logs and diff. It shows the pending question/next action, removes the generic intervention/resume controls for collaboration, and supports Stop even while no worker PID exists. Cached state does not establish fresh verification; the receipt supplies current evidence.

## Local delivery evidence and recovery

Fresh status/receipt views include `delivery_evidence`, `answer_allowed` and `recovery`. The optional, internally versioned `round_evidence` block lives in the same owner-only `collaboration.json`; there is no second delivery authority or acknowledgement store. Existing records without it return unknown evidence, with no history reconstructed and no read-time writeback.

The current run records reservation, owner/native stdin write outcomes, valid native initialization, structured-result validation, artifact checks, independent verification and local publication. A pipe write proves only that write. Initialization does not prove execution, a result does not prove the answer was used, and receipt reads never acknowledge Brain consumption or acceptance. Both Brain fields remain `unknown`.

Current evidence plus recent history is capped at 4 KiB and at most eight previous rounds. Older rounds are omitted with a count; retained run IDs and the digest-only reply ledger are preserved. The complete collaboration record stays capped at 32 KiB. Compact MCP views can additionally omit history/timestamps and shorten question text/references, marking truncation; use the full CLI/core view before reasoning from omitted evidence.

`answer_allowed` is a fresh local eligibility projection, not permission or proof that a native session can resume. Recovery uses bounded enum reasons and safe actions:

| Reason | Next step |
|---|---|
| `none` | Answer the current eligible question, wait for execution, or let the Brain review the completed task. |
| `dispatch_uncertain` / `input_uncertain` | Inspect the reservation and partial diff; never resend automatically. |
| `owner_lost` / `execution_interrupted` | Inspect the existing work before an explicitly authorized new task. |
| `native_result_invalid` | Inspect partial work; no reliable handoff was produced. |
| `artifact_drift` | Do not accept old evidence or replace the baseline. |
| `verification_failed` / `gate_failed` | Inspect the failed checks/partial diff; no automatic repair is dispatched. |
| `stopped` | The question is closed; inspect existing evidence only. |
| `unknown` | Older evidence is unavailable; do not infer delivery facts. |

These facts use the existing atomic replacement and task lock, not power-loss durability or exactly-once delivery. Unknown delivery is not silently replayed. Detached execution requires the committed successful owner-input observation; EOF containing a partial prompt after sender death cannot launch native execution. No raw answer, prompt or tool input/output is added to this evidence block; existing redacted operational logs retain their original behavior.

If a fresh authoritative read fails, listing adapters preserve correlation IDs but clear the old question, set `answer_allowed=false`, and return `freshness_unavailable` with unknown observations. A cached positive receipt cannot override fresh drift, stale verification or ineligibility in the dashboard.

## Team admission is diagnostic, not a Team runtime

`execution_intent` reports inherited execution and the existing OMC directive intent. `observed_execution` reports bounded Skill/subagent/native-Team/OMC-Team/background-writer call/result/error counts from supported complete native events, associated with the current run. Duplicate tool IDs/results are not double-counted; the pairing cache is bounded and omissions are counted. Missing historical observations remain unknown. Prose, streamed tool-input fragments and a subagent's own claims do not establish execution or quality.

The collaboration receipt also carries `tool_usage`, as every receipt does. The two fields answer different questions and are not expected to match. `observed_execution` serves Team admission: five tool categories, duplicate ids removed. `tool_usage` serves the Brain reading the receipt: every tool by name, counted as the native stream wrote it, plus the load status of the skills the Brain named. Neither changes the gate verdict.

`team_readiness.capability` is **unsupported**, `ready` is false and `quiescence` remains unknown: there is no reliable native Team/OMC CLI lifecycle adapter. Explicit collaborative `--omc team ...`, `/oh-my-claudecode:team ...` or Team/Ralph requests are rejected before dispatch. Ordinary non-collaborative OMC behavior is unchanged; no new Team entrypoint, request schema or scheduler is added.

Known native named Agent/Task teammates (including current implicit Team routing), legacy Team tool/routing indicators, explicit `omc team` Bash calls (including supported separators and `env`/command wrappers) and native background-writer flags are handled conservatively. A Team Skill call expresses intent, not proof that a Team actually ran. When known writers cannot be proved quiescent, the round fails with `writers_unverified`, skips the independent gate and does not publish a reliable question/completion handoff. Partial diff remains inspectable. Tool-result success, idle prose, parent exit and a momentarily matching fingerprint do not establish quiescence.

This is a narrow observer of supported native event shapes, not arbitrary shell-process analysis or a filesystem sandbox. Installation documentation and local fixtures do not prove Team availability or that all hidden/external writers can be detected. No real Team is launched by these tests.

## Local verification and release gate

The Phase-1 snapshot on 2026-11-27 passed 73 Python tests (38 legacy, 30 collaboration, 5 diff-adapter). The Phase-2 regression on the same date passed 92 Python tests (38 legacy, 49 collaboration, 5 diff-adapter). After the two fixes below, the regression passes **98 Python tests** (39 legacy, 54 collaboration, 5 diff-adapter), the dashboard Node VM assertions, three separate Node syntax checks, Python source compilation, all module line budgets and `git diff --check`. One independent review of Phase 2 identified four Important issues; actual pipe/native-event/adapter/VM regressions reproduced them before the single fix pass and green full suite. These are local fixture results, not live-host or cost evidence.

```bash
python3 tests/verify_v3.py
python3 tests/verify_collaboration.py
python3 tests/verify_diff_adapters.py
node tests/verify_dashboard.mjs
node --check sidecars/monitor/main.mjs
node --check mcp/server.mjs
node --check hooks/session-start.mjs
git diff --check
```

These use temporary checkouts/HOME, fake Claude output, a Sidecar SDK boundary double, real stdio/HTTP adapters, and Node VM execution of dashboard JavaScript. They do not run a real model, Antigravity conversation or browser; VM assertions are not visual QA.

### Authorized native smoke — failed, no retry

The separate 2026-11-27 smoke used a non-sensitive disposable committed Git fixture, inherited model/effort and existing permissions, and at most two rounds with `max_time=120` seconds each. It did not change host configuration or bypass nesting protections.

- Round 1 wrote `first.txt`, returned a successful native `needs_input` result and published the expected design question.
- One answer dispatched round 2 with a new `run_id` and the same native `session_id`. Both local stdin deliveries and native initialization were observed.
- Round 2 wrote `second.txt` and returned a native success with `{"status":"completed","evidence":["first.txt:1","second.txt:1"]}`. The CLI schema permits this, but `worker_handoff` at the time accepted completion only when `status` was the sole field. It raised HTTP 422: `Claude Code returned an invalid design question`.
- The runner therefore published `failed`, `native_result_invalid` and `verification=not_run`; **the runner's independent gate did not execute**. Read-only postmortem checks found both expected file contents, but these are not a passing gate or Brain acceptance.
- Inherited oh-my-claudecode hooks also created 39 visible `.omc/` files in the worker checkout. A read-only replay against the real gate showed what that would have done: a compliant task flagged `OUT_OF_SCOPE` with 39 files, about 98% of the diff bytes being hook state, and `second.txt` pushed out of the compact receipt's `files_changed`.
- The smoke exited 1 after the second round. No model retry, additional fix pass, permission/configuration change or protection bypass followed.

Both defects were fixed afterwards under a separate approval:

- `worker_handoff` now accepts validated optional evidence on `completed` and still rejects a question, extra fields, or oversized/oversized-count evidence on it. Regression: `test_completed_with_evidence_finishes_the_round`.
- New untracked `.omc/` state is no longer task output. The gate ignores it, and the checkpoint fingerprint excludes it, so a hook write in the answer window no longer rejects the Brain's answer with 409. Tracked `.omc/` files and every other untracked file still count as real changes. The same replay now returns `pass` with no flags and `files_changed` of exactly `first.txt` and `second.txt`. Regressions: `test_harness_state_is_not_a_task_change`, `test_hook_state_in_the_answer_window_does_not_reject_the_answer`, `test_real_edit_in_the_answer_window_still_rejects_the_answer`.

The live path has **not** been re-run since these fixes. A separately authorized new live smoke is still required before claiming a successful native end-to-end path.

Before calling the preview usable in Antigravity, separately authorize one non-sensitive live task and bounded model costs. Verify that the original Brain reads the question and evidence, answers it, and causes the same worker session to change its implementation and pass the original independent checks. Record manual trigger/review effort. A later controlled comparison must include Brain, worker, review, retries, failed tasks and human costs before claiming savings. `cost_usd` remains a CLI estimate; resumed totals may be cumulative and must not be summed blindly. Brain and independent review costs are not included.
