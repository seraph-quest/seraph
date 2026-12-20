import assert from 'node:assert/strict';
import test from 'node:test';
import { Context, FiberState, symbols } from 'cordis';
import { readFileSync } from 'node:fs';
import { Composition, MANDATORY_PLUGINS, validateProfile } from '../src/composition.js';
import { decodeJson, validateFacadeRequest, validateFrame, validateProviderReport } from '../src/protocol.js';
import { facadeActivations } from '../src/plugins/proxy.js';
import { hostProviderReports } from '../src/plugins/state/index.js';
import { invokeService, servicePlugins, SERVICE_KEYS } from '../src/plugins/index.js';
import { SERVICE_METHODS, validateInput, validateResult, type Input, type ServiceMethod } from '../src/contracts/methods.js';
import type { ScopedRequestClient } from '../src/contracts/client.js';
import { ref, digest } from '../src/contracts/schema.js';

const blocked = {status: 'blocked', reason_code: 'native_variant_not_supported', memory_status: 'no_learning'};
const profile = () => validateProfile(decodeJson(readFileSync(new URL('../../profile.json', import.meta.url))));
const input: Record<ServiceMethod, unknown> = {
  'authority.resolve': {}, 'goals.read': {},
  'tasks.admit': {request_ref:'native-1'}, 'tasks.inspect':{job_ref:'native-1'}, 'tasks.cancel':{job_ref:'native-1',expected_revision:1}, 'tasks.checkpoint':{checkpoint_ref:'native-1'}, 'tasks.settle':{outcome_ref:'native-1'},
  'capabilities.list':{cursor:null,limit:10}, 'capabilities.describe':{capability_id:'work.json-format.v1'}, 'capabilities.invoke':{request_ref:'native-1'}, 'inference.request':{request_ref:'native-1'},
  'memory.retrieve':{query_ref:'native-1',limit:10}, 'memory.propose':{request_ref:'native-1'}, 'memory.applyReviewed':{review_ref:'native-1'}, 'memory.forget':{request_ref:'native-1'},
  'artifacts.read':{artifact_ref:'native-1',max_bytes:4096,offset:0}, 'artifacts.stage':{request_ref:'native-1',content:null,content_digest:null}, 'artifacts.adopt':{request_ref:'native-1'}, 'audit.append':{event_ref:'native-1'},
  'research.buildPlan':{task_ref:'native-1'}, 'research.executeAccepted':{plan_ref:'native-1'},
  'conversation.accept':{turn_ref:'native-1'}, 'conversation.append':{message_ref:'native-1'}, 'conversation.read':{conversation_ref:'native-1',limit:10,before_message_ref:null}, 'conversation.cancel':{turn_ref:'native-1',expected_revision:1},
  'scheduler.register':{request_ref:'native-1'}, 'scheduler.disable':{schedule_ref:'native-1',expected_revision:1}, 'scheduler.dispatchDue':{limit:10},
  'connections.inspect':{connection_ref:'native-1'}, 'connections.invokeBoundAdapter':{operation_ref:'native-1'},
  'agent-loop.startTurn':{turn_ref:'native-1'}, 'agent-loop.cancelTurn':{turn_ref:'native-1',expected_revision:1}, 'agent-loop.inspectTurn':{turn_ref:'native-1'},
  'guardian.startTurn':{turn_ref:'native-1'}, 'delegation.startChild':{turn_ref:'native-1'}, 'board-workers.startTurn':{turn_ref:'native-1'},
  'source-extraction.extract':{artifact_ref:'native-1',acquisition_receipt_ref:'receipt-1',source_slot:0,first_line:1,last_line:3},
};
test('canonical refs and digests reject terminal line separators and preserve exact bounds', () => {
  for (const value of ['A', 'a'.repeat(128), 'AZaz09_.:-']) assert.equal(ref.parse(value), value);
  for (const value of ['a'.repeat(64), '0123456789abcdef'.repeat(4)]) assert.equal(digest.parse(value), value);
  for (const suffix of ['\n', '\r', '\u2028', '\u2029']) {
    assert.throws(() => ref.parse('native-1' + suffix), /canonical reference/);
    assert.throws(() => digest.parse('a'.repeat(64) + suffix), /service digest/);
    assert.throws(() => validateResult('artifacts.read', {status:'succeeded', memory_status:'no_learning', value:{artifact_ref:'native-1', digest:'a'.repeat(64) + suffix, size_bytes:2, content:'ok'}}), /service digest/);
  }
  for (const value of ['', 'a'.repeat(129), 'a/b', 'é', null, 1, true, [], {}, new String('native-1')]) assert.throws(() => ref.parse(value));
  for (const value of ['', 'a'.repeat(63), 'a'.repeat(65), 'A'.repeat(64), null, 1, true, [], {}, new String('a'.repeat(64))]) assert.throws(() => digest.parse(value));
});
test('real scoped proxies reject terminal reference separators before IPC and preserve composition readiness', async () => {
  const composition = new Composition(profile()); await composition.start();
  let contacts = 0;
  const client: ScopedRequestClient = {isActive:()=>true, request:async()=>{contacts++;return blocked;}};
  const states = composition.states();
  const remaining = composition.resources.remaining;
  try {
    const hostServices = SERVICE_KEYS.map(key => {
      const original = (composition.context.get(key) as unknown as Record<symbol, unknown>)[symbols.original];
      assert.ok(original !== null && original !== undefined, `${key} must have an original registered service`);
      return original;
    });
    for (const method of SERVICE_METHODS) {
      for (const [field, value] of Object.entries(input[method] as Record<string, unknown>)) {
        if (typeof value !== 'string') continue;
        for (const suffix of ['\n', '\r', '\u2028', '\u2029']) {
          const invalid = {...input[method] as object, [field]:value + suffix};
          await assert.rejects(composition.invoke(method, invalid as Input<typeof method>, client), /canonical reference/);
          assert.equal(contacts, 0, `${method}.${field} must not contact native IPC`);
          composition.assertReady();
          assert.deepEqual(composition.states(), states);
          assert.equal(composition.resources.remaining, remaining);
          for (const [index, key] of SERVICE_KEYS.entries()) {
            const original = (composition.context.get(key) as unknown as Record<symbol, unknown>)[symbols.original];
            assert.equal(original === hostServices[index], true, `${key} registered service must be unchanged`);
          }
        }
      }
    }
    assert.deepEqual(await composition.invoke('goals.read', {}, client), blocked);
    assert.equal(contacts, 1, 'unrelated valid work remains usable');
  } finally {
    assert.deepEqual(await composition.dispose(), {resources_remaining:0, cordis_disposal:'confirmed'});
  }
});
// Composed in Cordis (#1008, #1019, #1020): these read their staged input first and never forward themselves.
const COMPOSED = new Set<ServiceMethod>(['research.buildPlan', 'research.executeAccepted', 'source-extraction.extract', 'agent-loop.startTurn', 'guardian.startTurn', 'delegation.startChild', 'board-workers.startTurn']);
for (const method of SERVICE_METHODS) test(`real scoped Cordis provider forwards ${method} once and preserves native block`, async () => {
  const calls: unknown[] = [];
  const client: ScopedRequestClient = {isActive: () => true, request: async (name, value) => {calls.push([name,value]); return blocked;}};
  const context = new Context(); context.logger.bufferSize = 0;
  const fibers = await Promise.all(Object.values(servicePlugins(client)).map(plugin => context.plugin(plugin, {})));
  assert.equal(calls.length,0, 'constructors must have no native effects');
  assert.ok(fibers.every(fiber => fiber.state === FiberState.ACTIVE));
  assert.ok(SERVICE_KEYS.every(key => context.get(key)));
  assert.deepEqual(await invokeService(context, method, input[method] as Input<typeof method>), blocked);
  assert.deepEqual(calls, COMPOSED.has(method) ? [['artifacts.read',{artifact_ref:'native-1',max_bytes:65536,offset:0}]] : [[method,input[method]]]);
  await Promise.all(fibers.map(fiber => fiber.dispose()));
  assert.equal(context.registry.size,0);
  assert.ok(SERVICE_KEYS.every(key => !context.get(key)));
});
test('positive native projections preserve artifact readback and honest memory mutation statuses', () => {
  const sha = 'a'.repeat(64);
  assert.equal(validateResult('artifacts.read',{status:'succeeded',memory_status:'no_learning',value:{artifact_ref:'native-1',digest:sha,size_bytes:2,content:'ok'}}).status,'succeeded');
  assert.equal(validateResult('tasks.admit',{status:'succeeded',memory_status:'no_learning',value:{job_ref:'native-1',revision:1,state:'accepted',replayed:true}}).status,'succeeded');
  for (const [method, status] of [['memory.propose','proposal_only'],['memory.applyReviewed','reviewed_update'],['memory.forget','forgotten']] as const) {
    const value = method === 'memory.propose' ? {proposal_ref:'proposal-1',revision:1,state:'proposed'} : {record_ref:'memory-1',receipt_ref:'memory-receipt-1'};
    assert.equal(validateResult(method,{status:'succeeded',memory_status:status,value}).memory_status,status);
    assert.throws(() => validateResult(method,{status:'succeeded',memory_status:'no_learning',value}));
  }
});
test('memory evidence results use exact text digests and real receipt references', () => {
  const value = {records:[{record_ref:'memory-1',text:'',text_digest:'a'.repeat(64)}]};
  assert.equal(validateResult('memory.retrieve',{status:'succeeded',memory_status:'no_learning',value}).status,'succeeded');
  assert.throws(() => validateResult('memory.retrieve',{status:'succeeded',memory_status:'no_learning',value:{records:[{record_ref:'memory-1',text:'',revision:1}]}}));
  assert.throws(() => validateResult('memory.forget',{status:'succeeded',memory_status:'forgotten',value:{record_ref:'memory-1',revision:1}}));
});
test('closed requests deny client authority, URL/path/bytes, unsafe limits and asserted extraction provenance before native contact', () => {
  for (const method of SERVICE_METHODS) for (const field of ['root_id','goal_id','route','budget','deadline_at','composition_epoch','owner_kind','authority_mode']) assert.throws(() => validateInput(method,{...input[method] as object,[field]:'injected'}));
  for (const artifact_ref of ['/private/path','https://example.com','x'.repeat(129)]) assert.throws(() => validateInput('artifacts.read',{artifact_ref,max_bytes:1,offset:0}));
  for (const max_bytes of [0,65537,1.5,Number.MAX_SAFE_INTEGER+1]) assert.throws(() => validateInput('artifacts.read',{artifact_ref:'native-1',max_bytes,offset:0}));
  for (const offset of [-1,1048577,1.5]) assert.throws(() => validateInput('artifacts.read',{artifact_ref:'native-1',max_bytes:1,offset}));
  assert.throws(() => validateInput('source-extraction.extract',{...input['source-extraction.extract'] as object,raw_bytes:'secret'}));
  assert.throws(() => validateInput('source-extraction.extract',{...input['source-extraction.extract'] as object,first_line:4,last_line:3}));
  assert.throws(() => validateResult('source-extraction.extract',{status:'succeeded',memory_status:'no_learning',value:{artifact_ref:'native-1',input_digest:'a'.repeat(64),provider_digest:'b'.repeat(64),config_digest:'c'.repeat(64),evidence:[{source_ref:'source:0',text:'é'.repeat(2049)}]}}));
});
test('scope disposal and expiry fence retained providers and late native responses', async () => {
  const composition = new Composition(profile()); await composition.start();
  let active = true, release: ((value:unknown)=>void) | undefined;
  const client: ScopedRequestClient = {isActive:()=>active,request:()=>new Promise(resolve=>{release=resolve;})};
  const waiting = composition.invoke('goals.read',{},client);
  await new Promise(resolve=>setImmediate(resolve));
  active = false; release?.(blocked);
  await assert.rejects(waiting,/unavailable/);
  // Every reviewed plugin but the host, plus logger/lifecycle (derived, so appended plugins need no edit here).
  assert.equal(composition.resources.remaining,profile().plugins.length+1);
  await composition.dispose(); assert.equal(composition.resources.remaining,0);
});
test('concurrent scopes retain independent original request clients and register no ambient authority', async () => {
  const composition = new Composition(profile()); await composition.start();
  const calls:string[]=[];
  const make = (name:string):ScopedRequestClient=>({isActive:()=>true,request:async(method)=>{calls.push(`${name}:${method}`);return blocked;}});
  assert.deepEqual(await Promise.all([composition.invoke('goals.read',{},make('first')),composition.invoke('tasks.inspect',{job_ref:'job-2'},make('second'))]),[blocked,blocked]);
  assert.deepEqual(calls.sort(),['first:goals.read','second:tasks.inspect']);
  await assert.rejects(composition.context.seraphGoals.read({}),/unavailable/);
  await composition.dispose();
});
test('service frames require native scope/epoch and exact direction schemas', () => {
  const frame={protocol:1,boot_nonce:'a'.repeat(64),request_id:'r-1',seq:1,kind:'request',method:'goals.read',invocation_ref:'job-1',composition_epoch:1,composition_digest:'b'.repeat(64),package_digest:'c'.repeat(64),deadline_at:2000000000000,payload:{}};
  assert.equal(validateFrame(frame).method,'goals.read');
  for (const change of [{invocation_ref:null},{composition_epoch:null},{composition_epoch:0},{method:'service.invoke'},{payload:{goal_id:'forged'}}]) assert.throws(()=>validateFrame({...frame,...change} as never));
  assert.throws(()=>validateFrame({...frame,kind:'response',payload:{status:'succeeded',value:{},memory_status:'no_learning'}}));
});
test('retained disposed service cannot use a replacement registration as authority', async () => {
  const context = new Context(); context.logger.bufferSize = 0;
  let contacts = 0;
  const client: ScopedRequestClient = {isActive:()=>true,request:async()=>{contacts++;return blocked;}};
  const old = await context.plugin(servicePlugins(client)['seraph.goals.v1'],{});
  const retained = context.seraphGoals;
  await old.dispose();
  const replacement = await context.plugin(servicePlugins(client)['seraph.goals.v1'],{});
  await assert.rejects(retained.read({}),/unavailable/);
  assert.equal(contacts,0);
  assert.deepEqual(await context.seraphGoals.read({}),blocked);
  await replacement.dispose();
});
test('scoped providers return positive read job artifact readback projections without synthesizing outputs', async () => {
  const composition = new Composition(profile()); await composition.start();
  const sha = 'a'.repeat(64);
  const responses = {
    'goals.read': {goal_ref:'goal-1',revision:1,title:'Reviewed goal',description:'Private native projection'},
    'tasks.admit': {job_ref:'child-1',revision:1,state:'accepted',replayed:false},
    'artifacts.adopt': {artifact_ref:'artifact-1',digest:sha,size_bytes:2,receipt_ref:'readback-1'},
    'artifacts.read': {artifact_ref:'artifact-1',digest:sha,size_bytes:2,content:'ok'},
  };
  const calls: string[] = [];
  const client: ScopedRequestClient = {isActive:()=>true,request:async(method)=>{
    calls.push(method);
    assert.ok(Object.hasOwn(responses,method));
    return {status:'succeeded',memory_status:'no_learning',value:responses[method as keyof typeof responses]};
  }};
  const goal = await composition.invoke('goals.read',{},client);
  const job = await composition.invoke('tasks.admit',{request_ref:'native-candidate-1'},client);
  const artifact = await composition.invoke('artifacts.adopt',{request_ref:'native-readback-1'},client);
  const readback = await composition.invoke('artifacts.read',{artifact_ref:'artifact-1',max_bytes:2,offset:0},client);
  assert.equal(goal.status,'succeeded'); assert.equal(job.status,'succeeded'); assert.equal(artifact.status,'succeeded');
  assert.deepEqual(readback,{status:'succeeded',memory_status:'no_learning',value:responses['artifacts.read']});
  assert.deepEqual(calls,['goals.read','tasks.admit','artifacts.adopt','artifacts.read']);
  await composition.dispose();
});
test('closed per-plugin config, optional providers and per-plugin digests fail closed', async () => {
  const base = profile() as unknown as {plugins: Record<string, unknown>[]} & Record<string, unknown>;
  const variant = (plugins: Record<string, unknown>[]) => ({...base, plugins}) as unknown as Parameters<typeof validateProfile>[0];
  assert.throws(() => validateProfile(variant(base.plugins.map((p, i) => i === 3 ? {...p, config: {path: '/tmp'}} : p))), /configuration/);
  assert.throws(() => validateProfile(variant([...base.plugins].reverse())), /plugin/);
  assert.throws(() => validateProfile(variant([...base.plugins, base.plugins[1]!])), /plugin/);
  assert.throws(() => validateProfile(variant(base.plugins.slice(1))), /host/);
  assert.throws(() => validateProfile(variant([{...base.plugins[0]!, required: false}, ...base.plugins.slice(1)])), /host/);
  assert.throws(() => validateProfile(variant([...base.plugins, {id: 'seraph.unreviewed.v1', required: false, dependencies: [], config: {}}])), /plugin/);
  const optional = validateProfile(variant(base.plugins.filter(p => p.id !== 'seraph.research.v1')
    .map(p => p.id === 'seraph.memory.v1' ? {...p, required: false} : p)));
  const composition = new Composition(optional); await composition.start();
  let contacts = 0;
  const client: ScopedRequestClient = {isActive: () => true, request: async () => { contacts++; return blocked; }};
  try {
    composition.assertReady();
    assert.deepEqual(await composition.invoke('research.buildPlan', {task_ref: 'native-1'}, client),
      {status: 'blocked', reason_code: 'service_provider_not_composed', memory_status: 'no_learning'});
    assert.equal(contacts, 0, 'an absent provider never contacts the native owner');
    assert.deepEqual(await composition.invoke('memory.retrieve', {query_ref: 'native-1', limit: 1}, client), blocked);
    assert.equal(contacts, 1);
    const states = composition.states();
    assert.equal(states.length, optional.plugins.length);
    assert.ok(states.every(state => /^[0-9a-f]{64}$/.test(state.digest)));
    assert.equal(new Set(states.map(state => state.digest)).size, states.length);
  } finally {
    assert.deepEqual(await composition.dispose(), {resources_remaining: 0, cordis_disposal: 'confirmed'});
  }
});

