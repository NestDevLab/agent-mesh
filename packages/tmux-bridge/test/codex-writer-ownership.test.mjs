import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chmod, mkdir, mkdtemp, readFile, rename, rm, symlink, writeFile } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { inspectCodexWriters } from '../bin/codex-writer-ownership.mjs';
import { addKernelHolder, kernelLockLine, holdRealFlock, assertStillLocked } from './fixtures/codex-writer-inventory.mjs';

const session = '11111111-1111-4111-8111-111111111111';
async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-kernel-lock-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = join(root, 'store/home'), proc = join(root, 'proc');
  const lock = join(home, 'thread-writer-locks', `${session}.lock`);
  await mkdir(dirname(lock), { recursive: true }); await mkdir(proc);
  await writeFile(lock, ''); await writeFile(join(proc, 'locks'), '');
  return { root, home, proc, lock, inspect: (options = {}) => inspectCodexWriters(session, { codexHome: home, procRoot: proc, ...options }) };
}

function mockFs(t, method, replacement) {
  const mock = t.mock.method(fs, method, replacement); syncBuiltinESMExports();
  t.after(() => { mock.mock.restore(); syncBuiltinESMExports(); });
}

for (const variant of ['direct', 'home symlink', 'ancestor symlink', 'lock symlink']) {
  test(`real flock is found by device/inode through ${variant}`, async t => {
    const f = await fixture(t), holder = await holdRealFlock(t, f.lock);
    let home = f.home;
    if (variant === 'home symlink') { home = join(f.root, 'alias'); await symlink(f.home, home); }
    if (variant === 'ancestor symlink') { const alias = join(f.root, 'ancestor'); await symlink(dirname(f.home), alias); home = join(alias, 'home'); }
    if (variant === 'lock symlink') { const actual = join(f.root, 'actual.lock'); await rename(f.lock, actual); await symlink(actual, f.lock); }
    assert.deepEqual(f.inspect({ codexHome: home, procRoot: '/proc' }), { writers: [{ pid: holder.pid, kind: 'codex', role: 'cli' }], complete: true });
  });
}

test('tightening permissions after a real flock never proves absence', async t => {
  const f = await fixture(t);
  await chmod(f.lock, 0o666);
  const holder = await holdRealFlock(t, f.lock);
  await chmod(f.lock, 0o600); await chmod(f.home, 0o700);
  assertStillLocked(f.lock);
  assert.equal(f.inspect({ procRoot: '/proc' }).writers[0].pid, holder.pid);
  const read = fs.readFileSync;
  mockFs(t, 'readFileSync', (path, ...args) => {
    if (path === `/proc/${holder.pid}/cmdline`) throw Object.assign(new Error('fixture command inaccessible'), { code: 'EACCES' });
    return read(path, ...args);
  });
  assert.deepEqual(f.inspect({ procRoot: '/proc' }), { writers: [], complete: false });
});

test('an inherited real flock with its listed process gone stays unknown', async t => {
  const f = await fixture(t), holder = await holdRealFlock(t, f.lock);
  await holder.inherit();
  assertStillLocked(f.lock);
  await assert.rejects(readFile(`/proc/${holder.pid}/cmdline`), { code: 'ENOENT' });
  assert.deepEqual(f.inspect({ procRoot: '/proc' }), { writers: [], complete: false });
});

test('a replacement lock file does not inherit the previous inode owner', async t => {
  const f = await fixture(t), holder = await holdRealFlock(t, f.lock);
  assert.equal(f.inspect({ procRoot: '/proc' }).writers[0].pid, holder.pid);
  const previous = join(f.root, 'previous.lock');
  await rename(f.lock, previous); await writeFile(f.lock, '');
  assertStillLocked(previous);
  assert.deepEqual(f.inspect({ procRoot: '/proc' }), { writers: [], complete: false });
});

test('waiters alone are not owners and unrelated processes do not matter', async t => {
  const f = await fixture(t);
  await addKernelHolder(f.proc, f.lock, 200, { waiting: true, unreadable: true });
  await mkdir(join(f.proc, '300'));
  assert.deepEqual(f.inspect(), { writers: [], complete: false });
});

test('a held entry wins over its blocked waiter and preserves app-server role', async t => {
  const f = await fixture(t);
  await addKernelHolder(f.proc, f.lock, 100, { argv: ['codex', '-m', 'fixture', 'app-server'] });
  await addKernelHolder(f.proc, f.lock, 200, { waiting: true, unreadable: true });
  assert.deepEqual(f.inspect(), { writers: [{ pid: 100, kind: 'codex', role: 'app-server' }], complete: true });
});

