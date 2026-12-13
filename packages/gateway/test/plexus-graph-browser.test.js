import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { appendFile, mkdir, mkdtemp, readFile, rename, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import test from "node:test";
import { exportJWK, generateKeyPair, SignJWT } from "jose";
import { encodeCursor } from "../../tmux-bridge/bin/plexus.mjs";
import { resolveCloudflareAccessPrincipal } from "../dist/mcp/cloudflare-access.js";
import { createMeshMcpHandler } from "../dist/mcp/mesh-mcp.js";
import { createPlexusGraphBrowserHandler } from "../dist/mcp/plexus-graph-browser.js";
import { PlexusGraphReads } from "../dist/mcp/plexus-graph.js";
import { ShellPlexusLedgerReader } from "../dist/mcp/plexus-ledger.js";
import { startMeshMcpServer } from "../dist/mcp/serve.js";

const bridgeRoot = fileURLToPath(new URL("../../tmux-bridge/bin/", import.meta.url));
const exec = promisify(execFile);
const gatewayUrl = new URL("https://gateway.example.test");
const prefix = "/api/plexus/v1/graph";
const snapshotTool = "mesh_plexus_subgraph";
const changesTool = "mesh_plexus_changes";
const workspace = "workspace.fixture";
const otherWorkspace = "workspace.other";
const domain = "fixture";
const ref = "fixture:item-a";
const otherRef = "fixture:item-b";
const hiddenRef = "fixture:item-a-extra";
const principal = "reader@example.test";
const otherPrincipal = "other@example.test";
const deniedPrincipal = "denied@example.test";
const delegate = "fixture-delegate";
const allowedUuid = "11111111-1111-4111-8111-111111111111";
const nearbyUuid = "22222222-2222-4222-8222-222222222222";
const hiddenUuid = "33333333-3333-4333-8333-333333333333";
const outsideUuid = "44444444-4444-4444-8444-444444444444";
const allowed = `codex:${allowedUuid}`;
const nearby = `codex:${nearbyUuid}`;
const outside = `codex:${outsideUuid}`;

function mcpRequest(tool, args, token) {
  return {
    method: "POST",
    headers: { "content-type": "application/json", accept: "application/json, text/event-stream",
      "mcp-protocol-version": "2026-07-28", "mcp-method": "tools/call", "mcp-name": tool,
      ...(token ? { "cf-access-jwt-assertion": token } : {}) },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: {
      name: tool, arguments: args, _meta: {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": { name: "graph-parity", version: "1" },
        "io.modelcontextprotocol/clientCapabilities": {}
      }
    } })
  };
}

