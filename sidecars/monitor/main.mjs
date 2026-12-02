import { execFile, execFileSync } from 'node:child_process';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const SKILL_ROOT = fileURLToPath(new URL('../../skills/cc-delegate/', import.meta.url));
const DASHBOARD_HTML = path.join(SKILL_ROOT, 'assets', 'dashboard.html');
const RUNNER = path.join(SKILL_ROOT, 'scripts', 'claude-agent');
const RUNS_ROOT = path.join(os.homedir(), '.gemini', 'antigravity', 'sidecar_data', 'cc-delegate', 'runs');
const ACTIVE_STATUSES = new Set(['running', 'waiting_model', 'tool_running', 'retrying']);
const RECEIPT_FIELDS = ['gate_verdict', 'flags', 'verify_results', 'auto_fix_used', 'diff_lines', 'review_summary',
  'review_recommended', 'human_intervened', 'human_interventions', 'brain_reworked', 'brain_reworks', 'tool_usage'];
const NO_STORE_HEADERS = { 'Cache-Control': 'no-store, no-cache, must-revalidate' };

export function sanitizeTaskName(name) {
  const cleaned = String(name || '').trim().replace(/[^a-zA-Z0-9._-]+/g, '-').replace(/^-+|-+$/g, '');
  return cleaned === '.' || cleaned === '..' ? '' : cleaned;
}

function isPidAlive(pid) {
  if (!pid || Number(pid) <= 0) return false;
  try {
    process.kill(Number(pid), 0);
    return true;
  } catch {
    return false;
  }
}

function unavailableCollaboration(view) {
  return { ...Object.fromEntries(['task_id', 'run_id', 'session_id', 'contract_revision'].map(key => [key, view?.[key]])),
    status: 'unknown', verification: 'stale', question: null, answer_allowed: false,
    recovery: { reason: 'freshness_unavailable', next_actions: ['inspect_partial_diff'], automatic_replay: false },
    delivery_evidence: { current: null, history: [], omitted_rounds: 0, brain_consumption: 'unknown', brain_acceptance: 'unknown' }, observed_execution: { coverage: 'unknown' }, team_readiness: { capability: 'unsupported', ready: false, quiescence: 'unknown', reason: 'freshness_unavailable' } };
}
function readJsonSafe(filePath, fallback = null) {
  try {
    return JSON.parse(readFileSync(filePath, 'utf-8'));
  } catch {
    return fallback;
  }
}

export function listRuns(runsRoot = RUNS_ROOT) {
  if (!existsSync(runsRoot)) return [];
  const runs = [];
  for (const name of readdirSync(runsRoot)) {
    const stateFile = path.join(runsRoot, name, 'state.json');
    if (!existsSync(stateFile)) continue;
    let data = readJsonSafe(stateFile);
    if (!data || typeof data !== 'object') continue;
    if (existsSync(path.join(runsRoot, name, 'collaboration.json'))) {
      const fresh = readCore(['collaboration-status', '--run-state', '--runs-root', runsRoot, '--', name]);
      data = fresh && !fresh.error ? fresh : { ...data, status: 'unknown', gate_verdict: null, verify_results: [], flags: [], review_summary: '', collaboration: unavailableCollaboration(data.collaboration) };
    }
    if (ACTIVE_STATUSES.has(data.status)) {
      const alive = isPidAlive(data.runner_pid) || isPidAlive(data.pid);
      if (!alive) data.status = 'unknown';
    }
    const receipt = data.collaboration_run_id ? null : getReceipt(name, runsRoot);
    for (const field of RECEIPT_FIELDS) {
      // The runner mirrors full evidence in state; the receipt is byte-capped.
      if (receipt && Object.hasOwn(receipt, field) && !Object.hasOwn(data, field)) data[field] = receipt[field];
    }
    runs.push(data);
  }
  runs.sort((a, b) => (b.updated_at || b.started_at || 0) - (a.updated_at || a.started_at || 0));
  return runs;
}

