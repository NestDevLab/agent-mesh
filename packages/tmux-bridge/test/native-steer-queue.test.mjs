import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { appendFile, chmod, mkdir, mkdtemp, readFile, rename, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import test from 'node:test';
import { createAppServer } from './fixtures/fake-app-server.mjs';
import { addKernelHolder, kernelLockLine, holdRealFlock, holdRealAppServer, lifecycleResumeArgs } from './fixtures/codex-writer-inventory.mjs';

const exec = promisify(execFile);
const bin = join(dirname(dirname(fileURLToPath(import.meta.url))), 'bin');
const session = '33333333-3333-4333-8333-333333333333';

async function fixture(t, mode = 'active') {
  const root = await mkdtemp(join(tmpdir(), 'mesh-steer-queue-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  let procRoot = join(root, 'proc');
  await mkdir(procRoot);
  await writeFile(join(procRoot, 'locks'), '');
  let codexHome = join(root, '.codex');
  const locks = join(codexHome, 'thread-writer-locks');
  await mkdir(locks, { recursive: true });
  const lock = join(locks, `${session}.lock`);
  if (['standalone', 'partial-owner', 'unknown-owner', 'unreadable-owner', 'malformed-locks', 'stat-error', 'symlink-home', 'symlink-ancestor', 'permissions-changed', 'inherited-owner', 'inherited-dead-listed', 'closed-app-server', 'no-holder', 'waiter-only', 'replaced-lock'].includes(mode)) {
    await writeFile(lock, '');
    if (mode === 'closed-app-server') { const holder = await holdRealAppServer(t, lock); await holder.handoff(); procRoot = '/proc'; }
    else if (['symlink-home', 'symlink-ancestor', 'permissions-changed'].includes(mode)) {
      const holder = await holdRealFlock(t, lock);
      procRoot = '/proc';
      if (mode === 'symlink-home') { const link = join(root, 'alias'); await symlink(codexHome, link); codexHome = link; }
      if (mode === 'symlink-ancestor') { const link = join(root, 'ancestor'); await symlink(root, link); codexHome = join(link, '.codex'); }
      if (mode === 'permissions-changed') { await chmod(lock, 0o600); await chmod(root, 0o700); }
    } else if (['standalone', 'partial-owner', 'replaced-lock'].includes(mode)) {
      await addKernelHolder(procRoot, lock, 123);
      if (mode === 'partial-owner') await addKernelHolder(procRoot, lock, 800, { unreadable: true });
      if (mode === 'replaced-lock') { await rename(lock, join(root, 'old.lock')); await writeFile(lock, ''); }
    } else if (mode === 'inherited-dead-listed') await writeFile(join(procRoot, 'locks'), await kernelLockLine(lock, 800));
    else if (mode === 'unknown-owner') await rm(join(procRoot, 'locks'));
    else if (mode === 'unreadable-owner') await addKernelHolder(procRoot, lock, 800, { unreadable: true });
    else if (mode === 'waiter-only') await addKernelHolder(procRoot, lock, 800, { waiting: true, unreadable: true });
    else if (mode === 'malformed-locks') await writeFile(join(procRoot, 'locks'), 'broken\n');
    else if (mode === 'stat-error') { await rm(lock); await symlink(lock, lock); }
  }
  if (mode === 'absent-lock-no-table') await rm(join(procRoot, 'locks'));
  const sessions = join(root, 'sessions');
  await mkdir(sessions);
  await writeFile(join(sessions, `rollout-${session}.jsonl`), JSON.stringify({ type: 'session_meta', payload: { id: session } }) + '\n');
  const calls = join(root, 'queue-calls.jsonl');
  const codex = join(root, 'fake-codex.mjs');
  await writeFile(codex, `#!/usr/bin/env node
import { appendFile } from 'node:fs/promises';
await appendFile(process.env.SYNTHETIC_QUEUE_CALLS, JSON.stringify(process.argv.slice(2)) + '\\n');
const mode = process.env.SYNTHETIC_STEER;
if (mode?.startsWith('queue-')) {
  console.error('Warning: earlier diagnostic');
  const refusal = 'Error: failed to queue session message: thread/queue/add failed: direct app-server input is not allowed for multi-agent v2 sub-agents (code -32600)';
  if (mode === 'queue-bare') console.error('thread/queue/add failed: direct app-server input is not allowed for unloaded spawned sub-agents');
  else console.error(mode === 'queue-quoted' ? 'previous result: ' + refusal : refusal);
  if (mode === 'queue-failure') console.error('queue result uncertain');
  process.exit(1);
}
`);
  await chmod(codex, 0o755);
  const requests = [];
  const server = createAppServer(async (message, peer) => {
    requests.push(message);
    if (!message.id) return;
    if (message.method === 'thread/turns/list') {
      peer.send({ id: message.id, result: { data: [{ id: 'turn-test', status: ['idle', 'standalone', 'partial-owner', 'unknown-owner', 'unreadable-owner', 'malformed-locks', 'stat-error', 'symlink-home', 'symlink-ancestor', 'permissions-changed', 'inherited-owner', 'inherited-dead-listed', 'closed-app-server', 'no-holder', 'waiter-only', 'replaced-lock', 'absent-lock', 'absent-lock-no-table'].includes(mode) ? 'interrupted' : 'inProgress' }] } });
    } else if (message.method === 'turn/steer') {
      if (mode === 'timeout') return;
      if (mode === 'error') peer.send({ id: message.id, error: { code: -32600, message: 'synthetic steer failure' } });
      else {
        if (mode.startsWith('reply-')) {
          const prompt = message.params.input[0].text;
          const token = prompt.match(/\[MESH:([a-f0-9]+)\]/)?.[1];
          const records = [
            { type: 'response_item', payload: { type: 'message', role: 'assistant', phase: 'final_answer', content: [{ type: 'output_text', text: 'Earlier turn result' }] } },
            { type: 'event_msg', payload: { type: 'task_complete', turn_id: 'earlier-turn' } },
          ];
          if (mode !== 'reply-no-anchor') records.push(mode === 'reply-event'
            ? { type: 'event_msg', payload: { type: 'user_message', message: prompt } }
            : { type: 'response_item', payload: { type: 'message', role: 'user', content: [{ type: 'input_text', text: prompt }] } });
          if (mode !== 'reply-stale-only') records.push(
            { type: 'response_item', payload: { type: 'message', role: 'assistant', phase: 'final_answer', content: [{ type: 'output_text', text: `[[R:${token}]]Current correlated result[[/R:${token}]]` }] } },
            { type: 'event_msg', payload: { type: 'task_complete', turn_id: 'turn-test' } },
          );
          await appendFile(join(sessions, `rollout-${session}.jsonl`), records.map(r => JSON.stringify(r) + '\n').join(''));
        }
        peer.send({ id: message.id, result: { turnId: mode === 'bad-ack' ? '' : 'turn-test' } });
      }
    } else peer.send({ id: message.id, result: {} });
  });
  const sock = join(root, 'server.sock');
  const simulated = mode.startsWith('bounded-');
  if (!simulated) await new Promise(resolve => server.listen(sock, resolve));
  t.after(() => new Promise(resolve => { server.close(resolve); server.closeAllConnections?.(); }));
  const env = { ...process.env, HOME: root, CODEX_HOME: codexHome, CODEX_SESSION_ROOT: sessions,
    CODEX_BIN: codex, SYNTHETIC_QUEUE_CALLS: calls, CODEX_REMOTE_SOCK: sock, CODEX_NO_REMOTE: '',
    PYTHONDONTWRITEBYTECODE: '1', AGENT_WRITER_PROC_ROOT: procRoot, MESH_COMMS_STATE: join(root, 'comms'), AGENT_FALLBACK_STATE: join(root, 'fallback'), AGENT_STEER_TIMEOUT_MS: mode === 'timeout' ? '300' : '3000' };
  if (simulated) {
    if (!mode.startsWith('bounded-queue-')) {
      env.NODE_OPTIONS = '--import=' + new URL('./fixtures/isolated-steer.mjs', import.meta.url).href;
    }
    env.SYNTHETIC_STEER = mode.slice('bounded-'.length);
    env.SYNTHETIC_METHODS = join(root, 'methods');
    env.AGENT_STEER_TIMEOUT_MS = mode.includes('timeout') ? '500' : '2500';
    if (mode === 'bounded-queue-missing') env.CODEX_BIN = join(root, 'absent');
  }
  delete env.MESH_COMMS_REPLAY_FD;
  async function run(command, args) {
    try { return { code: 0, ...await exec(command, args, { env, timeout: 10000 }) }; }
    catch (error) { return { code: error.code, stdout: error.stdout || '', stderr: error.stderr || '' }; }
  }
  return {
    requests,
    methods: () => readFile(env.SYNTHETIC_METHODS, 'utf8'),
    lifecycle: () => run('python3', lifecycleResumeArgs(bin, session)),
    group: (budget = null) => run('python3', ['-c', `import sys,json; sys.path.insert(0,sys.argv[1]); from mesh_group_dispatch import native_transport; print(json.dumps(native_transport('codex:${session}', 'group-return', 'Synthetic response', timeout=3, delivery_budget=json.loads(sys.argv[2]))))`, bin, JSON.stringify(budget)]),
    invoke: ({ message = 'Synthetic response', extra = [], flags = ['--steer-or-queue', '--delivery-only'] } = {}) => run(process.execPath,
      [join(bin, 'agent-native-call.mjs'), '--agent', 'codex', '--session', session, '--correlation-id', 'return-test',
        '--message', message, '--timeout', '3', ...flags, ...extra]),
    gate: action => run('python3', [join(bin, 'mesh-comms.py'), action, '--scope', 'codex', '--reason', 'synthetic gate', '--by', 'test']),
    queueCalls: async () => { try { return (await readFile(calls, 'utf8')).trim().split('\n').filter(Boolean).map(JSON.parse); } catch (error) { if (error.code === 'ENOENT') return []; throw error; } },
  };
}

for (const mode of ['missing', 'refused', 'handshake', 'read-timeout', 'provider-refusal', 'error', 'timeout', 'bad-ack', 'crash']) {
  test(`bounded steer classifies ${mode} at the turn write boundary`, async t => {
    const f = await fixture(t, 'bounded-' + mode);
    const result = await f.group(4);
    assert.equal(result.code, 0, result.stderr);
    const sent = ['error', 'timeout', 'bad-ack', 'crash'].includes(mode);
    if (!['missing', 'refused', 'handshake'].includes(mode)) {
      assert.equal((await f.methods()).includes('turn/steer'), sent);
    }
    const receipt = JSON.parse(result.stdout);
    assert.equal(receipt.outcome, sent ? 'unknown' : 'pre_enqueue_refused');
    if (!sent) assert.equal(receipt.proven_pre_enqueue, true);
    assert.deepEqual(await f.queueCalls(), []);
  });
}

for (const mode of ['queue-missing', 'queue-refusal', 'queue-bare', 'queue-failure', 'queue-quoted']) {
  test(`bounded ${mode} requires proof of refusal from the provider`, async t => {
    const f = await fixture(t, 'bounded-' + mode);
    const result = await f.invoke({ flags: ['--delivery-only', '--delivery-budget', '4', '--goal-resume', 'off'] });
    const attempted = mode === 'queue-failure' || mode === 'queue-quoted';
    assert.equal(result.code, attempted ? 1 : 78, result.stderr);
    const receipt = JSON.parse(result.stdout);
    assert.equal(receipt.status, attempted ? 'unknown' : 'blocked');
    assert.equal(receipt.delivery.attempted, attempted);
    assert.equal((await f.queueCalls()).length, mode === 'queue-missing' ? 0 : 1);
  });
}

test('composed native response steers an active turn once under concurrent deduplication', async t => {
  const f = await fixture(t);
  const results = await Promise.all([f.invoke(), f.invoke()]);
  for (const result of results) assert.equal(result.code, 0, result.stderr);
  const receipt = results.map(r => JSON.parse(r.stdout)).find(r => r.status === 'steered');
  assert.equal(receipt.deliveryMethod, 'steer');
  assert.equal(receipt.turnId, 'turn-test');
  assert.equal(f.requests.filter(r => r.method === 'turn/steer').length, 1);
  assert.equal(f.requests.find(r => r.method === 'turn/steer').params.input[0].text, 'Synthetic response');
  assert.deepEqual(await f.queueCalls(), []);
  assert.notEqual((await f.invoke({ message: 'Changed response' })).code, 0);
  assert.equal(f.requests.filter(r => r.method === 'turn/steer').length, 1);
});

test('composed native response queues once only after proven no-active-turn and preserves resume', async t => {
  const f = await fixture(t, 'idle');
  const result = await f.invoke();
  assert.equal(result.code, 0, result.stderr);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.status, 'queued');
  assert.equal(receipt.deliveryMethod, 'queue');
  assert.equal(receipt.resumeRequested, true);
  assert.equal(receipt.resumeVerified, false);
  assert.equal(receipt.resumeDiagnostic, false);
  assert.equal(f.requests.some(r => r.method === 'turn/steer'), false);
  assert.deepEqual(await f.queueCalls(), [['queue', '--thread', session, '--message', 'Synthetic response', '--resume']]);
  assert.equal((await f.invoke({ extra: ['--resume'] })).code, 0);
  assert.equal((await f.queueCalls()).length, 1);
});

for (const mode of ['error', 'timeout', 'bad-ack']) {
  test(`composed native ${mode} never falls back or resends`, async t => {
    const f = await fixture(t, mode);
    const result = await f.invoke();
    assert.equal(result.code, 70, result.stderr);
    assert.match(result.stderr, /inspect before retrying/);
    const before = f.requests.length;
    assert.notEqual((await f.invoke()).code, 0);
    assert.equal(f.requests.length, before);
    assert.deepEqual(await f.queueCalls(), []);
  });
}

test('held composed response retains steer preference through capability-bound replay', async t => {
  const f = await fixture(t);
  assert.equal((await f.gate('queue')).code, 0);
  const held = await f.invoke();
  assert.equal(held.code, 0, held.stderr);
  assert.equal(JSON.parse(held.stdout).held, true);
  assert.deepEqual(f.requests, []);
  const flushed = await f.gate('on');
  assert.equal(flushed.code, 0, flushed.stderr);
  assert.equal(JSON.parse(flushed.stdout).counts.delivered, 1);
  assert.equal(f.requests.filter(r => r.method === 'turn/steer').length, 1);
  assert.equal((await f.invoke()).code, 0);
  assert.equal(f.requests.filter(r => r.method === 'turn/steer').length, 1);
  assert.deepEqual(await f.queueCalls(), []);
});

test('off and invalid composed modes send nothing', async t => {
  const f = await fixture(t);
  assert.equal((await f.invoke({ extra: ['--agent', 'claude'] })).code, 2);
  assert.equal((await f.invoke({ extra: ['--cloud'] })).code, 2);
  assert.equal((await f.gate('off')).code, 0);
  assert.notEqual((await f.invoke()).code, 0);
  assert.deepEqual(f.requests, []);
  assert.deepEqual(await f.queueCalls(), []);
});

for (const mode of ['reply-response', 'reply-event']) {
  test(`urgent result follows the steered anchor in the running turn (${mode})`, async t => {
    const f = await fixture(t, mode);
    const result = await f.invoke({ flags: ['--steer-or-queue'] });
    assert.equal(result.code, 0, result.stderr);
    assert.equal(result.stdout.trim(), 'Current correlated result');
    assert.deepEqual(await f.queueCalls(), []);
    assert.equal(f.requests.filter(r => r.method === 'turn/steer').length, 1);
    assert.match(f.requests.find(r => r.method === 'turn/steer').params.input[0].text, /Final result markers:/);
  });
}
for (const mode of ['active', 'reply-no-anchor', 'reply-stale-only']) {
  test(`accepted steer times out without resending or consuming an earlier final (${mode})`, async t => {
    const f = await fixture(t, mode);
    const result = await f.invoke({ flags: ['--steer-or-queue'] });
    assert.equal(result.code, 124, result.stderr);
    assert.match(result.stderr, /result collection timed out/);
    assert.deepEqual(await f.queueCalls(), []);
    const before = f.requests.length;
    await f.invoke({ flags: ['--steer-or-queue'] });
    assert.equal(f.requests.length, before);
  });
}

for (const [mode, code] of [['standalone', 80], ['partial-owner', 80], ['symlink-home', 80], ['symlink-ancestor', 80], ['permissions-changed', 80], ['unknown-owner', 81], ['unreadable-owner', 81], ['malformed-locks', 81], ['stat-error', 81], ['closed-app-server', 81], ['inherited-dead-listed', 81], ['absent-lock-no-table', 81]]) {
  for (const flags of [['--steer-or-queue', '--delivery-only', '--resume'], ['--steer-or-queue']]) {
    test(`${mode} refuses composed delivery (${flags.join(' ')}) without queue or receipt`, async t => {
      const f = await fixture(t, mode);
      const result = await f.invoke({ flags });
      assert.equal(result.code, code, result.stderr);
      assert.equal(result.stdout, '');
      assert.doesNotMatch(result.stderr, /--resume/);
      if (code === 81) assert.match(result.stderr, /inspect the local lock and process evidence, then retry after ownership can be verified/);
      assert.deepEqual(await f.queueCalls(), []);
      assert.equal(f.requests.some(r => r.method === 'turn/steer'), false);
    });
  }
  test(`${mode} held replay and group dispatch never report delivery or queue`, async t => {
    const f = await fixture(t, mode);
    assert.equal((await f.gate('queue')).code, 0);
    assert.equal(JSON.parse((await f.invoke()).stdout).held, true);
    const flushed = await f.gate('on');
    assert.equal(flushed.code, 0, flushed.stderr);
    assert.equal(JSON.parse(flushed.stdout).counts.delivered ?? 0, 0);
    const result = await f.group();
    assert.equal(result.code, 0, result.stderr);
    assert.equal(JSON.parse(result.stdout).outcome, 'unknown');
    assert.deepEqual(await f.queueCalls(), []);
    assert.equal(f.requests.some(r => r.method === 'turn/steer'), false);
  });
}

for (const mode of ['absent-lock', 'no-holder', 'waiter-only', 'replaced-lock', 'inherited-owner']) {
  test(`${mode} retains queue fallback with no listed holder`, async t => {
    const f = await fixture(t, mode);
    const result = await f.invoke({ extra: ['--resume'] });
    assert.equal(result.code, 0, result.stderr);
    assert.equal(JSON.parse(result.stdout).deliveryMethod, 'queue');
    assert.deepEqual(await f.queueCalls(), [['queue', '--thread', session, '--message', 'Synthetic response', '--resume']]);
    assert.equal(f.requests.some(r => r.method === 'turn/steer'), false);
  });
  test(`${mode} held replay still delivers through the queue exactly once`, async t => {
    const f = await fixture(t, mode);
    assert.equal((await f.gate('queue')).code, 0);
    assert.equal(JSON.parse((await f.invoke()).stdout).held, true);
    const flushed = await f.gate('on');
    assert.equal(flushed.code, 0, flushed.stderr);
    assert.equal(JSON.parse(flushed.stdout).counts.delivered, 1);
    assert.equal((await f.queueCalls()).length, 1);
  });
}

test('lifecycle refuses a listed live app-server that closed its descriptor', async t => {
  const f = await fixture(t, 'closed-app-server');
  const result = await f.lifecycle();
  assert.notEqual(result.code, 0);
  assert.match(result.stderr, /writer status unknown/);
  assert.deepEqual(await f.queueCalls(), []);
});
