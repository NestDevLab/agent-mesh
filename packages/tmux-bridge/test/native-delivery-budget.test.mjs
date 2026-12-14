import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { chmod, mkdir, mkdtemp, readFile, rm, stat, utimes, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { promisify } from 'node:util';
import { createAppServer } from './fixtures/fake-app-server.mjs';

const exec = promisify(execFile);
const bin = join(dirname(dirname(fileURLToPath(import.meta.url))), 'bin');
const session = '44444444-4444-4444-8444-444444444444';
const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

async function records(path) {
  try { return (await readFile(path, 'utf8')).trim().split('\n').filter(Boolean).map(JSON.parse); }
  catch (error) { if (error.code === 'ENOENT') return []; throw error; }
}

async function running(pid) {
  try {
    const stat = await readFile(`/proc/${pid}/stat`, 'utf8');
    return !['Z', 'X'].includes(stat.slice(stat.lastIndexOf(')') + 2).split(' ')[0]);
  } catch (error) { if (['ENOENT', 'ESRCH'].includes(error.code)) return false; throw error; }
}

async function fixture(t, { queueDelay = 0, inventoryDelay = 0, descendants = false, stalledSteer = false, killGate = false } = {}) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-native-budget-'));
  const sessions = join(root, 'sessions'), proc = join(root, 'proc'), inbox = join(root, 'inbox');
  for (const dir of [sessions, proc, inbox]) await mkdir(dir);
  await writeFile(join(proc, 'locks'), '');
  await writeFile(join(sessions, `rollout-${session}.jsonl`), JSON.stringify({ type: 'session_meta', payload: { id: session } }) + '\n');
  const inboxFile = join(inbox, session + '.jsonl');
  await writeFile(inboxFile, '');
  const calls = join(root, 'provider-calls.jsonl'), pids = join(root, 'provider-pids.jsonl');
  const codex = join(root, 'fake-codex.mjs'), claude = join(root, 'fake-claude.mjs');
  await writeFile(codex, `#!/usr/bin/env node
import { appendFile, readFile, writeFile } from 'node:fs/promises';
import { spawn } from 'node:child_process';
await appendFile(process.env.SYNTHETIC_PROVIDER_CALLS, JSON.stringify({ argv: process.argv.slice(2), at: Date.now() }) + '\\n');
await appendFile(process.env.SYNTHETIC_PROVIDER_PIDS, JSON.stringify(process.pid) + '\\n');
if (${JSON.stringify(descendants)}) {
  const child = spawn(process.execPath, ['-e', 'setInterval(()=>{},1000)'], { stdio: 'ignore' });
  await appendFile(process.env.SYNTHETIC_PROVIDER_PIDS, JSON.stringify(child.pid) + '\\n');
}
await new Promise(resolve => setTimeout(resolve, ${queueDelay}));
if (${JSON.stringify(killGate)}) {
  const children = (await readFile('/proc/' + process.ppid + '/task/' + process.ppid + '/children', 'utf8')).trim().split(/\\s+/).filter(Boolean);
  const gates = [];
  for (const id of children) {
    if (Number(id) === process.pid) continue;
    try {
      const argv = (await readFile('/proc/' + id + '/cmdline', 'utf8')).split('\\0');
      if (argv.some(arg => arg.endsWith('/mesh-comms.py')) && argv.includes('lease')) gates.push(Number(id));
    } catch { /* An unrelated phase child may already have exited. */ }
  }
  if (gates.length !== 1) throw new Error('expected exactly one synthetic gate lease');
  process.kill(gates[0], 'SIGKILL');
  await writeFile(process.env.SYNTHETIC_KILLED_GATE, JSON.stringify(gates[0]));
}
`);
  await writeFile(claude, `#!/usr/bin/env node
import { appendFile } from 'node:fs/promises';
await appendFile(process.env.SYNTHETIC_PROVIDER_CALLS, JSON.stringify({ argv: process.argv.slice(2), at: Date.now() }) + '\\n');
await appendFile(process.env.SYNTHETIC_PROVIDER_PIDS, JSON.stringify(process.pid) + '\\n');
await new Promise(resolve => setTimeout(resolve, ${inventoryDelay}));
console.log('[]');
`);
  await chmod(codex, 0o755); await chmod(claude, 0o755);
  const requests = [];
  const server = createAppServer(async (message, peer) => {
    requests.push(message);
    if (!message.id) return;
    if (message.method === 'thread/turns/list') {
      peer.send({ id: message.id, result: { data: [{ id: 'fixture-turn', status: stalledSteer ? 'inProgress' : 'completed' }] } });
    } else if (stalledSteer && message.method === 'turn/steer') {
      // A deliberately nonresponsive fake provider, never a native session.
    } else peer.send({ id: message.id, result: {} });
  });
  const socket = join(root, 'app.sock');
  await new Promise(resolve => server.listen(socket, resolve));
  const lockers = [];
  const env = { ...process.env, HOME: root, CODEX_HOME: join(root, 'codex-home'), CLAUDE_CONFIG_DIR: join(root, 'claude-home'),
    CODEX_SESSION_ROOT: sessions, CLAUDE_SESSION_ROOT: sessions, CODEX_STATE_DB: join(root, 'missing.db'),
    CODEX_BIN: codex, CLAUDE_BIN: claude, CODEX_REMOTE_SOCK: socket, CODEX_NO_REMOTE: '', AGENT_STEER_TIMEOUT_MS: '15000',
    AGENT_WRITER_PROC_ROOT: proc, AGENT_CLAUDE_INVENTORY_TIMEOUT_MS: '15000',
    SYNTHETIC_PROVIDER_CALLS: calls, SYNTHETIC_PROVIDER_PIDS: pids, SYNTHETIC_KILLED_GATE: join(root, 'killed-gate.json'),
    MESH_COMMS_STATE: join(root, 'comms'), AGENT_FALLBACK_STATE: join(root, 'fallback'), PYTHONDONTWRITEBYTECODE: '1' };
  for (const key of ['MESH_COMMS_REPLAY_FD', 'PROJECT_DIRECTOR_GUARD_PID', 'PROJECT_DIRECTOR_GUARD_CLAIM']) delete env[key];
  t.after(async () => {
    for (const child of lockers) { try { process.kill(-child.pid, 'SIGKILL'); } catch { /* Completed fixture. */ } }
    for (const pid of await records(pids)) {
      if (!await running(pid)) continue;
      try { process.kill(-pid, 'SIGKILL'); }
      catch { try { process.kill(pid, 'SIGKILL'); } catch { /* Completed fixture. */ } }
    }
    await new Promise(resolve => { server.close(resolve); server.closeAllConnections?.(); });
    await rm(root, { recursive: true, force: true });
  });
  async function invoke({ agent = 'codex', correlation = 'budget-fixture', budget = '12', extra = [], deliveryOnly = true } = {}) {
    const started = performance.now();
    const args = [join(bin, 'agent-native-call.mjs'), '--agent', agent, '--session', session,
      '--correlation-id', correlation, '--message', 'Synthetic scheduled observation', '--timeout', '5',
      ...(deliveryOnly ? ['--delivery-only'] : []), ...(budget === null ? [] : ['--delivery-budget', budget]),
      ...(agent === 'codex' ? ['--goal-resume', 'off'] : ['--managed-inbox-root', inbox]), ...extra];
    try {
      const result = await exec(process.execPath, args, { env, timeout: 14000 });
      return { code: 0, ...result, duration: performance.now() - started };
    }
    catch (error) { return { code: error.code, stdout: error.stdout || '', stderr: error.stderr || '', killed: error.killed, duration: performance.now() - started }; }
  }
  async function python(script, ...args) {
    return exec('python3', ['-B', '-c', script, ...args], { env, timeout: 4000 });
  }
  async function sql(statement) {
    return python("import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); db.execute(sys.argv[2]); db.commit()", join(env.MESH_COMMS_STATE, 'comms.sqlite'), statement);
  }
  async function lock(ms) {
    await mkdir(env.MESH_COMMS_STATE, { recursive: true, mode: 0o700 });
    const released = join(root, 'lock-released.json');
    const child = spawn('python3', ['-B', '-c', "import fcntl,sys,time,json; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); time.sleep(float(sys.argv[2])); open(sys.argv[3],'w').write(json.dumps(time.time()*1000)); fcntl.flock(f,fcntl.LOCK_UN)",
      join(env.MESH_COMMS_STATE, 'delivery.lock'), String(ms / 1000), released], { env, detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
    lockers.push(child);
    await new Promise((resolve, reject) => {
      child.once('error', reject);
      child.stdout.once('data', data => data.toString().includes('ready') ? resolve() : reject(new Error('lock fixture failed')));
    });
    return released;
  }
  return { root, env, requests, calls: () => records(calls), pids: () => records(pids), inboxFile, invoke, python, sql, lock };
}

test('budgeted queue accepts a healthy six-second enqueue before the fourteen-second outer limit with no goal RPC', async t => {
  const f = await fixture(t, { queueDelay: 6000 });
  const result = await f.invoke();
  assert.equal(result.code, 0, result.stderr);
  assert.equal(JSON.parse(result.stdout).status, 'queued');
  assert.ok(result.duration >= 6000 && result.duration < 14000, `elapsed ${result.duration}`);
  const calls = await f.calls();
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].argv, ['queue', '--thread', session, '--message', 'Synthetic scheduled observation', '--resume']);
  assert.deepEqual(f.requests, [], 'goal-resume off must not issue any app-server RPC');
});

