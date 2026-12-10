/** The plugin tree's process (#1211).
 *
 * The managed supervisor (`worker_host.ts`) starts this program as its only other child, in a process group of its
 * own, with the closed environment (`LANG`, `TZ`), a fixed argv and `/` as its directory, and hands it the tree's
 * ends of the worker's channel as descriptors 4 (frames from the worker) and 5 (frames to the worker).
 *
 * Before any plugin code loads it closes every other descriptor it inherited, so the tree holds stdio and the
 * channel only. It then serves every session the channel carries (`serveTree`) and exits 0 when the worker closes
 * the channel, or `TREE_FENCED` when the tree fenced it. A plugin that throws outside any call ends it with Node's
 * own failure exit (1). A plugin that blocks (a busy loop, or a native call that never returns) blocks only this
 * process: when the worker exits, the supervisor kills it and exits with the worker's code. */
import { closeSync, readdirSync, readFileSync } from 'node:fs';
import { Socket } from 'node:net';

/** The tree's ends of the worker's channel. */
export const TREE_PROCESS_FDS = Object.freeze({ fromWorker: 4, toWorker: 5 });
/** The tree fenced the channel: the supervisor reports `plugin_tree_lost` (mirrored in `worker_host.ts`). */
export const TREE_FENCED = 2;
const KEPT = new Set([0, 1, 2, TREE_PROCESS_FDS.fromWorker, TREE_PROCESS_FDS.toWorker]);
const O_CLOEXEC = 0o2000000;

/** Close what was inherited beyond stdio and the channel. Node's own descriptors are all close-on-exec, and an
 * inherited one never is, so on Linux each open descriptor's flags tell them apart. Elsewhere (macOS, development
 * only) the supervisor holds nothing inheritable but the channel once the worker has its launch record. */
export function closeInherited(): void {
  if (process.platform !== 'linux') return;
  for (const name of readdirSync('/proc/self/fd')) {
    const fd = Number(name);
    if (KEPT.has(fd)) continue;
    let info: string;
    try { info = readFileSync(`/proc/self/fdinfo/${fd}`, 'utf8'); } catch { continue; } // the listing's own descriptor
    const flags = /^flags:\s*([0-7]+)$/m.exec(info)?.[1];
    if (flags !== undefined && (parseInt(flags, 8) & O_CLOEXEC) === 0) closeSync(fd);
  }
}

if (process.argv[1] !== undefined && import.meta.filename === process.argv[1]) {
  closeInherited();
  // Loaded only now: no plugin code runs while an inherited descriptor is open.
  const { serveTree } = await import('./bootstrap.js');
  const input = new Socket({ fd: TREE_PROCESS_FDS.fromWorker, readable: true, writable: false });
  const output = new Socket({ fd: TREE_PROCESS_FDS.toWorker, readable: false, writable: true });
  // A worker that is gone is the end of the channel, seen by `serveTree` as the end of its input.
  output.on('error', () => {});
  serveTree(input, output).then(() => { process.exit(0); }, () => { process.exit(TREE_FENCED); });
}
