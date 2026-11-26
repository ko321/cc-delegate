import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, readdirSync, appendFileSync, writeFileSync, renameSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DASHBOARD_HTML = path.resolve(__dirname, '..', '..', 'skills', 'cc-delegate', 'assets', 'dashboard.html');
const RUNS_ROOT = path.join(os.homedir(), '.gemini', 'antigravity', 'sidecar_data', 'cc-delegate', 'runs');
const DIFF_LIMIT = 65536;
const ACTIVE_STATUSES = new Set(['running', 'waiting_model', 'tool_running', 'retrying']);
const NO_STORE_HEADERS = { 'Cache-Control': 'no-store, no-cache, must-revalidate' };

export function sanitizeTaskName(name) {
  const cleaned = String(name || '').trim().replace(/[^a-zA-Z0-9._-]+/g, '-').replace(/^-+|-+$/g, '');
  return cleaned || '';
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

function readJsonSafe(filePath, fallback = null) {
  try {
    return JSON.parse(readFileSync(filePath, 'utf-8'));
  } catch {
    return fallback;
  }
}

function atomicWriteJson(filePath, obj) {
  mkdirSync(path.dirname(filePath), { recursive: true });
  const tmp = `${filePath}.tmp.${process.pid}.${Date.now()}`;
  writeFileSync(tmp, JSON.stringify(obj, null, 2), 'utf-8');
  renameSync(tmp, filePath);
}

export function listRuns(runsRoot = RUNS_ROOT) {
  if (!existsSync(runsRoot)) return [];
  const runs = [];
  for (const name of readdirSync(runsRoot)) {
    const stateFile = path.join(runsRoot, name, 'state.json');
    if (!existsSync(stateFile)) continue;
    const data = readJsonSafe(stateFile);
    if (!data || typeof data !== 'object') continue;
    if (ACTIVE_STATUSES.has(data.status)) {
      const alive = isPidAlive(data.runner_pid) || isPidAlive(data.pid);
      if (!alive) data.status = 'unknown';
    }
    runs.push(data);
  }
  runs.sort((a, b) => (b.updated_at || b.started_at || 0) - (a.updated_at || a.started_at || 0));
  return runs;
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

export function getDiff(taskRaw, runsRoot = RUNS_ROOT) {
  const task = sanitizeTaskName(taskRaw);
  if (!task) return { error: 'Missing task' };
  const runDir = path.join(runsRoot, task);
  const state = readJsonSafe(path.join(runDir, 'state.json'));
  if (!state) return null;

  let gitStatus = state.git_status || '';
  let gitDiffStat = state.git_diff_stat || '';
  let gitDiff = '';
  const patchFile = path.join(runDir, 'diff.patch');
  if (existsSync(patchFile)) {
    gitDiff = readFileSync(patchFile, 'utf-8');
  } else if (state.cwd && existsSync(state.cwd)) {
    try {
      gitStatus = execFileSync('git', ['status', '--short'], { cwd: state.cwd, encoding: 'utf-8', timeout: 4000 }).trim();
      gitDiffStat = execFileSync('git', ['diff', '--stat'], { cwd: state.cwd, encoding: 'utf-8', timeout: 4000 }).trim();
      gitDiff = execFileSync('git', ['diff'], { cwd: state.cwd, encoding: 'utf-8', timeout: 4000, maxBuffer: DIFF_LIMIT * 2 }).slice(0, DIFF_LIMIT);
    } catch {
      // Not a git repo or git unavailable
    }
  }
  return { git_status: gitStatus, git_diff_stat: gitDiffStat, git_diff: gitDiff };
}

export function stopRun(taskRaw, runsRoot = RUNS_ROOT) {
  const task = sanitizeTaskName(taskRaw);
  if (!task) return { error: 'Missing task' };
  const runDir = path.join(runsRoot, task);
  const stateFile = path.join(runDir, 'state.json');
  const state = readJsonSafe(stateFile);
  if (!state) return null;

  const pid = Number(state.pid || 0);
  if (pid > 0 && isPidAlive(pid)) {
    try {
      process.kill(-pid, 'SIGTERM');
    } catch {
      try {
        process.kill(pid, 'SIGTERM');
      } catch {
        // Ignore already exited
      }
    }
  }

  if (state.status !== 'stopped') {
    const now = Date.now() / 1000;
    state.status = 'stopped';
    state.updated_at = now;
    state.in_flight_tools = {};
    state.exit_code = 130;
    state.last_action = '任务已手动中止';
    atomicWriteJson(stateFile, state);

    const evFile = path.join(runDir, 'events.jsonl');
    let nextSeq = 1;
    if (existsSync(evFile)) {
      const lines = readFileSync(evFile, 'utf-8').trim().split('\n').filter(Boolean);
      if (lines.length) {
        try {
          nextSeq = (Number(JSON.parse(lines[lines.length - 1]).seq) || lines.length) + 1;
        } catch {
          nextSeq = lines.length + 1;
        }
      }
    }
    const sec = Math.max(0, Math.floor(now - (state.started_at || now)));
    const offset = `+${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`;
    const ev = {
      seq: nextSeq,
      ts: now,
      offset,
      turn: state.turns || 0,
      kind: 'stopped',
      level: 'warn',
      subagent: false,
      summary: '⏹ 任务已在侧栏手动中止',
      detail: '',
    };
    appendFileSync(evFile, JSON.stringify(ev) + '\n', 'utf-8');
  }
  return { ok: true, task, status: 'stopped' };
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

  app.api('/api/events', (data) => {
    const task = sanitizeTaskName(data?.task);
    if (!task) {
      return new Response(JSON.stringify({ error: 'Missing task' }), { status: 400, contentType: 'application/json' });
    }
    return getEvents(task, data?.since || 0);
  }, 'GET');

  app.api('/api/diff', (data) => {
    const task = sanitizeTaskName(data?.task);
    if (!task) {
      return new Response(JSON.stringify({ error: 'Missing task' }), { status: 400, contentType: 'application/json' });
    }
    const res = getDiff(task);
    if (!res) {
      return new Response(JSON.stringify({ error: 'Run not found' }), { status: 404, contentType: 'application/json' });
    }
    return res;
  }, 'GET');

  app.api('/api/stop', (data) => {
    const task = sanitizeTaskName(data?.task);
    if (!task) {
      return new Response(JSON.stringify({ error: 'Missing task' }), { status: 400, contentType: 'application/json' });
    }
    const res = stopRun(task);
    if (!res) {
      return new Response(JSON.stringify({ error: 'Run not found' }), { status: 404, contentType: 'application/json' });
    }
    return res;
  }, 'POST');

  app.run();
}
