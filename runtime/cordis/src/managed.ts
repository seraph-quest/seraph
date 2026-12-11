/** The managed entry (#1210, design #1026 §7 phase 2): `manage.sh` and Compose start this program.
 *
 *   launcher (backend/managed_entry.py) -> this process (and its plugin tree) -> one Python worker (the backend)
 *
 * It validates its own invocation and the reviewed package, starts the worker, reports readiness, passes a stop on
 * and waits for it. It also starts the plugin tree (#1211) as its only other child (`tree_process.ts`), in a process
 * group of its own, and gives it the other ends of the worker's two channel descriptors: the worker composes nothing
 * in Node itself. It reads no setting and no secret and opens no socket. If the tree ends after it served, the
 * worker sees its channel end and stops (77), and this process ends with `treeLost`; a tree that never served did not
 * start, and the worker keeps serving with Cordis blocked. If this process dies, the worker sees parent loss.
 * When the worker exits, this process kills the tree's group, reaps it and exits with the worker's code, whatever
 * a plugin is doing. */
import { readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { isAbsolute } from 'node:path';
import { packageIdentity } from './composition.js';
import { EXIT, TREE_PROGRAM, WorkerHost, type WorkerSpec } from './worker_host.js';

/** The complete environment. CoreFoundation adds the last name itself on macOS. */
export const ALLOWED_ENV: readonly string[] = Object.freeze(['LANG', 'TZ', ...(process.platform === 'darwin' ? ['__CF_USER_TEXT_ENCODING'] : [])]);
export interface ManagedArguments extends WorkerSpec { readyFile: string | null; hangup: 'stop' | 'ignore'; }

/** The fixed argument list, in this order: interpreter, backend root, ready file (or `-`), hangup rule. */
export function parseArguments(args: readonly string[]): ManagedArguments | undefined {
  const [interpreter, backendRoot, readyFile, hangup] = args;
  if (args.length !== 4 || !interpreter || !backendRoot || !readyFile || !isAbsolute(interpreter) || !isAbsolute(backendRoot)
    || (readyFile !== '-' && !isAbsolute(readyFile)) || (hangup !== 'stop' && hangup !== 'ignore')) return undefined;
  return { interpreter, backendRoot, readyFile: readyFile === '-' ? null : readyFile, hangup };
}
export const unexpectedEnvironment = (names: readonly string[]): string[] => names.filter(name => !ALLOWED_ENV.includes(name)).sort();

const report = (event: string, fields: Record<string, string | number | string[] | null>): void => {
  process.stderr.write(JSON.stringify({ event: `seraph_managed_${event}`, ...fields }) + '\n');
};

/** The ready file names this process and its worker. `manage.sh` believes it only for the pid it started. */
function writeReady(path: string | null, worker: number): void {
  if (path === null) return;
  const temporary = `${path}.${process.pid}`;
  try {
    writeFileSync(temporary, JSON.stringify({ supervisor: process.pid, worker, state: 'ready' }) + '\n', { mode: 0o600 });
    renameSync(temporary, path);
  } catch (error) { rmSync(temporary, { force: true }); throw error; }
}
/** Only this process's own file: another start may have replaced it. */
function removeReady(path: string | null): void {
  if (path === null) return;
  try { if (readFileSync(path, 'utf8').startsWith(`{"supervisor":${process.pid},`)) rmSync(path); } catch { /* none */ }
}

async function main(): Promise<number> {
  const refuse = (reason: string, names: string[] = []): number => { report('exit', { code: EXIT.refused, reason, names }); return EXIT.refused; };
  const options = parseArguments(process.argv.slice(2));
  if (!options) return refuse('managed_arguments_invalid');
  const extra = unexpectedEnvironment(Object.keys(process.env));
  if (extra.length) return refuse('managed_env_not_closed', extra);
  // PID 1 must reap strangers, which Node does not: containers run this under an init (`init: true`).
  if (process.pid === 1) return refuse('managed_init_required');
  try { packageIdentity(); } catch { return refuse('managed_package_not_reviewed'); }

  const host = new WorkerHost(options, worker => { writeReady(options.readyFile, worker); report('ready', { pid: process.pid, worker }); }, TREE_PROGRAM);
  // Handlers first, then the worker, in one synchronous turn: no signal can fall between them.
  let interrupts = 0;
  process.on('SIGTERM', () => host.stop());
  process.on('SIGINT', () => { if (++interrupts > 1) host.force(); else host.stop(); });
  process.on('SIGHUP', () => { if (options.hangup === 'stop') host.stop(); });
  // A plugin's own failures stay in the tree's process. Anything thrown here is this process failing: a live worker
  // is told by parent loss and stops in order, and `run` reports how it went; a worker that already exited reports
  // itself. With no worker started this process ends now, leaving no ready file behind.
  const crashed = (): void => {
    if (host.failed('managed_internal_error', EXIT.spawnFailed)) return;
    removeReady(options.readyFile);
    report('exit', { code: EXIT.spawnFailed, reason: 'managed_internal_error' });
    process.exit(EXIT.spawnFailed);
  };
  process.on('uncaughtException', crashed);
  process.on('unhandledRejection', crashed);
  const outcome = await host.run();
  removeReady(options.readyFile);
  report('exit', { code: outcome.code, reason: outcome.reason });
  return outcome.code;
}

if (process.argv[1] !== undefined && import.meta.filename === process.argv[1]) {
  main().then(code => { process.exit(code); }, () => { report('exit', { code: EXIT.spawnFailed, reason: 'managed_internal_error' }); process.exit(EXIT.spawnFailed); });
}