test('governed services are composed only with their authority, task, artifact and audit owners', async () => {
  const base = profile() as unknown as {plugins: Record<string, unknown>[]} & Record<string, unknown>;
  // The audit owner is mandatory (#1024): a profile cannot remove it at all.
  assert.throws(() => validateProfile({...base, plugins: base.plugins.filter(p => p.id !== 'seraph.audit.v1')} as never), /required provider/);
  // Withdrawn optional governed providers stay unregistered and never contact the owner.
  const governed = new Set(['seraph.capabilities.v1', 'seraph.inference.v1', 'seraph.connections.v1']);
  const withoutGoverned = validateProfile({...base, plugins: base.plugins.filter(p => !governed.has(String(p.id)))} as never);
  const composition = new Composition(withoutGoverned); await composition.start();
  let contacts = 0;
  const client: ScopedRequestClient = {isActive: () => true, request: async () => { contacts++; return blocked; }};
  try {
    for (const [method, input] of [['capabilities.invoke', {request_ref: 'native-1'}], ['inference.request', {request_ref: 'native-1'}],
      ['connections.invokeBoundAdapter', {operation_ref: 'native-1'}]] as const) {
      assert.deepEqual(await composition.invoke(method, input as never, client),
        {status: 'blocked', reason_code: 'service_provider_not_composed', memory_status: 'no_learning'});
    }
    assert.equal(contacts, 0, 'a withdrawn governed provider never contacts the native owner');
  } finally { await composition.dispose(); }
});
test('state, authority and audit facades are mandatory with fixed dependencies (#1024)', () => {
  const base = profile() as unknown as {plugins: Record<string, unknown>[]} & Record<string, unknown>;
  const variant = (plugins: Record<string, unknown>[]) => ({...base, plugins}) as unknown as Parameters<typeof validateProfile>[0];
  assert.deepEqual(MANDATORY_PLUGINS, ['seraph.host-lifecycle@1.0.0', 'seraph.state.v1', 'seraph.authority.v1', 'seraph.audit.v1']);
  for (const id of ['seraph.state.v1', 'seraph.authority.v1', 'seraph.audit.v1']) {
    assert.throws(() => validateProfile(variant(base.plugins.filter(p => p.id !== id))), /required provider/);
    assert.throws(() => validateProfile(variant(base.plugins.map(p => p.id === id ? {...p, required: false} : p))), /required provider/);
  }
  for (const [id, dependencies] of [['seraph.memory.v1', []], ['seraph.authority.v1', ['seraph.state.v1', 'seraph.audit.v1']],
    ['seraph.state.v1', ['seraph.authority.v1']], ['seraph.research.v1', ['seraph.state.v1']]] as const) {
    assert.throws(() => validateProfile(variant(base.plugins.map(p => p.id === id ? {...p, dependencies} : p))), /plugin/);
  }
  assert.ok(validateProfile(variant(base.plugins.map(p => p.id === 'seraph.memory.v1' ? {...p, required: false} : p))));
});
test('provider frames are closed host reports that only update the state facade (#1024)', async () => {
  const frame = {protocol: 1, boot_nonce: 'a'.repeat(64), request_id: 'r-2', seq: 2, kind: 'request', method: 'provider.readiness',
    invocation_ref: null, composition_epoch: null, composition_digest: 'b'.repeat(64), package_digest: 'c'.repeat(64), deadline_at: 2000000000000,
    payload: {domain: 'seraph.state.v1', state: 'active', epoch: 1, composition_digest: 'd'.repeat(64), reason_code: null}};
  assert.equal(validateFrame(frame as never).method, 'provider.readiness');
  for (const payload of [{...frame.payload, database_handle: 'x'}, {...frame.payload, vault_key: 'k'}, {...frame.payload, domain: 'seraph.research.v1'},
    {...frame.payload, state: 'quiescing'}, {...frame.payload, epoch: 0}, {...frame.payload, reason_code: 'has spaces'}]) {
    assert.throws(() => validateFrame({...frame, payload} as never), /provider report|fields|integer/);
  }
  assert.throws(() => validateFrame({...frame, method: 'provider.quiesce'} as never), /provider report/);
  assert.equal(validateFrame({...frame, method: 'provider.quiesce', payload: {...frame.payload, state: 'quiescing'}} as never).method, 'provider.quiesce');
  assert.equal(validateFrame({...frame, kind: 'response', payload: {domain: 'seraph.state.v1', state: 'recorded'}} as never).kind, 'response');
  assert.throws(() => validateFrame({...frame, kind: 'response', payload: {domain: 'seraph.state.v1', state: 'active'}} as never));
  const composition = new Composition(profile()); await composition.start();
  try {
    assert.equal(composition.context.seraphState.readiness('seraph.audit.v1'), undefined);
    hostProviderReports.record(validateProviderReport({...frame.payload, domain: 'seraph.audit.v1'}, 'provider.readiness'));
    assert.deepEqual(composition.context.seraphState.readiness('seraph.audit.v1'),
      {domain: 'seraph.audit.v1', state: 'active', epoch: 1, composition_digest: 'd'.repeat(64), reason_code: null});
    assert.ok(composition.states().some(state => state.id === 'seraph.state.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
});
test('the dispatch facade is a readiness-only provider: no method, timer, store or execution (#1025)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('dispatch.')), 'dispatch exposes no service method');
  const composition = new Composition(profile()); await composition.start();
  try {
    assert.deepEqual(composition.context.seraphDispatch.describe(),
      {domain: 'seraph.dispatch.v1', timers: false, storage: false, executes: false});
    assert.ok(composition.states().some(state => state.id === 'seraph.dispatch.v1' && state.state === 'ready'));
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(order.indexOf('seraph.dispatch.v1'), order.indexOf('seraph.scheduler.v1') + 1);
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.dispatch.v1')], 'seraphDispatch');
  } finally { await composition.dispose(); }
});

test('the python-host and interface plugins are readiness-only providers in the reviewed profile (#1208)', async () => {
  const facades = {'seraph.python-host.v1': 'seraphPythonHost', 'seraph.settings.v1': 'seraphSettings',
    'seraph.http.v1': 'seraphHttp', 'seraph.websocket.v1': 'seraphWebsocket'} as const;
  for (const prefix of ['python-host.', 'settings.', 'http.', 'websocket.']) {
    assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith(prefix)), `${prefix} exposes no service method`);
  }
  const reviewed = profile();
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    for (const [domain, key] of Object.entries(facades)) {
      assert.deepEqual((composition.context[key] as {describe(): unknown}).describe(),
        {domain, timers: false, storage: false, executes: false});
      assert.ok(composition.states().some(state => state.id === domain && state.state === 'ready'), domain);
      assert.equal(SERVICE_KEYS[order.indexOf(domain)], key);
      assert.ok(reviewed.plugins.some(spec => spec.id === domain && spec.required), `${domain} is a required reviewed plugin`);
    }
    // The interfaces follow the lifecycle plugins in the literal registry order; settings and HTTP first
    // (looked up by id, never by position: later slices append their plugins after them).
    const ids = reviewed.plugins.map(spec => spec.id);
    const at = (id: string) => ids.indexOf(id);
    assert.ok(at('seraph.dispatch.v1') < at('seraph.python-host.v1') && at('seraph.python-host.v1') < at('seraph.settings.v1')
      && at('seraph.settings.v1') < at('seraph.http.v1') && at('seraph.http.v1') < at('seraph.websocket.v1'));
  } finally { await composition.dispose(); }
});

