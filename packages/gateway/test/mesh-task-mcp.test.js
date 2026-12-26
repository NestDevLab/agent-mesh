import assert from "node:assert/strict";
import { mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import "./ts-extension-resolver.mjs";

const { AgentSessionRegistry, ShellAgentSessionProvider } = await import("../src/adapters/agent-session-provider.ts");
const { AgentSessionTransportAdapter } = await import("../src/adapters/agent-session-transport-adapter.ts");
const { MeshTaskCoordinator } = await import("../src/mcp/mesh-task-coordinator.ts");
const { MeshTaskStore } = await import("../src/mcp/mesh-task-store.ts");
const { MeshMcpFacade, FixedWindowMeshMcpRateLimiter, executeMeshTask } = await import(
  "../src/mcp/mesh-mcp.ts"
);

async function setup(
  execute = async (task) => ({ text: `reply:${task.message}` }),
  sessionRegistry
) {
  const stateDir = await mkdtemp(join(tmpdir(), "agent-mesh-task-test-"));
  const store = new MeshTaskStore({ stateDir });
  const taskCoordinator = new MeshTaskCoordinator({ store, execute });
  const principal = {
    id: "principal-owner",
    kind: "service",
    requesterId: "agent.web_chat",
    allowedTools: [
      "mesh_call", "mesh_submit", "mesh_task_get", "mesh_task_cancel", "mesh_thread_get",
      "mesh_agent_sessions_list", "mesh_agent_session_get", "mesh_agent_sessions_search",
      "mesh_agent_session_transcript", "mesh_session_status"
    ],
    allowedAgentIds: ["agent.codex"],
    allowedWorkspaceIds: ["workspace.demo"],
    allowedDomainIds: ["domain.demo"]
  };
  const facade = new MeshMcpFacade({
    gateway: {},
    principal,
    agents: [{ id: "agent.codex", name: "Codex", provider: "codex" }],
    rateLimiter: new FixedWindowMeshMcpRateLimiter(),
    taskCoordinator,
    ...(sessionRegistry === undefined ? {} : { sessionRegistry })
  });
  return { stateDir, store, taskCoordinator, principal, facade };
}

function input(overrides = {}) {
  return {
    targetAgentId: "agent.codex",
    contextId: "context-1",
    message: "Do bounded work.",
    idempotencyKey: "request-1",
    ...overrides
  };
}

test("mesh_call returns a durable correlated result and preserves service provenance", async () => {
  const { facade, store } = await setup();
  const output = await facade.callTask(input(), 2_000);
  assert.equal(output.duplicate, false);
  assert.equal(output.task.status, "completed");
  assert.equal(output.task.result.text, "reply:Do bounded work.");
  assert.equal(output.task.principal_kind, "service");
  assert.equal((await store.get(output.task.task_id)).message_id, output.task.message_id);
});

test("session discovery and targeted tasks remain scoped to the principal workspace", async () => {
  const session = {
    session_id: "session-1",
    agent_id: "agent.codex",
    provider: "codex",
    workspace_id: "workspace.demo",
    status: "available",
    updated_at: "2026-08-30T12:00:00Z"
  };
  const registry = {
    has: (agentId) => agentId === "agent.codex",
    async list(_agentId, input) {
      assert.equal(input.workspaceId, "workspace.demo");
      return { sessions: [session], next_cursor: null };
    },
    async get(_agentId, input) {
      return input.workspaceId === "workspace.demo" && input.sessionId === session.session_id
        ? session
        : undefined;
    },
    async transcript(_agentId, input) {
      return input.workspaceId === "workspace.demo" && input.sessionId === session.session_id
        ? { ...session, events: [{ event_id: "e1", role: "user", timestamp: null, text: "unique-token" }], next_cursor: null }
        : undefined;
    },
    async search(_agentId, input) {
      assert.equal(input.workspaceId, "workspace.demo");
      return { results: [{ ...session, matches: [{ event_id: "e1", role: "user", timestamp: null, text: "unique-token" }] }], next_cursor: null };
    }
  };
  const { facade, store } = await setup(undefined, registry);
  assert.deepEqual(
    await facade.listAgentSessions({ targetAgentId: "agent.codex", limit: 25 }),
    { sessions: [session], next_cursor: null }
  );
  assert.deepEqual(
    await facade.getAgentSession({ targetAgentId: "agent.codex", sessionId: "session-1" }),
    session
  );
  assert.equal((await facade.getAgentSessionTranscript({
    targetAgentId: "agent.codex", sessionId: "session-1", limit: 50
  })).events[0].text, "unique-token");
  assert.equal((await facade.searchAgentSessions({
    targetAgentId: "agent.codex", query: "unique-token", limit: 25
  })).results[0].session_id, "session-1");
  const output = await facade.callTask(input({ sessionId: "session-1" }), 2_000);
  assert.equal(output.task.session_id, "session-1");
  assert.equal((await store.get(output.task.task_id)).session_id, "session-1");
  await assert.rejects(
    facade.callTask(input({ sessionId: "session-outside", idempotencyKey: "outside" }), 2_000),
    /not available in the authenticated workspace/
  );
});

test("mesh_submit is idempotent per principal and rejects changed input", async () => {
  const { facade } = await setup();
  const [first, duplicate] = await Promise.all([
    facade.submitTask(input()),
    facade.submitTask(input())
  ]);
  assert.equal(first.task.task_id, duplicate.task.task_id);
  assert.equal([first.duplicate, duplicate.duplicate].filter(Boolean).length, 1);
  await assert.rejects(
    facade.submitTask(input({ message: "Different work." })),
    /idempotency key conflicts/
  );
});

test("a replay without context_id returns the original task instead of an idempotency conflict", async () => {
  const { facade } = await setup();
  const first = await facade.submitTask(input({ contextId: undefined, idempotencyKey: "no-context" }));
  const replay = await facade.submitTask(input({ contextId: undefined, idempotencyKey: "no-context" }));
  assert.equal(replay.duplicate, true);
  assert.equal(replay.task.task_id, first.task.task_id);
  assert.match(first.task.context_id, /^mesh_context_/);
});

test("two concurrent tasks retain distinct message, task, context, and result correlation", async () => {
  const { facade } = await setup(async (task) => {
    await new Promise((resolve) => setTimeout(resolve, task.message === "first" ? 10 : 1));
    return { text: `${task.context_id}:${task.task_id}:${task.message_id}:${task.message}` };
  });
  const [first, second] = await Promise.all([
    facade.callTask(input({ message: "first", contextId: "thread-a", idempotencyKey: "request-a" }), 2_000),
    facade.callTask(input({ message: "second", contextId: "thread-b", idempotencyKey: "request-b" }), 2_000)
  ]);
  for (const item of [first.task, second.task]) {
    assert.equal(item.status, "completed");
    assert.equal(item.result.text, `${item.context_id}:${item.task_id}:${item.message_id}:${item.message}`);
  }
  assert.notEqual(first.task.task_id, second.task.task_id);
  assert.notEqual(first.task.message_id, second.task.message_id);
});

test("tasks for different sessions of one agent execute independently", async () => {
  let releaseFirst;
  let secondStarted = false;
  const firstPending = new Promise((resolve) => { releaseFirst = resolve; });
  const registry = {
    has: () => true,
    async get(_agentId, request) {
      return { session_id: request.sessionId, workspace_id: request.workspaceId };
    }
  };
  const { facade } = await setup(async (task) => {
    if (task.session_id === "session-a") await firstPending;
    if (task.session_id === "session-b") secondStarted = true;
    return { text: task.session_id };
  }, registry);
  const first = await facade.submitTask(input({ sessionId: "session-a", idempotencyKey: "session-a" }));
  const second = await facade.submitTask(input({ sessionId: "session-b", idempotencyKey: "session-b" }));
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(secondStarted, true);
  releaseFirst();
  const [firstDone, secondDone] = await Promise.all([
    facade.callTask(input({ sessionId: "session-a", idempotencyKey: "session-a" }), 2_000),
    facade.callTask(input({ sessionId: "session-b", idempotencyKey: "session-b" }), 2_000)
  ]);
  assert.equal(firstDone.task.task_id, first.task.task_id);
  assert.equal(secondDone.task.task_id, second.task.task_id);
});

test("same-session execution stays serialized after the running task is cancelled", async () => {
  let releaseFirst;
  let secondStarted = false;
  const firstPending = new Promise((resolve) => { releaseFirst = resolve; });
  const registry = {
    has: () => true,
    async get(_agentId, request) {
      return { session_id: request.sessionId, workspace_id: request.workspaceId };
    }
  };
  const { facade } = await setup(async (task) => {
    if (task.message === "first") await firstPending;
    if (task.message === "second") secondStarted = true;
    return { text: task.message };
  }, registry);
  const first = await facade.submitTask(input({ sessionId: "session-a", message: "first", idempotencyKey: "same-a" }));
  await new Promise((resolve) => setTimeout(resolve, 10));
  await facade.cancelTask(first.task.task_id);
  const second = await facade.submitTask(input({ sessionId: "session-a", message: "second", idempotencyKey: "same-b" }));
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal(secondStarted, false);
  releaseFirst();
  const completed = await facade.callTask(input({ sessionId: "session-a", message: "second", idempotencyKey: "same-b" }), 2_000);
  assert.equal(completed.task.task_id, second.task.task_id);
  assert.equal(completed.task.status, "completed");
  assert.equal(secondStarted, true);
});

test("task and thread reads are isolated to the authenticated principal", async () => {
  const { facade, taskCoordinator, principal } = await setup();
  const task = (await facade.callTask(input(), 2_000)).task;
  await assert.rejects(taskCoordinator.getOwned(task.task_id, "principal-other"), /not owned/);
  assert.deepEqual(await taskCoordinator.thread("context-1", "principal-other"), []);
  assert.equal((await taskCoordinator.thread("context-1", principal.id))[0].task_id, task.task_id);
});

test("cooperative cancellation remains terminal when a late agent result arrives", async () => {
  let finish;
  const pending = new Promise((resolve) => { finish = resolve; });
  const { facade } = await setup(async () => pending);
  const submitted = await facade.submitTask(input());
  const cancelled = await facade.cancelTask(submitted.task.task_id);
  assert.equal(cancelled.status, "cancelled");
  finish({ text: "late result" });
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.equal((await facade.getTask(submitted.task.task_id)).status, "cancelled");
});

test("task store replays the latest revision after restart", async () => {
  const { facade, stateDir } = await setup();
  const completed = (await facade.callTask(input(), 2_000)).task;
  const reopened = new MeshTaskStore({ stateDir });
  assert.deepEqual(await reopened.get(completed.task_id), completed);
});

test("executeMeshTask selects the latest terminal delivery and audit reply", async () => {
  const task = {
    schema: "agent-mesh.mcp-task.v1",
    task_id: "mesh_task_1",
    context_id: "context-1",
    message_id: "mcp_1",
    principal_id: "principal-owner",
    principal_kind: "service",
    requester_id: "agent.web_chat",
    target_agent_id: "agent.codex",
    workspace_id: "workspace.demo",
    domain_id: "domain.demo",
    message: "Return evidence.",
    labels: [],
    idempotency_key: "principal-owner:request-1",
    input_hash: "hash",
    status: "working",
    created_at: "2026-08-29T12:00:00.000Z",
    updated_at: "2026-08-29T12:00:00.000Z"
  };
  const gateway = {
    async submitEnvelope(envelope) {
      assert.equal(envelope.metadata.principal_kind, "service");
      assert.equal(envelope.task_id, task.task_id);
      assert.equal(envelope.trace_id, task.context_id);
      assert.equal(envelope.correlation_id, task.task_id);
      return {
        envelope,
        duplicate: true,
        deliveries: [
          { adapter_id: "tmux-transport", status: "queued" },
          { adapter_id: "tmux-transport", status: "delivered" }
        ],
        auditEventIds: []
      };
    },
    async listAudit() {
      return [{ type: "delivery.updated", details: { adapter_id: "tmux-transport", adapter_details: { correlation_id: task.task_id, reply: "Codex result" } } }];
    }
  };
  assert.deepEqual(await executeMeshTask(gateway, task), { text: "Codex result", artifacts: [] });
});

test("executeMeshTask targets the session adapter and preserves session metadata", async () => {
  const task = { ...executionTask(), session_id: "session-1" };
  const gateway = {
    async submitEnvelope(envelope) {
      assert.equal(envelope.metadata.session_id, "session-1");
      return {
        envelope,
        duplicate: false,
        deliveries: [{ adapter_id: "agent-session-transport", status: "delivered" }],
        auditEventIds: []
      };
    },
    async listAudit() {
      return [{ details: { adapter_id: "agent-session-transport", adapter_details: {
        correlation_id: task.task_id,
        session_id: "session-1",
        reply: "SESSION_RESULT_OK"
      } } }];
    }
  };
  assert.deepEqual(await executeMeshTask(gateway, task), { text: "SESSION_RESULT_OK", artifacts: [] });
});

function executionTask() {
  return {
    schema: "agent-mesh.mcp-task.v1",
    task_id: "mesh_task_result_test",
    context_id: "context-result-test",
    message_id: "mcp_result_test",
    principal_id: "principal-owner",
    principal_kind: "service",
    requester_id: "agent.web_chat",
    target_agent_id: "agent.codex",
    workspace_id: "workspace.demo",
    domain_id: "domain.demo",
    message: "Return a multiline result.",
    labels: [],
    idempotency_key: "principal-owner:result-test",
    input_hash: "hash",
    status: "working",
    created_at: "2026-08-29T12:00:00.000Z",
    updated_at: "2026-08-29T12:00:00.000Z"
  };
}

function executionGateway(task, listAudit, delivery = { adapter_id: "tmux-transport", status: "delivered" }) {
  return {
    async submitEnvelope() { return { deliveries: [delivery], auditEventIds: [], duplicate: false }; },
    listAudit
  };
}

for (const [reason, observed] of [
  ["correlated native session result collection timed out", true],
  ["queued turn did not start before native session result collection timed out", false],
  ["uncorrelated native session result collection timed out", false]
]) {
  test(`native timeout confirms delivery only after observing the request: ${reason}`, async () => {
    const task = { ...executionTask(), session_id: "session-example" };
    const inspection = { agent_type: "codex", sessions: [
      { session_id: task.session_id, cwd: tmpdir(), updated_at: task.created_at }
    ] };
    const writerStatus = { agent: "codex", sessionId: task.session_id, writers: [{ pid: 42, kind: "codex" }] };
    let attempts = 0;
    const provider = new ShellAgentSessionProvider({
      agentId: task.target_agent_id, agentType: "codex", workspaceRoots: { [task.workspace_id]: [tmpdir()] },
      agentSessionPath: "session", agentSendPath: "send", agentNativeCallPath: "native",
      run: async (_command, args) => {
        if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify(inspection), stderr: "" };
        if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify(writerStatus), stderr: "" };
        assert.equal(args[0], "native");
        attempts++;
        return { code: 124, stdout: "", stderr: `PRIVATE_DIAGNOSTIC\nagent-native-call: ${reason}\n` };
      }
    });
    const adapter = new AgentSessionTransportAdapter(new AgentSessionRegistry([provider]));
    const audits = [];
    const gateway = {
      async submitEnvelope(envelope) {
        const result = await adapter.dispatch({ target_agent_id: envelope.to }, envelope);
        audits.push({ details: { adapter_id: adapter.id, adapter_details: result.details } });
        return { deliveries: [{ adapter_id: adapter.id, status: result.status }] };
      },
      async listAudit() { return audits; }
    };
    await assert.rejects(executeMeshTask(gateway, task, () => new Date(), { resultWaitMs: 0 }), {
      code: "result_timeout",
      message: observed ? "Delivery confirmed. Agent result collection timed out. Do not resend." : "Agent result collection timed out."
    });
    assert.equal(attempts, 1);
  });
}

