import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import test from 'node:test';

const exec = promisify(execFile);
const conf = fileURLToPath(new URL('../agents/codex.conf', import.meta.url));
const bridge = fileURLToPath(new URL('../bin/agent-session.sh', import.meta.url));

async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-socket-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const bin = join(root, 'bin');
  const control = join(root, '.codex/app-server-control');
  await mkdir(bin);
  await mkdir(control, { recursive: true });
  await writeFile(join(bin, 'ss'), '#!/bin/sh\nprintf "%s\\n" "$FIXTURE_LISTENING"\n', { mode: 0o755 });
  const env = { ...process.env, HOME: root, CODEX_HOME: join(root, '.codex'), PATH: `${bin}:${process.env.PATH}`, FIXTURE_LISTENING: '' };
  delete env.CODEX_REMOTE_SOCK;
  delete env.CODEX_NO_REMOTE;
  delete env.CODEX_MESH_SUBAGENT_CAP;
  return { root, bin, control, env,
    read: async (extra = {}) => {
      const { stdout } = await exec('bash', ['-euo', 'pipefail', '-c', 'source "$1"; printf "%s\\n" "$AGENT_NEW_CMD" "$AGENT_RESUME_CMD" "$AGENT_LAUNCH_WARNING"', '_', conf], { env: { ...env, ...extra } });
      const [launch, resume, warning] = stdout.trimEnd().split('\n');
      return { launch, resume, warning: warning || '' };
    },
    launch: async (extra = {}) => {
      const agents = join(root, 'agents');
      await mkdir(agents);
      const cli = join(bin, 'fixture-cli');
      await writeFile(cli, '#!/bin/bash\nprintf "›\\n"\nwhile read -r line; do :; done\n', { mode: 0o755 });
      await writeFile(join(agents, 'codex.conf'), await readFile(conf, 'utf8') + `\nAGENT_NEW_CMD="${cli}"\nAGENT_BIN="${cli}"\n`);
      const socket = `mesh-socket-test-${root.split('/').pop()}`;
      const launchEnv = { ...env, ...extra, MESH_TMUX_SOCKET: socket, AGENT_MESH_AGENTS_DIR: agents,
        XDG_CONFIG_HOME: join(root, 'config'), XDG_STATE_HOME: join(root, 'state'),
        MESH_GRAPH_DISABLE: '1', CODEX_THREAD_ID: '11111111-1111-4111-8111-111111111111',
        MESH_LAUNCH_RECORD_FILE: join(root, 'launches.jsonl') };
      t.after(async () => { try { await exec('tmux', ['-L', socket, 'kill-server']); } catch {} });
      return exec('bash', [bridge, '--agent', 'codex', '--model', 'synthetic', '--effort', 'low', 'new', root, 'fixture-target'], { env: launchEnv, timeout: 15000 });
    },
    listen: async () => {
      const target = join(root, 'target.sock');
      const server = createServer();
      await new Promise(resolve => server.listen(target, resolve));
      t.after(() => new Promise(resolve => server.close(resolve)));
      return target;
    },
  };
}

test('socket discovery resolves a symlink to a listening target under pipefail', async t => {
  const f = await fixture(t);
  const target = await f.listen();
  const link = join(f.control, 'app-server-control.sock');
  await symlink(target, link);
  const result = await f.read({ FIXTURE_LISTENING: `u_str LISTEN 0 4096 ${target} 123 * 0` });
  assert.ok(result.launch.includes(`--remote unix://${link}`), result.launch);
  assert.ok(result.resume.includes(`--remote unix://${link}`));
  assert.equal(result.warning, '');
});

for (const reason of ['no socket file', 'dangling link', 'socket present but not listening', 'ss unavailable', 'ss failed', 'CODEX_REMOTE_SOCK is empty', 'CODEX_NO_REMOTE']) {
  test(`standalone warning explains ${reason} and consequences`, async t => {
    const f = await fixture(t);
    const extra = {};
    if (reason === 'dangling link') await symlink(join(f.root, 'absent.sock'), join(f.control, 'app-server-control.sock'));
    if (reason === 'socket present but not listening') await f.listen().then(target => symlink(target, join(f.control, 'app-server-control.sock')));
    if (reason === 'ss unavailable') await writeFile(join(f.bin, 'ss'), '#!/bin/sh\nexit 127\n', { mode: 0o755 });
    if (reason === 'ss failed') await writeFile(join(f.bin, 'ss'), '#!/bin/sh\nexit 1\n', { mode: 0o755 });
    if (reason === 'CODEX_REMOTE_SOCK is empty') extra.CODEX_REMOTE_SOCK = '';
    if (reason === 'CODEX_NO_REMOTE') extra.CODEX_NO_REMOTE = '1';
    const result = await f.read(extra);
    assert.ok(!result.launch.includes('--remote'));
    assert.match(result.warning, new RegExp(reason));
    assert.match(result.warning, /no steer/);
    assert.match(result.warning, /not visible in Desktop/);
    const launched = await f.launch(extra);
    assert.equal(launched.stdout, 'fixture-target\n');
    assert.equal(launched.stderr.split('\n').filter(line => line.startsWith('WARN:')).length, 1, launched.stderr);
    assert.match(launched.stderr, new RegExp(reason));
    assert.match(launched.stderr, /no steer, not visible in Desktop/);
  });
}

test('stale regular files and substring listener matches cannot select a socket', async t => {
  const f = await fixture(t);
  const path = join(f.control, 'app-server-control.sock');
  await writeFile(path, 'stale');
  let result = await f.read({ FIXTURE_LISTENING: `u_str LISTEN 0 4096 ${path} 123 * 0` });
  assert.ok(!result.launch.includes('--remote'));
  await rm(path);
  await symlink(await f.listen(), path);
  result = await f.read({ FIXTURE_LISTENING: `u_str LISTEN 0 4096 ${join(f.root, 'target.sock')}.other 123 * 0` });
  assert.ok(!result.launch.includes('--remote'));
});

test('explicit socket override keeps precedence over automatic discovery and disable flag', async t => {
  const f = await fixture(t);
  const target = await f.listen();
  const result = await f.read({ CODEX_REMOTE_SOCK: target, CODEX_NO_REMOTE: '1' });
  assert.ok(result.launch.includes(`--remote unix://${target}`));
  assert.equal(result.warning, '');
});