async function fixture(t) {
  const stateRoot = await mkdtemp(join(tmpdir(), "plexus-graph-test-"));
  t.after(() => rm(stateRoot, { recursive: true, force: true }));
  const state = join(stateRoot, "agent-mesh", "graph");
  await mkdir(state, { recursive: true });
  const stateHooks = { reads: 0 };
  const shell = (file, args, input) => {
    const proc = exec(file, args, { env: {
      ...process.env, XDG_STATE_HOME: stateRoot, MESH_PLEXUS_HOST: "synthetic-host",
      ...(stateHooks.replayHeap ? { NODE_OPTIONS: "--max-old-space-size=32" } : {})
    } });
    proc.child.stdin.end(input);
    return proc.then(result => result.stdout);
  };
  const graph = (...args) => shell(process.execPath, [join(bridgeRoot, "mesh-graph.mjs"), "--state", state, ...args]);
  const nodes = [];
  for (const [uuid, title, nodeDomain] of [
    [allowedUuid, "Visible seed", domain], [nearbyUuid, "Visible neighbour", domain],
    [hiddenUuid, "Denied session title", domain], [outsideUuid, "Denied domain title", "outside"]
  ]) {
    const result = await graph("add", "--agent", "codex", "--tmux-target", `fixture-${nodes.length}`,
      "--runtime-uuid", uuid, "--cwd", state, "--title", title, "--domains", nodeDomain, "--json");
    nodes.push(JSON.parse(result).node.id);
  }
  await graph("migrate", "--apply");
  const link = (uuid, item, ...args) =>
    graph("link", "open", "--agent", "codex", "--runtime-uuid", uuid, "--ref", item, ...args);
  const edge = (from, to) => graph("link", "--from", nodes[from], "--to", nodes[to], "--type", "spawned-by", "--json");
  await link(allowedUuid, ref, "--title", "Visible item");
  await link(allowedUuid, hiddenRef, "--title", "Denied ref title");
  await edge(0, 1);
  await edge(0, 2);
  await edge(0, 3);

  const grant = { workspace_id: workspace, ledger_refs: [ref, otherRef], session_ids: [allowed, nearby, outside] };
  const binding = {
    kind: "user", selector: principal, allowedTools: [snapshotTool, changesTool], allowedAgentIds: [],
    allowedWorkspaceIds: [workspace, otherWorkspace], allowedDomainIds: [domain],
    ledgerReadGrants: [grant, { ...grant, workspace_id: otherWorkspace }]
  };
  const bindings = [binding, { ...binding, selector: otherPrincipal },
    { ...binding, selector: deniedPrincipal, allowedTools: [] },
    { ...binding, kind: "service", selector: delegate, plexusLedgerReadDelegate: true }];
  function auth(selector) {
    return { token: "fixture", clientId: selector, scopes: [], expiresAt: Date.now() / 1000 + 300,
      extra: { cloudflareAccessAlgorithm: "RS256",
        cloudflareAccessIdentity: { subject: selector, selector, kind: selector === delegate ? "service" : "user" } } };
  }
  const source = new ShellPlexusLedgerReader({ bridgeRoot }, async (...args) => {
    stateHooks.reads++;
    stateHooks.onRead?.();
    return shell(...args);
  });
  const options = {
    gateway: {}, agents: [], plexusGraphReads: new PlexusGraphReads(source),
    rateLimiter: { consume: (_id, tool) => stateHooks.rateLimitedTool !== tool },
    resolvePrincipal: identity => resolveCloudflareAccessPrincipal(identity, bindings)
  };
  const browser = createPlexusGraphBrowserHandler(options, {
    async authenticate(request) {
      const selector = request.headers.get("cf-access-jwt-assertion");
      if (!selector) throw new Error("Missing test assertion.");
      const authInfo = auth(selector);
      return { authInfo, identity: authInfo.extra.cloudflareAccessIdentity };
    }
  });
  const mcp = createMeshMcpHandler(options);
  return {
    graph, link, edge, nodes, grant, bindings, stateHooks, stateRoot, journal: join(state, "events.jsonl"),
    async request(path, query, selector = principal, method = "GET") {
      const url = new URL(prefix + path, gatewayUrl);
      url.search = new URLSearchParams(query);
      const response = await browser.fetch(new Request(url, { method,
        headers: selector ? { "cf-access-jwt-assertion": selector } : {} }));
      assert.equal(response.headers.get("cache-control"), "no-store");
      return { status: response.status, body: await response.json() };
    },
    async mcp(tool, args, selector = principal) {
      const request = new Request(new URL("/agent-mesh", gatewayUrl), mcpRequest(tool, args));
      const response = await mcp.fetch(request, { authInfo: auth(selector) });
      const { result, error } = await response.json();
      return result ?? { rpcError: error };
    }
  };
}

const query = { workspace_id: workspace, refs: JSON.stringify([ref]) };
const mcpQuery = { ...query, refs: [ref] };
const payload = ({ next_cursor, ...content }) => content;

