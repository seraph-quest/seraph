/** The Python worker process of the managed entry (#1210, design #1026 §1).
 *
 * ADR-036 §1 keeps the provider-worker host in the composition bootstrap, so this is bootstrap code and not a
 * transferable plugin. It starts exactly one worker (backend/src/runtime_plugins/worker_entry.py), in its own
 * process group and with a closed argv and environment, and never starts a second one: losing the worker ends
 * the managed entry, and a restart is a fresh start. It reads no setting and no secret. The launch record
 * (the backend's environment) is a pipe on descriptor 3 that only the worker reads.
 *
 * The plugin tree's channel (#1211) is two more inherited descriptors, one per direction: the worker reads
 * frames on 4 and writes them on 5. The tree is this process's only other child (`tree_process.ts`), in a process
 * group of its own and holding the other ends as its descriptors 3 and 4; this process keeps none. A plugin that
 * blocks blocks only the tree: when the worker exits, this process kills the tree's group, reaps it and exits
 * with the worker's code. The worker reads its channel at all times and judges the tree's end itself. */
import { spawn, type ChildProcess } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { randomBytes } from 'node:crypto';
import { closeSync } from 'node:fs';
import { constants } from 'node:os';
import { closed, decodeJson, integer, MAX_FRAME, ProtocolError, type Json } from './protocol.js';

/** Mirror of worker_entry.WORKER_BOOTSTRAP: the worker refuses any other program. */
export const WORKER_BOOTSTRAP = "import runpy,sys\nsys.path.insert(0,sys.argv[1])\nrunpy.run_module('src.runtime_plugins.worker',run_name='__main__',alter_sys=True)\n";
/** Where the launcher leaves the launch record. */
export const LAUNCH_FD = 3;
/** The plugin tree's channel, as the worker sees it: it reads frames on the first and writes them on the second. */
export const TREE_FDS = Object.freeze({ toWorker: 4, fromWorker: 5 });
/** worker_entry.EXIT_CODES.plugin_tree_lost: the worker saw its session on the tree channel lost or fenced. */
const WORKER_TREE_LOST = 77;
/** Exits of the managed entry itself; every other code is the worker's own (worker_entry.EXIT_CODES). */
export const EXIT = Object.freeze({ stopped: 0, refused: 64, protocol: 65, spawnFailed: 70, workerLost: 71, treeLost: 76 });

export interface WorkerSpec { interpreter: string; backendRoot: string; }
export interface WorkerLaunch { command: string; args: string[]; env: Record<string, string>; cwd: string; }
export function workerLaunch(spec: WorkerSpec, parentPid: number): WorkerLaunch {
  return {
    command: spec.interpreter, args: ['-I', '-B', '-c', WORKER_BOOTSTRAP, spec.backendRoot], cwd: spec.backendRoot,
    // The complete environment: nothing of this process's own is inherited.
    env: { SERAPH_WORKER_PARENT_PID: String(parentPid), SERAPH_SETTINGS_ENV_FILE: '', SERAPH_WORKER_LAUNCH_FD: String(LAUNCH_FD),
      PATH: '/usr/bin:/bin', LANG: 'C.UTF-8', TZ: 'UTC' },
  };
}

type WorkerMethod = 'worker.hello' | 'worker.shutdown';
const FRAME_FIELDS = ['protocol', 'boot_nonce', 'request_id', 'seq', 'kind', 'method', 'payload'];
export interface WorkerExit { code: number; reason: string; }
/** The tree's program (`tree_process.ts`): it serves the plugin tree on the worker's channel. */
export const TREE_PROGRAM = fileURLToPath(new URL('./tree_process.js', import.meta.url));
/** tree_process.TREE_FENCED: the tree fenced the channel. */
const TREE_FENCED = 2;
/** The tree's whole environment: the names this process was itself allowed (managed.ALLOWED_ENV). */
const TREE_ENV = ['LANG', 'TZ'];
/** Node's permission model, named `--experimental-permission` before Node 22.13 (the package allows 22.12). */
const [NODE_MAJOR = 0, NODE_MINOR = 0] = process.versions.node.split('.').map(Number);
const PERMISSION = NODE_MAJOR > 22 || NODE_MINOR >= 13 ? ['--permission']
  : ['--experimental-permission', '--disable-warning=ExperimentalWarning'];

