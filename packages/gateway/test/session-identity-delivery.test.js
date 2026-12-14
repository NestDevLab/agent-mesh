import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import "./ts-extension-resolver.mjs";

const { ShellAgentSessionProvider, AgentSessionRegistry } = await import("../src/adapters/agent-session-provider.ts");
const { MeshMcpFacade, FixedWindowMeshMcpRateLimiter, executeMeshTask, publicTask } = await import("../src/mcp/mesh-mcp.ts");
const { MeshTaskStore } = await import("../src/mcp/mesh-task-store.ts");
const { MeshTaskCoordinator } = await import("../src/mcp/mesh-task-coordinator.ts");
const id = "11111111-1111-4111-8111-111111111111";
const scope = { workspaceId: "workspace.example", sessionId: id };
const input = { ...scope, message: "hello", messageId: "m", contextId: "c", correlationId: "task-test", idempotencyKey: "key" };

function shell(overrides = {}) {
  const calls = [];
  const diagnostics = [];
  const run = async (command, args) => {
    calls.push({ command, args });
    const custom = await overrides.run?.(command, args, calls);
    if (custom) return custom;
    if (args[2] === "inspect") return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [{ session_id: args[3], cwd: "/workspace/project", updated_at: "2026-01-01T00:00:00Z" }] }), stderr: "" };
    if (args[2] === "writer-status") return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: id, writers: [{ pid: 123, kind: "codex" }] }), stderr: "" };
    if (command === process.execPath) return { code: 0, stdout: "answer", stderr: "" };
    throw new Error("unexpected fixture command");
  };
  return { calls, diagnostics, provider: new ShellAgentSessionProvider({ agentId: "agent.example", agentType: "codex", agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh", agentNativeCallPath: "/bridge/agent-native-call.mjs", workspaceRoots: { [scope.workspaceId]: ["/workspace"] }, run, onDiagnostic: e => diagnostics.push(e) }) };
}

test("all local selectors resolve once before read, binding and idempotency", async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-alias-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const selectors = [id, `local_${id}`, "session_example", "cse_example", "https://claude.ai/code/session_example"];
  let resolves = 0;
  const seen = [];
  const provider = { agentId: "agent.example", provider: "claude", resolve: async ({ sessionId }) => { resolves++; assert.ok(selectors.includes(sessionId)); return id; },
    get: async x => { seen.push(x.sessionId); return { session_id: x.sessionId, workspace_id: x.workspaceId }; },
    status: async x => { seen.push(x.sessionId); return { state: "free", checklist: [] }; },
    transcript: async x => { seen.push(x.sessionId); return { session_id: x.sessionId, events: [] }; } };
  const store = new MeshTaskStore({ stateDir: root });
  const coordinator = new MeshTaskCoordinator({ store, execute: async () => ({ text: "answer" }) });
  const facade = new MeshMcpFacade({ gateway: {}, sessionRegistry: new AgentSessionRegistry([provider]), taskCoordinator: coordinator,
    agents: [{ id: provider.agentId, provider: "claude" }], rateLimiter: new FixedWindowMeshMcpRateLimiter(), principal: { id: "owner", kind: "user", requesterId: "agent.sender", allowedAgentIds: [provider.agentId], allowedWorkspaceIds: [scope.workspaceId], allowedDomainIds: ["domain.example"], allowedTools: ["mesh_agent_session_get", "mesh_session_status", "mesh_agent_session_transcript", "mesh_submit"] } });
  for (const selector of selectors) {
    const before = resolves;
    await facade.getAgentSession({ targetAgentId: provider.agentId, ...scope, sessionId: selector });
    assert.equal(resolves, before + 1);
    await facade.getSessionStatus({ targetAgentId: provider.agentId, ...scope, sessionId: selector });
    await facade.getAgentSessionTranscript({ targetAgentId: provider.agentId, ...scope, sessionId: selector, limit: 1 });
    const task = await facade.submitTask({ targetAgentId: provider.agentId, ...scope, sessionId: selector, message: "same", idempotencyKey: "same" });
    assert.equal(task.task.session_id, id);
  }
  assert.ok(seen.every(x => x === id));
  assert.equal((await store.list()).length, 1);
});

test("unexpected writer crash retries exactly once before send with sanitized diagnostic", async () => {
  let inspections = 0;
  const h = shell({ run: async (_command, args) => args[2] === "writer-status" && ++inspections === 1 ? { code: 1, stdout: "", stderr: "TypeError: credential=do-not-retain\n /private/example\nNode.js v24.0.0\n" } : undefined });
  const result = await h.provider.send(input);
  assert.equal(result.ok, true);
  assert.equal(inspections, 2);
  assert.equal(h.calls.filter(c => c.command === process.execPath).length, 1);
  assert.equal(h.diagnostics[0].errorClass, "TypeError");
  assert.equal(h.diagnostics[0].exitCode, 1);
  assert.doesNotMatch(JSON.stringify(h.diagnostics), /do-not-retain|private/);
});

test("ownership refusal is never retried and no native message is sent", async () => {
  const h = shell({ run: async (_command, args) => args[2] === "writer-status" ? { code: 5, stdout: "", stderr: "ownership is unknown" } : undefined });
  const result = await h.provider.send(input);
  assert.equal(h.calls.filter(c => c.args[2] === "writer-status").length, 1);
  assert.equal(h.calls.filter(c => c.command === process.execPath).length, 0);
  assert.deepEqual([result.delivery.state, result.delivery.attempted, result.delivery.retryable], ["refused", false, true]);
});

for (const receipt of [{ status: "queued", held: true }, { status: "queued" }, { status: "unknown", delivery: { attempted: true } }]) {
  test(`native ${JSON.stringify(receipt)} preserves delivery independently of result`, async () => {
    const h = shell({ run: async command => command === process.execPath ? { code: receipt.status === "unknown" ? 70 : 0, stdout: JSON.stringify({ ...receipt, agent: "codex", sessionId: id, correlationId: input.correlationId }), stderr: "" } : undefined });
    const result = await h.provider.send({ ...input, urgent: true });
    assert.equal(result.delivery.state, receipt.status);
    assert.equal(result.reply, undefined);
    assert.equal(h.calls.filter(c => c.command === process.execPath).length, 1);
  });
}

for (const state of ["queued", "unknown", "refused"]) test(`task persists ${state} without inventing a result`, async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-receipt-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = new MeshTaskStore({ stateDir: root });
  let executions = 0;
  const delivery = { state, reason_code: "fixture", attempted: state === "refused" ? false : "unknown", retryable: false, timestamp: new Date().toISOString(), evidence_kind: "transport_receipt" };
  const coordinator = new MeshTaskCoordinator({ store, execute: async (_task, hooks) => { executions++; await hooks.recordDelivery(delivery); return {}; } });
  const task = await coordinator.call({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" }, 20);
  for (let attempt = 0; attempt < 200; attempt++) {
    task.task = await store.get(task.task.task_id);
    if (task.task.delivery?.state === state && (state !== "refused" || task.task.status === "failed")) break;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.equal(task.task.delivery.state, state);
  assert.equal(task.task.result, undefined);
  assert.equal(task.task.status, state === "refused" ? "failed" : "working");
  if (state === "refused") assert.equal(task.task.error.code, "transport_failure");
  assert.equal(publicTask(task.task).delivery.state, state);
  await coordinator.submit({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" });
  await coordinator.resume();
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(executions, 1);
});

test("a correlated result proves read while a result timeout preserves delivery", async () => {
  const task = { task_id: "task", context_id: "context", message_id: "message", target_agent_id: "agent.example", session_id: id, requester_id: "agent.sender", principal_id: "owner", workspace_id: scope.workspaceId, domain_id: "domain.example", idempotency_key: "key", message: "hello", labels: [] };
  const updates = [];
  const gateway = { submitEnvelope: async () => ({ deliveries: [{ adapter_id: "agent-session-transport", status: "delivered" }] }),
    listAudit: async () => [{ details: { adapter_id: "agent-session-transport", adapter_details: { correlation_id: task.task_id, reply: "answer" } } }] };
  await executeMeshTask(gateway, task, () => new Date(), { recordDelivery: async d => updates.push(d) });
  assert.equal(updates.at(-1).state, "read");
  gateway.listAudit = async () => [{ details: { adapter_id: "agent-session-transport", adapter_details: { correlation_id: task.task_id, result_error_code: "result_timeout" } } }];
  await assert.rejects(executeMeshTask(gateway, task, () => new Date(), { recordDelivery: async d => updates.push(d) }), { code: "result_timeout" });
  assert.equal(updates.at(-1).state, "delivered");
});

test("selector resolution hides out-of-scope candidates and cannot fall through to cloud", async () => {
  const h = shell({ run: async (command, args) => {
    if (command === "python3") return { code: 0, stdout: JSON.stringify({ candidates: [id] }), stderr: "" };
    if (args[2] === "inspect") return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [{ session_id: id, cwd: "/outside", updated_at: "2026-01-01T00:00:00Z" }] }), stderr: "" };
  } });
  await assert.rejects(h.provider.resolve({ ...scope, sessionId: "session_example" }), { code: "session_selector_unknown" });
  assert.equal(h.calls.filter(c => c.command === process.execPath).length, 0);
});

test("ambiguous and unsupported selectors have distinct errors without exposing candidates", async () => {
  const other = "22222222-2222-4222-8222-222222222222";
  const h = shell({ run: async command => command === "python3" ? { code: 0, stdout: JSON.stringify({ candidates: [id, other] }), stderr: "" } : undefined });
  await assert.rejects(h.provider.resolve({ ...scope, sessionId: "session_example" }), { code: "session_selector_ambiguous" });
  assert.equal(await h.provider.resolve({ ...scope, sessionId: "session_example", authorize: async candidate => candidate === id }), id);
  await assert.rejects(h.provider.resolve({ ...scope, sessionId: "session_example", authorize: async () => false }), { code: "session_selector_unknown" });
  const unsupported = shell({ run: async command => command === "python3" ? { code: 0, stdout: JSON.stringify({ error_code: "session_selector_unsupported" }), stderr: "" } : undefined });
  await assert.rejects(unsupported.provider.resolve({ ...scope, sessionId: "cshk_example" }), { code: "session_selector_unsupported" });
});

test("a second inspection crash records only exit and error class and never sends", async () => {
  const h = shell({ run: async (_command, args) => args[2] === "writer-status" ? { code: 1, stdout: "", stderr: "SyntaxError: private payload\nNode.js v24.0.0" } : undefined });
  const result = await h.provider.send(input);
  assert.equal(h.calls.filter(c => c.args[2] === "writer-status").length, 2);
  assert.equal(h.calls.filter(c => c.command === process.execPath).length, 0);
  assert.match(result.error, /exit=1 error=SyntaxError/);
  assert.doesNotMatch(result.error, /private|Node.js/);
  assert.equal(result.delivery.state, "refused");
});

test("mismatched native receipt never proves acceptance or a result", async () => {
  const h = shell({ run: async command => command === process.execPath ? { code: 0, stdout: JSON.stringify({ status: "queued", agent: "codex", sessionId: id, correlationId: "different" }), stderr: "" } : undefined });
  const result = await h.provider.send(input);
  assert.equal(result.delivery.state, "unknown");
  assert.equal(result.delivery.reason_code, "receipt_uncorrelated");
  assert.equal(result.reply, undefined);
});

test("tmux held and uncertain receipts survive the adapter and prevent another send", async t => {
  const { TmuxTransportAdapter } = await import("../src/adapters/tmux-transport-adapter.ts");
  for (const state of ["queued", "unknown", "refused"]) {
    const root = await mkdtemp(join(tmpdir(), "mesh-tmux-receipt-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    let sends = 0;
    const delivery = { state, reason_code: "fixture", attempted: "unknown", retryable: false, timestamp: new Date().toISOString(), evidence_kind: "transport_receipt" };
    const adapter = new TmuxTransportAdapter({ stateDir: root, sender: { send: async () => { sends++; return { ok: state === "queued", delivery }; } }, routes: [{ target_agent_id: "agent.example", tmux_target: "example", enable_real_send: true }] });
    const record = { id: "delivery", message_id: "message", target_agent_id: "agent.example" };
    const envelope = { message_id: "message", conversation_id: "conversation", correlation_id: "task", content: { text: "hello" }, ttl: 3, hop_count: 0, idempotency_key: "key", from: "agent.sender", to: "agent.example" };
    assert.equal((await adapter.dispatch(record, envelope)).status, state);
    assert.equal((await adapter.dispatch(record, envelope)).status, state);
    assert.equal(sends, 1);
  }
});

test("graph selectors resolve through the same provider under exact graph grants", async () => {
  const { PlexusGraphReads, graphSnapshotQuery } = await import("../src/mcp/plexus-graph.ts");
  const canonical = `claude:${id}`;
  const source = { readGraph: async (_operation, query) => { assert.deepEqual(query.sessions, [canonical]); return { cursor: "source", sessions: [], ledgers: [], links: [], edges: [] }; } };
  const options = { principal: { id: "reader", kind: "user", allowedTools: ["mesh_plexus_subgraph"], allowedWorkspaceIds: [scope.workspaceId], allowedDomainIds: ["domain.example"], ledgerReadGrants: [{ workspace_id: scope.workspaceId, ledger_refs: [], session_ids: [canonical] }] }, rateLimiter: new FixedWindowMeshMcpRateLimiter(), sessionRegistry: new AgentSessionRegistry([{ agentId: "agent.example", provider: "claude", resolve: async ({ authorize }) => { assert.equal(await authorize(id), true); return id; }, get: async () => ({ session_id: id }) }]) };
  await new PlexusGraphReads(source).snapshot(options, graphSnapshotQuery.parse({ sessions: ["https://claude.ai/code/session_example"] }));
});

test("explicit local evidence wins over the cloud list, including denied local aliases", async () => {
  const instance = new ShellAgentSessionProvider({ agentId: "agent.example", agentType: "claude", agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh", agentNativeCallPath: "/bridge/agent-native-call.mjs", workspaceRoots: { [scope.workspaceId]: ["/workspace"] }, cloudSessions: { [scope.workspaceId]: ["session_example"] }, run: async (command, args) => command === "python3" ? { code: 0, stdout: JSON.stringify({ candidates: [id] }), stderr: "" } : { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [{ session_id: args[3], cwd: "/workspace/project", updated_at: "2026-01-01T00:00:00Z" }] }), stderr: "" } });
  assert.equal(await instance.resolve({ ...scope, sessionId: "cse_example" }), id);
  await assert.rejects(instance.resolve({ ...scope, sessionId: "session_example", authorize: async () => false }), { code: "session_selector_unknown" });
});

test("stale completion and cancellation snapshots cannot regress newer receipt evidence", async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-receipt-race-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = new MeshTaskStore({ stateDir: root });
  const { task } = await store.create({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" });
  const stale = await store.update({ ...task, status: "working" });
  const read = { state: "read", reason_code: "correlated_result", attempted: true, retryable: false, timestamp: new Date().toISOString(), evidence_kind: "correlated_processing" };
  await store.update({ ...stale, delivery: read });
  const cancelled = await store.update({ ...stale, status: "cancelled" });
  assert.equal(cancelled.delivery.state, "read");
  const terminal = await store.update({ ...stale, status: "completed", result: { text: "late", artifacts: [] } });
  assert.equal(terminal.status, "cancelled");
  assert.equal(terminal.delivery.state, "read");
});

test("unknown and unauthorized canonical session lookups have identical public errors", async () => {
  const provider = { agentId: "agent.example", provider: "codex", resolve: async ({ sessionId }) => sessionId, get: async () => undefined };
  const facade = new MeshMcpFacade({ gateway: {}, agents: [{ id: provider.agentId, provider: "codex" }], sessionRegistry: new AgentSessionRegistry([provider]), rateLimiter: new FixedWindowMeshMcpRateLimiter(), principal: { id: "reader", kind: "user", requesterId: "agent.sender", allowedTools: ["mesh_agent_session_get"], allowedAgentIds: [provider.agentId], allowedWorkspaceIds: [scope.workspaceId], allowedDomainIds: ["domain.example"] } });
  await assert.rejects(facade.getAgentSession({ targetAgentId: provider.agentId, ...scope }), { message: "session_selector_unknown" });
  provider.get = async () => { throw new Error("fixture: a stored session belongs to another workspace"); };
  await assert.rejects(facade.getAgentSession({ targetAgentId: provider.agentId, ...scope }), { message: "session_selector_unknown" });
});

test("correlated JSON result content is not confused with an unbound transport receipt", async () => {
  const text = JSON.stringify({ status: "queued", description: "example result data" });
  const h = shell({ run: async command => command === process.execPath ? { code: 0, stdout: text, stderr: "" } : undefined });
  const result = await h.provider.send(input);
  assert.equal(result.reply, text);
  assert.equal(result.ok, true);
});
