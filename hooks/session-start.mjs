import { existsSync, readFileSync, readdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const ACTIVE_STATUSES = new Set(['running', 'waiting_model', 'tool_running', 'retrying']);
const RESUMABLE_STATUSES = new Set(['stalled', 'stopped', 'timeout']);

function isPidAlive(pid) {
  if (!pid || Number(pid) <= 0) return false;
  try {
    process.kill(Number(pid), 0);
    return true;
  } catch {
    return false;
  }
}

function main() {
  try {
    let modelName = 'default';
    const settingsPath = path.join(os.homedir(), '.claude', 'settings.json');
    if (existsSync(settingsPath)) {
      try {
        const cfg = JSON.parse(readFileSync(settingsPath, 'utf-8'));
        if (typeof cfg?.model === 'string' && cfg.model.trim()) {
          modelName = cfg.model.trim();
        }
      } catch {
        // Ignore malformed settings
      }
    }

    const runsRoot = path.join(os.homedir(), '.gemini', 'antigravity', 'sidecar_data', 'cc-delegate', 'runs');
    let activeCount = 0;
    const resumable = [];
    if (existsSync(runsRoot)) {
      for (const name of readdirSync(runsRoot)) {
        const stFile = path.join(runsRoot, name, 'state.json');
        if (!existsSync(stFile)) continue;
        try {
          const st = JSON.parse(readFileSync(stFile, 'utf-8'));
          const alive = isPidAlive(st.runner_pid) || isPidAlive(st.pid);
          if (ACTIVE_STATUSES.has(st.status) && alive) {
            activeCount += 1;
          } else if (RESUMABLE_STATUSES.has(st.status) && st.session_id) {
            resumable.push(st.task || name);
          }
        } catch {
          // Ignore malformed run state
        }
      }
    }

    const resumableLabel = resumable.length ? resumable.slice(0, 5).join(',') : 'none';
    const msg = `[cc-delegate] ready | claude-settings-model=${modelName} | active=${activeCount} | resumable=${resumableLabel}`;
    process.stdout.write(JSON.stringify({ injectSteps: [{ systemMessage: { systemMessage: msg } }] }) + '\n');
  } catch {
    process.stdout.write('{}\n');
  }
}

main();