test('queue timeout produces unknown, stops transport descendants and never claims pre-enqueue refusal', async t => {
  const f = await fixture(t, { queueDelay: 10000, descendants: true });
  const result = await f.invoke({ budget: '2' });
  assert.notEqual(result.code, 0);
  assert.equal(result.killed, false, 'inner deadline must finish before the outer kill');
  assert.ok(result.stdout.trim(), `missing timeout receipt: ${result.stderr}`);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.status, 'unknown');
  assert.equal(receipt.delivery.attempted, true);
  assert.ok(result.duration < 3000, `elapsed ${result.duration}`);
  const pids = await f.pids();
  assert.equal(pids.length, 2);
  for (let tries = 0; tries < 30 && (await Promise.all(pids.map(running))).some(Boolean); tries++) await pause(10);
  assert.deepEqual(await Promise.all(pids.map(running)), [false, false]);
  const repeated = await f.invoke({ budget: '2' });
  assert.notEqual(JSON.parse(repeated.stdout).status, 'queued');
  assert.equal((await f.calls()).length, 1, 'unknown transport must never be attempted twice');
});

test('a stalled steer remains unknown within the shared budget and never falls back to queue', async t => {
  const f = await fixture(t, { stalledSteer: true });
  const result = await f.invoke({ budget: '2', extra: ['--steer-or-queue'] });
  assert.notEqual(result.code, 0);
  assert.ok(result.stdout.trim(), `missing timeout receipt: ${result.stderr}`);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.status, 'unknown');
  assert.equal(receipt.delivery.attempted, true);
  assert.ok(result.duration < 3000, `elapsed ${result.duration}`);
  assert.ok(f.requests.some(request => request.method === 'turn/steer'));
  assert.deepEqual(await f.calls(), [], 'uncertain steer must never queue');
});

