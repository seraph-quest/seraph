/** #1211: the plugin tree that the supervisor serves on one channel, session after session. */
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import test from 'node:test';
import { PassThrough } from 'node:stream';
import { serveTree, scopeCandidates } from '../src/bootstrap.js';
import { packageIdentity, PACKAGE_ROOT } from '../src/composition.js';
import { encodeFrame, readFrames, type Frame, type Method } from '../src/protocol.js';

type Identity = ReturnType<typeof packageIdentity>;
const request = (identity: Identity, nonce: string, seq: number, method: Method): Frame => ({
  protocol: 1, boot_nonce: nonce, request_id: `r-${seq}`, seq, kind: 'request', method, invocation_ref: null,
  composition_epoch: null, composition_digest: identity.composition_digest, package_digest: identity.package_digest,
  deadline_at: Date.now() + 4_000, payload: {},
});

test('one channel serves successive sessions, each from hello to shutdown, in any reviewed scope', async () => {
  const input = new PassThrough(), output = new PassThrough();
  const served = serveTree(input, output);
  const answers = readFrames(output)[Symbol.asyncIterator]();
  // The full profile, then a headless one: the hello names its scope by digest.
  for (const dropped of [[], ['seraph-cockpit', 'seraph-edge', 'seraph-coach']]) {
    const identity = packageIdentity(PACKAGE_ROOT, dropped);
    const nonce = randomBytes(32).toString('hex');
    input.write(encodeFrame(request(identity, nonce, 1, 'bootstrap.hello')));
    const ready = (await answers.next()).value as Frame;
    assert.equal(ready.method, 'runtime.ready');
    assert.equal(ready.seq, 1);
    assert.equal(ready.boot_nonce, nonce);
    const plugins = ready.payload.plugins as { id: string; state: string }[];
    const coach = plugins.find(({ id }) => id === 'seraph.coach.v1');
    assert.equal(coach?.state, dropped.includes('seraph-coach') ? undefined : 'ready');
    input.write(encodeFrame(request(identity, nonce, 2, 'runtime.shutdown')));
    const stopped = (await answers.next()).value as Frame;
    assert.equal(stopped.method, 'runtime.shutdown');
    assert.equal(stopped.payload.cordis_disposal, 'confirmed');
  }
  // The worker closing its end is the end of the channel, never a failure of the tree.
  input.end();
  await served;
});

test('a hello that names no reviewed scope fences the tree', async () => {
  const input = new PassThrough(), output = new PassThrough();
  const fences: boolean[] = [];
  const served = serveTree(input, output, undefined, false, () => { fences.push(input.destroyed && output.destroyed); });
  const identity = { ...packageIdentity(PACKAGE_ROOT, []), composition_digest: 'b'.repeat(64) };
  input.write(encodeFrame(request(identity, 'a'.repeat(64), 1, 'bootstrap.hello')));
  await assert.rejects(served, /identity/);
  // Refused before the session began, the tree still closes both directions, and then tells its caller once.
  assert.ok(input.destroyed && output.destroyed);
  assert.deepEqual(fences, [true]);
});

test('a session repeats no hello and a fenced tree closes its output at once', async () => {
  const input = new PassThrough(), output = new PassThrough();
  const fences: boolean[] = [];
  const served = serveTree(input, output, undefined, false, () => { fences.push(input.destroyed && output.destroyed); });
  const identity = packageIdentity(PACKAGE_ROOT, []);
  const nonce = 'a'.repeat(64);
  input.write(encodeFrame(request(identity, nonce, 1, 'bootstrap.hello')));
  const answers = readFrames(output)[Symbol.asyncIterator]();
  assert.equal(((await answers.next()).value as Frame).method, 'runtime.ready');
  input.write(encodeFrame(request(identity, nonce, 2, 'bootstrap.hello')));
  await assert.rejects(served, /repeated hello/);
  assert.equal(output.destroyed, true);
  // The session's fence and the tree's own both tell the caller, each after closing both directions.
  assert.ok(fences.length >= 1 && fences.every(Boolean));
});

test('every droppable-bundle scope is a candidate, the full profile first', () => {
  const scopes = scopeCandidates();
  assert.equal(scopes.length, 16);
  assert.deepEqual(scopes[0], []);
  assert.equal(new Set(scopes.map(scope => scope.join())).size, 16);
  assert.ok(scopes.some(scope => scope.join() === "seraph-coach"));
});
