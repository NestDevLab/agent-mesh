import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { createServer, get } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { exportJWK, generateKeyPair, SignJWT } from "jose";
import "./ts-extension-resolver.mjs";

const { AgentSessionRegistry, ShellAgentSessionProvider } = await import("../src/adapters/agent-session-provider.ts");
const { cloudflarePrincipalId, resolveCloudflareAccessPrincipal } = await import("../src/mcp/cloudflare-access.ts");
const { createMeshMcpHandler } = await import("../src/mcp/mesh-mcp.ts");
const { createPlexusBrowserHandler } = await import("../src/mcp/plexus-browser.ts");
const { ShellPlexusLedgerReader } = await import("../src/mcp/plexus-ledger.ts");
const { startMeshMcpServer } = await import("../src/mcp/serve.ts");

const workspace = "workspace.demo";
const target = "agent.codex";
const prefix = "/api/plexus/v1";
const listInput = { target_agent_id: target };
const firstRef = "work:item-000";
const hiddenRef = "work:restricted";
const owner = "owner@example.test";
const other = "reader@example.test";
const service = "synthetic-service";
const stamp = "2030-01-01T00:00:00Z";
const uuid = (i) => `12345678-0000-4000-8000-${String(i).padStart(12, "0")}`;
const graphId = (i) => `codex:${uuid(i)}`;
const hiddenId = uuid(999);
const tools = ["mesh_plexus_work_items", "mesh_plexus_ledger_sessions", "mesh_agent_sessions_list", "mesh_agent_session_get", "mesh_session_status"];
const privateText = "synthetic-adapter-detail";
const roots = join(tmpdir(), "plexus-fixture-workspace");

function authInfo(selector) {
  const kind = selector === service ? "service" : "user";
  return {
    token: "fixture", clientId: selector, scopes: [], expiresAt: Math.floor(Date.now() / 1000) + 60,
    extra: { cloudflareAccessIdentity: { kind, selector, subject: selector } }
  };
}

function fixture() {
  const items = Array.from({ length: 205 }, (_, i) => ({
    ref: `work:item-${String(i).padStart(3, "0")}`, title: `Fixture item ${i}`, status: "open",
    updatedAt: stamp, fields: { diagnostic: privateText }, sourceRevision: "sha256:" + "a".repeat(64)
  }));
  const grant = { workspace_id: workspace, ledger_refs: items.map(item => item.ref), session_ids: [graphId(0), graphId(1)] };
  items.push({ ...items[0], ref: hiddenRef, title: privateText });
  const graph = {
    migrated: true, lastSeq: 12,
    nodes: [0, 1, 999].map(i => ({ id: `node-${i}`, agent: "codex", runtimeUuid: uuid(i), title: `Session ${i}`, updatedAt: stamp })),
    links: [0, 1, 999].map(i => ({ id: `link-${i}`, session: graphId(i), ref: firstRef, role: "works-on", until: null }))
  };
  const catalog = Array.from({ length: 105 }, (_, i) => ({
    session_id: uuid(i), agent_type: "codex", cwd: roots, updated_at: stamp, title: `Session ${i}`, summary: privateText
  }));
  catalog.push({ ...catalog[0], session_id: hiddenId, cwd: `${roots}-restricted`, title: privateText });
  const binding = {
    kind: "user", selector: owner, allowedTools: [...tools], allowedAgentIds: [target], allowedWorkspaceIds: [workspace],
    allowedDomainIds: [], ledgerReadGrants: [grant]
  };
  const bindings = [
    binding,
    { ...binding, selector: other, allowedTools: tools.filter(tool => tool !== "mesh_session_status") },
    { ...binding, kind: "service", selector: service, allowedTools: tools.slice(0, 2), plexusLedgerReadDelegate: true }
  ];
  const state = { reads: 0, onLedgerRead: undefined, rateLimitedTool: undefined };
  const provider = new ShellAgentSessionProvider({
    agentId: target, agentType: "codex", workspaceRoots: { [workspace]: [roots] },
    agentSessionPath: "fixture-session", agentSendPath: "fixture-send", agentNativeCallPath: "fixture-native",
    run: async (_file, args) => {
      if (args[0]?.endsWith("agent-session-status.mjs")) return {
        code: 0, stderr: "", stdout: JSON.stringify({ state: "busy", last_activity_at: stamp, last_step: privateText,
          checklist: [{ text: privateText, status: "active" }] })
      };
      const rows = args[2] === "list" ? catalog : catalog.filter(row => row.session_id === args[3]);
      return {
        code: rows.length || args[2] === "list" ? 0 : 3, stderr: "",
        stdout: JSON.stringify({ agent_type: "codex", metadata_available: true, sessions: rows })
      };
    }
  });
  const options = {
    gateway: {}, agents: [{ id: target, provider: "codex", name: "Synthetic provider" }],
    sessionRegistry: new AgentSessionRegistry([provider]),
    plexusLedgerReader: new ShellPlexusLedgerReader({
      bridgeRoot: fileURLToPath(new URL("../../tmux-bridge/bin/", import.meta.url))
    }, async (_file, args, input) => {
      state.reads += 1;
      await state.onLedgerRead?.();
      if (args.includes("show")) return JSON.stringify(graph);
      const refs = JSON.parse(input).refs;
      return JSON.stringify({ items: items.filter(item => refs.includes(item.ref)), missing: [], errors: [] });
    }),
    rateLimiter: { consume: (_id, tool) => state.rateLimitedTool !== tool },
    resolvePrincipal: (auth) => resolveCloudflareAccessPrincipal(auth, bindings, cloudflarePrincipalId("user", owner))
  };
  const browser = createPlexusBrowserHandler(options, {
    async authenticate(request) {
      const selector = request.headers.get("cf-access-jwt-assertion");
      if (selector === null) throw new Error("Missing test assertion.");
      const auth = authInfo(selector);
      return { authInfo: auth, identity: auth.extra.cloudflareAccessIdentity };
    }
  });
  const mcp = createMeshMcpHandler(options);
  return {
    binding, grant, items, graph, catalog, state,
    async request(path, query = {}, selector = owner, method = "GET") {
      const url = new URL(prefix + path, "https://gateway.example.test");
      url.search = new URLSearchParams(query);
      const response = await browser.fetch(new Request(url, {
        method, headers: selector === "" ? {} : { "cf-access-jwt-assertion": selector }
      }));
      assert.equal(response.headers.get("cache-control"), "no-store");
      return { status: response.status, body: await response.json() };
    },
    async mcp(tool, args, selector = owner) {
      const response = await mcp.fetch(new Request("https://gateway.example.test/agent-mesh", {
        method: "POST",
        headers: {
          "content-type": "application/json", accept: "application/json, text/event-stream",
          "mcp-protocol-version": "2026-07-28", "mcp-method": "tools/call", "mcp-name": tool
        },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call", params: {
          name: tool, arguments: args, _meta: {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": { name: "browser-parity", version: "1" },
            "io.modelcontextprotocol/clientCapabilities": {}
          }
        } })
      }), { authInfo: authInfo(selector) });
      const { result } = await response.json();
      return result?.isError === false || (result?.isError === undefined && result?.content)
        ? JSON.parse(result.content[0].text) : null;
    }
  };
}