test('slow Claude ownership is bounded before enqueue and leaves the managed inbox empty', async t => {
  const f = await fixture(t, { inventoryDelay: 6000 });
  const result = await f.invoke({ agent: 'claude', budget: '2' });
  assert.equal(result.code, 78, result.stderr);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.status, 'blocked');
  assert.equal(receipt.delivery.attempted, false);
  assert.equal(receipt.ownership.discovery.complete, false);
  assert.ok(result.duration < 3000, `elapsed ${result.duration}`);
  assert.equal(await readFile(f.inboxFile, 'utf8'), '');
});

test('a temporary gate lock is awaited before a budgeted enqueue and never bypassed', async t => {
  const f = await fixture(t);
  const released = await f.lock(350);
  const result = await f.invoke({ budget: '2' });
  assert.equal(result.code, 0, result.stderr);
  assert.equal(JSON.parse(result.stdout).status, 'queued');
  const calls = await f.calls();
  assert.equal(calls.length, 1);
  assert.ok(calls[0].at >= JSON.parse(await readFile(released, 'utf8')));
  assert.ok(result.duration < 3000);
});

test('a gate lock exceeding the admission budget fails closed without a provider call', async t => {
  const f = await fixture(t);
  await f.lock(4000);
  const result = await f.invoke({ budget: '2' });
  assert.notEqual(result.code, 0);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.status, 'blocked');
  assert.equal(receipt.delivery.attempted, false);
  assert.deepEqual(await f.calls(), []);
  assert.ok(result.duration < 3000, `elapsed ${result.duration}`);
});

