import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chmod, mkdir, mkdtemp, rm, stat, writeFile } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { inspectCodexWriters } from '../bin/codex-writer-ownership.mjs';
import { writeCodexProcess } from './fixtures/codex-writer-inventory.mjs';

const session = '11111111-1111-4111-8111-111111111111';
async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-writer-users-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  await chmod(root, 0o755);
  const procRoot = join(root, 'proc'), codexHome = join(root, 'home'), lockRoot = join(codexHome, 'thread-writer-locks');
  await mkdir(procRoot); await mkdir(lockRoot, { recursive: true });
  await chmod(codexHome, 0o755); await chmod(lockRoot, 0o755);
  const lock = join(lockRoot, `${session}.lock`);
  await writeFile(lock, ''); await chmod(lock, 0o666);
  const owner = await stat(lock);
  const foreign = owner.uid === 1001 ? 1002 : 1001;
  const foreignGroup = owner.gid === 1001 ? 1002 : 1001;
  const hidden = new Set();
  const readdir = fs.readdirSync;
  const mock = t.mock.method(fs, 'readdirSync', (path, ...args) => {
    if (hidden.has(String(path))) throw Object.assign(new Error('fixture descriptors denied'), { code: 'EACCES' });
    return readdir(path, ...args);
  });
  syncBuiltinESMExports();
  t.after(() => { mock.mock.restore(); syncBuiltinESMExports(); });
  return { root, procRoot, codexHome, lockRoot, lock, owner, foreign, foreignGroup,
    inspect: options => inspectCodexWriters(session, { procRoot, codexHome, ...options }),
    process: async (pid, options = {}) => {
      const path = await writeCodexProcess(procRoot, pid, { uids: Array(4).fill(foreign), gids: Array(4).fill(foreignGroup), ...options });
      if (options.hidden !== false) hidden.add(join(path, 'fd'));
      return path;
    },
  };
}

for (const gate of ['private lock', 'private directory', 'private ancestor', 'foreign group directory']) {
  test(`several foreign non-root users are excluded by a verified ${gate}`, async t => {
    const f = await fixture(t);
    if (gate === 'private lock') await chmod(f.lock, 0o600);
    if (gate === 'private directory') await chmod(f.lockRoot, 0o700);
    if (gate === 'private ancestor') await chmod(f.codexHome, 0o700);
    if (gate === 'foreign group directory') await chmod(f.codexHome, 0o750);
    for (let i = 0; i < 3; i++) await f.process(100 + i, { uids: Array(4).fill(f.foreign + i) });
    assert.deepEqual(f.inspect(), { writers: [], complete: true });
  });
}

for (const scenario of ['world-readable lock', 'world-writable lock', 'matching primary group', 'matching supplementary group', 'matching saved group', 'extended ACL', 'ACL unavailable', 'malformed ACL', 'missing credentials', 'privileged capability']) {
  test(`unreadable Codex remains unknown: ${scenario}`, async t => {
    const f = await fixture(t);
    await chmod(f.codexHome, 0o750);
    const options = {};
    let readAcl;
    if (scenario.startsWith('world-')) {
      await chmod(f.codexHome, 0o755);
      await chmod(f.lock, scenario === 'world-readable lock' ? 0o644 : 0o622);
    }
    if (scenario === 'matching primary group') options.gids = Array(4).fill(f.owner.gid);
    if (scenario === 'matching supplementary group') options.groups = [f.owner.gid];
    if (scenario === 'matching saved group') options.gids = [f.foreignGroup, f.foreignGroup, f.owner.gid, f.foreignGroup];
    if (scenario === 'extended ACL') readAcl = () => `user::rwx\nuser:${f.foreign}:r-x\ngroup::r-x\nmask::r-x\nother::---\n`;
    if (scenario === 'ACL unavailable') readAcl = () => { throw new Error('fixture ACL unavailable'); };
    if (scenario === 'malformed ACL') readAcl = () => 'user::rwx\ngroup::rwx\nother::---\n';
    if (scenario === 'privileged capability') options.caps = '2';
    const path = await f.process(100, options);
    if (scenario === 'missing credentials') await writeFile(join(path, 'status'), 'Uid:\t1\t1\t1\t1\n');
    assert.deepEqual(f.inspect(readAcl ? { readAcl } : {}), { writers: [], complete: false });
  });
}

for (let slot = 0; slot < 4; slot++) {
  test(`real root Codex in UID slot ${slot} remains unknown despite private permissions`, async t => {
    const f = await fixture(t);
    await chmod(f.codexHome, 0o700); await chmod(f.lock, 0o600);
    const uids = Array(4).fill(f.foreign); uids[slot] = 0;
    await f.process(100, { uids });
    assert.deepEqual(f.inspect(), { writers: [], complete: false });
  });
}

for (const executable of ['/usr/bin/runuser', null, '/usr/bin/python3']) {
  test(`wrapper arguments never identify a writer (${executable ?? 'protected exe'})`, async t => {
    const f = await fixture(t);
    await f.process(100, { executable, argv: ['runuser', '-u', 'example', '--', 'codex'], uids: [0, 0, 0, 0], lock: f.lock });
    await f.process(200, { hidden: false, lock: f.lock });
    assert.deepEqual(f.inspect(), { writers: [{ pid: 200, kind: 'codex', role: 'cli' }], complete: true });
  });
}

test('a readable non-Codex executable is excluded even with forged Codex argv zero', async t => {
  const f = await fixture(t);
  await f.process(100, { executable: '/usr/bin/python3', argv: ['codex'], uids: [0, 0, 0, 0], lock: f.lock });
  assert.deepEqual(f.inspect(), { writers: [], complete: true });
});

test('positive CLI owner survives an incomplete inventory containing real root Codex', async t => {
  const f = await fixture(t);
  await f.process(100, { hidden: false, lock: f.lock });
  await f.process(200, { uids: [0, 0, 0, 0] });
  assert.deepEqual(f.inspect(), { writers: [{ pid: 100, kind: 'codex', role: 'cli' }], complete: false });
});

for (const kind of ['unrelated named user', 'unrelated named group', 'named user denial']) {
  test(`extended ACL can prove foreign access denied: ${kind}`, async t => {
    const f = await fixture(t);
    await chmod(f.codexHome, 0o750);
    await f.process(100);
    const entry = kind === 'named user denial' ? `user:${f.foreign}:---` : kind === 'unrelated named user' ? `user:${f.foreign + 100}:r-x` : `group:${f.foreignGroup + 100}:r-x`;
    assert.deepEqual(f.inspect({ readAcl: () => `user::rwx\n${entry}\ngroup::r-x\nmask::r-x\nother::---\n` }), { writers: [], complete: true });
  });
}

test('an unidentified process with fully observable empty descriptors cannot hold the lock', async t => {
  const f = await fixture(t);
  await f.process(100, { executable: null, argv: [], hidden: false });
  assert.deepEqual(f.inspect(), { writers: [], complete: true });
});

for (const [name, entry, mask, expected] of [
  ['named group grant', f => `group:${f.foreignGroup}:r-x`, 'r-x', false],
  ['matching named user takes precedence over a group grant', f => `user:${f.foreign}:---\ngroup:${f.foreignGroup}:r-x`, 'r-x', true],
]) {
  test(`extended ACL evaluation: ${name}`, async t => {
    const f = await fixture(t);
    await chmod(f.codexHome, 0o750);
    await f.process(100);
    assert.equal(f.inspect({ readAcl: () => `user::rwx\n${entry(f)}\ngroup::r-x\nmask::${mask}\nother::---\n` }).complete, expected);
  });
}
