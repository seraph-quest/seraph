import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { decodeJson, type Json } from '../src/protocol.js';
import { canonical, DROPPABLE_BUNDLES, parseDropped, scopeProfile, validateProfile } from '../src/composition.js';
import { parseArguments, unexpectedEnvironment } from '../src/managed.js';
import { treeKillTargets, WORKER_BOOTSTRAP, workerLaunch } from '../src/worker_host.js';

test('the supervisor accepts only its fixed argument list', () => {
  assert.deepEqual(parseArguments(['/py', '/backend', '-', 'stop']), { interpreter: '/py', backendRoot: '/backend', readyFile: null, hangup: 'stop' });
  assert.equal(parseArguments(['/py', '/backend', '/run/x.ready', 'ignore'])?.readyFile, '/run/x.ready');
  for (const args of [[], ['/py', '/backend', '-'], ['py', '/backend', '-', 'stop'], ['/py', 'backend', '-', 'stop'], ['/py', '/backend', 'x.ready', 'stop'], ['/py', '/backend', '-', 'go'], ['/py', '/backend', '-', 'stop', '']]) assert.equal(parseArguments(args), undefined);
});
test('any name beyond LANG and TZ is reported', () => {
  assert.deepEqual(unexpectedEnvironment(['LANG', 'TZ']), []);
  assert.deepEqual(unexpectedEnvironment(['TZ', 'WORKSPACE_DIR', 'NODE_OPTIONS']), ['NODE_OPTIONS', 'WORKSPACE_DIR']);
});
test('the worker inherits nothing: its argv and environment are literal', () => {
  const launch = workerLaunch({ interpreter: '/py', backendRoot: '/backend' }, 42);
  assert.deepEqual([launch.command, ...launch.args], ['/py', '-I', '-B', '-c', WORKER_BOOTSTRAP, '/backend']);
  assert.deepEqual(launch.env, { SERAPH_WORKER_PARENT_PID: '42', SERAPH_SETTINGS_ENV_FILE: '', SERAPH_WORKER_LAUNCH_FD: '3', PATH: '/usr/bin:/bin', LANG: 'C.UTF-8', TZ: 'UTC' });
});
test('a profile scope is closed and removes exactly the dropped bundles', () => {
  const profile = validateProfile(decodeJson(readFileSync('profile.json')));
  // The digest is taken over this text, so dropping nothing keeps it.
  const text = (value: unknown): string => canonical(value as Json);
  assert.equal(text(scopeProfile(profile, [])), text(profile));
  assert.deepEqual(parseDropped([]), []);
  const dropped = parseDropped(['--drop=seraph-cockpit,seraph-edge']);
  const removed = dropped.flatMap(bundle => DROPPABLE_BUNDLES[bundle]!);
  assert.deepEqual(scopeProfile(profile, dropped).plugins, profile.plugins.filter(spec => !removed.includes(spec.id)));
  for (const args of [['--drop='], ['--drop=seraph-trust'], ['--drop=constructor'], ['--drop=seraph-edge,seraph-cockpit'], ['--drop=seraph-edge,seraph-edge'], ['seraph-edge'], ['--drop=seraph-edge', '--drop=seraph-edge']]) assert.throws(() => parseDropped(args), /scope/);
});

test('the tree is signalled only while it is unreaped, never by a number that may have been reused (#1211)', () => {
  assert.deepEqual(treeKillTargets({ pid: 4242, exitCode: null, signalCode: null }), [-4242, 4242]);
  // Reaped: Node recorded how it ended, so its pid and group id are free for others.
  assert.deepEqual(treeKillTargets({ pid: 4242, exitCode: 0, signalCode: null }), []);
  assert.deepEqual(treeKillTargets({ pid: 4242, exitCode: 1, signalCode: null }), []);
  assert.deepEqual(treeKillTargets({ pid: 4242, exitCode: null, signalCode: 'SIGKILL' }), []);
  // Never started.
  assert.deepEqual(treeKillTargets({ pid: undefined, exitCode: null, signalCode: null }), []);
  assert.deepEqual(treeKillTargets(undefined), []);
  // The supervisor signals the tree through this rule only.
  const host = readFileSync(new URL('../../src/worker_host.ts', import.meta.url), 'utf8');
  assert.match(host, /for \(const target of treeKillTargets\(this\.treeProcess\)\)/);
});
