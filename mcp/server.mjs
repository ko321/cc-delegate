import { execFileSync, spawn } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const RUNNER_PATH = path.resolve(__dirname, '..', 'skills', 'cc-delegate', 'scripts', 'claude-agent');
const RUNS_ROOT = path.join(os.homedir(), '.gemini', 'antigravity', 'sidecar_data', 'cc-delegate', 'runs');

const runProperties = {
  task: { type: 'string', description: 'Short task slug for state, dashboard, and resume' },
  cwd: { type: 'string', description: 'Absolute workspace/project directory (never "/")' },
  prompt: { type: 'string', description: 'Scoped task instructions' },
  mode: { type: 'string', enum: ['auto', 'code', 'review'], default: 'auto' },
  resume: { anyOf: [{ type: 'boolean' }, { type: 'string' }], description: 'true to resume by task, or an explicit session ID' },
  omc: { type: 'string', description: 'Optional OMC workflow directive' },
  agent: { type: 'string', description: 'Optional Claude agent name' },
  worktree: { anyOf: [{ type: 'boolean' }, { type: 'string' }], description: 'true or branch/worktree name to isolate edits' },
  verify: { type: 'array', items: { type: 'string' }, description: 'Shell checks authorized by the caller, run independently in cwd' },
  scope: { type: 'array', items: { type: 'string' }, description: 'Allowed relative paths or directory prefixes' },
  criteria: { type: 'array', items: { type: 'string' }, description: 'Acceptance criteria' },
  autoFixMax: { type: 'integer', minimum: 0, default: 1 },
  autoReview: { type: 'boolean', default: false },
  reviewThreshold: { type: 'integer', minimum: 0, default: 200 },
};

const TOOLS = [
  {
    name: 'cc_start',
    description: 'Start a delegated Claude Code task in the background. Follow it with cc_status and collect the result with cc_receipt.',
    inputSchema: {
      type: 'object',
      required: ['cwd', 'prompt'],
      properties: { ...runProperties, autoReview: { type: 'boolean', default: true } },
    },
  },
  {
    name: 'cc_receipt',
    description: 'Read the compact verification receipt, or current status while the run is in progress.',
    inputSchema: { type: 'object', properties: { task: { type: 'string' } }, required: ['task'] },
  },
  {
    name: 'cc_run',
    description: 'Run a delegated Claude Code task synchronously and return a compact summary (<=4KB).',
    inputSchema: {
      type: 'object',
      properties: {
        ...runProperties,
        idleTimeout: { type: 'integer', description: 'Seconds without output before liveness probe / stall (default 600)' },
        toolTimeout: { type: 'integer', description: 'Seconds while tool executes before liveness probe / stall (default 600)' },
        maxTime: { type: 'integer', description: 'Wall-clock limit in seconds (0 = unlimited, default 0)' },
      },
      required: ['cwd', 'prompt'],
    },
  },
  {
    name: 'cc_status',
    description: 'Check status of recorded Claude Code delegated runs (all runs or a single task).',
    inputSchema: {
      type: 'object',
      properties: {
        task: { type: 'string', description: 'Optional task slug to filter' },
      },
    },
  },
  {
    name: 'cc_stop',
    description: 'Stop a running Claude Code delegated task cleanly while preserving session_id.',
    inputSchema: {
      type: 'object',
      properties: {
        task: { type: 'string', description: 'Task slug to stop' },
      },
      required: ['task'],
    },
  },
  {
    name: 'cc_diff',
    description: 'Inspect git status, diff stat, and bounded git diff (<=6KB) for a delegated task.',
    inputSchema: {
      type: 'object',
      properties: {
        task: { type: 'string', description: 'Task slug to inspect diff for' },
      },
      required: ['task'],
    },
  },
];

function sanitizeTask(name) {
  const slug = String(name || '').trim().replace(/[^a-zA-Z0-9._-]+/g, '-').replace(/^-+|-+$/g, '');
  return slug === '.' || slug === '..' ? '' : slug;
}

function textResult(payload, isError = false) {
  const text = typeof payload === 'string' ? payload : JSON.stringify(payload);
  return { isError, content: [{ type: 'text', text }] };
}

