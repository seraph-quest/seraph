/** The Python worker process of the managed entry (#1210, design #1026 §1).
 *
 * ADR-036 §1 keeps the provider-worker host in the composition bootstrap, so this is bootstrap code and not a
 * transferable plugin. It starts exactly one worker (backend/src/runtime_plugins/worker_entry.py), in its own
 * process group and with a closed argv and environment, and never starts a second one: losing the worker ends
 * the managed entry, and a restart is a fresh start. It reads no setting and no secret. The launch record
 * (the backend's environment) is a pipe on descriptor 3 that only the worker reads. */
import { spawn, type ChildProcess } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { closeSync } from 'node:fs';
import { constants } from 'node:os';
import { closed, decodeJson, integer, MAX_FRAME, ProtocolError, type Json } from './protocol.js';

/** Mirror of worker_entry.WORKER_BOOTSTRAP: the worker refuses any other program. */
export const WORKER_BOOTSTRAP = "import runpy,sys\nsys.path.insert(0,sys.argv[1])\nrunpy.run_module('src.runtime_plugins.worker',run_name='__main__',alter_sys=True)\n";
/** Where the launcher leaves the launch record. */
export const LAUNCH_FD = 3;
/** Exits of the managed entry itself; every other code is the worker's own (worker_entry.EXIT_CODES). */
export const EXIT = Object.freeze({ stopped: 0, refused: 64, protocol: 65, spawnFailed: 70, workerLost: 71 });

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

  /** `onReady` gets the worker's pid once it holds the workspace and listens. A provider that failed meanwhile does
   * not change that: the application serves its status and repair routes with typed blocks. */
  constructor(private readonly spec: WorkerSpec, private readonly onReady: (pid: number) => void) {}

  /** Start the worker and resolve when it is gone and its process group is empty of survivors. Call once. */
  run(): Promise<WorkerExit> {
    if (this.child) throw new Error('the worker was already started');
    return new Promise(resolve => {
      const launch = workerLaunch(this.spec, process.pid);
      // `detached` makes the worker the leader of its own session and group: a terminal's Ctrl-C reaches only
      // this process, and the whole group can be killed without touching anything else.
      const child = this.child = spawn(launch.command, launch.args, { cwd: launch.cwd, env: launch.env, detached: true, stdio: ['pipe', 'pipe', 'inherit', LAUNCH_FD] });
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
        child.stdin!.destroy();
        child.stdout!.destroy();
        resolve(this.outcome(code, signal));
      });
      if (child.pid !== undefined) this.send('worker.hello');
    });
  }

  /** Ask for the orderly stop, once. Safe at any time after `run`: the frame waits behind `hello` until the worker
   * serves, so a stop during startup is neither lost nor able to interrupt a half-done activation. */
  stop(): void {
    if (this.stopping) return;
    this.stopping = true;
    if (this.child?.pid !== undefined) this.send('worker.shutdown');
  }

  /** The operator's explicit second interrupt: kill the worker and its group now. */
  force(): void {
    this.forced = true;
    if (this.child?.exitCode === null && this.child.signalCode === null) this.killGroup();
  }

  private killGroup(): void {
    const pid = this.child?.pid;
    if (pid === undefined) return;
    try { process.kill(-pid, 'SIGKILL'); } catch { /* ESRCH: the group is already empty. */ }
  }

  private outcome(code: number | null, signal: NodeJS.Signals | null): WorkerExit {
    if (this.abandoned) return this.abandoned;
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
