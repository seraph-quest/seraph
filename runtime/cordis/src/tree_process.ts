/** The plugin tree's process (#1211).
 *
 * The managed supervisor (`worker_host.ts`) starts this program as its only other child, in a process group of its
 * own, with the closed environment (`LANG`, `TZ`), a fixed argv and `/` as its directory, and hands it the tree's
 * ends of the worker's channel as its stdin (frames from the worker) and stdout (frames to the worker), as the old
 * Cordis child had them: a process a plugin starts with its own stdio (the default) never gets the channel, and
 * `console` writes to stderr, so a stray log line cannot corrupt the channel.
 *
 * It ignores the stop signals: its only ends are its channel ending and the supervisor's SIGKILL, so a stop that
 * signals every process (`local down`) still stops the worker first, in order. On Linux it closes every other
 * descriptor it inherited before any plugin code loads. It then serves every session the channel carries
 * (`serveTree`) and exits 0 when the worker closes the channel, or `TREE_FENCED` when the tree fenced it. A plugin
 * that throws outside any call ends it with Node's own failure exit (1). A plugin that blocks (a busy loop, or a
 * native call that never returns) blocks only this process: when the worker exits, the supervisor kills it and exits
 * with the worker's code. */
import { Console } from 'node:console';
import { closeSync, readdirSync, readFileSync } from 'node:fs';

/** The tree fenced the channel: the supervisor reports `plugin_tree_lost` (mirrored in `worker_host.ts`). */
export const TREE_FENCED = 2;
const KEPT = new Set([0, 1, 2]);
const O_CLOEXEC = 0o2000000;

/** Close what was inherited beyond stdio. Node's own descriptors are all close-on-exec, and an inherited one never
 * is, so on Linux each open descriptor's flags tell them apart. Node cannot read those flags on macOS, so there a
 * descriptor the supervisor itself inherited (from the operator's shell) stays open in the tree too. */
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
  for (const signal of ['SIGTERM', 'SIGINT', 'SIGHUP'] as const) process.on(signal, () => {});
  closeInherited();
  globalThis.console = new Console({ stdout: process.stderr, stderr: process.stderr });
  // Loaded only now: no plugin code runs while an inherited descriptor is open.
  const { serveTree } = await import('./bootstrap.js');
  // A worker that is gone is the end of the channel, seen by `serveTree` as the end of its input.
  process.stdout.on('error', () => {});
  // A fence ends the process at once: Node never closes stdio when its streams are destroyed, and the worker must
  // see its channel end now, not after the plugins' cleanup. The supervisor kills and reaps what is left.
  const fenced = (): never => process.exit(TREE_FENCED);
  serveTree(process.stdin, process.stdout, undefined, false, fenced).then(() => { process.exit(0); }, fenced);
}
