import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createContext, runInContext } from 'node:vm';

const html = readFileSync(new URL('../skills/cc-delegate/assets/dashboard.html', import.meta.url), 'utf8');
const elements = new Map([...html.matchAll(/\bid="([\w-]+)"/g)].map(([, id]) => [id, {
  hidden: false, disabled: false, textContent: '', innerHTML: '',
  addEventListener() {}, classList: { toggle() {} },
}]));
const context = createContext({
  document: { getElementById: id => elements.get(id) }, location: { search: '' }, URLSearchParams, AbortSignal,
  fetch: () => new Promise(() => {}),
});
runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1], context);
const render = run => {
  context.testRun = run;
  runInContext('selected = {}; renderSelected(testRun);', context);
};
const waiting = { task: 'fixture', status: 'waiting_input', session_id: 'native-session', collaboration: {
  status: 'waiting_input', verification: 'not_run', question: { text: '<draft> Which default?', evidence: ['src/cache.py:15'] },
} };
render(waiting);
assert.equal(elements.get('collaboration-card')?.hidden, false, 'waiting task has a collaboration card');
assert.match(elements.get('collaboration-card').innerHTML, /等待 Brain/);
assert.match(elements.get('collaboration-card').innerHTML, /&lt;draft&gt; Which default\?/);
assert.match(elements.get('collaboration-card').innerHTML, /src\/cache\.py:15/);
assert.equal(elements.get('btn-stop').hidden, false);
assert.equal(elements.get('intervene-send').disabled, true);
assert.equal(elements.get('copy-resume').hidden, true);

render({ ...waiting, status: 'done', collaboration: { status: 'conflict', verification: 'stale', question: null } });
assert.match(elements.get('collaboration-card').innerHTML, /证据已过期/);
assert.doesNotMatch(elements.get('collaboration-card').innerHTML, /Which default/);

context.testRun = { ...waiting, status: 'done', gate_verdict: 'pass',
  verify_results: [{ cmd: 'check old artifact', passed: true, exit_code: 0 }],
  collaboration: { run_id: 'round', status: 'ready_for_review', verification: 'passed' } };
runInContext(`selected = {receipt: {collaboration: {run_id: 'round', status: 'conflict', verification: 'stale'}}};
renderSelected(testRun);`, context);
assert.match(elements.get('collaboration-card').innerHTML, /证据已过期/);
assert.doesNotMatch(elements.get('sel-badges').innerHTML, /PASS/);
assert.doesNotMatch(elements.get('pane-gate').innerHTML, /check old artifact/);

render({ ...waiting, collaboration: { ...waiting.collaboration, answer_allowed: false,
  recovery: { reason: 'owner_lost', next_actions: ['inspect_partial_diff'] },
  delivery_evidence: { current: { phases: { native_input: { outcome: 'written' } } }, brain_consumption: 'unknown', brain_acceptance: 'unknown' },
} });
assert.match(elements.get('collaboration-card').innerHTML, /owner_lost/);
assert.match(elements.get('collaboration-card').innerHTML, /Brain 消费.*未知/);
assert.match(elements.get('collaboration-card').innerHTML, /written/);

render({ ...waiting, collaboration: { ...waiting.collaboration,
  team_readiness: { capability: 'unsupported', reason: 'writers_unverified', quiescence: 'unknown' },
} });
assert.match(elements.get('collaboration-card').innerHTML, /Team.*unsupported/);
assert.match(elements.get('collaboration-card').innerHTML, /writers_unverified/);

context.testRun = { ...waiting, gate_verdict: 'pass', collaboration: {
  run_id: 'round', status: 'conflict', verification: 'stale', question: null,
  answer_allowed: false, recovery: { reason: 'artifact_drift', next_actions: ['inspect_partial_diff'] },
} };
context.cached = { gate_verdict: 'pass', verify_results: [{ cmd: 'obsolete check', passed: true }],
  collaboration: { run_id: 'round', status: 'ready_for_review', verification: 'passed', answer_allowed: false } };