test('the browser capability seam is an optional readiness-only provider in the reviewed profile (#1327)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('browser.')), 'browser exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.browser.v1');
  assert.ok(spec, 'the browser seam is in the reviewed profile');
  assert.equal(spec.required, false, 'losing the browser seam never fences the composition');
  assert.deepEqual(spec.dependencies, []);
  const composition = new Composition(reviewed); await composition.start();
  try {
    assert.deepEqual(composition.context.seraphBrowser.describe(),
      {domain: 'seraph.browser.v1', timers: false, storage: false, executes: false});
    assert.ok(composition.states().some(state => state.id === 'seraph.browser.v1' && state.state === 'ready'));
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.browser.v1')], 'seraphBrowser');
  } finally { await composition.dispose(); }
  // Without the plugin the rest of the reviewed composition still starts: only browser capability is lost.
  const without = new Composition({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.browser.v1')});
  await without.start();
  try { without.assertReady(); assert.equal(without.context.get('seraphBrowser'), undefined); }
  finally { await without.dispose(); }
});

test('the observer and channel interfaces are optional readiness-only providers (#1209)', async () => {
  const facades = {'seraph.observer.v1': 'seraphObserver', 'seraph.channels.v1': 'seraphChannels'} as const;
  for (const prefix of ['observer.', 'channels.']) {
    assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith(prefix)), `${prefix} exposes no service method`);
  }
  const reviewed = profile();
  const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
  const ids = reviewed.plugins.map(spec => spec.id);
  for (const [domain, key] of Object.entries(facades)) {
    const spec = reviewed.plugins.find(item => item.id === domain);
    assert.ok(spec && spec.required === false, `${domain} is an optional reviewed plugin`);
    assert.equal(SERVICE_KEYS[order.indexOf(domain)], key);
    // After the #1208 interfaces in the literal registry order.
    assert.ok(ids.indexOf(domain) > ids.indexOf('seraph.websocket.v1'), domain);
  }
  const composition = new Composition(reviewed); await composition.start();
  try {
    for (const [domain, key] of Object.entries(facades)) {
      assert.deepEqual((composition.context[key] as {describe(): unknown}).describe(),
        {domain, required: false, timers: false, storage: false, executes: false});
      assert.ok(composition.states().some(state => state.id === domain && state.state === 'ready'), domain);
    }
  } finally { await composition.dispose(); }
  // Optional means a profile without them still composes and is ready: no core plugin depends on them.
  const without = {...reviewed, plugins: reviewed.plugins.filter(spec => !(spec.id in facades))};
  const core = new Composition(validateProfile(without as unknown as Parameters<typeof validateProfile>[0])); await core.start();
  try {
    core.assertReady();
    assert.ok(!core.states().some(state => state.id in facades));
  } finally { await core.dispose(); }
});