test("snapshot redacts denied nodes and omits their edges, with browser and MCP parity", async t => {
  const h = await fixture(t);
  const result = await h.request("", query);
  assert.equal(result.status, 200);
  assert.equal(result.body.version, 1);
  assert.ok(result.body.next_cursor);
  const mcp = await h.mcp(snapshotTool, mcpQuery);
  assert.deepEqual(payload(result.body), payload(mcp.structuredContent));
  const { sessions, ledgers, links, edges } = result.body;
  assert.deepEqual(sessions.filter(s => !s.redacted).map(s => s.sessionId), [allowed, nearby]);
  assert.equal(sessions.filter(s => s.redacted).length, 2);
  for (const row of sessions.filter(s => s.redacted)) {
    assert.deepEqual(Object.keys(row).sort(), ["handle", "harness", "redacted"]);
  }
  assert.deepEqual(ledgers, [{ ref, title: "Visible item" }]);
  assert.deepEqual(links.map(l => [l.session, l.ref]), [[allowed, ref]]);
  assert.deepEqual(edges.map(e => [e.from, e.to]), [[allowed, nearby]]);
  assert.doesNotMatch(JSON.stringify(payload(result.body)), /Denied|cwd|host|nativeId|handleKey|item-a-extra|33333333|44444444/);
  const foreign = await h.request("", query, otherPrincipal);
  assert.ok(foreign.body.sessions.filter(s => s.redacted).every(s => !sessions.some(row => row.handle === s.handle)));
  assert.equal((await h.request("", { ...query, limit: 6 })).body.error.code, "snapshot_too_large");
  assert.equal((await h.request("", { ...query, depth: 0, limit: 3 })).status, 200);
  assert.equal((await h.request("", { ...query, limit: 201 })).status, 400);
  const direct = await h.request("", { workspace_id: workspace, sessions: JSON.stringify([`codex:${hiddenUuid}`]) });
  assert.deepEqual(direct.body.sessions, []);
});

test("replay advances through filtered events and accepts either transport's cursor", async t => {
  const h = await fixture(t);
  const { next_cursor: start } = (await h.mcp(snapshotTool, mcpQuery)).structuredContent;
  await h.link(hiddenUuid, ref);
  await h.link(outsideUuid, ref);
  await h.link(nearbyUuid, hiddenRef);
  await h.link(nearbyUuid, otherRef);
  const filtered = await h.request("/changes", { ...query, cursor: start });
  assert.equal(filtered.status, 200);
  assert.deepEqual(filtered.body.events, []);
  assert.notEqual(filtered.body.next_cursor, start);
  const quiet = await h.request("/changes", { ...query, cursor: filtered.body.next_cursor });
  assert.equal(quiet.body.next_cursor, filtered.body.next_cursor);

  await h.link(nearbyUuid, ref);
  await h.edge(1, 2);
  await h.graph("summary", "--id", h.nodes[1], "--summary", "Private synthetic note", "--status", "waiting", "--json");
  const page = await h.request("/changes", { ...query, cursor: filtered.body.next_cursor });
  assert.equal(page.status, 200);
  assert.deepEqual(page.body.events.map(e => e.type), ["edge.added", "session.updated", "session.state_changed"]);
  assert.deepEqual(page.body.events.filter(e => e.type === "edge.added").map(e => [e.from, e.to]), [[nearby, ref]]);
  assert.doesNotMatch(JSON.stringify(page.body.events), /Private|host|item-a-extra|33333333|44444444/);
  const mcp = await h.mcp(changesTool, { ...mcpQuery, cursor: filtered.body.next_cursor });
  assert.deepEqual(payload(page.body), payload(mcp.structuredContent));
  assert.deepEqual((await h.request("/changes", { ...query, cursor: start })).body.events, page.body.events);
  const first = await h.request("/changes", { ...query, cursor: start, limit: 1 });
  const rest = await h.request("/changes", { ...query, cursor: first.body.next_cursor, limit: 1 });
  assert.deepEqual([...first.body.events, ...rest.body.events], page.body.events);
});