test("browser v1 work item list matches the owner MCP projection and redacts private fields", async () => {
  const h = fixture();
  const query = { sort: "title:asc", filter: JSON.stringify({ status: "open" }), limit: 1 };
  const mcp = await h.mcp("mesh_plexus_work_items", {
    ...query, sort: ["title:asc"], filter: { status: "open" }, view: "plexus.ledger-view/v1", format: "json"
  });
  const { status, body } = await h.request("/work-items", query);
  assert.equal(status, 200);
  assert.equal(body.version, 1);
  assert.equal(body.source_schema, mcp.schema);
  assert.equal(body.total, mcp.total);
  assert.equal(body.total, 205);
  assert.equal(body.result_revision, mcp.result_revision);
  assert.deepEqual(body.items.map(({ ref, title }) => ({ ref, title })), mcp.items.map(({ ref, title }) => ({ ref, title })));
  assert.equal(mcp.items[0].fields.diagnostic, privateText);
  assert.doesNotMatch(JSON.stringify(body), /restricted|synthetic-adapter-detail|grant_revision|thread|groups/);

  const n = h.state.reads;
  for (const selector of [other, service, "unbound@example.test"]) {
    assert.equal((await h.mcp("mesh_plexus_work_items", { view: "plexus.ledger-view/v1" }, selector)), null);
    assert.equal((await h.request("/work-items", {}, selector)).status, 403);
  }
  assert.equal((await h.request("/work-items", {}, "")).status, 401);
  assert.equal((await h.request("/work-items", {}, owner, "POST")).status, 405);
  assert.equal((await h.request("/work-items", { workspace_id: "workspace.restricted" })).status, 403);
  assert.equal(h.state.reads, n);
});

