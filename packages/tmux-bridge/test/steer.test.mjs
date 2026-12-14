import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdir, mkdtemp, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { createAppServer } from "./fixtures/fake-app-server.mjs";

const session = "22222222-2222-4222-8222-222222222222";
const bridge = fileURLToPath(new URL("../bin/agent-session.sh", import.meta.url));

async function fixture(t, respond, onPong) {
  const root = await mkdtemp(join(tmpdir(), "mesh-steer-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const procRoot = join(root, "proc");
  await mkdir(procRoot);
  const sock = join(root, "server.sock");
  const requests = [];
  const server = createAppServer((message, peer) => {
    requests.push(message);
    if (message.id) respond(message, peer);
  }, onPong);
  await new Promise((resolve) => server.listen(sock, resolve));
  t.after(() => new Promise((resolve) => { server.close(resolve); server.closeAllConnections?.(); }));
  const run = (agent, args, extra = {}) => new Promise((resolve) => {
    execFile("bash", [bridge, "--agent", agent, "steer", ...args], {
      cwd: root,
      env: { ...process.env, HOME: root, CODEX_HOME: join(root, ".codex"), CODEX_REMOTE_SOCK: sock, CODEX_NO_REMOTE: "", MESH_GRAPH_DISABLE: "1", AGENT_WRITER_PROC_ROOT: procRoot, AGENT_STEER_TIMEOUT_MS: "3000", ...extra },
      timeout: 10000,
    }, (error, stdout, stderr) => resolve({ code: error?.code || 0, stdout, stderr }));
  });
  return { requests, run, root, procRoot };
}

const activeTurn = (message, peer) => {
  if (message.method === "thread/turns/list") peer.send({ id: message.id, result: { data: [{ id: "turn-1", status: "inProgress" }] } });
  else if (message.method === "turn/steer") peer.send({ id: message.id, result: { turnId: "turn-1" } });
  else peer.send({ id: message.id, result: {} });
};

test("steer targets the active turn with the expected turn id", async (t) => {
  const f = await fixture(t, activeTurn);
  const response = await f.run("codex", [session, "--message", "Stop and read this", "--json"]);
  assert.equal(response.code, 0, response.stderr);
  assert.deepEqual(JSON.parse(response.stdout), { agent: "codex", sessionId: session, status: "steered", turnId: "turn-1" });
  assert.deepEqual(f.requests.map((request) => request.method), ["initialize", "initialized", "thread/read", "thread/turns/list", "turn/steer"]);
  assert.equal(f.requests[0].params.capabilities.experimentalApi, true);
  assert.deepEqual(f.requests[2].params, { threadId: session, includeTurns: false });
  assert.deepEqual(f.requests[3].params, { threadId: session, limit: 1, sortDirection: "desc", itemsView: "notLoaded" });
  assert.deepEqual(f.requests[4].params, {
    threadId: session,
    input: [{ type: "text", text: "Stop and read this", text_elements: [] }],
    expectedTurnId: "turn-1",
  });
});

for (const [name, data] of [["finished", [{ id: "turn-1", status: "completed" }]], ["empty", []]]) {
  test(`steer sends nothing on a ${name} thread`, async (t) => {
    const f = await fixture(t, (message, peer) => {
      peer.send({ id: message.id, result: message.method === "thread/turns/list" ? { data } : {} });
    });
    const response = await f.run("codex", [session, "--message", "Too late"]);
    assert.equal(response.code, 3);
    assert.match(response.stderr, /no active turn; nothing was sent/);
    assert.equal(f.requests.some((request) => request.method === "turn/steer"), false);
  });
}

test("steer reports app-server errors", async (t) => {
  const f = await fixture(t, (message, peer) => {
    if (message.method === "turn/steer") peer.send({ id: message.id, error: { code: -32600, message: "turn is not steerable" } });
    else activeTurn(message, peer);
  });
  const response = await f.run("codex", [session, "--message", "Hello"]);
  assert.equal(response.code, 1);
  assert.match(response.stderr, /app-server: turn is not steerable/);
});

test("steer times out with an unknown outcome", async (t) => {
  const f = await fixture(t, (message, peer) => {
    if (message.method !== "turn/steer") activeTurn(message, peer);
  });
  const response = await f.run("codex", [session, "--message", "Hello"], { AGENT_STEER_TIMEOUT_MS: "300" });
  assert.equal(response.code, 124);
  assert.match(response.stderr, /outcome unknown/);
});

test("transport handles large fragmented responses and answers pings", async (t) => {
  const pongs = [];
  const f = await fixture(t, (message, peer) => {
    if (message.method === "thread/turns/list") {
      peer.ping("still-there");
      peer.sendFragmented({ id: message.id, result: { data: [{ id: "turn-1", status: "inProgress", padding: "x".repeat(200000) }] } });
    } else activeTurn(message, peer);
  }, (text) => pongs.push(text));
  const response = await f.run("codex", [session, "--message", "Hello", "--json"]);
  assert.equal(response.code, 0, response.stderr);
  assert.equal(JSON.parse(response.stdout).turnId, "turn-1");
  assert.deepEqual(pongs, ["still-there"]);
});

test("steer refuses Claude and invalid input before connecting", async (t) => {
  const f = await fixture(t, activeTurn);
  const cases = [
    ["claude", [session, "--message", "Hello"], /unsupported for claude/],
    ["codex", ["not-a-uuid", "--message", "Hello"], /complete UUID/],
    ["codex", [session], /requires --message/],
    ["codex", [session, "--message", "   "], /requires --message/],
  ];
  for (const [agent, args, expected] of cases) {
    const response = await f.run(agent, args);
    assert.equal(response.code, 1);
    assert.match(response.stderr, expected);
  }
  assert.deepEqual(f.requests, []);
});

for (const owner of ['cli', 'cli-stale-active', 'cli-incomplete', 'none', 'stale-lock', 'unknown', 'incomplete', 'app-server']) {
  test(`unloaded thread with ${owner} ownership never mistakes a live CLI for idle`, async t => {
    const f = await fixture(t, (message, peer) => {
      peer.send({ id: message.id, result: message.method === 'thread/turns/list'
        ? { data: [{ id: 'old-turn', status: owner === 'cli-stale-active' ? 'inProgress' : 'interrupted' }] }
        : message.method === 'thread/read' ? { thread: { status: { type: 'notLoaded' } } } : {} });
    });
    if (owner === 'unknown') await rm(f.procRoot, { recursive: true });
    if (['cli', 'cli-stale-active', 'cli-incomplete', 'incomplete', 'stale-lock', 'app-server'].includes(owner)) {
      const locks = join(f.root, '.codex/thread-writer-locks');
      await mkdir(locks, { recursive: true });
      const lock = join(locks, `${session}.lock`);
      await writeFile(lock, '');
      await mkdir(join(f.procRoot, '123/fd'), { recursive: true });
      await writeFile(join(f.procRoot, '123/cmdline'), ['codex', owner === 'app-server' ? 'app-server' : 'resume', session, ''].join('\0'));
      await symlink(lock, join(f.procRoot, '123/fd/7'));
      await symlink('/opt/mesh-bin/codex', join(f.procRoot, '123/exe'));
      if (owner === 'cli-incomplete') {
        await mkdir(join(f.procRoot, '999'));
        await writeFile(join(f.procRoot, '999/cmdline'), 'codex\0');
        await symlink('/opt/mesh-bin/codex', join(f.procRoot, '999/exe'));
      }
      if (owner === 'incomplete') await rm(join(f.procRoot, '123/fd'), { recursive: true });
      if (owner === 'stale-lock') await rm(join(f.procRoot, '123'), { recursive: true });
    }
    const result = await f.run('codex', [session, '--message', 'Synthetic prompt']);
    assert.equal(result.code, owner.startsWith('cli') ? 80 : ['unknown', 'incomplete'].includes(owner) ? 81 : 3, result.stderr);
    assert.equal(result.stdout, '');
    assert.equal(f.requests.some(r => r.method === 'turn/steer'), false);
    if (owner.startsWith('cli')) {
      assert.match(result.stderr, /standalone/);
      assert.match(result.stderr, /idle.*interrupt/);
      assert.doesNotMatch(result.stderr, /--resume|no active turn/);
    }
    if (['unknown', 'incomplete'].includes(owner)) {
      assert.match(result.stderr, /ownership.*unknown/);
      assert.doesNotMatch(result.stderr, /--resume|no active turn/);
    }
  });
}