test("changes return a reset for stale or foreign cursors and respect current grants", async t => {
  const h = await fixture(t);
  const { next_cursor: cursor } = (await h.request("", query)).body;
  async function stale(fields, selector) {
    const result = await h.request("/changes", { ...query, cursor, ...fields }, selector);
    assert.equal(result.status, 409);
    assert.equal(result.body.error.code, "cursor_stale");
  }
  await stale({}, otherPrincipal);
  await stale({ workspace_id: otherWorkspace });
  await stale({ refs: JSON.stringify([otherRef]) });
  await stale({ cursor: (cursor.startsWith("A") ? "B" : "A") + cursor.slice(1) });
  await h.link(nearbyUuid, ref);
  const oldEvents = await readFile(h.journal);
  await h.graph("compact", "--all-history", "--apply");
  await stale({});
  assert.equal((await h.mcp(changesTool, { ...mcpQuery, cursor })).content[0].text, "cursor_stale");
  const reset = (await h.request("", query)).body.next_cursor;
  assert.equal((await h.request("/changes", { ...query, cursor: reset })).status, 200);
  // An interrupted compaction can leave the snapshotted prefix in the journal.
  await h.graph("summary", "--id", h.nodes[1], "--summary", "Synthetic update", "--json");
  await writeFile(h.journal + ".fixture", Buffer.concat([oldEvents, await readFile(h.journal)]));
  await rename(h.journal + ".fixture", h.journal);
  const retained = await h.request("/changes", { ...query, cursor: reset });
  assert.equal(retained.status, 200);
  assert.deepEqual(retained.body.events.map(event => event.type), ["session.updated"]);
  h.grant.session_ids.pop();
  await stale({ cursor: reset });
});

test("filtered replay advances through a journal larger than the reader heap", async t => {
  const h = await fixture(t);
  const { next_cursor: cursor } = (await h.request("", query)).body;
  const { lastSeq } = JSON.parse(await h.graph("show", "--json"));
  const padding = "x".repeat(128 * 1024);
  for (let index = 1; index <= 400; index++) {
    const event = { schema: "agent-mesh.session-graph-event.v1", id: `fixture-${index}`,
      type: "store.migrated", at: "2026-01-01T00:00:00.000Z", seq: lastSeq + index, padding };
    await appendFile(h.journal, JSON.stringify(event) + "\n");
  }
  h.stateHooks.replayHeap = true;
  const response = await h.request("/changes", { ...query, cursor });
  assert.equal(response.status, 200);
  assert.deepEqual(response.body.events, []);
  assert.notEqual(response.body.next_cursor, cursor);
  const result = await h.graph("query", "changes", "--input", JSON.stringify({
    sinceCursor: encodeCursor({ kind: "changes", host: "synthetic-host", seq: lastSeq + 401 }),
    scope: { exact: { refs: [ref], sessions: [allowed], domains: [domain] }, handleKey: "fixture-handle-key" }
  }));
  assert.equal(JSON.parse(result).reset, true);
});

test("workspace grants, access bindings, method and shared rate limits gate reads", async t => {
  const h = await fixture(t);
  assert.equal((await h.request("", query, "")).status, 401);
  assert.equal((await h.request("", query, "unbound@example.test")).status, 403);
  assert.equal((await h.request("", query, deniedPrincipal)).status, 403);
  assert.equal((await h.request("", query, principal, "POST")).status, 405);
  assert.equal((await h.request("", { ...query, workspace_id: "workspace.denied" })).status, 403);
  assert.equal((await h.request("", { refs: query.refs })).status, 403);
  assert.equal((await h.request("", { ...query, refs: "[" })).status, 400);
  assert.equal((await h.request("", [["refs", query.refs], ["refs", query.refs]])).status, 400);
  assert.ok((await h.mcp(snapshotTool, mcpQuery, deniedPrincipal)).rpcError);
  assert.equal(h.stateHooks.reads, 0);
  assert.equal((await h.request("", query, delegate)).status, 200);
  assert.deepEqual(payload((await h.request("", query, delegate)).body),
    payload((await h.mcp(snapshotTool, mcpQuery, delegate)).structuredContent));
  h.stateHooks.rateLimitedTool = snapshotTool;
  assert.equal((await h.request("", query)).status, 429);
  assert.equal((await h.mcp(snapshotTool, mcpQuery)).content[0].text, "rate_limited");
  h.stateHooks.rateLimitedTool = undefined;
  h.stateHooks.onRead = () => { h.grant.session_ids.pop(); };
  assert.equal((await h.request("", query)).body.error.code, "denied");
  assert.equal((await h.mcp(snapshotTool, mcpQuery)).content[0].text, "denied");
});