test("executeMeshTask waits for delayed persistence and preserves multiline output", async () => {
  const task = executionTask();
  let polls = 0;
  const gateway = executionGateway(task, async () => {
    polls += 1;
    return polls < 3 ? [] : [{ details: { adapter_id: "tmux-transport", adapter_details: {
      correlation_id: task.task_id,
      reply: "line one\nline two"
    } } }];
  });
  const result = await executeMeshTask(gateway, task, () => new Date(), {
    resultWaitMs: 100,
    resultPollMs: 1,
    sleep: async () => undefined
  });
  assert.equal(polls, 3);
  assert.equal(result.text, "line one\nline two");
});

test("executeMeshTask distinguishes empty, uncorrelated, parsing, timeout, and transport failures", async () => {
  const task = executionTask();
  const correlated = (adapter_details) => [{ details: { adapter_id: "tmux-transport", adapter_details } }];
  const cases = [
    [correlated({ correlation_id: task.task_id, reply: "" }), "result_no_output"],
    [correlated({ correlation_id: "mesh_task_wrong", reply: "wrong task" }), "result_uncorrelated"],
    [correlated({ correlation_id: task.task_id, result_error_code: "result_parsing_failure", result_error: "bad markers" }), "result_parsing_failure"],
    [[], "result_timeout"]
  ];
  for (const [audits, code] of cases) {
    await assert.rejects(
      executeMeshTask(executionGateway(task, async () => audits), task, () => new Date(), { resultWaitMs: 0 }),
      (error) => error.code === code
    );
  }
  await assert.rejects(
    executeMeshTask(executionGateway(task, async () => [], { adapter_id: "tmux-transport", status: "failed" }), task),
    (error) => error.code === "transport_failure"
  );
});