/** What to signal to kill the tree: its group and itself, only while Node has not reaped it. Node reaps a child
 * and records `exitCode`/`signalCode` in one callback, before any script runs, so while both are null the tree is
 * alive or a zombie and its pid (and so its group id) can name nothing else. Once reaped, nothing is signalled: the
 * number may have been reused. Nothing of the group outlives the tree, which under the permission model starts no
 * process, thread or addon and cannot `execve`. */
type TreeHandle = { pid?: number | undefined; exitCode: number | null; signalCode: string | null };
export function treeKillTargets(tree: TreeHandle | undefined): number[] {
  if (tree?.pid === undefined || tree.exitCode !== null || tree.signalCode !== null) return [];
  return [-tree.pid, tree.pid];
}

/** The tree's argv: its program under Node's permission model. It may start no process and no thread (so a plugin
 * can never hand the channel on), load no addon, write no file and read only its own package (`program` is
 * `<package>/dist/src/…`) and, on Linux, its own descriptor table (to close what it inherited). */
export function treeArgv(program: string): string[] {
  // A directory grant covers everything under it. `/proc/self/fd` is not granted: it is a prefix of
  // `/proc/self/fdinfo`, which lists the same descriptors.
  const readable = [resolve(dirname(program), '..', '..'), ...(process.platform === 'linux' ? ['/proc/self/fdinfo'] : [])];
  return [...PERMISSION, ...readable.map(path => `--allow-fs-read=${path}`), program];
}

export class WorkerHost {
  private child: ChildProcess | undefined;
  private readonly nonce = randomBytes(32).toString('hex');
  private readonly pending = new Map<string, WorkerMethod>();
  private sent = 0;
  private received = 0;
  private buffered = Buffer.alloc(0);
  private stopping = false;
  private forced = false;
  private abandoned: WorkerExit | undefined;
  /** How the tree ended while the worker lived (#1211), if it did: the reason for a worker that then lost its session. */
  private treeEnded: WorkerExit | undefined;
  private killingTree = false;
  private treeProcess: ChildProcess | undefined;

  /** `onReady` gets the worker's pid once it holds the workspace and listens. A provider that failed meanwhile does
   * not change that: the application serves its status and repair routes with typed blocks. `treeProgram` is the tree's
   * program, run with this process's own Node (`TREE_PROGRAM` in production). */
  constructor(private readonly spec: WorkerSpec, private readonly onReady: (pid: number) => void, private readonly treeProgram?: string) {}

  /** Start the worker and resolve when it is gone and its process group is empty of survivors. Call once. */
  run(): Promise<WorkerExit> {
    if (this.child) throw new Error('the worker was already started');
    return new Promise(resolve => {
      const launch = workerLaunch(this.spec, process.pid);
      // `detached` makes the worker the leader of its own session and group: a terminal's Ctrl-C reaches only
      // this process, and the whole group can be killed without touching anything else.
      const stdio = this.treeProgram ? ['pipe', 'pipe', 'inherit', LAUNCH_FD, 'pipe', 'pipe'] as const : ['pipe', 'pipe', 'inherit', LAUNCH_FD] as const;
      const child = this.child = spawn(launch.command, launch.args, { cwd: launch.cwd, env: launch.env, detached: true, stdio: [...stdio] });
      // Only the worker keeps the launch record's read end.
      closeSync(LAUNCH_FD);
      child.once('error', () => { if (child.pid === undefined) resolve({ code: EXIT.spawnFailed, reason: 'worker_not_started' }); });
      // A worker that is already gone reports itself through `exit`; a write to it is not a second failure.
      child.stdin!.on('error', () => {});
      child.stdout!.on('error', () => {});
      child.stdout!.on('data', (chunk: Buffer) => this.read(chunk));
      child.once('exit', (code, signal) => {
        // Anything the worker left in its group dies with it. This runs in the same turn that learned of the exit.
        this.killGroup();
        for (const stream of child.stdio) stream?.destroy();
        // Whatever the tree is doing (a plugin may block forever), its group is killed and reaped now, and this
        // process then exits with the worker's code. The outcome is read once the tree is reaped, so a tree that
        // ended by itself (which is why a worker loses its session) is reported however the two exits interleave.
        const tree = this.treeProcess;
        if (tree?.pid === undefined || tree.exitCode !== null || tree.signalCode !== null) {
          resolve(this.outcome(code, signal));
          return;
        }
        tree.once('exit', () => { resolve(this.outcome(code, signal)); });
        this.killingTree = true;
        this.killTree();
      });
      if (child.pid !== undefined) {
        this.send('worker.hello');
        if (this.treeProgram) this.serveTree(child, this.treeProgram);
      }
    });
  }

