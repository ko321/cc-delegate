import { opendirSync, readFileSync } from 'node:fs';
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
    const runsRoot = path.join(os.homedir(), '.gemini', 'antigravity', 'sidecar_data', 'cc-delegate', 'runs');
    let activeCount = 0;
    let resumableCount = 0;
    let partial = false;
    let dir;
    try {
      dir = opendirSync(runsRoot);
      // Keep startup bounded even if the run directory has years of history.
      const deadline = performance.now() + 10;
      for (let entry, count = 0; (entry = dir.readSync()); count++) {
        if (count >= 128 || performance.now() >= deadline) {
          partial = true;
          break;
        }
        if (!entry.isDirectory()) continue;
        try {
          const st = JSON.parse(readFileSync(path.join(runsRoot, entry.name, 'state.json'), 'utf-8'));
          if (ACTIVE_STATUSES.has(st.status) && (isPidAlive(st.runner_pid) || isPidAlive(st.pid))) {
            activeCount += 1;
          } else if (RESUMABLE_STATUSES.has(st.status) && st.session_id) {
            resumableCount += 1;
          }
        } catch {
          // Ignore missing or malformed run state.
        }
      }
    } catch (err) {
      if (err.code !== 'ENOENT') partial = true;
    } finally {
      dir?.closeSync();
    }

    // Inject only counts, not settings values, task names or session IDs.
    const msg = `[cc-delegate v3.0.0] ready | active=${activeCount} | resumable=${resumableCount}${partial ? ' | scan=partial; use cc_status' : ''}`;
    process.stdout.write(JSON.stringify({ injectSteps: [{ systemMessage: { systemMessage: msg } }] }) + '\n');
  } catch {
    process.stdout.write('{}\n');
  }
}

main();
