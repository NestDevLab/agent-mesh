import assert from "node:assert/strict";
import test from "node:test";
import { execFileSync } from "node:child_process";
import { mkdtemp, rm, mkdir, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import "./ts-extension-resolver.mjs";

const { CompatibleNativeProvider: ShellAgentSessionProvider } = await import("./fixtures/compatible-native-provider.mjs");
const { AgentSessionRegistry } = await import("../src/adapters/agent-session-provider.ts");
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
    const h = shell({ run: async command => command === process.execPath ? { code: 83, stdout: JSON.stringify({ schema: "agent-mesh.transport-receipt.v1", ...receipt, agent: "codex", sessionId: id, correlationId: input.correlationId }), stderr: "" } : undefined });
    const result = await h.provider.send({ ...input, urgent: true });
    assert.equal(result.delivery.state, receipt.status);
    assert.equal(result.reply, undefined);
    assert.equal(h.calls.filter(c => c.command === process.execPath).length, 1);
  });
}

for (const state of ["accepted", "queued", "unknown", "refused"]) test(`task closes ${state} with delivery separate from the reply`, async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-receipt-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = new MeshTaskStore({ stateDir: root });
  let executions = 0;
  const delivery = { state, reason_code: "fixture", attempted: state === "refused" ? false : "unknown", retryable: false, timestamp: new Date().toISOString(), evidence_kind: "transport_receipt" };
  const coordinator = new MeshTaskCoordinator({ store, execute: async (_task, hooks) => { executions++; await hooks.recordDelivery(delivery); return {}; } });
  const task = await coordinator.call({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" }, 20);
  for (let attempt = 0; attempt < 200; attempt++) {
    task.task = await store.get(task.task.task_id);
    if (task.task.delivery?.state === state && ["completed", "failed"].includes(task.task.status)) break;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.equal(task.task.delivery.state, state);
  assert.equal(task.task.status, ["queued", "accepted"].includes(state) ? "completed" : "failed");
  if (["queued", "accepted"].includes(state)) assert.match(task.task.result.text, /no reply.*through this task/i);
  else assert.equal(task.task.result, undefined);
  if (state === "unknown") assert.equal(task.task.error.code, "delivery_uncertain");
  assert.equal(await coordinator.sessionQueueLength(id), 0);
  assert.equal(await coordinator.nonterminalTaskCount(), 0);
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
  assert.equal((await executeMeshTask(gateway, task, () => new Date(), { recordDelivery: async d => updates.push(d) })).error.code, "result_timeout");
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
  const h = shell({ run: async command => command === process.execPath ? { code: 83, stdout: JSON.stringify({ schema: "agent-mesh.transport-receipt.v1", status: "queued", agent: "codex", sessionId: id, correlationId: "different" }), stderr: "" } : undefined });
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
  const instance = new ShellAgentSessionProvider({ agentId: "agent.example", agentType: "claude", agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh", agentNativeCallPath: "/bridge/agent-native-call.mjs", workspaceRoots: { [scope.workspaceId]: ["/workspace"] }, cloudSessions: { [scope.workspaceId]: ["session_example"] }, run: async (command, args) => command === "ionice" ? { code: 0, stdout: JSON.stringify({ candidates: [id] }), stderr: "" } : { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [{ session_id: args[3], cwd: "/workspace/project", updated_at: "2026-01-01T00:00:00Z" }] }), stderr: "" } });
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


for (const state of ["accepted", "queued", "delivered", "read", "unknown", "refused"]) test(`restart closes ${state} without resend and drains`, async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-restart-receipt-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = new MeshTaskStore({ stateDir: root });
  const { task } = await store.create({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" });
  await store.update({ ...task, status: "working", delivery: { state, reason_code: "native_fixture", attempted: state === "refused" ? false : true, retryable: false, timestamp: new Date().toISOString(), evidence_kind: "transport_receipt" } });
  const coordinator = new MeshTaskCoordinator({ store, execute: async () => { throw new Error("must not execute"); } });
  await coordinator.resume();
  for (let n = 0; n < 100 && await coordinator.nonterminalTaskCount(); n++) await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(await coordinator.nonterminalTaskCount(), 0);
  assert.equal(await coordinator.sessionQueueLength(id), 0);
  const terminal = await store.get(task.task_id);
  assert.equal(terminal.delivery.state, state);
  assert.equal(terminal.status, ["accepted", "queued"].includes(state) ? "completed" : "failed");
  if (["delivered", "read"].includes(state)) { assert.equal(terminal.error.code, "result_timeout"); assert.match(terminal.error.message, /not resend/i); }
});

test("writer crash retains matching safe errno and owned script frame in delivery and log", async t => {
  const h = shell({ run: async (_command, args) => args[2] === "writer-status" ? { code: 1, stdout: "", stderr: "Error: secret text\n    at open (/private/foreign.js:3:2)\n    at inspect (/private/session-writer-status.mjs:42:9)\n    at ignored (/private/agent-native-call.mjs:77:1)\n  code: 'EMFILE'\nNode.js v24.0.0" } : undefined });
  const sent = await h.provider.send(input);
  const expected = { exit_code: 1, error_class: "Error", errno: "EMFILE", script: "session-writer-status.mjs", line: 42 };
  assert.deepEqual(sent.delivery.diagnostic, expected);
  assert.deepEqual(h.diagnostics.at(-1).diagnostic, expected);
  const root = await mkdtemp(join(tmpdir(), "mesh-crash-task-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const coordinator = new MeshTaskCoordinator({ store: new MeshTaskStore({ stateDir: root }), execute: async () => ({ delivery: sent.delivery }) });
  const { task } = await coordinator.call({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" }, 1000);
  assert.deepEqual(task.delivery.diagnostic, h.diagnostics.at(-1).diagnostic);

  assert.doesNotMatch(JSON.stringify(h.diagnostics), /private|foreign|secret text|ignored/);
});


for (const state of ["queued", "accepted", "delivered", "unknown"]) test(`collector timeout closes task and retains ${state}`, async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-timeout-receipt-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = new MeshTaskStore({ stateDir: root });
  let executions = 0;
  const delivery = { state, reason_code: "native_fixture", attempted: true, retryable: false, timestamp: new Date().toISOString(), evidence_kind: "transport_receipt" };
  const coordinator = new MeshTaskCoordinator({ store, execute: async (task, hooks) => {
    executions++;
    return executeMeshTask({ submitEnvelope: async () => ({ deliveries: [{ adapter_id: "agent-session-transport", status: state }] }),
      listAudit: async () => [{ details: { adapter_id: "agent-session-transport", adapter_details: { correlation_id: task.task_id, delivery, result_error_code: "result_timeout" } } }] }, task, () => new Date(), hooks);
  } });
  const request = { principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", ...scope, domainId: "domain.example", message: "hello", labels: [], idempotencyKey: "one" };
  const { task } = await coordinator.call(request, 1000);
  assert.equal(task.status, "failed");
  assert.equal(task.error.code, "result_timeout");
  assert.match(task.error.message, /not resend/i);
  assert.equal(task.delivery.state, state);
  assert.equal(await coordinator.nonterminalTaskCount(), 0);
  assert.equal(await coordinator.sessionQueueLength(id), 0);
  await coordinator.submit(request); await coordinator.resume();
  assert.equal(executions, 1);
});


test("complete configured cloud check and bounded unconfigured lookup retain their separate contracts", async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-cloud-budget-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const projects = join(root, "projects");
  await mkdir(join(projects, "example"), { recursive: true });
  for (let n = 0; n < 20; n++) await writeFile(join(projects, "example", `${String(n).padStart(8, "0")}-1111-4111-8111-111111111111.jsonl`), " ".repeat(128 * 1024));
  const resolver = new URL("../../tmux-bridge/bin/session-link-sources.py", import.meta.url).pathname;
  const provider = new ShellAgentSessionProvider({ agentId: "agent.example", agentType: "claude", agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh", agentNativeCallPath: "/bridge/agent-native-call.mjs", workspaceRoots: { [scope.workspaceId]: ["/workspace"] }, cloudSessions: { [scope.workspaceId]: ["session_example"] }, run: async (command, args) => {
    assert.ok(["python3", "ionice"].includes(command));
    const complete = command === "ionice";
    const stdout = execFileSync("python3", ["-B", resolver, ...(complete ? args.slice(7) : args.slice(1))], { encoding: "utf8", env: { ...process.env, HOME: root, CLAUDE_SESSION_ROOT: projects, CLAUDE_SESSION_METADATA_ROOT: join(root, "metadata"), CLAUDE_DESKTOP_SESSION_ROOT: join(root, "desktop"), MESH_GRAPH_STATE: join(root, "graph") } });
    assert.deepEqual(JSON.parse(stdout).candidates, []);
    if (!complete) assert.equal(JSON.parse(stdout).incomplete, true);
    return { code: 0, stdout, stderr: "" };
  } });
  for (const selector of ["session_example", "cse_example", "https://claude.ai/code/session_example"]) assert.equal(await provider.resolve({ ...scope, sessionId: selector }), "session_example");
  await assert.rejects(provider.resolve({ ...scope, sessionId: "session_unconfigured" }), { code: "session_selector_unknown" });
  await assert.rejects(provider.resolve({ ...scope, sessionId: "session_example", authorize: async () => false }), { code: "session_selector_unknown" });
});
