import { execFileSync, spawn } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const RUNNER_PATH = path.resolve(__dirname, '..', 'skills', 'cc-delegate', 'scripts', 'claude-agent');
const RUNS_ROOT = path.join(os.homedir(), '.gemini', 'antigravity', 'sidecar_data', 'cc-delegate', 'runs');

const TOOLS = [
  {
    name: 'cc_run',
    description:
      'Delegate a coding, refactoring, test-running, lint/build-fixing, or read-only review task to local Claude Code via claude-agent (--no-ui). Never overrides model/effort unless user asked. Returns compact structured summary (<=4KB).',
    inputSchema: {
      type: 'object',
      properties: {
        task: { type: 'string', description: 'Short task slug for state, dashboard, and --resume (e.g. "fix-auth-tests")' },
        cwd: { type: 'string', description: 'Absolute path to valid workspace/project directory (never "/")' },
        prompt: { type: 'string', description: 'Scoped instructions including target files and verification command' },
        mode: { type: 'string', enum: ['auto', 'code', 'review'], default: 'auto' },
        resume: { anyOf: [{ type: 'boolean' }, { type: 'string' }], description: 'true to auto-resume task, or explicit session_id string' },
        omc: { type: 'string', description: 'Optional OMC workflow directive (e.g. tdd, execute, fix-ci, debug)' },
        agent: { type: 'string', description: 'Optional Claude agent name (e.g. oh-my-claudecode:executor)' },
        worktree: { anyOf: [{ type: 'boolean' }, { type: 'string' }], description: 'true or branch/worktree name to isolate edits' },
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
  return String(name || '').trim().replace(/[^a-zA-Z0-9._-]+/g, '-').replace(/^-+|-+$/g, '');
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
  const runs = [];
  for (const name of readdirSync(RUNS_ROOT)) {
    if (filterSlug && name !== filterSlug) continue;
    const st = readJsonSafe(path.join(RUNS_ROOT, name, 'state.json'));
    if (st) {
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

function handleCcRun(args) {
  return new Promise((resolve) => {
    const cwd = path.resolve(String(args?.cwd || ''));
    const prompt = String(args?.prompt || '').trim();
    if (!cwd || cwd === '/' || !existsSync(cwd) || !statSync(cwd).isDirectory()) {
      resolve({ isError: true, content: [{ type: 'text', text: `Invalid --cwd directory: ${cwd}` }] });
      return;
    }
    if (!prompt) {
      resolve({ isError: true, content: [{ type: 'text', text: 'Missing required parameter: prompt' }] });
      return;
    }

    const task = sanitizeTask(args.task) || `task-${new Date().toISOString().replace(/[:.T-]/g, '').slice(0, 14)}`;
    const mode = ['auto', 'code', 'review'].includes(args.mode) ? args.mode : 'auto';
    const cmdArgs = ['run', '--no-ui', '--task', task, '--cwd', cwd, '--mode', mode];

    if (args.resume === true) {
      cmdArgs.push('--resume');
    } else if (typeof args.resume === 'string' && args.resume.trim()) {
      cmdArgs.push('--resume', args.resume.trim());
    }
    if (typeof args.omc === 'string' && args.omc.trim()) {
      cmdArgs.push('--omc', args.omc.trim());
    }
    if (typeof args.agent === 'string' && args.agent.trim()) {
      cmdArgs.push('--agent', args.agent.trim());
    }
    if (args.worktree === true) {
      cmdArgs.push('--worktree');
    } else if (typeof args.worktree === 'string' && args.worktree.trim()) {
      cmdArgs.push('--worktree', args.worktree.trim());
    }
    if (Number.isInteger(args.idleTimeout) && args.idleTimeout > 0) {
      cmdArgs.push('--idle-timeout', String(args.idleTimeout));
    }
    if (Number.isInteger(args.toolTimeout) && args.toolTimeout > 0) {
      cmdArgs.push('--tool-timeout', String(args.toolTimeout));
    }
    if (Number.isInteger(args.maxTime) && args.maxTime >= 0) {
      cmdArgs.push('--max-time', String(args.maxTime));
    }
    cmdArgs.push('-');

    const child = spawn(RUNNER_PATH, cmdArgs, { stdio: ['pipe', 'pipe', 'pipe'] });
    const tailLines = [];
    let stderrBuf = '';

    child.stdout.on('data', (chunk) => {
      for (const ln of chunk.toString('utf-8').split('\n')) {
        if (ln.trim()) {
          tailLines.push(ln.trim());
          if (tailLines.length > 25) tailLines.shift();
        }
      }
    });
    child.stderr.on('data', (chunk) => {
      stderrBuf += chunk.toString('utf-8');
      if (stderrBuf.length > 4000) stderrBuf = stderrBuf.slice(-4000);
    });

    child.stdin.write(prompt);
    child.stdin.end();

    child.on('close', (code) => {
      const st = readJsonSafe(path.join(RUNS_ROOT, task, 'state.json'), {});
      const result = {
        status: st.status || (code === 0 ? 'done' : 'failed'),
        exitCode: code ?? st.exit_code ?? 1,
        task,
        sessionId: st.session_id || '',
        model: st.model || '',
        turns: st.turns || 0,
        retries: st.retries_used || 0,
        costUsd: st.cost_usd ?? null,
        gitStatus: clampStr(st.git_status || '', 800),
        gitDiffStat: clampStr(st.git_diff_stat || '', 800),
        finalSummary: clampStr(st.final_summary || tailLines.slice(-8).join('\n') || stderrBuf, 1400),
        panelHint: '可在 Antigravity 右侧「Claude 监控」面板查看完整实时步骤与行内 Diff',
      };
      const text = clampStr(JSON.stringify(result, null, 2), 4000);
      resolve({ isError: (code ?? 1) !== 0 && result.status !== 'done', content: [{ type: 'text', text }] });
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
        serverInfo: { name: 'cc-delegate-mcp', version: '2.0.0' },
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
    if (toolName === 'cc_run') result = await handleCcRun(args);
    else if (toolName === 'cc_status') result = handleCcStatus(args);
    else if (toolName === 'cc_stop') result = handleCcStop(args);
    else if (toolName === 'cc_diff') result = handleCcDiff(args);
    else result = { isError: true, content: [{ type: 'text', text: `Unknown tool: ${toolName}` }] };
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