export function getReceipt(taskRaw, runsRoot = RUNS_ROOT) {
  const task = sanitizeTaskName(taskRaw);
  if (!task) return null;
  const runDir = path.join(runsRoot, task);
  if (existsSync(path.join(runDir, 'collaboration.json'))) {
    const data = readCore(['collaboration-status', '--with-receipt', '--runs-root', runsRoot, '--', task]);
    if (!data || data.error) return null;
    const { receipt, ...collaboration } = data;
    return { ...receipt, collaboration };
  }
  const receipt = readJsonSafe(path.join(runDir, 'receipt.json'));
  return receipt && typeof receipt === 'object' && !Array.isArray(receipt) ? receipt : null;
}

function runnerCommand(args, input) {
  return new Promise(resolve => {
    const child = execFile(RUNNER, args, { encoding: 'utf-8', timeout: 15000, maxBuffer: 1024 * 1024 }, (err, stdout) => {
      if (!err || err.code === 1) {
        try {
          const result = JSON.parse(stdout);
          if (typeof result?.ok === 'boolean') return resolve(result);
        } catch {
          // Do not expose raw process output or spawn errors to the UI.
        }
      }
      resolve({ ok: false, error: `Unable to ${args[0]} task`, http_status: 500 });
    });
    child.stdin.on('error', () => {}); // Validation may reject the request before stdin is read.
    child.stdin.end(input);
  });
}

function validTask(task) {
  return typeof task === 'string' && /^[a-zA-Z0-9._-]+$/.test(task) && !['.', '..'].includes(task);
}

export async function getTranscript(taskRaw, agentId = '', runsRoot = RUNS_ROOT) {
  if (!validTask(taskRaw)) return { ok: false, error: 'Missing or invalid task', http_status: 400 };
  if (typeof agentId !== 'string' || (agentId && !/^[a-zA-Z0-9_-]{3,64}$/.test(agentId))) {
    return { ok: false, error: 'Invalid agent_id', http_status: 400 };
  }
  const args = ['transcript', '--runs-root', runsRoot];
  if (agentId) args.push(`--agent=${agentId}`);
  return runnerCommand([...args, '--', taskRaw]);
}

export async function interveneRun(taskRaw, prompt, interrupt = false, runsRoot = RUNS_ROOT) {
  if (!validTask(taskRaw)) return { ok: false, error: 'Missing or invalid task', http_status: 400 };
  if (typeof prompt !== 'string' || !prompt.trim() || [...prompt.trim()].length > 8000 || typeof interrupt !== 'boolean') {
    return { ok: false, error: 'Expected a non-empty prompt (at most 8000 characters) and a boolean interrupt', http_status: 400 };
  }
  const args = ['steer', '--runs-root', runsRoot];
  if (interrupt) args.push('--interrupt');
  return runnerCommand([...args, '--', taskRaw, '-'], prompt);
}

function jsonResponse(status, data) {
  return new Response(JSON.stringify(data), { status, contentType: 'application/json', headers: NO_STORE_HEADERS });
}

async function runnerResponse(action) {
  const result = await action;
  return jsonResponse(result.ok ? 200 : result.http_status, result);
}

function runDetail(data, read, missingMessage) {
  const task = sanitizeTaskName(data?.task);
  if (!task) return jsonResponse(400, { error: 'Missing or invalid task' });
  const startedAt = data?.started_at;
  const stateFile = path.join(RUNS_ROOT, task, 'state.json');
  function matchesRun() {
    if (startedAt === undefined) return true;
    const state = readJsonSafe(stateFile);
    return Boolean(state && !state.reserved && state.started_at === Number(startedAt));
  }
  const conflict = () => jsonResponse(409, { error: 'Task changed or is still starting' });
  if (!matchesRun()) return conflict();
  const result = read(task);
  if (!matchesRun()) return conflict();
  return result ?? jsonResponse(404, { error: missingMessage });
}