test('bounded admission preserves gate policy and FIFO without replaying older queued work', async t => {
  const f = await fixture(t);
  await exec('python3', ['-B', join(bin, 'mesh-comms.py'), 'queue', '--scope', 'codex', '--reason', 'synthetic FIFO test', '--by', 'test'], { env: f.env });
  const first = await f.invoke({ correlation: 'queued-first', budget: '2' });
  assert.equal(JSON.parse(first.stdout).status, 'queued');
  assert.equal(JSON.parse(first.stdout).held, true);
  await f.sql("UPDATE policy SET mode='on' WHERE scope='codex'");
  const second = await f.invoke({ correlation: 'queued-second', budget: '2' });
  assert.equal(JSON.parse(second.stdout).status, 'queued');
  assert.equal(JSON.parse(second.stdout).held, true);
  assert.deepEqual(await f.calls(), [], 'bounded lease cannot replay or overtake the first queued message');
  const result = await f.python("import sqlite3,sys,json; db=sqlite3.connect(sys.argv[1]); print(json.dumps(db.execute('SELECT status FROM deliveries ORDER BY seq').fetchall()))", join(f.env.MESH_COMMS_STATE, 'comms.sqlite'));
  assert.deepEqual(JSON.parse(result.stdout), [['queued'], ['queued']]);
});

test('bounded admission still expires old queued work before admitting a new message', async t => {
  const f = await fixture(t);
  await exec('python3', ['-B', join(bin, 'mesh-comms.py'), 'queue', '--scope', 'codex', '--reason', 'synthetic expiry test', '--by', 'test'], { env: f.env });
  await f.invoke({ correlation: 'expired-first', budget: '2' });
  await f.sql("UPDATE deliveries SET expires=0 WHERE status='queued'");
  await f.sql("UPDATE policy SET mode='on' WHERE scope='codex'");
  const next = await f.invoke({ correlation: 'after-expiry', budget: '2' });
  assert.equal(JSON.parse(next.stdout).status, 'queued');
  assert.notEqual(JSON.parse(next.stdout).held, true);
  assert.equal((await f.calls()).length, 1);
  const result = await f.python("import sqlite3,sys,json; db=sqlite3.connect(sys.argv[1]); print(json.dumps(db.execute('SELECT status FROM deliveries ORDER BY seq').fetchall()))", join(f.env.MESH_COMMS_STATE, 'comms.sqlite'));
  assert.deepEqual(JSON.parse(result.stdout), [['expired'], ['delivered']]);
});

test('delivery budget validation requires delivery-only and an integer from two through six hundred', async t => {
  const f = await fixture(t);
  for (const options of [{ budget: '1' }, { budget: '601' }, { budget: '2.5' }, { budget: '2', deliveryOnly: false }]) {
    const result = await f.invoke(options);
    assert.equal(result.code, 2, result.stderr);
    assert.match(result.stderr, /delivery-budget requires/);
  }
  assert.deepEqual(await f.calls(), []);
  assert.deepEqual(f.requests, []);
});


test('provider acknowledgement survives a killed gate lease as queued with a separate completion warning', async t => {
  const f = await fixture(t, { killGate: true });
  const result = await f.invoke();
  assert.equal(result.code, 0, result.stderr);
  const receipt = JSON.parse(result.stdout);
  assert.equal(receipt.status, 'queued');
  assert.equal(typeof receipt.gateCompletionError, 'string');
  assert.ok(receipt.gateCompletionError.length > 0);
  assert.equal((await f.calls()).length, 1);
  const gatePid = JSON.parse(await readFile(f.env.SYNTHETIC_KILLED_GATE, 'utf8'));
  assert.equal(await running(gatePid), false);
  assert.deepEqual(f.requests, [], 'ack preservation must not introduce goal RPC');
});

