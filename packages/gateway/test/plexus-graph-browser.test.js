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
import { cloudflarePrincipalId, resolveCloudflareAccessPrincipal } from "../dist/mcp/cloudflare-access.js";
import { createMeshMcpHandler } from "../dist/mcp/mesh-mcp.js";
import { createPlexusBrowserHandler } from "../dist/mcp/plexus-browser.js";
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

async function fixture(t, { deniedNeighbours = true } = {}) {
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
  if (deniedNeighbours) {
    await edge(0, 2);
    await edge(0, 3);
  }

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
    return { token: selector, clientId: selector, scopes: [], expiresAt: Date.now() / 1000 + 300,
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
  const browser = createPlexusBrowserHandler(options, {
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

test("denied adjacency leaves the snapshot payload and its size decision unchanged", async t => {
  const h = await fixture(t, { deniedNeighbours: false });
  const atLimit = { ...query, limit: 5 };
  const tooSmall = { ...query, limit: 4 };
  const baseline = await h.request("", atLimit);
  assert.equal(baseline.status, 200);
  const overflow = await h.request("", tooSmall);
  assert.equal(overflow.status, 422);
  await h.edge(0, 2);
  await h.edge(0, 3);
  await h.link(hiddenUuid, ref);
  await h.link(outsideUuid, ref);
  const result = await h.request("", atLimit);
  assert.equal(result.status, 200);
  assert.equal(result.body.version, 1);
  assert.ok(result.body.next_cursor);
  const mcp = await h.mcp(snapshotTool, mcpQuery);
  assert.deepEqual(payload(result.body), payload(mcp.structuredContent));
  const { sessions, ledgers, links, edges } = result.body;
  assert.deepEqual(sessions.map(s => s.sessionId), [allowed, nearby]);
  assert.deepEqual(payload(result.body), payload(baseline.body));
  assert.deepEqual(await h.request("", tooSmall), overflow);
  assert.deepEqual(ledgers, [{ ref, title: "Visible item" }]);
  assert.deepEqual(links.map(l => [l.session, l.ref]), [[allowed, ref]]);
  assert.deepEqual(edges.map(e => [e.from, e.to]), [[allowed, nearby]]);
  assert.doesNotMatch(JSON.stringify(payload(result.body)), /Denied|cwd|host|nativeId|handleKey|item-a-extra|33333333|44444444/);
  assert.equal((await h.request("", { ...query, depth: 0, limit: 3 })).status, 200);
  assert.equal((await h.request("", { ...query, limit: 201 })).status, 400);
  const direct = await h.request("", { workspace_id: workspace, sessions: JSON.stringify([`codex:${hiddenUuid}`]) });
  assert.deepEqual(direct.body.sessions, []);
});

test("excluded aliases contribute no snapshot metadata, edges, rows or replay effects", async t => {
  const h = await fixture(t, { deniedNeighbours: false });
  const selection = { ...query, limit: 5 };
  const baseline = await h.request("", selection);
  assert.equal(baseline.status, 200);
  const cursor = baseline.body.next_cursor;
  const { node: alias } = JSON.parse(await h.graph("add", "--agent", "codex", "--tmux-target", "fixture-alias",
    "--runtime-uuid", allowedUuid, "--title", "Excluded alias", "--domains", "outside", "--status", "waiting", "--json"));
  const aliasOnly = await h.request("", selection);
  assert.equal(aliasOnly.status, 200);
  assert.deepEqual(payload(aliasOnly.body), payload(baseline.body));

  const { edge } = JSON.parse(await h.graph("link", "--from", alias.id, "--to", h.nodes[1], "--type", "spawned-by", "--json"));
  const withEdge = await h.request("", selection);
  assert.equal(withEdge.status, 200);
  assert.deepEqual(payload(withEdge.body), payload(baseline.body));
  assert.equal((await h.request("", { ...selection, limit: 4 })).status, 422);

  await h.graph("summary", "--id", alias.id, "--summary", "Excluded update", "--status", "active", "--json");
  await h.graph("edge", "end", "--id", edge.id);
  await h.graph("purge", "--id", alias.id);
  const replay = (await h.mcp(changesTool, { ...mcpQuery, cursor })).structuredContent;
  assert.deepEqual(replay, { version: 1, events: [], next_cursor: cursor });
});

test("ref-filtered replay tracks expanded snapshot members across transports and pages", async t => {
  const h = await fixture(t, { deniedNeighbours: false });
  await h.graph("add", "--tmux-target", "fixture-3", "--domains", domain);
  const { edge: path } = JSON.parse(await h.edge(1, 3));
  const shallow = await h.request("", { ...query, depth: 0 });
  const oneHop = await h.request("", query);
  const twoHops = (await h.mcp(snapshotTool, { ...mcpQuery, depth: 2 })).structuredContent;
  assert.deepEqual(shallow.body.sessions.map(s => s.sessionId), [allowed]);
  assert.deepEqual(oneHop.body.sessions.map(s => s.sessionId), [allowed, nearby]);
  assert.deepEqual(twoHops.sessions.map(s => s.sessionId), [allowed, nearby, outside]);

  await h.graph("summary", "--id", h.nodes[1], "--summary", "Visible update", "--status", "waiting", "--json");
  const first = (await h.mcp(changesTool, { ...mcpQuery, cursor: oneHop.body.next_cursor })).structuredContent;
  assert.deepEqual(first.events.map(e => [e.type, e.session]), [
    ["session.updated", nearby], ["session.state_changed", nearby]
  ]);
  const { edge: relationship } = JSON.parse(await h.edge(3, 1));
  await h.graph("edge", "end", "--id", path.id);
  await h.graph("edge", "end", "--id", relationship.id);
  await h.graph("summary", "--id", h.nodes[3], "--summary", "Still covered by the original snapshot", "--status", "waiting", "--json");
  const page = await h.request("/changes", { ...query, cursor: twoHops.next_cursor, limit: 1 });
  assert.equal(page.status, 200);
  const next = (await h.mcp(changesTool, { ...mcpQuery, cursor: page.body.next_cursor })).structuredContent;
  assert.deepEqual([page.body.events[0], ...next.events].map(e => [e.type, e.session ?? e.edgeId]), [
    ["session.updated", nearby], ["session.state_changed", nearby],
    ["edge.added", relationship.id], ["edge.ended", path.id], ["edge.ended", relationship.id],
    ["session.updated", outside], ["session.state_changed", outside]
  ]);
  const quiet = await h.request("/changes", { ...query, cursor: shallow.body.next_cursor });
  assert.deepEqual(quiet, { status: 200, body: { version: 1, events: [], next_cursor: shallow.body.next_cursor } });
});

test("filtered-only and quiet reads match, and either transport can resume a page", async t => {
  const h = await fixture(t);
  const { next_cursor: start } = (await h.mcp(snapshotTool, mcpQuery)).structuredContent;
  const quiet = await h.request("/changes", { ...query, cursor: start });
  assert.deepEqual(quiet, { status: 200, body: { version: 1, events: [], next_cursor: start } });
  await h.link(hiddenUuid, ref);
  await h.link(outsideUuid, ref);
  await h.link(nearbyUuid, hiddenRef);
  const filtered = await h.request("/changes", { ...query, cursor: start });
  assert.deepEqual(filtered, quiet);
  assert.deepEqual((await h.mcp(changesTool, { ...mcpQuery, cursor: start })).structuredContent, quiet.body);

  await h.link(nearbyUuid, ref);
  await h.edge(1, 2);
  await h.graph("summary", "--id", h.nodes[1], "--summary", "Private synthetic note", "--status", "waiting", "--json");
  const page = await h.request("/changes", { ...query, cursor: filtered.body.next_cursor });
  assert.equal(page.status, 200);
  assert.deepEqual(page.body.events.map(e => e.type), ["edge.added", "session.updated", "session.state_changed"]);
  assert.deepEqual(page.body.events.map(e => e.seq), [1, 2, 3]);
  assert.equal(page.body.next_cursor.length, start.length);
  assert.deepEqual(page.body.events.filter(e => e.type === "edge.added").map(e => [e.from, e.to]), [[nearby, ref]]);
  assert.doesNotMatch(JSON.stringify(page.body.events), /Private|host|item-a-extra|33333333|44444444/);
  const mcp = await h.mcp(changesTool, { ...mcpQuery, cursor: filtered.body.next_cursor });
  assert.deepEqual(payload(page.body), payload(mcp.structuredContent));
  assert.deepEqual((await h.request("/changes", { ...query, cursor: start })).body.events, page.body.events);
  const first = await h.request("/changes", { ...query, cursor: start, limit: 1 });
  const second = (await h.mcp(changesTool, {
    ...mcpQuery, cursor: first.body.next_cursor, limit: 1
  })).structuredContent;
  const last = await h.request("/changes", { ...query, cursor: second.next_cursor, limit: 1 });
  assert.equal(first.body.events.length, 1);
  assert.equal(second.events.length, 1);
  assert.equal(last.body.events.length, 1);
  assert.deepEqual([...first.body.events, ...second.events, ...last.body.events], page.body.events);
  const end = await h.request("/changes", { ...query, cursor: last.body.next_cursor });
  assert.deepEqual(end.body.events, []);
  assert.equal(end.body.next_cursor, last.body.next_cursor);
});

test("replay covers opening and closing an expanded neighbour's granted non-seed link", async t => {
  const h = await fixture(t);
  const start = (await h.request("", query)).body;
  const { link } = JSON.parse(await h.link(nearbyUuid, otherRef, "--title", "Neighbour item", "--json"));
  const added = (await h.mcp(changesTool, { ...mcpQuery, cursor: start.next_cursor })).structuredContent;
  assert.deepEqual(added.events.map(event => [event.type, event.edgeId, event.ref]), [
    ["edge.added", link.id, otherRef]
  ]);
  assert.deepEqual((await h.request("", query)).body.ledgers, [...start.ledgers, { ref: otherRef, title: "Neighbour item" }]);

  await h.graph("link", "close", "--link-id", link.id);
  const removed = await h.request("/changes", { ...query, cursor: added.next_cursor });
  assert.equal(removed.status, 200);
  assert.deepEqual(removed.body.events.map(event => [event.type, event.edgeId, event.ref]), [
    ["edge.ended", link.id, otherRef]
  ]);
  assert.deepEqual(payload((await h.request("", query)).body), payload(start));
});

test("replay invalidates a snapshot when a granted link expands it beyond the original members", async t => {
  const h = await fixture(t, { deniedNeighbours: false });
  await h.graph("add", "--tmux-target", "fixture-3", "--domains", domain);
  const start = (await h.request("", query)).body;
  await h.link(allowedUuid, otherRef);
  const first = await h.request("/changes", { ...query, cursor: start.next_cursor });
  assert.deepEqual(first.body.events.map(event => event.type), ["edge.added"]);

  await h.link(outsideUuid, otherRef);
  const second = (await h.mcp(changesTool, { ...mcpQuery, cursor: first.body.next_cursor })).structuredContent;
  assert.deepEqual(second.events.map(({ eventId, at, ...event }) => event), [
    { type: "snapshot.invalidated", seq: 2 }
  ]);
  assert.deepEqual((await h.request("", query)).body.sessions.map(session => session.sessionId), [allowed, nearby, outside]);
});

test("replay followed by refresh reproduces fresh snapshots over random mutation sequences", async t => {
  const h = await fixture(t, { deniedNeighbours: false });
  await h.graph("add", "--tmux-target", "fixture-3", "--domains", domain);
  const original = JSON.parse(await h.graph("show", "--json"));
  const nodes = h.nodes.map(id => original.nodes.find(node => node.id === id));
  const links = original.links.filter(link => link.until === null);
  const edges = original.edges.filter(edge => !edge.endedAt);
  let seq = original.lastSeq;
  let random = 0x7ab319c5;
  const pick = rows => {
    random = (Math.imul(random, 1664525) + 1013904223) >>> 0;
    return rows[Math.floor((random / 2 ** 32) * rows.length)];
  };
  const schema = "agent-mesh.session-graph-event.v1";
  const selections = [
    { ...query, depth: 0 },
    { ...query, depth: 1 },
    { ...query, sessions: JSON.stringify([outside]), depth: 2 },
    { workspace_id: workspace, sessions: JSON.stringify([allowed]), depth: 2 },
  ];
  async function snapshot(selection) {
    const result = await h.request("", selection);
    assert.equal(result.status, 200, JSON.stringify(result.body));
    assert.ok(result.body.next_cursor);
    return result.body;
  }
  const clients = await Promise.all(selections.map(snapshot));
  const starts = [...clients];

  function mutation() {
    const next = seq + 1;
    const at = new Date(Date.UTC(2026, 0, 1, 0, 0, next)).toISOString();
    const id = `fixture-${next}`;
    const nodeIndex = pick([0, 1, 2, 3]);
    const node = nodes[nodeIndex];
    const session = `codex:${node.runtimeUuid}`;
    const refId = pick([ref, otherRef, hiddenRef]);
    const kind = pick(["node.upserted", "node.purged", "link.opened", "link.closed",
      "edge.added", "edge.ended", "role.changed"]);
    const open = { id, session, ref: refId, role: "works-on", since: at, until: null,
      title: `Item ${next}`, source: "operator" };
    const updated = { ...node, catalogTitle: `Session ${next}`, status: pick(["active", "waiting", "quiet"]),
      domains: [pick([domain, domain, "outside"])], updatedAt: at };
    let event;
    switch (kind) {
      case "node.upserted":
        nodes[nodeIndex] = updated;
        event = { node: updated };
        break;
      case "node.purged":
        for (let index = edges.length - 1; index >= 0; index--) {
          if (edges[index].from === node.id || edges[index].to === node.id) edges.splice(index, 1);
        }
        event = { id: node.id };
        break;
      case "link.opened":
        links.push(open);
        event = { link: open };
        break;
      case "link.closed":
        if (!links.length) return mutation();
        event = { linkId: links.splice(pick(links.map((_, index) => index)), 1)[0].id };
        break;
      case "edge.added": {
        const to = pick(nodes.filter(candidate => candidate.id !== node.id));
        const edge = { id, from: node.id, to: to.id, type: "spawned-by", createdAt: at };
        edges.push(edge);
        event = { edge };
        break;
      }
      case "edge.ended":
        if (!edges.length) return mutation();
        event = { edgeId: edges.splice(pick(edges.map((_, index) => index)), 1)[0].id };
        break;
      case "role.changed":
        nodes[nodeIndex] = updated;
        links.push(open);
        event = { claim: { id }, nodes: [updated], links: [open], edges: [] };
        break;
    }
    return { schema, id, type: kind, at, seq: ++seq, ...event };
  }

  async function replay(selection, client, context) {
    // Change pages contain effects and invalidations. Either tells the consumer
    // to refresh the snapshot using the original selection, as documented.
    let cursor = client.next_cursor;
    let seen = false;
    for (;;) {
      const page = await h.request("/changes", { workspace_id: workspace,
        ...(selection.refs ? { refs: selection.refs } : {}), cursor, limit: 2 });
      assert.equal(page.status, 200, `${context}: ${JSON.stringify(page.body)}`);
      if (page.body.events.length === 0) return seen ? await snapshot(selection) : client;
      assert.notEqual(page.body.next_cursor, cursor);
      seen = true;
      cursor = page.body.next_cursor;
    }
  }

  for (let batch = 0; batch < 12; batch++) {
    const records = Array.from({ length: pick([1, 2, 3, 5]) }, mutation);
    await appendFile(h.journal, records.map(record => JSON.stringify(record) + "\n").join(""));
    await Promise.all(selections.map(async (selection, index) => {
      const fresh = await snapshot(selection);
      clients[index] = await replay(selection, clients[index], `batch ${batch}, selection ${index}`);
      assert.deepEqual(payload(clients[index]), payload(fresh), `batch ${batch}, selection ${index}`);
    }));
  }
  await Promise.all(selections.map(async (selection, index) => {
    const fresh = await snapshot(selection);
    assert.deepEqual(payload(await replay(selection, starts[index], `full replay, selection ${index}`)), payload(fresh), `full replay, selection ${index}`);
  }));
});

test("replay splits a compound record at 200 with stable IDs for admitted effects", async t => {
  const h = await fixture(t);
  const { next_cursor: cursor } = (await h.request("", query)).body;
  const { lastSeq } = JSON.parse(await h.graph("show", "--json"));
  const at = "2026-01-01T00:00:00.000Z";
  const prefix = await readFile(h.journal, "utf8");
  const edge = (index, to) => ({
    id: `edge-fixture-${index}`, from: h.nodes[0], to: h.nodes[to], type: "spawned-by"
  });
  const record = {
    schema: "agent-mesh.session-graph-event.v1", id: "fixture-role", type: "role.changed",
    at, seq: lastSeq + 1, claim: { id: "fixture-claim" }, links: [], nodes: [],
    edges: [edge(0, 1)]
  };
  await appendFile(h.journal, JSON.stringify(record) + "\n");
  const single = await h.request("/changes", { ...query, cursor, limit: 200 });
  assert.equal(single.status, 200);
  assert.equal(single.body.events.length, 1);

  const edges = Array.from({ length: 201 }, (_, index) => edge(index, 1));
  edges.splice(0, 0, edge("denied-first", 2));
  edges.splice(200, 0, edge("denied-middle", 2));
  edges.push(edge("denied-last", 3));
  const filtered = { ...record, id: "fixture-denied", type: "edge.added", edge: edge("denied-record", 2) };
  await writeFile(h.journal, prefix + JSON.stringify(filtered) + "\n" +
    JSON.stringify({ ...record, seq: lastSeq + 2, edges }) + "\n");
  const first = await h.request("/changes", { ...query, cursor, limit: 200 });
  assert.equal(first.status, 200);
  assert.equal(first.body.events.length, 200);
  assert.deepEqual(first.body.events[0], single.body.events[0]);
  const last = (await h.mcp(changesTool, { ...mcpQuery, cursor: first.body.next_cursor, limit: 1 })).structuredContent;
  assert.equal(last.events.length, 1);
  const all = [...first.body.events, ...last.events];
  assert.deepEqual(all.map(e => e.seq), Array.from({ length: 201 }, (_, index) => index + 1));
  assert.deepEqual(all.map(e => e.edgeId), Array.from({ length: 201 }, (_, index) => `edge-fixture-${index}`));
  assert.equal(new Set(all.map(e => e.eventId)).size, 201);
  const end = await h.request("/changes", { ...query, cursor: last.next_cursor });
  assert.deepEqual(end.body.events, []);
  assert.equal(end.body.next_cursor, last.next_cursor);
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
  await h.graph("summary", "--id", h.nodes[0], "--summary", "Synthetic state change", "--status", "waiting", "--json");
  const partial = await h.request("/changes", { ...query, cursor, limit: 1 });
  assert.deepEqual(partial.body.events.map(event => event.type), ["session.updated"]);
  const oldEvents = await readFile(h.journal);
  await h.graph("compact", "--all-history", "--apply");
  await stale({});
  await stale({ cursor: partial.body.next_cursor });
  assert.equal((await h.mcp(changesTool, { ...mcpQuery, cursor })).content[0].text, "cursor_stale");
  const reset = (await h.request("", query)).body.next_cursor;
  assert.equal((await h.request("/changes", { ...query, cursor: reset })).status, 200);
  // An interrupted compaction can leave the snapshotted prefix in the journal.
  await h.graph("summary", "--id", h.nodes[0], "--summary", "Synthetic update", "--json");
  await writeFile(h.journal + ".fixture", Buffer.concat([oldEvents, await readFile(h.journal)]));
  await rename(h.journal + ".fixture", h.journal);
  const retained = await h.request("/changes", { ...query, cursor: reset });
  assert.equal(retained.status, 200);
  assert.deepEqual(retained.body.events.map(event => event.type), ["session.updated"]);
  h.grant.session_ids.pop();
  await stale({ cursor: reset });
});

test("filtered replay fits a small heap while reconstructing effect-bearing session churn", async t => {
  const h = await fixture(t);
  const { next_cursor: cursor } = (await h.request("", query)).body;
  const { lastSeq } = JSON.parse(await h.graph("show", "--json"));
  let seq = lastSeq;
  const at = "2026-01-01T00:00:00.000Z";
  const schema = "agent-mesh.session-graph-event.v1";
  let batch = "";
  for (let index = 1; index <= 150_000; index++) {
    const uuid = `55555555-5555-4555-8555-${String(index).padStart(12, "0")}`;
    const id = `fixture-node-${index}`;
    const node = { id, agent: "codex", runtimeUuid: uuid };
    batch += JSON.stringify({ schema, at, seq: ++seq, id: `fixture-upsert-${index}`, type: "node.upserted", node }) + "\n";
    batch += JSON.stringify({ schema, at, seq: ++seq, id: `fixture-renew-${index}`, type: "session.renewed",
      from: `codex:${uuid}`, to: `codex:${hiddenUuid}` }) + "\n";
    const link = { id: `fixture-link-${index}`, session: `codex:${uuid}`, ref, role: "works-on",
      since: at, until: null, source: "operator" };
    batch += JSON.stringify({ schema, at, seq: ++seq, id: `fixture-open-${index}`, type: "link.opened", link }) + "\n";
    batch += JSON.stringify({ schema, at, seq: ++seq, id: `fixture-close-${index}`, type: "link.closed", linkId: link.id }) + "\n";
    batch += JSON.stringify({ schema, at, seq: ++seq, id, type: "node.purged" }) + "\n";
    if (index % 500 === 0) {
      await appendFile(h.journal, batch);
      batch = "";
    }
  }
  h.stateHooks.replayHeap = true;
  const response = await h.request("/changes", { ...query, cursor });
  assert.deepEqual(response, { status: 200, body: { version: 1, events: [], next_cursor: cursor } });

  // A subsequent authorized effect remains reachable from the unchanged cursor.
  const edge = { id: "edge-fixture-tail", from: h.nodes[0], to: h.nodes[1], type: "spawned-by" };
  await appendFile(h.journal, JSON.stringify({ schema, at, seq: ++seq, id: "fixture-tail", type: "edge.added", edge }) + "\n");
  const tail = await h.request("/changes", { ...query, cursor });
  assert.equal(tail.status, 200);
  assert.deepEqual(tail.body.events.map(event => [event.edgeId, event.seq]), [[edge.id, 1]]);
});

test("replay fits a small heap with hundreds of thousands of compacted renewals", async t => {
  const h = await fixture(t);
  const { lastSeq } = JSON.parse(await h.graph("show", "--json"));
  const schema = "agent-mesh.session-graph-event.v1";
  const at = "2026-01-01T00:00:00.000Z";
  const count = 300_000;
  const record = { schema, at, type: "session.renewed", from: allowed, to: nearby };
  for (let first = 0; first < count; first += 1000) {
    const batch = Array.from({ length: 1000 }, (_, offset) => {
      const index = first + offset + 1;
      return JSON.stringify({ ...record, id: `fixture-renew-${index}`, seq: lastSeq + index }) + "\n";
    });
    await appendFile(h.journal, batch.join(""));
  }
  const compacted = JSON.parse(await h.graph("compact", "--apply", "--all-history", "--json"));
  assert.equal(compacted.events, lastSeq + count);
  const { next_cursor: cursor } = (await h.request("", query)).body;
  h.stateHooks.replayHeap = true;
  const response = await h.request("/changes", { ...query, cursor });
  assert.deepEqual(response, { status: 200, body: { version: 1, events: [], next_cursor: cursor } });

  const edge = { id: "edge-after-compaction", from: h.nodes[0], to: h.nodes[1], type: "spawned-by" };
  await appendFile(h.journal, JSON.stringify({ schema, at, seq: lastSeq + count + 1,
    id: "retained-edge", type: "edge.added", edge }) + "\n");
  const replay = (await h.mcp(changesTool, { ...mcpQuery, cursor })).structuredContent;
  assert.deepEqual(replay.events.map(event => [event.edgeId, event.seq]), [[edge.id, 1]]);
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

test("one signed browser session can read ledger links, graph snapshots and changes with separate cursors", async t => {
  const h = await fixture(t);
  await h.link(nearbyUuid, ref);
  h.bindings[0].allowedTools = [snapshotTool, changesTool, "mesh_plexus_ledger_sessions"];
  const config = join(h.stateRoot, "config.json");
  await writeFile(config, JSON.stringify({
    stateDir: join(h.stateRoot, "gateway"),
    agents: [],
    contexts: [workspace, otherWorkspace].map(id => ({
      id, type: "workspace", name: "Fixture workspace", parent_id: null,
      policy_profile: "private", status: "active"
    })),
    plexusLedger: { bridgeRoot, ownerPrincipalId: cloudflarePrincipalId("user", principal) },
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
    const linkedPath = "/api/plexus/v1/work-items/sessions";
    const linkedQuery = { workspace_id: workspace, ref, limit: 1 };
    const linked = await request(linkedPath, linkedQuery, token);
    assert.equal(linked.status, 200);
    const page = await linked.json();
    assert.equal(page.sessions.length, 1);
    assert.ok(page.next_cursor);
    for (const [path, params] of [
      [linkedPath, { ...linkedQuery, cursor }],
      [prefix + "/changes", { ...query, cursor: page.next_cursor }]
    ]) {
      const wrongCursor = await request(path, params, token);
      assert.equal(wrongCursor.status, 409);
      assert.equal((await wrongCursor.json()).error.code, "cursor_stale");
    }
    assert.equal((await request(prefix, query)).status, 401);
    assert.equal((await request(prefix, query, await sign({ aud: "different-audience" }))).status, 401);
    for (const invalid of [await sign({ exp: undefined }),
      await assertion().setProtectedHeader({ alg: "ES256", kid: "fixture-ec" }).sign(ec.privateKey)]) {
      for (const path of [prefix, prefix + "/changes", linkedPath]) {
        const denied = await request(path, {}, invalid);
        assert.equal(denied.status, 401);
        assert.equal(denied.headers.get("cache-control"), "no-store");
        assert.equal((await denied.json()).error.code, "authentication_required");
      }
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