function interventionFields(data) {
  const humanInterventions = Array.isArray(data.human_interventions) ? data.human_interventions : [];
  return { humanIntervened: Boolean(data.human_intervened), interventionsCount: humanInterventions.length, humanInterventions };
}

function readInterventionFields(runDir, data) {
  if (Array.isArray(data.human_interventions) && data.human_intervened) return interventionFields(data);
  const history = readJsonSafe(path.join(runDir, 'interventions.json'));
  const records = Array.isArray(history) ? history.filter(record => typeof record?.prompt === 'string').slice(-5) : [];
  return interventionFields(records.length ? { human_intervened: true, human_interventions: records } : data);
}

function gateFields(data = {}) {
  return {
    ...interventionFields(data),
    gateVerdict: data.gate_verdict ?? null,
    flags: data.flags ?? [],
    verifyResults: data.verify_results ?? [],
    autoFixUsed: data.auto_fix_used ?? 0,
    diffLines: data.diff_lines ?? null,
    reviewSummary: data.review_summary ?? '',
  };
}

function handleCcReceipt(args) {
  const task = sanitizeTask(args.task);
  if (!task) return textResult('Missing or invalid task', true);
  const runDir = path.join(RUNS_ROOT, task);
  const receipt = readJsonSafe(path.join(runDir, 'receipt.json'));
  if (receipt) {
    const { humanIntervened, interventionsCount } = interventionFields(receipt);
    const text = JSON.stringify({ ...receipt, humanIntervened, interventionsCount });
    return text.length <= 3072 ? textResult(text) : textResult('Receipt exceeds 3072 characters', true);
  }
  const st = readJsonSafe(path.join(runDir, 'state.json'));
  if (!st) return textResult(`Run not found: ${task}`, true);
  const { humanIntervened, interventionsCount } = readInterventionFields(runDir, st);
  const pending = { status: st.status, task, ready: false, lastAction: clampStr(st.last_action, 2500),
    humanIntervened, interventionsCount, message: 'Receipt not generated yet; check cc_status' };
  if (JSON.stringify(pending).length > 3072) pending.lastAction = clampStr(pending.lastAction, 400);
  const text = JSON.stringify(pending);
  return text.length <= 3072 ? textResult(text) : textResult('Pending receipt exceeds 3072 characters', true);
}

function readJsonSafe(filePath, fallback = null) {
  try {
    return JSON.parse(readFileSync(filePath, 'utf-8'));
  } catch {
    return fallback;
  }
}

function clampStr(str, maxChars) {
  const s = String(str || '');
  return s.length <= maxChars ? s : s.slice(0, maxChars - 18) + '\n...[truncated]';
}

function loadRuns(taskFilter) {
  if (!existsSync(RUNS_ROOT)) return [];
  const filterSlug = taskFilter ? sanitizeTask(taskFilter) : '';
  if (taskFilter && !filterSlug) return [];
  const runs = [];
  for (const name of readdirSync(RUNS_ROOT)) {
    if (filterSlug && name !== filterSlug) continue;
    const st = readJsonSafe(path.join(RUNS_ROOT, name, 'state.json'));
    if (st) {
      const runDir = path.join(RUNS_ROOT, name);
      const receipt = readJsonSafe(path.join(runDir, 'receipt.json'), {});
      const data = { ...receipt, ...st };
      const { gateVerdict, flags, autoFixUsed, diffLines, verifyResults } = gateFields(data);
      const { humanIntervened, interventionsCount } = readInterventionFields(runDir, data);
      runs.push({
        task: st.task,
        status: st.status,
        mode: st.mode,
        cwd: st.cwd,
        model: st.model || 'default',
        turns: st.turns || 0,
        retriesUsed: st.retries_used || 0,
        sessionId: st.session_id || '',
        lastAction: st.last_action || '',
        costUsd: st.cost_usd ?? null,
        updatedAt: st.updated_at || null,
        gateVerdict,
        flagsCount: flags.length,
        autoFixUsed,
        diffLines,
        verifyPassed: verifyResults.length ? verifyResults.every(check => check.passed) : null,
        humanIntervened,
        interventionsCount,
      });
    }
  }
  runs.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  return runs;
}