test("both transports discard the graph result if the assertion expires during a read", async t => {
  const h = await fixture(t);
  const clock = Date.now.bind(Date);
  let offset = 0;
  t.mock.method(Date, "now", () => clock() + offset);
  h.stateHooks.onRead = () => { offset = 301_000; };
  assert.equal((await h.request("", query)).status, 401);
  offset = 0;
  assert.equal((await h.mcp(snapshotTool, mcpQuery)).content[0].text, "authentication_required");
});

test("the serving entry point mounts both v1 graph routes behind signed Access assertions", async t => {
  const h = await fixture(t);
  const config = join(h.stateRoot, "config.json");
  await writeFile(config, JSON.stringify({
    stateDir: join(h.stateRoot, "gateway"),
    agents: [],
    contexts: [workspace, otherWorkspace].map(id => ({
      id, type: "workspace", name: "Fixture workspace", parent_id: null,
      policy_profile: "private", status: "active"
    })),
    plexusLedger: { bridgeRoot },
    bindings: h.bindings
  }));
  const probe = createServer();
  await new Promise(resolve => probe.listen(0, "127.0.0.1", resolve));
  const port = probe.address().port;
  await new Promise(resolve => probe.close(resolve));
  const issuer = "https://access.example.test";
  const audience = "fixture-audience";
  const key = await generateKeyPair("RS256");
  const ec = await generateKeyPair("ES256");
  const keys = [
    { ...await exportJWK(key.publicKey), alg: "RS256", kid: "fixture-rsa" },
    { ...await exportJWK(ec.publicKey), alg: "ES256", kid: "fixture-ec" }
  ];
  const httpFetch = globalThis.fetch;
  t.mock.method(globalThis, "fetch", async url => {
    assert.equal(String(url), `${issuer}/cdn-cgi/access/certs`);
    return Response.json({ keys });
  });
  const oldStateHome = process.env.XDG_STATE_HOME;
  process.env.XDG_STATE_HOME = h.stateRoot;
  let close;
  try {
    close = await startMeshMcpServer({
      AGENT_MESH_MCP_PORT: String(port), AGENT_MESH_MCP_CONFIG: config,
      AGENT_MESH_MCP_TEAM_DOMAIN: issuer, AGENT_MESH_MCP_AUDIENCE: audience
    });
    const assertion = claims => new SignJWT({
      iss: issuer, aud: audience, sub: "fixture-subject", email: principal,
      exp: Math.floor(Date.now() / 1000) + 300, ...claims
    });
    const sign = claims => assertion(claims)
      .setProtectedHeader({ alg: "RS256", kid: "fixture-rsa" }).sign(key.privateKey);
    const request = (path, params, token) => httpFetch(`http://127.0.0.1:${port}${path}?${new URLSearchParams(params)}`, {
      headers: token ? { "cf-access-jwt-assertion": token } : {}
    });
    const token = await sign();
    const response = await request(prefix, query, token);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("cache-control"), "no-store");
    const { version, next_cursor: cursor, sessions } = await response.json();
    assert.equal(version, 1);
    assert.equal(sessions[0].sessionId, allowed);
    const callMcp = async jwt => (await httpFetch(`http://127.0.0.1:${port}/agent-mesh`,
      mcpRequest(snapshotTool, mcpQuery, jwt))).json();
    assert.deepEqual((await callMcp(token)).result.structuredContent.sessions, sessions);
    assert.equal((await request(prefix + "/changes", { ...query, cursor }, token)).status, 200);
    assert.equal((await request(prefix, query)).status, 401);
    assert.equal((await request(prefix, query, await sign({ aud: "different-audience" }))).status, 401);
    for (const invalid of [await sign({ exp: undefined }),
      await assertion().setProtectedHeader({ alg: "ES256", kid: "fixture-ec" }).sign(ec.privateKey)]) {
      assert.equal((await request(prefix, query, invalid)).status, 401);
      assert.equal((await callMcp(invalid)).result.content[0].text, "authentication_required");
    }
    assert.equal((await request("/api/plexus/v2/graph", query, token)).status, 404);
  } finally {
    try { await close?.(); }
    finally {
      if (oldStateHome === undefined) delete process.env.XDG_STATE_HOME;
      else process.env.XDG_STATE_HOME = oldStateHome;
    }
  }
});