test("exact ledger links follow MCP grants independently of session catalog access", async () => {
  const h = fixture();
  const query = { ref: firstRef, limit: 1 };
  const mcp = await h.mcp("mesh_plexus_ledger_sessions", { ref: firstRef }, service);
  const first = await h.request("/work-items/sessions", query, service);
  assert.equal(first.status, 200);
  const last = await h.request("/work-items/sessions", { ...query, cursor: first.body.next_cursor }, service);
  assert.equal(last.status, 200);
  assert.equal(last.body.next_cursor, null);
  const sessions = [...first.body.sessions, ...last.body.sessions];
  assert.deepEqual(sessions.map(s => s.session), mcp.sessions.map(s => s.session));
  assert.deepEqual(sessions.map(s => s.session), [graphId(0), graphId(1)]);
  assert.doesNotMatch(JSON.stringify(sessions), /nativeId|cwd|host/);
  const n = h.state.reads;
  assert.equal((await h.request("/work-items/sessions", { ref: hiddenRef }, service)).status, 403);
  assert.equal(h.state.reads, n);
  assert.equal((await h.request("/sessions", listInput, service)).status, 403);
  assert.equal((await h.request(`/sessions/${graphId(0)}`, {}, service)).status, 403);
});

test("browser session list and detail match MCP for an equivalent agent and workspace", async () => {
  const h = fixture();
  const list = await h.mcp("mesh_agent_sessions_list", { ...listInput, limit: 100 }, other);
  const page = await h.request("/sessions", { ...listInput, limit: 100 }, other);
  assert.equal(page.status, 200);
  assert.deepEqual(page.body.sessions.map(s => s.session_id), list.sessions.map(s => s.session_id));
  assert.equal(page.body.sessions.length, 100);
  const end = await h.request("/sessions", { ...listInput, limit: 100, cursor: page.body.next_cursor }, other);
  assert.equal(end.status, 200);
  assert.equal(end.body.sessions.length, 5);
  assert.equal(end.body.next_cursor, null);
  assert.ok(end.body.sessions.every(session => session.session_id !== hiddenId));
  assert.doesNotMatch(JSON.stringify(page.body), /summary|synthetic-adapter-detail|cwd/);
  assert.equal((await h.request("/sessions", { target_agent_id: "agent.hidden" }, other)).status, 403);
  assert.equal((await h.request("/sessions", { ...listInput, workspace_id: "workspace.hidden" }, other)).status, 403);

  const detail = await h.request(`/sessions/${encodeURIComponent(graphId(0))}`);
  const raw = await h.request(`/sessions/${uuid(0)}`, listInput);
  const mcpInput = { ...listInput, session_id: uuid(0) };
  const mcpSession = await h.mcp("mesh_agent_session_get", mcpInput);
  const live = await h.mcp("mesh_session_status", mcpInput);
  assert.equal(detail.status, 200);
  assert.deepEqual(detail.body, raw.body);
  assert.equal(detail.body.session.id, graphId(0));
  assert.equal(detail.body.session.title, mcpSession.session.title);
  assert.deepEqual(detail.body.live, { state: live.state, last_activity_at: live.last_activity_at, queue_length: live.queue_length });
  assert.doesNotMatch(JSON.stringify(detail.body), /synthetic-adapter-detail|last_step|checklist/);
  const withoutStatus = await h.request(`/sessions/${graphId(0)}`, {}, other);
  assert.equal(withoutStatus.status, 200);
  assert.equal(withoutStatus.body.live, undefined);
  const invisible = await h.request(`/sessions/${hiddenId}`);
  assert.equal(invisible.status, 404);
  assert.deepEqual(invisible, await h.request(`/sessions/${uuid(998)}`));
  assert.equal(await h.mcp("mesh_agent_session_get", { ...listInput, session_id: hiddenId }), null);
  h.binding.allowedTools = h.binding.allowedTools.filter(tool => tool !== "mesh_agent_session_get");
  assert.equal((await h.request(`/sessions/${graphId(0)}`)).status, 403);
});

