/** The plugin tree: a trusted finite two-way channel; native state and execution remain Python-owned.
 *
 * The managed supervisor (`managed.ts`, #1211) runs the tree as its only other child (`tree_process.ts`), which
 * serves its one worker on its stdin and stdout. Run as a program, this file serves one session on stdin and stdout
 * and then exits; only the `cli.py probe` diagnostic and the tests start it that way.
 *
 * One channel carries successive sessions. A session starts with `bootstrap.hello` at sequence 1 and a fresh boot
 * nonce, composes a fresh tree, and ends with `runtime.shutdown`; the next hello may then start the next session
 * (the #1344 maintenance restart). A plugin that does not start answers the hello with `blocked`; that session admits
 * nothing and ends at the worker's shutdown like any other. Anything else that breaks the protocol fences the tree:
 * both directions close at once and `serveTree` rejects; the worker sees its channel end and stops, and the
 * supervisor ends after it. */
import type { Readable, Writable } from 'node:stream';
import { Composition, DROPPABLE_BUNDLES, packageIdentity, PACKAGE_ROOT, parseDropped } from './composition.js';
import { InputEnded, MAX_PENDING, ProtocolError, readFrames, writeFrame, validateFacadeRequest, validateIncomingDeadline, validateProviderReport, type FacadeActivate, type Frame, type Json, type Method } from './protocol.js';
import { isServiceMethod, validateInput, validateResult, type Input, type ServiceMethod } from './contracts/methods.js';
import type { ScopedRequestClient } from './contracts/client.js';
import { Resources } from './resources.js';
import { hostProviderReports } from './plugins/state/index.js';
import { facadeActivations } from './plugins/proxy.js';

type Identity = ReturnType<typeof packageIdentity>;
interface Pending { frame: Frame; resolve(value: unknown): void; reject(error: Error): void; }

export function assertSupportedNode(): void {
  const [major, minor] = process.versions.node.split(".").map(Number);
  if (!((major === 22 && (minor ?? 0) >= 12) || major === 24)) throw new ProtocolError("unsupported Node");
}

/** Every scope a booted profile may select, in table order: each subset of the droppable bundles. */
export function scopeCandidates(): string[][] {
  const bundles = Object.keys(DROPPABLE_BUNDLES);
  return Array.from({ length: 2 ** bundles.length }, (_, mask) => bundles.filter((_, index) => mask & (1 << index)));
}

/** Serve sessions until the input ends, or after the first one when `once` (resolves), or until the tree is fenced (rejects).
 *
 * `scopes` are the compositions a hello may name. The worker picks one by its composition digest, so the frames
 * stay as they are and the tree never reads a setting; a digest that names no candidate fences the tree. The
 * identities are read once, at the start: they describe the code this process loaded. `fenced` runs when the tree
 * fences, after both streams are destroyed: a caller whose streams are its stdio, which destroying does not close,
 * ends the process there (`tree_process.ts`). */
export async function serveTree(input: Readable, output: Writable, scopes: readonly (readonly string[])[] = scopeCandidates(), once = false, fenced?: () => void): Promise<void> {
  assertSupportedNode();
  const identities = new Map<string, Identity>();
  for (const dropped of scopes) { const identity = packageIdentity(PACKAGE_ROOT, dropped); identities.set(identity.composition_digest, identity); }
  const channel = new Resources();
  channel.track("owned-input", () => { input.destroy(); });
  const frames = readFrames(input)[Symbol.asyncIterator]();
  // A fenced tree closes both directions at once, so its worker learns at its next read, not after cleanup.
  const closeBoth = (): void => { input.destroy(); output.destroy(); fenced?.(); };
  try {
    while (await serveSession(frames, output, identities, closeBoth) && !once) { /* the next session */ }
  } catch (error) {
    // Also a failure before the session's own fence exists: a malformed first frame or an unknown hello.
    closeBoth();
    throw error;
  } finally {
    await channel.dispose();
  }
}