export function getEvents(taskRaw, since = 0, runsRoot = RUNS_ROOT) {
  const task = sanitizeTaskName(taskRaw);
  if (!task) return [];
  const evFile = path.join(runsRoot, task, 'events.jsonl');
  if (!existsSync(evFile)) return [];
  const out = [];
  const minSeq = Number(since) || 0;
  for (const line of readFileSync(evFile, 'utf-8').split('\n')) {
    const s = line.trim();
    if (!s) continue;
    try {
      const ev = JSON.parse(s);
      if ((Number(ev.seq) || 0) > minSeq) out.push(ev);
    } catch {
      // Ignore partial line
    }
  }
  return out;
}

// The core owns bounds and redaction; never relay exec stderr.
function readCore(args) {
  let stdout = '';
  try {
    stdout = execFileSync(RUNNER, args, {
      encoding: 'utf-8', timeout: 15000, maxBuffer: 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'],
    });
  } catch (err) {
    stdout = typeof err.stdout === 'string' ? err.stdout : '';
  }
  try { return JSON.parse(stdout); } catch { return null; }
}

export function getDiff(taskRaw, runsRoot = RUNS_ROOT) {
  const task = sanitizeTaskName(taskRaw);
  if (!task) return { error: 'Missing task' };
  const data = readCore(['task-diff', '--runs-root', runsRoot, '--', task]);
  if (!data || typeof data !== 'object') return { error: 'Unable to read task diff' };
  if (typeof data.error === 'string') {
    if (data.http_status === 404) return null;
    return { error: String(data.error).slice(0, 400) };
  }
  return {
    git_status: data.git_status || '',
    git_diff_stat: data.git_diff_stat || '',
    git_diff: data.git_diff || '',
  };
}

export function stopRun(taskRaw, runsRoot = RUNS_ROOT, startedAt) {
  const task = sanitizeTaskName(taskRaw);
  if (!task) return { error: 'Missing task', http_status: 400 };
  if (startedAt !== undefined && (!Number.isFinite(startedAt) || startedAt <= 0)) {
    return { error: 'Expected a positive started_at timestamp', http_status: 400 };
  }
  const args = ['request-stop', '--runs-root', runsRoot];
  if (startedAt !== undefined) args.push('--started-at', String(startedAt));
  // Request cancellation under the runner's lock. Only the runner signals its own child.
  try {
    const result = JSON.parse(execFileSync(RUNNER, [...args, '--', task], {
      encoding: 'utf-8', timeout: 4000, maxBuffer: 16384,
    }));
    return result.http_status === 404 ? null : result;
  } catch {
    return { error: 'Unable to stop task', http_status: 500 };
  }
}

if (process.env.CC_DELEGATE_SIDECAR_TEST !== '1') {
  const app = new SidecarApp();

  app.page('/', () => {
    if (!existsSync(DASHBOARD_HTML)) {
      return new Response('dashboard.html not found', { status: 404, contentType: 'text/plain' });
    }
    return new Response(readFileSync(DASHBOARD_HTML, 'utf-8'), {
      contentType: 'text/html; charset=utf-8',
      headers: NO_STORE_HEADERS,
    });
  });

  app.api('/api/runs', () => listRuns(), 'GET');

  app.api('/api/receipt', data => runDetail(data, getReceipt, 'Receipt not found'), 'GET');
  app.api('/api/events', data => runDetail(data, task => getEvents(task, data?.since || 0)), 'GET');
  app.api('/api/diff', data => runDetail(data, getDiff, 'Run not found'), 'GET');

  app.api('/api/transcript', data => runnerResponse(getTranscript(data?.task, data?.agent)), 'GET');
  app.api('/api/intervene', data => runnerResponse(interveneRun(data?.task, data?.prompt, data?.interrupt)), 'POST');

  app.api('/api/stop', (data) => {
    const task = sanitizeTaskName(data?.task);
    if (!task) {
      return new Response(JSON.stringify({ error: 'Missing task' }), { status: 400, contentType: 'application/json' });
    }
    const res = stopRun(task, RUNS_ROOT, data?.started_at);
    if (!res) return jsonResponse(404, { error: 'Run not found' });
    if (res.error) return jsonResponse(res.http_status, { error: res.error });
    return res;
  }, 'POST');

  app.run();
}