test('real role-run expiry kills the inherited Python native transport subtree before releasing the graph lock', async t => {
  const f = await fixture(t, { queueDelay: 10000, descendants: true });
  const graphState = join(f.root, 'graph'), graphBin = join(bin, 'mesh-graph.mjs');
  async function graph(...args) {
    return exec(process.execPath, [graphBin, '--state', graphState, '--json', ...args], { env: f.env, timeout: 8000 });
  }
  await graph('add', '--agent', 'codex', '--runtime-uuid', session, '--tmux-target', 'fixture-budget', '--cwd', f.root);
  const role = ['--session', 'codex:' + session, '--role', 'global-controller', '--project', 'example'];
  const claimed = JSON.parse((await graph('role', 'claim', ...role, '--ttl', '4')).stdout).claim;
  const driverPath = join(f.root, 'driver.json');
  const driver = [
    'import json,os,sys',
    'sys.path.insert(0,sys.argv[1])',
    'from mesh_group_dispatch import native_transport',
    "open(sys.argv[2],'w').write(json.dumps({'pid':os.getpid(),'pgid':os.getpgrp()}))",
    "print(json.dumps(native_transport('codex:'+sys.argv[3],'role-expiry-fixture','Synthetic scheduled observation',timeout=5,process_timeout=14,delivery_budget=12)),flush=True)",
  ].join(';');
  t.after(async () => {
    try {
      const { pid } = JSON.parse(await readFile(driverPath, 'utf8'));
      try { process.kill(-pid, 'SIGKILL'); } catch { /* Guard already terminated its group. */ }
    } catch { /* Driver may not have started. */ }
  });
  const launched = performance.now();
  const resultPromise = graph('role', 'run', ...role, '--claim-id', claimed.id, '--input',
    JSON.stringify({ argv: ['python3', '-B', '-c', driver, bin, driverPath, session] }))
    .then(result => ({ code: 0, ...result }), error => ({ code: error.code, stderr: error.stderr || '', killed: error.killed }));
  let providerPids = [];
  for (let tries = 0; tries < 200; tries++) {
    providerPids = await f.pids();
    if (providerPids.length === 2) break;
    await pause(10);
  }
  if (providerPids.length !== 2) assert.fail('fake provider must start before lease expiry: ' + JSON.stringify(await resultPromise));
  const owner = JSON.parse(await readFile(driverPath, 'utf8'));
  assert.equal(owner.pgid, owner.pid, 'role-run owns the isolated process group');
  async function procInfo(pid) {
    const fields = (await readFile(`/proc/${pid}/stat`, 'utf8')).split(') ').slice(1).join(') ').split(' ');
    return { ppid: Number(fields[1]), pgid: Number(fields[2]) };
  }
  const wrapper = (await procInfo(providerPids[0])).ppid;
  const gateAndProvider = (await readFile(`/proc/${wrapper}/task/${wrapper}/children`, 'utf8')).trim().split(/\s+/).filter(Boolean).map(Number);
  const allPids = [...new Set([owner.pid, wrapper, ...providerPids, ...gateAndProvider])];
  assert.ok(allPids.length >= 5, 'capture the Python driver, wrapper, gate, provider and descendant');
  for (const pid of allPids) assert.equal((await procInfo(pid)).pgid, owner.pid,
    'native_transport Popen and all transport descendants must inherit the role-run process group');
  const lockPath = join(graphState, 'graph.lock');
  await stat(lockPath);
  let released = false;
  while (performance.now() - launched < 6500) {
    try { await stat(lockPath); }
    catch (error) { if (error.code !== 'ENOENT') throw error; released = true; break; }
    await pause(2);
  }
  assert.ok(released, 'role-run must release its lock after the controlled lease deadline');
  assert.deepEqual(await Promise.all(allPids.map(running)), allPids.map(() => false),
    'lock release must never expose still-running transport descendants');
  const result = await resultPromise;
  assert.notEqual(result.code, 0);
  assert.notEqual(result.killed, true, 'role-run must enforce its own fence before the outer test timeout');
  assert.match(result.stderr, /guarded writer deadline exceeded/);
  assert.equal((await f.calls()).length, 1);
});

