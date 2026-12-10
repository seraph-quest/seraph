/** The plugin tree's thread inside the managed supervisor (#1211).
 *
 * The supervisor (`managed.ts`, `worker_host.ts`) starts this module as a `worker_threads` Worker, never as a
 * process, and relays the worker's channel to it: `data` and `end` arrive here, `data` and `close` go back. A plugin
 * that blocks this thread (a busy loop or a synchronous native call) cannot block the supervisor's own thread, which
 * keeps watching the worker; when the worker exits the supervisor exits too and this thread ends with it.
 *
 * `done` says the channel ended cleanly; `failed` says the tree fenced it. Anything thrown outside a call ends this
 * thread with an error, which the supervisor reports as `plugin_tree_crashed`. */
import { parentPort } from 'node:worker_threads';
import { PassThrough, Writable } from 'node:stream';
import { serveTree } from './bootstrap.js';

/** What the supervisor sends this thread, and what this thread answers. */
export type ToTree = { kind: 'data'; chunk: Uint8Array } | { kind: 'end' };
export type FromTree = { kind: 'data'; chunk: Uint8Array } | { kind: 'close' } | { kind: 'done' } | { kind: 'failed' };

const port = parentPort;
if (port !== null) {
  const send = (message: FromTree): void => { port.postMessage(message); };
  const input = new PassThrough();
  const output = new Writable({
    write(chunk: Buffer, _encoding, callback) { send({ kind: 'data', chunk }); callback(); },
    // The tree closes both directions at once when it fences: the supervisor closes the worker's descriptors.
    destroy(error, callback) { send({ kind: 'close' }); callback(error); },
  });
  port.on('message', (message: ToTree) => {
    if (input.destroyed || input.writableEnded) return;
    if (message.kind === 'data') input.write(Buffer.from(message.chunk));
    else input.end();
  });
  serveTree(input, output).then(() => { send({ kind: 'done' }); port.close(); }, () => { send({ kind: 'failed' }); port.close(); });
}