runInContext('selected = {receipt: cached}; renderSelected(testRun);', context);
assert.match(elements.get('collaboration-card').innerHTML, /证据已过期/);
assert.doesNotMatch(elements.get('sel-badges').innerHTML, /PASS/);
context.cached = { collaboration: { ...waiting.collaboration, run_id: 'round', answer_allowed: true } };
runInContext('selected = {receipt: cached}; renderSelected(testRun);', context);
assert.doesNotMatch(elements.get('collaboration-card').innerHTML, /Which default/);
assert.equal(runInContext('collaborationOf(testRun).answer_allowed', context), false);
assert.match(elements.get('collaboration-card').innerHTML, /artifact_drift/);

render({ task: 'legacy', status: 'done', session_id: 'native-session' });
assert.equal(elements.get('collaboration-card').hidden, true);
assert.equal(elements.get('intervene-send').disabled, false);
assert.equal(elements.get('copy-resume').hidden, false);
assert.match(runInContext("statusBadge('ready_for_review')", context), /待 Brain 验收/);
assert.match(runInContext("statusBadge('dispatching')", context), /准备续接/);

// Tool and skill usage in the receipt: pills in the strip, a section in the gate pane.
const usage = { coverage: 'native_events', tools: { Read: { calls: 3, errors: 0 }, Bash: { calls: 1, errors: 1 } },
  skills: [{ name: 'superpowers:tdd', calls: 1, errors: 0 }], subagents: [{ type: 'executor', calls: 1, errors: 0 }],
  prescribed: [{ name: 'tdd', status: 'loaded' }, { name: 'simplify', status: 'not_loaded' }], omitted: 0 };
render({ task: 'usage', status: 'done', session_id: 'native-session', tool_usage: usage });
assert.match(elements.get('strip-pills').innerHTML, /技能 ×1/);
assert.match(elements.get('strip-pills').innerHTML, /指定技能未加载/);
const gatePane = elements.get('pane-gate').innerHTML;
for (const text of ['执行者工具使用', 'Read', 'Bash', 'superpowers:tdd', 'executor', 'simplify', '未加载', '已加载']) assert.match(gatePane, new RegExp(text));
// Every prescribed skill loaded: no warning pill.
render({ task: 'usage-ok', status: 'done', session_id: 'native-session',
  tool_usage: { ...usage, prescribed: [{ name: 'tdd', status: 'loaded' }] } });
assert.doesNotMatch(elements.get('strip-pills').innerHTML, /指定技能未加载/);
// A legacy run without the field renders exactly as before.
render({ task: 'legacy-usage', status: 'done', session_id: 'native-session' });
assert.doesNotMatch(elements.get('strip-pills').innerHTML, /技能/);
assert.doesNotMatch(elements.get('pane-gate').innerHTML, /执行者工具使用/);

// Brain rework notes are shown apart from human interventions.
render({ task: 'reworked', status: 'done', session_id: 'native-session', brain_reworked: true,
  brain_reworks: [{ ts: 1, round: 1, prompt: '<b>add the LRU test</b>' }, { ts: 2, round: 2, prompt: 'still failing' }] });
assert.match(elements.get('sel-badges').innerHTML, /Brain 打回/);
assert.match(elements.get('pane-gate').innerHTML, /Brain 打回记录/);
assert.match(elements.get('pane-gate').innerHTML, /第 1 轮/);
assert.match(elements.get('pane-gate').innerHTML, /&lt;b&gt;add the LRU test&lt;\/b&gt;/);
assert.doesNotMatch(elements.get('pane-gate').innerHTML, /人工介入记录/);
render({ task: 'legacy-rework', status: 'done', session_id: 'native-session' });
assert.doesNotMatch(elements.get('sel-badges').innerHTML, /Brain 打回/);
assert.doesNotMatch(elements.get('pane-gate').innerHTML, /Brain 打回记录/);
// Older Sidecar hosts can deliver core diff errors in a successful JSON response.
context.fetch = async () => ({ ok: true, json: async () => ({ error: 'Recorded delivery diff is unavailable' }) });
await runInContext(`runs = [{ task: 'diff-fixture', status: 'done' }];
selected = { task: 'diff-fixture' }; loadDiff(true);`, context);
assert.equal(elements.get('diff-body').textContent, '读取 Diff 失败。');
console.log('Dashboard collaboration, tool usage, Brain rework, diff errors and legacy UI verified without a browser');