test("coordinator persists a typed result error instead of generic agent_execution_failed", async () => {
  const typed = Object.assign(new Error("bad result markers"), { code: "result_parsing_failure" });
  const { facade } = await setup(async () => { throw typed; });
  const completed = (await facade.callTask(input(), 2_000)).task;
  assert.equal(completed.status, "failed");
  assert.equal(completed.error.code, "result_parsing_failure");
});

function sessionsIn(state) {
  const summary = { session_id: "session-1", title: "Thread", last_activity_at: "2026-11-01T00:00:00Z" };
  return {
    has: () => true,
    get: async () => summary,
    status: async () => ({ state, last_activity_at: null, last_step: "tool: Bash", checklist: [] })
  };
}

const neverEnds = () => new Promise(() => {});

test("mesh_call does not wait on a busy session unless the caller asked to steer", async () => {
  const { facade } = await setup(neverEnds, sessionsIn("busy"));
  const started = Date.now();
  const queued = await facade.callTask(input({ sessionId: "session-1" }), 5_000);
  assert.ok(Date.now() - started < 2_000);
  assert.equal(queued.sessionState, "busy");
  const urgent = facade.callTask(input({ sessionId: "session-1", idempotencyKey: "request-2", priority: "urgent" }), 300);
  const steeredStart = Date.now();
  await urgent;
  assert.ok(Date.now() - steeredStart >= 250);
});