function handleCcStatus(args) {
  const runs = loadRuns(args?.task);
  return { content: [{ type: 'text', text: JSON.stringify({ runs }, null, 2) }] };
}

function handleCcStop(args) {
  const task = sanitizeTask(args?.task);
  if (!task) {
    return { isError: true, content: [{ type: 'text', text: 'Missing required parameter: task' }] };
  }
  try {
    const out = execFileSync(RUNNER_PATH, ['stop', task], { encoding: 'utf-8', timeout: 8000 });
    return { content: [{ type: 'text', text: JSON.stringify({ ok: true, task, message: out.trim() }) }] };
  } catch (err) {
    return { isError: true, content: [{ type: 'text', text: err.stderr || err.message }] };
  }
}

function handleCcDiff(args) {
  const task = sanitizeTask(args?.task);
  if (!task) {
    return { isError: true, content: [{ type: 'text', text: 'Missing required parameter: task' }] };
  }
  const runDir = path.join(RUNS_ROOT, task);
  const st = readJsonSafe(path.join(runDir, 'state.json'));
  if (!st) {
    return { isError: true, content: [{ type: 'text', text: `Run not found: ${task}` }] };
  }
  let gitDiff = '';
  const patchFile = path.join(runDir, 'diff.patch');
  if (existsSync(patchFile)) {
    gitDiff = readFileSync(patchFile, 'utf-8');
  } else if (st.cwd && existsSync(st.cwd)) {
    try {
      gitDiff = execFileSync('git', ['diff'], { cwd: st.cwd, encoding: 'utf-8', timeout: 4000 });
    } catch {
      // ignore
    }
  }
  const payload = {
    task,
    gitStatus: clampStr(st.git_status || '', 1200),
    gitDiffStat: clampStr(st.git_diff_stat || '', 1200),
    gitDiff: clampStr(gitDiff, 6000),
  };
  return { content: [{ type: 'text', text: JSON.stringify(payload, null, 2) }] };
}

function runArguments(args, task, cwd, detach) {
  const mode = ['auto', 'code', 'review'].includes(args.mode) ? args.mode : 'auto';
  const flags = ['run', '--no-ui', '--quiet-stream', '--task', task, '--cwd', cwd, '--mode', mode];
  if (detach) flags.push('--detach');
  for (const key of ['resume', 'worktree', 'omc', 'agent']) {
    if (typeof args[key] === 'string' && args[key].trim()) flags.push(`--${key}=${args[key].trim()}`);
    else if (args[key] === true && ['resume', 'worktree'].includes(key)) flags.push(`--${key}`);
  }
  for (const key of ['verify', 'scope', 'criteria']) {
    if (args[key] === undefined) continue;
    if (!Array.isArray(args[key]) || args[key].some(value => typeof value !== 'string')) {
      throw new Error(`${key} must be an array of strings`);
    }
    for (const value of args[key]) flags.push(`--${key}=${value}`);
  }
  for (const [key, min, flag] of [
    ['idleTimeout', 1, 'idle-timeout'], ['toolTimeout', 1, 'tool-timeout'], ['maxTime', 0, 'max-time'],
    ['autoFixMax', 0, 'auto-fix-max'], ['reviewThreshold', 0, 'review-threshold'],
  ]) {
    if (Number.isSafeInteger(args[key]) && args[key] >= min) flags.push(`--${flag}=${args[key]}`);
  }
  if (args.autoReview === true || (detach && args.autoReview === undefined)) flags.push('--auto-review');
  return [...flags, '--', '-']; // Optional --resume/--worktree must not consume the stdin marker.
}

function compactRunResult(result) {
  const encode = () => JSON.stringify(result);
  const fits = () => Buffer.byteLength(encode()) <= 4096;
  if (!fits()) {
    result.gitStatus = '';
    result.gitDiffStat = '';
  }
  if (!fits()) result.finalSummary = '';
  for (const key of ['task', 'sessionId', 'model', 'reviewSummary']) {
    if (fits()) break;
    result[key] = clampStr(result[key], 120);
  }
  return encode();
}