test("all collection cursors reject foreign queries, altered tokens and changed results", async () => {
  const h = fixture();
  const query = { limit: 1 };
  const work = (await h.request("/work-items", query)).body.next_cursor;
  const linked = (await h.request("/work-items/sessions", { ...query, ref: firstRef })).body.next_cursor;
  const list = (await h.request("/sessions", { ...query, ...listInput })).body.next_cursor;
  assert.equal((await h.request("/work-items", { limit: 200 })).body.items.length, 200);
  assert.equal((await h.request("/work-items", { ...query, cursor: work })).status, 200);
  async function stale(path, query, selector) {
    const response = await h.request(path, query, selector);
    assert.equal(response.status, 409);
    assert.equal(response.body.error.code, "cursor_stale");
  }
  await stale("/work-items", { limit: 2, cursor: work });
  await stale("/work-items", { ...query, cursor: linked });
  await stale("/work-items", { ...query, cursor: (work.startsWith("A") ? "B" : "A") + work.slice(1) });
  await stale("/work-items/sessions", { ...query, ref: h.items[1].ref, cursor: linked });
  await stale("/sessions", { ...query, ...listInput, cursor: list }, other);
  await stale("/sessions", { ...query, ...listInput, title: "Session", cursor: list });
  h.items[0].title = "Item changed";
  h.graph.nodes[0].title = "Link changed";
  h.catalog[0].title = "Session changed";
  await stale("/work-items", { ...query, cursor: work });
  await stale("/work-items/sessions", { ...query, ref: firstRef, cursor: linked });
  await stale("/sessions", { ...query, ...listInput, cursor: list });

  const granted = (await h.request("/work-items/sessions", { ...query, ref: firstRef })).body.next_cursor;
  h.grant.session_ids.pop();
  await stale("/work-items/sessions", { ...query, ref: firstRef, cursor: granted });
  assert.equal((await h.request("/work-items", { limit: 201 })).status, 400);
  assert.equal((await h.request("/work-items/sessions", { ref: firstRef, limit: 101 })).status, 400);
  assert.equal((await h.request("/sessions", { ...listInput, limit: 101 })).status, 400);
  assert.equal((await h.request("/sessions", { ...listInput, limit: 0 })).status, 400);
  assert.equal((await h.request("/work-items", [["limit", "1"], ["limit", "2"]])).status, 400);
  assert.equal((await h.request("/work-items", { filter: "{" })).status, 400);
  assert.equal((await h.request("/work-items", { ledger_refs: hiddenRef })).status, 400);
});

test("browser shares the MCP tool limiter and rechecks grants after a delayed source read", async () => {
  const h = fixture();
  h.state.rateLimitedTool = tools[0];
  assert.equal((await h.request("/work-items")).status, 429);
  assert.equal(await h.mcp(tools[0], { view: "plexus.ledger-view/v1" }), null);
  assert.equal(h.state.reads, 0);
  h.state.rateLimitedTool = undefined;
  h.state.onLedgerRead = () => { h.binding.allowedTools = []; };
  const response = await h.request("/work-items");
  assert.equal(response.status, 403);
  assert.deepEqual(Object.keys(response.body).sort(), ["error", "version"]);
});

test("the serving entry point mounts v1 GET routes behind signed Access assertions", async t => {
  const directory = await mkdtemp(join(tmpdir(), "plexus-http-"));
  const config = join(directory, "config.json");
  await writeFile(config, JSON.stringify({
    stateDir: directory, agents: [], contexts: [], bindings: [{ kind: "user", selector: owner,
      allowedTools: [], allowedAgentIds: [], allowedWorkspaceIds: [], allowedDomainIds: [] }]
  }));
  const probe = createServer();
  await new Promise(resolve => probe.listen(0, "127.0.0.1", resolve));
  const port = probe.address().port;
  await new Promise(resolve => probe.close(resolve));
  const issuer = "https://access.example.test";
  const audience = "fixture-audience";
  const { publicKey, privateKey } = await generateKeyPair("ES256");
  const key = { ...await exportJWK(publicKey), kid: "fixture-key", alg: "ES256" };
  t.mock.method(globalThis, "fetch", async url => {
    assert.equal(String(url), `${issuer}/cdn-cgi/access/certs`);
    return Response.json({ keys: [key] });
  });
  const sign = aud => new SignJWT({ email: owner }).setIssuer(issuer).setAudience(aud).setSubject("fixture-subject")
    .setExpirationTime("1m").setProtectedHeader({ alg: "ES256", kid: "fixture-key" }).sign(privateKey);
  const close = await startMeshMcpServer({
    AGENT_MESH_MCP_PORT: String(port), AGENT_MESH_MCP_CONFIG: config,
    AGENT_MESH_MCP_TEAM_DOMAIN: issuer, AGENT_MESH_MCP_AUDIENCE: audience
  });
  t.after(async () => { await close(); await rm(directory, { recursive: true, force: true }); });
  const status = (path, token) => new Promise((resolve, reject) => {
    const headers = token ? { "cf-access-jwt-assertion": token } : {};
    get(`http://127.0.0.1:${port}${path}`, { headers }, response => {
      response.resume();
      resolve(response.statusCode);
    }).on("error", reject);
  });
  for (const path of ["/work-items", `/work-items/sessions?ref=${encodeURIComponent(firstRef)}`,
    "/sessions?target_agent_id=agent.codex", `/sessions/${uuid(0)}`]) {
    assert.equal(await status(prefix + path), 401);
    assert.equal(await status(prefix + path, await sign(audience)), 403);
  }
  assert.equal(await status(prefix + "/work-items", await sign("wrong-audience")), 401);
  assert.equal(await status("/api/plexus/v2/work-items"), 404);
});