async function guardedRun(t, body, env = {}) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-role-run-')), state = join(root, 'graph'), pidPath = join(root, 'pid');
  const run = (extra, args) => exec(process.execPath, [join(bin, 'mesh-graph.mjs'), '--state', state, '--json', ...args], { env: { ...process.env, ...extra } });
  const graph = (...args) => run(env, args);
  let pid;
  t.after(async () => {
    if (pid) try { process.kill(pid, 'SIGKILL'); } catch { /* Already gone. */ }
    await rm(root, { recursive: true, force: true });
  });
  await graph('add', '--agent', 'codex', '--runtime-uuid', session, '--tmux-target', 'fixture-role-run', '--cwd', root);
  const role = ['--session', 'codex:' + session, '--role', 'global-controller', '--project', 'example'];
  const claim = JSON.parse((await graph('role', 'claim', ...role, '--ttl', '60')).stdout).claim;
  // The descendant has its own output, so closed pipes say nothing about it.
  const driver = [
    'import os,subprocess,sys',
    `child=subprocess.Popen([sys.executable,'-c',${JSON.stringify(body)}],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)`,
    'child.stdout.readline()',
    "open(sys.argv[1]+'.new','w').write(str(child.pid))",
    "os.rename(sys.argv[1]+'.new',sys.argv[1])",
  ].join('\n');
  const result = graph('role', 'run', ...role, '--claim-id', claim.id, '--input', JSON.stringify({ argv: ['python3', '-c', driver, pidPath] }))
    .then(value => ({ code: 0, ...value }), error => ({ code: error.code, stderr: error.stderr }));
  for (let tries = 0; !pid && tries < 2000; tries++) { pid = Number(await readFile(pidPath, 'utf8').catch(() => 0)); await pause(2); }
  assert.ok(pid, 'the descendant must start');
  const write = () => run({}, ['add', '--agent', 'codex', '--tmux-target', 'fixture-next-writer']);
  return { pid, result, write, lock: join(state, 'graph.lock') };
}

test('role run holds the graph lock until a slow descendant has ended', async t => {
  // Freeing this memory takes the kernel long enough to expose an early release.
  const { pid, result, lock } = await guardedRun(t, "import time; data=b'x'*200_000_000; print('ready',flush=True); time.sleep(60)");
  while (await stat(lock).catch(() => null)) await pause(1);
  assert.equal(await running(pid), false, 'the lock was released while a descendant was still ending');
  assert.equal((await result).code, 0);
});

const preload = code => ({ NODE_OPTIONS: `--import=data:text/javascript,${encodeURIComponent(code)}` });
const ignoreGroupKill = preload("const kill=process.kill.bind(process);process.kill=(pid,signal)=>pid<0&&signal==='SIGKILL'||kill(pid,signal)");
async function age(lock) { const old = Date.now() / 1000 - 65; await utimes(lock, old, old); }

test('a lock kept for a surviving process is taken over only after that process has ended', async t => {
  const { pid, result, write, lock } = await guardedRun(t, "import time; print('ready',flush=True); time.sleep(60)", ignoreGroupKill);
  const { code, stderr } = await result;
  assert.equal(code, 1);
  assert.match(stderr, /processes did not end; graph lock kept/);
  await age(lock);
  await assert.rejects(write(), /graph is busy/, 'an old lock must not admit a writer beside the survivor');
  assert.equal(await running(pid), true);
  process.kill(pid, 'SIGKILL');
  while (await running(pid)) await pause(5);
  await age(lock);
  await write();
  await assert.rejects(stat(lock), { code: 'ENOENT' });
});