/** One session. Resolves true after a clean `runtime.shutdown` and false when the input ended. */
async function serveSession(frames: AsyncIterator<Frame>, output: Writable, identities: ReadonlyMap<string, Identity>, closeInput: () => void): Promise<boolean> {
  // The worker's end closing is the end of the channel, never a failure of the tree.
  const next = async (): Promise<IteratorResult<Frame>> => {
    try { return await frames.next(); } catch (error) { if (error instanceof InputEnded) return { done: true, value: undefined }; throw error; }
  };
  const first = await next();
  if (first.done) return false;
  const hello = first.value;
  const identity = identities.get(hello.composition_digest);
  // Nothing of an earlier session survives into this one.
  hostProviderReports.clear();
  facadeActivations.clear();
  if (identity === undefined || hello.package_digest !== identity.package_digest) throw new ProtocolError("frame identity or deadline mismatch");
  const composition = new Composition(identity.profile, identity.plugin_digests);
  const pipes = new Resources();
  const pending = new Map<string, Pending>();
  const scopes = new Map<string, { frame: Frame; active: boolean; done: Promise<void> }>();
  let nonce: string | undefined, inboundSeq = 0, outboundSeq = 0;
  let quiescing = false, shutDown = false, failure: Error | undefined;
  let writeQueue = Promise.resolve();
  const send = (frame: Frame): Promise<void> => {
    // Sequence assignment and pipe writes use one ordered queue in both directions.
    writeQueue = writeQueue.then(() => writeFrame(output, frame, pipes));
    return writeQueue;
  };
  const response = (request: Frame, method: Method, payload: Record<string, Json>) => send({ ...request, seq: ++outboundSeq, kind: "response", method, payload });
  const fence = (error: Error) => {
    failure ??= error; quiescing = true;
    for (const scope of scopes.values()) scope.active = false;
    for (const [id, item] of pending) { pending.delete(id); item.reject(error); void pipes.release(`service-${id}`).catch(() => {}); }
    closeInput();
  };
  const invoke = (incoming: Frame & { method: ServiceMethod }) => {
    if (pending.size + scopes.size >= MAX_PENDING || quiescing) return response(incoming, incoming.method, {status: "blocked", reason_code: quiescing ? "runtime_quiescing" : "bridge_capacity_exceeded", memory_status: "no_learning"});
    const scope = { frame: incoming, active: true, done: Promise.resolve() };
    const client: ScopedRequestClient = {
      isActive: () => scope.active && !quiescing && !failure && incoming.deadline_at > Date.now(),
      request: async <M extends ServiceMethod>(method: M, input: Input<M>) => {
        // Any finite service method may be requested; Python admits only methods in
        // the original invocation's reviewed closure and returns typed blocks otherwise.
        if (!client.isActive()) throw new ProtocolError("stale native service scope");
        if (pending.size + scopes.size >= MAX_PENDING) return {status: "blocked", reason_code: "bridge_capacity_exceeded", memory_status: "no_learning"};
        const seq = ++outboundSeq;
        // The callback keeps the original's invocation, epoch and deadline but names its own method.
        const request: Frame = { ...incoming, seq, request_id: `c-${seq}`, kind: "request", method, payload: validateInput(method, input) as unknown as Record<string, Json> };
        const result = new Promise<unknown>((resolve, reject) => {
          const timer = setTimeout(() => fence(new ProtocolError("native service acknowledgement expired")), Math.max(1, incoming.deadline_at - Date.now()));
          pipes.track(`service-${request.request_id}`, () => { clearTimeout(timer); });
          pending.set(request.request_id, { frame: request, resolve, reject });
        });
        // Attach a rejection observer before asynchronous pipe publication.
        void result.catch(() => {});
        try { await send(request); return await result; }
        catch (error) { fence(new ProtocolError("native service pipe failed")); throw error; }
      },
    };
    scopes.set(incoming.request_id, scope);
    scope.done = (async () => {
      try {
        const result = await composition.invoke(incoming.method, validateInput(incoming.method, incoming.payload), client);
        // A call that finished after the host quiesced the session is dropped, not a failure of the tree:
        // the host already stopped waiting for it (#1211).
        if (!client.isActive() && quiescing && !failure) return;
        if (!client.isActive()) throw new ProtocolError("service response scope expired");
        await response(incoming, incoming.method, result as unknown as Record<string, Json>);
      } finally { scope.active = false; scopes.delete(incoming.request_id); }
    })();
    void scope.done.catch(error => fence(error instanceof Error ? error : new ProtocolError("service failed")));
    return Promise.resolve();
  };
  try {
    for (let item: IteratorResult<Frame> = first; !item.done; item = await next()) {
      const frame = item.value;
      if (failure || frame.seq !== inboundSeq + 1 || frame.composition_digest !== identity.composition_digest || frame.package_digest !== identity.package_digest) throw new ProtocolError("frame identity or deadline mismatch");
      validateIncomingDeadline(frame);
      if (nonce === undefined) {
        if (frame.kind !== "request" || frame.method !== "bootstrap.hello" || frame.seq !== 1) throw new ProtocolError("hello required");
        nonce = frame.boot_nonce;
      } else if (frame.boot_nonce !== nonce || frame.method === "bootstrap.hello") throw new ProtocolError("stale boot or repeated hello");
      inboundSeq = frame.seq;
      if (frame.kind === "response") {
        const item = pending.get(frame.request_id);
        if (!item || !isServiceMethod(frame.method)) throw new ProtocolError("unsolicited service response");
        const original = item.frame;
        if (frame.method !== original.method || frame.invocation_ref !== original.invocation_ref || frame.composition_epoch !== original.composition_epoch || frame.deadline_at !== original.deadline_at) throw new ProtocolError("service response binding mismatch");
        pending.delete(frame.request_id);
        await pipes.release(`service-${frame.request_id}`);
        item.resolve(validateResult(frame.method, frame.payload));
        continue;
      }
      if (frame.request_id !== `r-${frame.seq}`) throw new ProtocolError("request identity mismatch");
      if (isServiceMethod(frame.method)) { await invoke(frame as Frame & {method: ServiceMethod}); continue; }
      if (frame.method === "bootstrap.hello") {
        // A plugin that does not start is a blocked boot, not a broken channel: the answer says so, the session
        // admits nothing and ends in order at the worker's shutdown, and the worker keeps serving (#1211).
        let started = true;
        try { await composition.start(); } catch { started = false; quiescing = true; }
        await response(frame, "runtime.ready", { state: started ? "ready" : "blocked", plugins: composition.states() as unknown as Json });
      } else if (frame.method === "runtime.status") {
        composition.assertReady();
        await response(frame, frame.method, { state: quiescing ? "quiescing" : "ready", plugins: composition.states() as unknown as Json, resources_remaining: composition.resources.remaining });
      } else if (frame.method === "runtime.quiesce") {
        quiescing = true;
        for (const scope of scopes.values()) scope.active = false;
        await response(frame, frame.method, { state: "quiescing" });
      } else if (frame.method === "runtime.shutdown") {
        // Also the end of a boot whose plugins did not start.
        quiescing = true;
        if (pending.size || scopes.size) throw new ProtocolError("service cleanup not quiescent");
        const cleanup = await composition.dispose();
        await response(frame, frame.method, { state: "stopped", ...cleanup });
        shutDown = true; break;
      } else if (frame.method === "provider.readiness" || frame.method === "provider.quiesce") {
        // Python hosts the providers; the facades only record what it reports.
        const report = validateProviderReport(frame.payload, frame.method);
        hostProviderReports.record(report);
        await response(frame, frame.method, { domain: report.domain, state: frame.method === "provider.quiesce" ? "quiescing" : "recorded" });
      } else if (frame.method === "provider.activate") {
        // The facade decides: it activates only while it is composed and active
        // at exactly the reviewed digest the Cordis owner row names.
        const request = validateFacadeRequest(frame.payload, frame.method) as FacadeActivate;
        const digest = quiescing ? undefined : composition.facadeDigest(request.domain);
        const activated = digest !== undefined && digest === request.composition_digest;
        if (activated) facadeActivations.activate(request.domain, request.epoch);
        else facadeActivations.deactivate(request.domain, request.epoch);
        await response(frame, frame.method, { domain: request.domain, state: activated ? "activated" : "unavailable", epoch: request.epoch,
          plugin_digest: digest ?? null, reason_code: activated ? null : digest === undefined ? "facade_not_composed" : "facade_digest_mismatch" });
      } else if (frame.method === "provider.deactivate") {
        const request = validateFacadeRequest(frame.payload, frame.method);
        facadeActivations.deactivate(request.domain, request.epoch);
        await response(frame, frame.method, { domain: request.domain, state: "deactivated", epoch: request.epoch });
      } else if (frame.method === "invocation.cancel") {
        for (const scope of scopes.values()) if (scope.frame.invocation_ref === frame.invocation_ref) scope.active = false;
        // Local fencing is not positive physical cancellation of native work.
        await response(frame, frame.method, { cancelled: false });
      } else throw new ProtocolError("method unavailable");
    }
  } catch (error) {
    failure ??= error instanceof Error ? error : new ProtocolError("session failed");
    closeInput();
  } finally {
    for (const scope of scopes.values()) scope.active = false;
    for (const item of pending.values()) item.reject(new ProtocolError("owned pipe closed"));
    pending.clear();
    await Promise.allSettled([...scopes.values()].map(scope => scope.done));
    if (!shutDown) await composition.dispose();
    await pipes.dispose();
    hostProviderReports.clear();
    facadeActivations.clear();
    if (!failure && (!pipes.clean || !composition.resources.clean)) failure = new ProtocolError("cleanup unknown");
  }
  if (failure) throw failure;
  return shutDown;
}

/** The standalone program: one optional `--drop=` scope, served on stdin and stdout. */
async function main(): Promise<void> {
  // Standalone diagnostics never have a validated operator patch. Only the managed worker
  // may select an opt-in composition, through its private channel and validated digest.
  const dropped = parseDropped(process.argv.slice(2));
  if (!dropped.includes('seraph-coach')) dropped.push('seraph-coach');
  await serveTree(process.stdin, process.stdout, [dropped], true);
}

if (process.argv[1] !== undefined && import.meta.filename === process.argv[1]) {
  main().catch(() => {
    process.stderr.write("Cordis runtime fenced: protocol, package, or lifecycle failure\n");
    process.exitCode = 1; process.stdin.destroy();
  });
}