test("priority urgent is recorded and needs a session", async () => {
  const { facade } = await setup(neverEnds, sessionsIn("free"));
  const { task } = await facade.submitTask(input({ sessionId: "session-1", priority: "urgent" }));
  assert.equal(task.priority, "urgent");
  await assert.rejects(facade.submitTask(input({ idempotencyKey: "request-2", priority: "urgent" })), /needs a session_id/);
  const normal = await facade.submitTask(input({ sessionId: "session-1", idempotencyKey: "request-3", priority: "normal" }));
  assert.equal(normal.task.priority, undefined);
});

test("mesh_session_status has live state and queue length but no transcript", async () => {
  const { facade } = await setup(neverEnds, sessionsIn("busy"));
  await facade.submitTask(input({ sessionId: "session-1" }));
  const status = await facade.getSessionStatus({ targetAgentId: "agent.codex", sessionId: "session-1" });
  assert.deepEqual(status, {
    session_id: "session-1", title: "Thread", state: "busy", last_step: "tool: Bash", checklist: [],
    last_activity_at: "2026-11-01T00:00:00Z", queue_length: 1
  });
});

test("an unreadable session state never blocks a dispatch", async () => {
  const { facade } = await setup(undefined, { ...sessionsIn("free"), status: async () => { throw new Error("boom"); } });
  const output = await facade.callTask(input({ sessionId: "session-1" }), 2_000);
  assert.equal(output.sessionState, "unknown");
  assert.equal(output.task.status, "completed");
});

test("urgent overtakes a task stuck on the same session", async () => {
  const seen = [];
  const { facade } = await setup((task) => {
    seen.push(task.priority ?? "normal");
    return task.priority === "urgent" ? { text: "steered" } : neverEnds();
  }, sessionsIn("busy"));
  await facade.submitTask(input({ sessionId: "session-1" }));
  await new Promise((done) => setTimeout(done, 20));
  await facade.submitTask(input({ sessionId: "session-1", idempotencyKey: "request-2", priority: "urgent" }));
  await new Promise((done) => setTimeout(done, 20));
  assert.deepEqual(seen, ["normal", "urgent"]);
});

test("cse_ and session_ forms of a cloud id share one task key", async () => {
  const { facade, store } = await setup(neverEnds, sessionsIn("free"));
  const { task } = await facade.submitTask(input({ sessionId: "cse_abc" }));
  assert.equal((await store.get(task.task_id)).session_id, "session_abc");
});