  /** Start the tree with the other ends of the worker's channel, then let go of them: only the worker and the tree
   * hold the channel, so either one's end is the other's end of input. A tree that ends while the worker lives is
   * the worker's to judge, from its channel: a session it had admitted is lost (the worker stops, 77, and this
   * process ends with `treeLost` and why the tree ended), and a tree that never answered a hello did not start
   * (Cordis stays blocked and the worker keeps serving management, settings and repair, with no restart loop). */
  private serveTree(child: ChildProcess, program: string): void {
    const streams = child.stdio as unknown as readonly ({ destroy(): void } | null | undefined)[];
    const toWorker = streams[TREE_FDS.toWorker]!, fromWorker = streams[TREE_FDS.fromWorker]!;
    const env: Record<string, string> = {};
    for (const name of TREE_ENV) { const value = process.env[name]; if (value !== undefined) env[name] = value; }
    let tree: ChildProcess;
    try {
      // Closed: this Node, one fixed program under the permission model, no shell, the root as its directory, the
      // closed environment, stdin on /dev/null, stdout and stderr on this process's stderr, and the channel on 3
      // (from the worker) and 4 (to it), apart from stdio so that nothing printed reaches it. The tree closes
      // anything else inherited before a plugin loads.
      tree = this.treeProcess = spawn(process.execPath, treeArgv(program), { cwd: '/', env, detached: true,
        stdio: ['ignore', 2, 'inherit', fromWorker as never, toWorker as never] });
    } catch {
      // No tree: the worker sees its channel end before any hello is answered (a tree that did not start).
      this.treeEnded = { code: EXIT.treeLost, reason: 'plugin_tree_crashed' };
      return;
    } finally {
      toWorker.destroy();
      fromWorker.destroy();
    }
    tree.once('error', () => { if (tree.pid === undefined) this.treeEnded ??= { code: EXIT.treeLost, reason: 'plugin_tree_crashed' }; });
    tree.once('exit', (code, signal) => {
      // Nothing is signalled now: Node has reaped the tree, so its number may already name another process or
      // group (treeKillTargets). Its group was the tree alone: under the permission model it starts no process.
      // A stop that is already under way, a tree whose channel ended and this process's own kill after the worker
      // exited have nothing to report: the worker's own exit says how it went.
      if (this.stopping || code === 0 || (this.killingTree && signal === 'SIGKILL')) return;
      this.treeEnded ??= { code: EXIT.treeLost, reason: code === TREE_FENCED ? 'plugin_tree_lost' : 'plugin_tree_crashed' };
    });
  }

  /** Kill the tree's group and the tree, only while it is unreaped (`treeKillTargets`). */
  private killTree(): void {
    for (const target of treeKillTargets(this.treeProcess)) {
      try { process.kill(target, 'SIGKILL'); } catch { /* ESRCH: already gone. */ }
    }
  }

  private workerAlive(): boolean {
    return this.child !== undefined && this.child.exitCode === null && this.child.signalCode === null;
  }

  /** Ask for the orderly stop, once. Safe at any time after `run`: the frame waits behind `hello` until the worker
   * serves, so a stop during startup is neither lost nor able to interrupt a half-done activation. */
  stop(): void {
    if (this.stopping) return;
    this.stopping = true;
    if (this.child?.pid !== undefined) this.send('worker.shutdown');
  }

  /** This process failed outside the tree. The worker is told by parent loss and stops in order, and this process
   * ends with `reason` once it has gone. Returns false when no worker was started: the caller ends now. A worker
   * that already exited reports itself through `run`. */
  failed(reason: string, code: number): boolean {
    if (this.child === undefined) return false;
    if (this.workerAlive()) this.abandon(reason, code);
    return true;
  }