test('the documents seam is an optional readiness-only provider in the reviewed profile (#1330)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('documents.')), 'documents exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.documents.v1');
  // Optional: losing it degrades only documents, never the composition's readiness.
  assert.ok(spec !== undefined && spec.required === false && spec.dependencies.length === 0 && Object.keys(spec.config).length === 0);
  assert.ok(!MANDATORY_PLUGINS.includes('seraph.documents.v1'));
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.documents.v1')], 'seraphDocuments');
    assert.deepEqual(composition.context.seraphDocuments.describe(),
      {domain: 'seraph.documents.v1', roles: ['compare', 'read', 'render'], timers: false, storage: false, executes: false});
    assert.ok(Object.isFrozen(composition.context.seraphDocuments.describe().roles));
    assert.ok(composition.states().some(state => state.id === 'seraph.documents.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
  // A profile without the seam still validates and composes: nothing else depends on it.
  const without = validateProfile(JSON.parse(JSON.stringify({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.documents.v1')})));
  const bare = new Composition(without); await bare.start();
  try {
    assert.ok(!bare.states().some(state => state.id === 'seraph.documents.v1'));
    assert.ok(bare.states().every(state => state.state === 'ready'));
  } finally { await bare.dispose(); }
});

test('the sandbox capability seam is an optional readiness-only provider in the reviewed profile (#1329)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => /^(sandbox|process|tool[-_]?package)\./.test(String(method))),
    'the sandbox seam exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.sandbox.v1');
  assert.ok(spec, 'the sandbox seam is in the reviewed profile');
  assert.equal(spec.required, false, 'losing the sandbox seam never fences the composition');
  assert.deepEqual(spec.dependencies, []);
  const composition = new Composition(reviewed); await composition.start();
  try {
    assert.deepEqual(composition.context.seraphSandbox.describe(),
      {domain: 'seraph.sandbox.v1', timers: false, storage: false, executes: false});
    assert.ok(composition.states().some(state => state.id === 'seraph.sandbox.v1' && state.state === 'ready'));
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.sandbox.v1')], 'seraphSandbox');
  } finally { await composition.dispose(); }
  // Without the plugin the rest of the reviewed composition still starts: only sandbox capability is lost.
  const without = new Composition({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.sandbox.v1')});
  await without.start();
  try { without.assertReady(); assert.equal(without.context.get('seraphSandbox'), undefined); }
  finally { await without.dispose(); }
});

test('the repository capability seam is an optional readiness-only provider in the reviewed profile (#1328)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('repository.')), 'repository exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.repository.v1');
  assert.ok(spec, 'the repository seam is in the reviewed profile');
  assert.equal(spec.required, false, 'losing the repository seam never fences the composition');
  assert.deepEqual(spec.dependencies, []);
  const composition = new Composition(reviewed); await composition.start();
  try {
    assert.deepEqual(composition.context.seraphRepository.describe(),
      {domain: 'seraph.repository.v1', timers: false, storage: false, executes: false});
    assert.ok(composition.states().some(state => state.id === 'seraph.repository.v1' && state.state === 'ready'));
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.repository.v1')], 'seraphRepository');
  } finally { await composition.dispose(); }
  // Without the plugin the rest of the reviewed composition still starts: only repository work is lost.
  const without = new Composition({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.repository.v1')});
  await without.start();
  try { without.assertReady(); assert.equal(without.context.get('seraphRepository'), undefined); }
  finally { await without.dispose(); }
});

test('the MCP external-adapter seam is an optional readiness-only provider in the reviewed profile (#1331)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => /^(external|mcp)/.test(String(method))), 'the seam exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.external-adapters.v1');
  // Optional: losing it degrades only MCP adapters, never the composition's readiness.
  assert.ok(spec !== undefined && spec.required === false && spec.dependencies.length === 0 && Object.keys(spec.config).length === 0);
  assert.ok(!MANDATORY_PLUGINS.includes('seraph.external-adapters.v1'));
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.external-adapters.v1')], 'seraphExternalAdapters');
    assert.deepEqual(composition.context.seraphExternalAdapters.describe(),
      {domain: 'seraph.external-adapters.v1', roles: ['call', 'connect'], timers: false, storage: false, executes: false});
    assert.ok(Object.isFrozen(composition.context.seraphExternalAdapters.describe().roles));
    assert.ok(composition.states().some(state => state.id === 'seraph.external-adapters.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
  // A profile without the seam still validates and composes: nothing else depends on it.
  const without = validateProfile(JSON.parse(JSON.stringify({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.external-adapters.v1')})));
  const bare = new Composition(without); await bare.start();
  try {
    assert.ok(!bare.states().some(state => state.id === 'seraph.external-adapters.v1'));
    assert.ok(bare.states().every(state => state.state === 'ready'));
  } finally { await bare.dispose(); }
});

test('the mail seam is an optional readiness-only provider in the reviewed profile (#1333)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('mail.')), 'mail exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.mail.v1');
  // Optional: losing it degrades only mail, never the composition's readiness.
  assert.ok(spec !== undefined && spec.required === false && spec.dependencies.length === 0 && Object.keys(spec.config).length === 0);
  assert.ok(!MANDATORY_PLUGINS.includes('seraph.mail.v1'));
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.mail.v1')], 'seraphMail');
    assert.deepEqual(composition.context.seraphMail.describe(),
      {domain: 'seraph.mail.v1', roles: ['read', 'reply'], timers: false, storage: false, executes: false});
    assert.ok(Object.isFrozen(composition.context.seraphMail.describe().roles));
    assert.ok(composition.states().some(state => state.id === 'seraph.mail.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
  // A profile without the seam still validates and composes: nothing else depends on it.
  const without = validateProfile(JSON.parse(JSON.stringify({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.mail.v1')})));
  const bare = new Composition(without); await bare.start();
  try {
    assert.ok(!bare.states().some(state => state.id === 'seraph.mail.v1'));
    assert.ok(bare.states().every(state => state.state === 'ready'));
  } finally { await bare.dispose(); }
});

test('the calendar seam is an optional readiness-only provider in the reviewed profile (#1334)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('calendar.')), 'calendar exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.calendar.v1');
  // Optional: losing it degrades only calendar, never the composition's readiness.
  assert.ok(spec !== undefined && spec.required === false && spec.dependencies.length === 0 && Object.keys(spec.config).length === 0);
  assert.ok(!MANDATORY_PLUGINS.includes('seraph.calendar.v1'));
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.calendar.v1')], 'seraphCalendar');
    assert.deepEqual(composition.context.seraphCalendar.describe(),
      {domain: 'seraph.calendar.v1', roles: ['control', 'read', 'reschedule'], timers: false, storage: false, executes: false});
    assert.ok(Object.isFrozen(composition.context.seraphCalendar.describe().roles));
    assert.ok(composition.states().some(state => state.id === 'seraph.calendar.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
  // A profile without the seam still validates and composes: nothing else depends on it.
  const without = validateProfile(JSON.parse(JSON.stringify({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.calendar.v1')})));
  const bare = new Composition(without); await bare.start();
  try {
    assert.ok(!bare.states().some(state => state.id === 'seraph.calendar.v1'));
    assert.ok(bare.states().every(state => state.state === 'ready'));
  } finally { await bare.dispose(); }
});

test('the GitHub execution seam is an optional readiness-only provider in the reviewed profile (#1335)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('github.')), 'GitHub exposes no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.github.v1');
  // Optional: losing it degrades only GitHub execution, never the composition's readiness.
  assert.ok(spec !== undefined && spec.required === false && spec.dependencies.length === 0 && Object.keys(spec.config).length === 0);
  assert.ok(!MANDATORY_PLUGINS.includes('seraph.github.v1'));
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.github.v1')], 'seraphGitHub');
    assert.deepEqual(composition.context.seraphGitHub.describe(),
      {domain: 'seraph.github.v1', roles: ['activity', 'source', 'publication'], timers: false, storage: false, executes: false});
    assert.ok(Object.isFrozen(composition.context.seraphGitHub.describe().roles));
    assert.ok(composition.states().some(state => state.id === 'seraph.github.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
  // A profile without the seam still validates and composes: nothing else depends on it.
  const without = validateProfile(JSON.parse(JSON.stringify({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.github.v1')})));
  const bare = new Composition(without); await bare.start();
  try {
    assert.ok(!bare.states().some(state => state.id === 'seraph.github.v1'));
    assert.ok(bare.states().every(state => state.state === 'ready'));
  } finally { await bare.dispose(); }
});

test('the connector SDK seam is an optional readiness-only provider with a closed provider map (#1309)', async () => {
  assert.ok(![...SERVICE_METHODS].some(method => String(method).startsWith('connectors.')), 'connectors expose no service method');
  const reviewed = profile();
  const spec = reviewed.plugins.find(item => item.id === 'seraph.connectors.v1');
  // Optional; #1553 M1 pins four reviewed connector providers, sorted per the mirror convention.
  assert.ok(spec !== undefined && spec.required === false && spec.dependencies.length === 0);
  assert.deepEqual(JSON.parse(JSON.stringify(spec.config)), {providers: {forgejo: '61b1f8eb413f4789a3a2089b17627ea31f7f94676301389c91dfbe12dc7deb9b', github: 'b150c4536175f88700fd9d727701903b1dc6b6792bdb7bb7b1ff8eb5fe3c71d1', gmail: '8625435e2e0df504d1e2d7708ebdb22824a638a5bc3438f2216e49a6fcd18103', google_calendar: '4e1c128b1c7f1fbdb95ac9e28fe3bee8794f37a6f9b05d8661d1feecb003c8ce'}});
  assert.ok(!MANDATORY_PLUGINS.includes('seraph.connectors.v1'));
  const composition = new Composition(reviewed); await composition.start();
  try {
    const order = Object.keys(servicePlugins({isActive: () => false, request: async () => blocked}));
    assert.equal(SERVICE_KEYS[order.indexOf('seraph.connectors.v1')], 'seraphConnectors');
    const facade = composition.context.seraphConnectors.describe();
    // No timers, storage or execution: the facade only describes the seam.
    assert.deepEqual(facade, {domain: 'seraph.connectors.v1', methods: ['manifest', 'read', 'draft', 'send'], providers: {forgejo: '61b1f8eb413f4789a3a2089b17627ea31f7f94676301389c91dfbe12dc7deb9b', github: 'b150c4536175f88700fd9d727701903b1dc6b6792bdb7bb7b1ff8eb5fe3c71d1', gmail: '8625435e2e0df504d1e2d7708ebdb22824a638a5bc3438f2216e49a6fcd18103', google_calendar: '4e1c128b1c7f1fbdb95ac9e28fe3bee8794f37a6f9b05d8661d1feecb003c8ce'},
      timers: false, storage: false, executes: false});
    assert.ok(Object.isFrozen(facade) && Object.isFrozen(facade.methods) && Object.isFrozen(facade.providers));
    assert.ok(composition.states().some(state => state.id === 'seraph.connectors.v1' && state.state === 'ready'));
  } finally { await composition.dispose(); }
  // The provider map is closed: an unreviewed connector, a non-digest value or an extra key is refused.
  for (const config of [{providers: {slack: 'a'.repeat(64)}}, {providers: {slack: 'not-a-digest'}}, {providers: []},
    {providers: {}, path: '/tmp'}, {}]) {
    const changed = JSON.parse(JSON.stringify(reviewed));
    changed.plugins.find((item: {id: string}) => item.id === 'seraph.connectors.v1').config = config;
    assert.throws(() => validateProfile(changed), /invalid plugin configuration/, JSON.stringify(config));
  }
  // A profile without the seam still validates and composes: nothing else depends on it.
  const without = validateProfile(JSON.parse(JSON.stringify({...reviewed, plugins: reviewed.plugins.filter(item => item.id !== 'seraph.connectors.v1')})));
  const bare = new Composition(without); await bare.start();
  try {
    assert.ok(!bare.states().some(state => state.id === 'seraph.connectors.v1'));
    assert.ok(bare.states().every(state => state.state === 'ready'));
  } finally { await bare.dispose(); }
});

test('facade activation frames are closed, never name a pinned domain, and a deactivated facade forwards nothing (#1024)', async () => {
  const frame = {protocol: 1, boot_nonce: 'a'.repeat(64), request_id: 'r-2', seq: 2, kind: 'request', method: 'provider.activate',
    invocation_ref: null, composition_epoch: null, composition_digest: 'b'.repeat(64), package_digest: 'c'.repeat(64), deadline_at: 2000000000000,
    payload: {domain: 'seraph.memory.v1', owner_kind: 'cordis', epoch: 2, composition_digest: 'd'.repeat(64)}};
  assert.equal(validateFrame(frame as never).method, 'provider.activate');
  for (const change of [{domain: 'seraph.state.v1'}, {domain: 'seraph.authority.v1'}, {domain: 'seraph.audit.v1'}, {domain: 'seraph.tasks.v1'},
    {owner_kind: 'legacy'}, {epoch: 0}, {vault_key: 'k'}, {database_handle: 'x'}]) {
    assert.throws(() => validateFrame({...frame, payload: {...frame.payload, ...change}} as never), /facade|fields|integer/);
  }
  assert.ok(validateFacadeRequest({domain: 'seraph.goals.v1', epoch: 3, reason_code: 'host_stopping'}, 'provider.deactivate'));
  assert.throws(() => validateFrame({...frame, kind: 'response', payload: {domain: 'seraph.memory.v1', state: 'activated', epoch: 2, plugin_digest: null, reason_code: null}} as never), /facade/);
  assert.ok(validateFrame({...frame, kind: 'response', payload: {domain: 'seraph.memory.v1', state: 'activated', epoch: 2, plugin_digest: 'd'.repeat(64), reason_code: null}} as never));
  const composition = new Composition(profile()); await composition.start();
  let contacts = 0;
  const client: ScopedRequestClient = {isActive: () => true, request: async () => { contacts++; return blocked; }};
  try {
    assert.match(composition.facadeDigest('seraph.memory.v1') ?? '', /^[0-9a-f]{64}$/);
    assert.equal(composition.facadeDigest('seraph.unreviewed.v1'), undefined);
    // Never asked: a legacy-owned facade keeps forwarding (Python decides).
    assert.deepEqual(await composition.invoke('memory.retrieve', {query_ref: 'native-1', limit: 1}, client), blocked);
    assert.equal(contacts, 1);
    facadeActivations.deactivate('seraph.memory.v1', 2);
    assert.deepEqual(await composition.invoke('memory.retrieve', {query_ref: 'native-1', limit: 1}, client),
      {status: 'blocked', reason_code: 'provider_facade_inactive', memory_status: 'no_learning'});
    assert.equal(contacts, 1, 'a deactivated facade never contacts the native owner');
    facadeActivations.activate('seraph.memory.v1', 3);
    assert.deepEqual(await composition.invoke('memory.retrieve', {query_ref: 'native-1', limit: 1}, client), blocked);
    assert.equal(contacts, 2);
  } finally { facadeActivations.clear(); await composition.dispose(); }
  assert.equal(composition.facadeDigest('seraph.memory.v1'), undefined, 'a disposed composition activates nothing');
});