for (const argv of [['worker', 'codex', 'app-server'], ['python3', 'holder.py'], ['codex', 'resume']]) {
  test(`every other kernel holder is a live owner (${argv[0]})`, async t => {
    const f = await fixture(t);
    await addKernelHolder(f.proc, f.lock, 100, { argv });
    assert.deepEqual(f.inspect(), { writers: [{ pid: 100, kind: 'codex', role: 'cli' }], complete: true });
  });
}

for (const content of [null, '', 'not terminated']) {
  test(`unreadable or invalid holder command stays unknown (${content === null ? 'absent' : content || 'empty'})`, async t => {
    const f = await fixture(t);
    await addKernelHolder(f.proc, f.lock, 100, { unreadable: true });
    if (content !== null) await writeFile(join(f.proc, '100/cmdline'), content);
    assert.deepEqual(f.inspect(), { writers: [], complete: false });
  });
}

test('positive live owner survives another unreadable holder', async t => {
  const f = await fixture(t);
  await addKernelHolder(f.proc, f.lock, 100);
  await addKernelHolder(f.proc, f.lock, 200, { unreadable: true });
  assert.deepEqual(f.inspect(), { writers: [{ pid: 100, kind: 'codex', role: 'cli' }], complete: false });
});

for (const failure of ['missing table', 'unreadable table', 'malformed table', 'truncated entry', 'invalid device', 'invalid inode', 'unparseable tail']) {
  test(`kernel lock evidence fails closed: ${failure}`, async t => {
    const f = await fixture(t), table = join(f.proc, 'locks');
    if (failure === 'missing table') await rm(table);
    if (failure === 'unreadable table') {
      const read = fs.readFileSync;
      mockFs(t, 'readFileSync', (path, ...args) => { if (path === table) throw Object.assign(new Error('fixture denied'), { code: 'EACCES' }); return read(path, ...args); });
    }
    if (failure === 'malformed table') await writeFile(table, 'broken\n');
    if (failure === 'truncated entry') await writeFile(table, '1: FLOCK ADVISORY WRITE 100\n');
    if (failure === 'invalid device') await writeFile(table, '1: FLOCK ADVISORY WRITE 100 zz:00:123 0 EOF\n');
    if (failure === 'invalid inode') await writeFile(table, '1: FLOCK ADVISORY WRITE 100 00:01:no 0 EOF\n');
    if (failure === 'unparseable tail') await writeFile(table, await kernelLockLine(f.lock, 100) + 'broken\n');
    assert.deepEqual(f.inspect(), { writers: [], complete: false });
  });
}

for (const code of ['EACCES', 'ELOOP', 'ENOTDIR', 'EIO']) {
  test(`unexpected lock stat error ${code} stays unknown`, async t => {
    const f = await fixture(t), original = fs.statSync;
    mockFs(t, 'statSync', (path, ...args) => { if (path === f.lock) throw Object.assign(new Error('fixture stat failure'), { code }); return original(path, ...args); });
    assert.deepEqual(f.inspect(), { writers: [], complete: false });
  });
}

test('an unheld present file stays unknown; an absent file is free even without a lock table', async t => {
  const f = await fixture(t);
  assert.deepEqual(f.inspect(), { writers: [], complete: false });
  await rm(f.lock); await rm(join(f.proc, 'locks'));
  assert.deepEqual(f.inspect(), { writers: [], complete: true });
});

test('a directory in place of a lock file is unknown', async t => {
  const f = await fixture(t);
  await rm(f.lock); await mkdir(f.lock);
  assert.deepEqual(f.inspect(), { writers: [], complete: false });
});

test('replacement during inspection makes the observation unknown', async t => {
  const f = await fixture(t), original = fs.statSync;
  let calls = 0;
  mockFs(t, 'statSync', (path, ...args) => {
    const result = original(path, ...args);
    if (path === f.lock && ++calls > 1) return { ...result, ino: result.ino + 1n };
    return result;
  });
  assert.deepEqual(f.inspect(), { writers: [], complete: false });
});

for (const [type, access] of [['POSIX', 'WRITE'], ['FLOCK', 'READ']]) {
  test(`app-server queue admission requires an exclusive flock (${type} ${access})`, async t => {
    const f = await fixture(t);
    await addKernelHolder(f.proc, f.lock, 100, { argv: ['codex', 'app-server'], type, access });
    assert.deepEqual(f.inspect(), { writers: [{ pid: 100, kind: 'codex', role: 'cli' }], complete: true });
  });
}