  /** The operator's explicit second interrupt: kill the worker and its group now. */
  force(): void {
    this.forced = true;
    if (this.child?.exitCode === null && this.child.signalCode === null) this.killGroup();
  }

  private killGroup(): void {
    // Unlike the tree, this group is signalled after the reap. Survivors keep its group id reserved (a pid is not
    // reused while its group has members); with none left -pid normally gets ESRCH. A narrow pid-reuse window
    // remains if the id is reused between the reap and this call.
    const pid = this.child?.pid;
    if (pid === undefined) return;
    try { process.kill(-pid, 'SIGKILL'); } catch { /* ESRCH: the group is already empty. */ }
  }

  private outcome(code: number | null, signal: NodeJS.Signals | null): WorkerExit {
    // An abandonment (a bad worker frame, an unrecorded ready, this process failing) always explains the exit.
    if (this.abandoned) return this.abandoned;
    // The worker stopped because it lost its session on the tree: why the tree ended, when this process saw it.
    if (signal === null && code === WORKER_TREE_LOST) return this.treeEnded ?? { code: EXIT.treeLost, reason: 'plugin_tree_lost' };
    if (signal !== null) return { code: 128 + constants.signals[signal], reason: this.forced ? 'worker_force_killed' : 'worker_killed' };
    if (code !== 0) return { code: code ?? EXIT.workerLost, reason: 'worker_failed' };
    // Exit 0 is a clean stop only when this process asked for it.
    return this.stopping ? { code: EXIT.stopped, reason: 'stopped' } : { code: EXIT.workerLost, reason: 'worker_stopped_unasked' };
  }

  private send(method: WorkerMethod): void {
    const seq = ++this.sent;
    const request_id = `m${seq}`;
    this.pending.set(request_id, method);
    const data = Buffer.from(JSON.stringify({ protocol: 1, boot_nonce: this.nonce, request_id, seq, kind: 'request', method, payload: {} }));
    const header = Buffer.alloc(4);
    header.writeUInt32BE(data.length);
    this.child!.stdin!.write(Buffer.concat([header, data]));
  }

  private read(chunk: Buffer): void {
    if (this.abandoned) return;
    this.buffered = Buffer.concat([this.buffered, chunk]);
    try {
      while (this.buffered.length >= 4) {
        const length = this.buffered.readUInt32BE(0);
        if (length < 1 || length > MAX_FRAME) throw new ProtocolError('frame size exceeded');
        if (this.buffered.length < 4 + length) return;
        const body = this.buffered.subarray(4, 4 + length);
        this.buffered = this.buffered.subarray(4 + length);
        this.accept(decodeJson(body));
      }
    } catch { this.abandon('worker_frame_invalid', EXIT.protocol); }
  }

  /** Closing its stdin is parent loss to the worker: it stops in order and releases the workspace. */
  private abandon(reason: string, code: number): void {
    this.abandoned ??= { code, reason };
    this.child!.stdin!.destroy();
  }

  private accept(value: Json): void {
    const frame = closed(value, FRAME_FIELDS);
    const method = this.pending.get(String(frame.request_id));
    if (frame.protocol !== 1 || frame.kind !== 'response' || frame.boot_nonce !== this.nonce || frame.seq !== this.received + 1 || method === undefined || frame.method !== method) throw new ProtocolError('unexpected worker frame');
    this.received++;
    this.pending.delete(String(frame.request_id));
    const payload = frame.payload as Record<string, Json>;
    if (method === 'worker.shutdown') {
      if (payload?.state !== 'stopped' || payload.workspace_lock !== 'released') throw new ProtocolError('invalid shutdown answer');
      return;
    }
    const pid = integer(payload?.pid, 2);
    if (payload.state !== 'ready' || payload.workspace_lock !== 'held' || typeof payload.mandatory_ready !== 'boolean' || pid !== this.child!.pid) throw new ProtocolError('worker is not ready');
    // Not a frame error: the worker is fine, but nobody could learn that it is ready.
    try { this.onReady(pid); } catch { this.abandon('ready_not_recorded', EXIT.spawnFailed); }
  }
}
