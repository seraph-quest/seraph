/** The plugin tree's process (#1211).
 *
 * The managed supervisor (`worker_host.ts`) starts this program as its only other child, in a process group of its
 * own, with the closed environment (`LANG`, `TZ`), a fixed argv and `/` as its directory, and hands it the tree's
 * ends of the worker's channel on descriptors of their own: 3 (frames from the worker) and 4 (frames to the worker).
 * Its stdin is `/dev/null` and its stdout is the supervisor's stderr, so nothing a plugin or a library prints, by
 * `console`, `process.stdout` or a raw write to descriptor 1, can reach the channel.
 *
 * It ignores the stop signals: its only ends are its channel ending and the supervisor's SIGKILL, so a stop that
 * signals every process (`local down`) still stops the worker first, in order. On Linux it closes every other
 * descriptor it inherited before any plugin code loads. It then serves every session the channel carries
 * (`serveTree`) and exits 0 when the worker closes the channel, or `TREE_FENCED` when the tree fenced it. A plugin
 * that throws outside any call ends it with Node's own failure exit (1). A plugin that blocks (a busy loop, or a
 * native call that never returns) blocks only this process: when the worker exits, the supervisor kills it and exits
 * with the worker's code. */
import { closeSync, readdirSync, readFileSync } from 'node:fs';
import { Socket } from 'node:net';

/** The tree fenced the channel: the supervisor reports `plugin_tree_lost` (mirrored in `worker_host.ts`). */
export const TREE_FENCED = 2;
/** The tree's ends of the worker's channel (worker_host.ts passes them in this order). */
export const TREE_CHANNEL_FDS = Object.freeze({ fromWorker: 3, toWorker: 4 });
const KEPT = new Set([0, 1, 2, TREE_CHANNEL_FDS.fromWorker, TREE_CHANNEL_FDS.toWorker]);
const O_CLOEXEC = 0o2000000;

/** Close what was inherited beyond stdio and the channel. Node's own descriptors are all close-on-exec, and an inherited one never
 * is, so on Linux each open descriptor's flags tell them apart. Node cannot read those flags on macOS, so there a
 * descriptor the supervisor itself inherited (from the operator's shell) stays open in the tree too. */
export function closeInherited(): void {
  if (process.platform !== 'linux') return;
  for (const name of readdirSync('/proc/self/fdinfo')) {
    const fd = Number(name);
    if (KEPT.has(fd)) continue;
    let info: string;
    try { info = readFileSync(`/proc/self/fdinfo/${fd}`, 'utf8'); } catch { continue; } // the listing's own descriptor
    const flags = /^flags:\s*([0-7]+)$/m.exec(info)?.[1];
    if (flags !== undefined && (parseInt(flags, 8) & O_CLOEXEC) === 0) closeSync(fd);
  }
}

if (process.argv[1] !== undefined && import.meta.filename === process.argv[1]) {
  for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP'] as const) process.on(signal, () => {});
  closeInherited();
  // Loaded only now: no plugin code runs while an inherited descriptor is open.
  const { serveTree } = await import('./bootstrap.js');
  const input = new Socket({ fd: TREE_CHANNEL_FDS.fromWorker, readable: true, writable: false });
  const output = new Socket({ fd: TREE_CHANNEL_FDS.toWorker, readable: false, writable: true });
  // A worker that is gone is the end of the channel, seen by `serveTree` as the end of its input.
  output.on('error', () => {});
  // A fence ends the process at once: the worker sees its channel end now, not after the plugins' cleanup (which a
  // plugin that never settles could hold forever). The supervisor kills and reaps what is left.
  const fenced = (): never => process.exit(TREE_FENCED);
  serveTree(input, output, undefined, false, fenced).then(() => { process.exit(0); }, fenced);
}