function handleCcRun(args, detach = false) {
  const prompt = typeof args.prompt === 'string' ? args.prompt.trim() : '';
  if (!prompt) return textResult('Missing required parameter: prompt', true);
  if (typeof args.cwd !== 'string' || !args.cwd.trim()) return textResult('Missing required parameter: cwd', true);
  const cwd = path.resolve(args.cwd);
  if (cwd === path.parse(cwd).root || !statSync(cwd, { throwIfNoEntry: false })?.isDirectory()) {
    return textResult(`Invalid --cwd directory: ${cwd}`, true);
  }
  const task = sanitizeTask(args.task) || `task-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const flags = runArguments(args, task, cwd, detach);
  return new Promise((resolve) => {
    const child = spawn(RUNNER_PATH, flags, { stdio: ['pipe', 'pipe', 'pipe'] });
    let out = '';
    let stderr = '';
    child.stdout.setEncoding('utf-8').on('data', chunk => { out = (out + chunk).slice(-8192); });
    child.stderr.setEncoding('utf-8').on('data', chunk => { stderr = (stderr + chunk).slice(-800); });
    child.on('error', err => resolve(textResult(err.message, true)));
    child.stdin.on('error', () => {}); // A rejected run can exit before reading its prompt.
    child.stdin.end(prompt);
    child.on('close', (code) => {
      let payload;
      try {
        payload = JSON.parse(out);
      } catch {
        resolve(textResult({ task, status: 'failed', exitCode: code || 1, message: stderr.trim() || 'No runner response' }, true));
        return;
      }
      if (detach) {
        resolve(textResult({ ...payload, next: 'Use cc_status for progress or cc_receipt for the final result.' }, code !== 0));
        return;
      }
      const st = readJsonSafe(path.join(RUNS_ROOT, task, 'state.json'), {});
      const summary = {
        status: payload.status,
        exitCode: code ?? payload.exit_code ?? 1,
        task,
        sessionId: payload.session_id || '',
        model: payload.model || '',
        turns: payload.turns || 0,
        retries: st.retries_used || 0,
        costUsd: payload.cost_usd ?? null,
        gitStatus: clampStr(st.git_status, 800),
        gitDiffStat: clampStr(st.git_diff_stat, 800),
        finalSummary: clampStr(st.final_summary || payload.claude_summary, 1400),
        panelHint: '可在 Antigravity 右侧「Claude 监控」面板查看完整实时步骤与行内 Diff',
        ...gateFields(payload),
      };
      resolve(textResult(compactRunResult(summary), code !== 0));
    });
  });
}

function send(msg) {
  process.stdout.write(JSON.stringify(msg) + '\n');
}

async function handleRequest(req) {
  const { id, method, params } = req;
  if (method === 'notifications/initialized' || id === undefined) return;
  if (method === 'initialize') {
    send({
      jsonrpc: '2.0',
      id,
      result: {
        protocolVersion: '2024-11-05',
        capabilities: { tools: {} },
        serverInfo: { name: 'cc-delegate-mcp', version: '3.1.0' },
      },
    });
    return;
  }
  if (method === 'ping') {
    send({ jsonrpc: '2.0', id, result: {} });
    return;
  }
  if (method === 'tools/list') {
    send({ jsonrpc: '2.0', id, result: { tools: TOOLS } });
    return;
  }
  if (method === 'tools/call') {
    const toolName = params?.name;
    const args = params?.arguments || {};
    let result;
    try {
      if (toolName === 'cc_run') result = await handleCcRun(args);
      else if (toolName === 'cc_start') result = await handleCcRun(args, true);
      else if (toolName === 'cc_receipt') result = handleCcReceipt(args);
      else if (toolName === 'cc_status') result = handleCcStatus(args);
      else if (toolName === 'cc_stop') result = handleCcStop(args);
      else if (toolName === 'cc_diff') result = handleCcDiff(args);
      else result = textResult(`Unknown tool: ${toolName}`, true);
    } catch (err) {
      result = textResult(err.message, true);
    }
    send({ jsonrpc: '2.0', id, result });
    return;
  }
  send({ jsonrpc: '2.0', id, error: { code: -32601, message: `Method not found: ${method}` } });
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const s = line.trim();
  if (!s) return;
  try {
    const req = JSON.parse(s);
    void handleRequest(req);
  } catch (err) {
    process.stderr.write(`[cc-mcp] parse error: ${err.message}\n`);
  }
});