test('a surviving process whose main thread has ended still keeps the lock', async t => {
  const { pid, result, write, lock } = await guardedRun(t, [
    'import ctypes,threading,time',
    "threading.Thread(target=lambda: (time.sleep(.2), print('ready',flush=True), time.sleep(60))).start()",
    'ctypes.CDLL(None).pthread_exit(None)',
  ].join('\n'), ignoreGroupKill);
  assert.equal(await running(pid), false, 'the fixture must look like a zombie');
  const { code, stderr } = await result;
  assert.equal(code, 1);
  assert.match(stderr, /processes did not end; graph lock kept/);
  await age(lock);
  await assert.rejects(write(), /graph is busy/);
  process.kill(pid, 'SIGKILL');
  while (await stat(`/proc/${pid}/task`).then(entry => entry.nlink > 3, () => false)) await pause(5);
  await age(lock);
  await write();
});

test('a kept lock ignores a later process that reuses the pid of a survivor', async t => {
  const { result, write, lock } = await guardedRun(t, "print('ready',flush=True)");
  await result;
  await mkdir(lock);
  const start = (await readFile(`/proc/${process.pid}/stat`, 'utf8')).split(') ').pop().split(' ')[19];
  const keep = async value => { await writeFile(join(lock, 'survivors.json'), JSON.stringify([{ pid: process.pid, start: value }])); await age(lock); };
  await keep(start);
  await assert.rejects(write(), /graph is busy/);
  await keep(String(Number(start) - 1));
  await write();
});

test('an invalid survivor record refuses a writer until the lock is removed by hand', async t => {
  const { result, write, lock } = await guardedRun(t, "print('ready',flush=True)");
  await result;
  const events = join(dirname(lock), 'events.jsonl'), before = await readFile(events, 'utf8');
  const start = '1', live = process.pid, missing = 2 ** 31 - 1;
  for (const [name, record] of Object.entries({
    'live pid without start': JSON.stringify([{ pid: live }]),
    'missing pid without start': JSON.stringify([{ pid: missing }]),
    'numeric start': JSON.stringify([{ pid: missing, start: 1 }]),
    'start without pid': JSON.stringify([{ start }]),
    'text pid': JSON.stringify([{ pid: String(missing), start }]),
    'one incomplete entry of two': JSON.stringify([{ pid: missing, start }, { pid: live }]),
    'truncated': JSON.stringify([{ pid: live, start }]).slice(0, -4),
    'empty file': '', 'object': '{}', 'null': 'null', 'null entry': '[null]', 'no entry': '[]',
  })) await t.test(name, async () => {
    await mkdir(lock, { recursive: true });
    await writeFile(join(lock, 'survivors.json'), record);
    await age(lock);
    await assert.rejects(write(), error => error.stderr.includes(`invalid survivor record: ${join(lock, 'survivors.json')}`) && error.stderr.includes(`remove ${lock}`));
    assert.equal(await readFile(events, 'utf8'), before);
    await stat(lock);
  });
  await rm(lock, { recursive: true });
  await write();
});

test('an old lock without a survivor record is still taken over by age', async t => {
  const { result, write, lock } = await guardedRun(t, "print('ready',flush=True)");
  await result;
  await mkdir(lock);
  await age(lock);
  await write();
  await assert.rejects(stat(lock), { code: 'ENOENT' });
});

test('role run ignores an unrelated group that reuses its group id', async t => {
  const reuse = preload(`import fs from 'node:fs'; import { syncBuiltinESMExports } from 'node:module';
    const kill = process.kill.bind(process), read = fs.readFileSync, list = fs.readdirSync; let group;
    process.kill = (pid, signal) => { if (pid < 0 && signal === 'SIGKILL') group = -pid; return signal === 0 && pid === -group || kill(pid, signal); };
    fs.readdirSync = (path, ...rest) => group && path === '/proc' ? [String(group), String(group + 1)] : list(path, ...rest);
    fs.readFileSync = (path, ...rest) => { const pid = group && [group, group + 1].find(id => path === '/proc/' + id + '/stat');
      return pid ? pid + ' (later group) S 1 ' + group + ' ' + '0 '.repeat(16) + '9999999999 0' : read(path, ...rest); };
    syncBuiltinESMExports();`);
  const { result, lock } = await guardedRun(t, "print('ready',flush=True)", reuse);
  assert.equal((await result).code, 0);
  await assert.rejects(stat(lock), { code: 'ENOENT' });
});
