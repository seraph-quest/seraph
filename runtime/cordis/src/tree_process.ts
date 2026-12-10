/** The plugin tree's process (#1211).
 *
 * The managed supervisor (`worker_host.ts`) starts this program as its only other child, in a process group of its
 * own, with the closed environment (`LANG`, `TZ`) and a fixed argv, and hands it the tree's ends of the worker's
 * channel as descriptors 4 (frames from the worker) and 5 (frames to the worker). Nothing else is inherited.
 *
 * It serves every session the channel carries (`serveTree`) and exits 0 when the worker closes the channel, or
 * `TREE_FENCED` when the tree fenced it. A plugin that throws outside any call ends it with Node's own failure
 * exit. A plugin that blocks (a busy loop, or a native call that never returns) blocks only this process: when the
 * worker exits, the supervisor kills this process group and exits with the worker's code. */
import { Socket } from 'node:net';
import { serveTree } from './bootstrap.js';

/** The tree's ends of the worker's channel. */
export const TREE_PROCESS_FDS = Object.freeze({ fromWorker: 4, toWorker: 5 });
/** The tree fenced the channel: the supervisor reports `plugin_tree_lost`. */
export const TREE_FENCED = 2;

if (process.argv[1] !== undefined && import.meta.filename === process.argv[1]) {
  const input = new Socket({ fd: TREE_PROCESS_FDS.fromWorker, readable: true, writable: false });
  const output = new Socket({ fd: TREE_PROCESS_FDS.toWorker, readable: false, writable: true });
  // A worker that is gone is the end of the channel, seen by `serveTree` as the end of its input.
  output.on('error', () => {});
  serveTree(input, output).then(() => { process.exit(0); }, () => { process.exit(TREE_FENCED); });
}
