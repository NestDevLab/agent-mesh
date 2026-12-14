import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

import "./ts-extension-resolver.mjs";

const { CompatibleNativeProvider: ShellAgentSessionProvider } = await import("./fixtures/compatible-native-provider.mjs");
const { AgentSessionRegistry } = await import(
  "../src/adapters/agent-session-provider.ts"
);

const sessions = [
  { session_id: "session-new", agent_type: "codex", cwd: "/workspace/project-a", updated_at: "2026-08-30T12:00:00Z" },
  { session_id: "session-old", agent_type: "codex", cwd: "/workspace/project-b", updated_at: "2026-08-29T12:00:00Z" },
  { session_id: "session-secret", agent_type: "codex", cwd: "/private/other", updated_at: "2026-08-28T12:00:00Z" }
];
const transcriptEvents = [
  { event_id: "event-1", role: "user", timestamp: "2026-08-30T12:00:00Z", text: "search-token question" },
  { event_id: "event-2", role: "assistant", timestamp: "2026-08-30T12:00:01Z", text: "answer" }
];

function provider(overrides = {}) {
  const calls = [];
  const run = async (command, args, options) => {
    calls.push({ command, args: [...args], options });
    if (command === "/bridge/agent-session.sh" && args.includes("list")) {
      return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions }), stderr: "" };
    }
    if (command === "/bridge/agent-session.sh" && args.includes("inspect")) {
      const session = sessions.find((candidate) => candidate.session_id === args.at(-2));
      return session === undefined
        ? { code: 3, stdout: "", stderr: "not found" }
        : { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [session] }), stderr: "" };
    }
    if (command === "/bridge/agent-session.sh" && args.includes("transcript")) {
      return { code: 0, stdout: JSON.stringify({
        agent_type: "codex", session_id: "session-new", events: transcriptEvents, next_cursor: null
      }), stderr: "" };
    }
    if (command === "/bridge/agent-session.sh" && args.includes("search")) {
      return { code: 0, stdout: JSON.stringify({ agent_type: "codex", results: [
        { agent_type: "codex", session_id: "session-new", cwd: "/workspace/project-a", updated_at: "2026-08-30T12:00:00Z", matches: [transcriptEvents[0]] },
        { agent_type: "codex", session_id: "session-secret", cwd: "/private/other", updated_at: "2026-08-28T12:00:00Z", matches: [transcriptEvents[0]] }
      ], next_cursor: null }), stderr: "" };
    }
    if (command === "/bridge/agent-session.sh" && args.includes("writer-status")) {
      return {
        code: 0,
        stdout: JSON.stringify({ agent: args[1], sessionId: args.at(-2), writers: [] }),
        stderr: ""
      };
    }
    if (command === "/bridge/agent-session.sh" && args.includes("resume")) {
      return { code: 0, stdout: "mesh-codex-session-new\n", stderr: "" };
    }
    if (command === "/bridge/agent-send.sh") {
      return { code: 0, stdout: "provider result\n", stderr: "" };
    }
    throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
  };
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.codex",
    agentType: "codex",
    agentSessionPath: "/bridge/agent-session.sh",
    agentSendPath: "/bridge/agent-send.sh",
    workspaceRoots: { "workspace.allowed": ["/workspace"] },
    run,
    ...overrides
  });
  return { instance, calls };
}

test("session discovery is workspace-scoped, paginated, and path-free", async () => {
  const { instance } = provider();
  const first = await instance.list({ workspaceId: "workspace.allowed", limit: 1 });
  assert.equal(first.sessions.length, 1);
  assert.equal(first.sessions[0].session_id, "session-new");
  assert.equal("cwd" in first.sessions[0], false);
  assert.ok(first.next_cursor);

  const second = await instance.list({
    workspaceId: "workspace.allowed",
    cursor: first.next_cursor,
    limit: 10
  });
  assert.deepEqual(second.sessions.map((session) => session.session_id), ["session-old"]);
  assert.equal(second.next_cursor, null);
});

test("session lookup fails closed outside the authorized workspace", async () => {
  const { instance } = provider();
  assert.equal(await instance.get({ workspaceId: "workspace.allowed", sessionId: "session-secret" }), undefined);
  await assert.rejects(
    instance.list({ workspaceId: "workspace.unknown", limit: 25 }),
    /workspace is not configured/
  );
  await assert.rejects(
    instance.list({ workspaceId: "workspace.allowed", cursor: "bm90LWEtbnVtYmVy", limit: 25 }),
    /Invalid agent session cursor/
  );
});

test("transcript reads and searches remain workspace-scoped and path-free", async () => {
  const { instance } = provider();
  const transcript = await instance.transcript({
    workspaceId: "workspace.allowed", sessionId: "session-new", limit: 50
  });
  assert.deepEqual(transcript.events, transcriptEvents);
  assert.equal("cwd" in transcript, false);

  const searched = await instance.search({
    workspaceId: "workspace.allowed", query: "search-token", limit: 25
  });
  assert.deepEqual(searched.results.map((item) => item.session_id), ["session-new"]);
  assert.equal("cwd" in searched.results[0], false);
});

test("targeted send resumes the exact session then preserves task correlation", async () => {
  const { instance, calls } = provider({ meshSocket: "mesh-session-test" });
  const result = await instance.send({
    sessionId: "session-new",
    workspaceId: "workspace.allowed",
    message: "Return the literal result.",
    messageId: "message-1",
    contextId: "context-1",
    taskId: "task-1",
    correlationId: "task-1",
    idempotencyKey: "idem-1"
  });
  assert.deepEqual(result, { ok: true, reply: "provider result" });
  const resume = calls.find((call) => call.command.endsWith("agent-session.sh") && call.args.includes("resume"));
  assert.deepEqual(resume.args, ["--agent", "codex", "resume", "session-new"]);
  assert.equal(resume.options.env.MESH_TMUX_SOCKET, "mesh-session-test");
  assert.equal(resume.options.env.MESH_REPLACE_UNREADY_SESSION, "1");
  assert.equal(resume.options.env.MESH_STRICT_READY, "1");
  assert.equal(resume.options.env.MESH_PRESERVE_SESSION_POLICY, "1");
  assert.ok(calls.some((call) => call.args.includes("writer-status")));
  const send = calls.find((call) => call.command.endsWith("agent-send.sh"));
  assert.ok(send.args.includes("--correlation-id"));
  assert.ok(send.args.includes("task-1"));
  assert.ok(send.args.includes("mesh-codex-session-new"));
});

test("active Codex sessions use the native queue collector without a second writer", async () => {
  const { instance, calls } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
        return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      }
      if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
        return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
      }
      if (command === process.execPath && args[0] === "/bridge/agent-native-call.mjs") {
        return { code: 0, stdout: "native result\n", stderr: "" };
      }
      throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
    }
  });
  const result = await instance.send({
    sessionId: "session-new",
    workspaceId: "workspace.allowed",
    message: "Return a result.",
    messageId: "message-native",
    contextId: "context-native",
    taskId: "task-native",
    correlationId: "task-native",
    idempotencyKey: "idem-native"
  });
  assert.deepEqual(result, { ok: true, reply: "native result" });
  assert.ok(calls.some((call) => call.command === process.execPath && call.args.includes("task-native")));
  assert.equal(calls.some((call) => call.args.includes("resume")), false);
  assert.equal(calls.some((call) => call.command.endsWith("agent-send.sh")), false);
});

test("Desktop-visible Codex sessions use the native queue instead of a tmux resume", async () => {
  for (const native of [true, false]) {
    const { instance, calls } = provider({
      ...(native ? { agentNativeCallPath: "/bridge/agent-native-call.mjs" } : {}),
      run: async (command, args) => {
        calls.push({ command, args: [...args] });
        if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
          return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
        }
        if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
          return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [] }), stderr: "" };
        }
        if (command.endsWith("agent-session.sh") && args.includes("resume")) {
          return { code: 6, stdout: "", stderr: "ERROR: visible in Codex Desktop and idle" };
        }
        if (command === process.execPath && args[0] === "/bridge/agent-native-call.mjs") {
          return { code: 0, stdout: "native result\n", stderr: "" };
        }
        throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
      }
    });
    const result = await instance.send({
      sessionId: "session-new",
      workspaceId: "workspace.allowed",
      message: "Return a result.",
      messageId: "message-desktop",
      contextId: "context-desktop",
      taskId: "task-desktop",
      correlationId: "task-desktop",
      idempotencyKey: "idem-desktop"
    });
    const resume = calls.find((call) => call.args.includes("resume"));
    assert.equal(resume.args.includes("--allow-desktop-thread"), false);
    assert.equal(calls.some((call) => call.command.endsWith("agent-send.sh")), false);
    if (native) {
      assert.deepEqual(result, { ok: true, reply: "native result" });
      assert.ok(calls.some((call) => call.command === process.execPath && call.args.includes("task-desktop")));
    } else {
      assert.equal(result.ok, false);
      assert.match(result.error, /visible in Codex Desktop/);
    }
  }
});

test("active Codex result collection failures remain delivered with typed result errors", async () => {
  for (const [code, resultErrorCode] of [
    [65, "result_no_output"],
    [66, "result_uncorrelated"],
    [67, "result_parsing_failure"],
    [124, "result_timeout"]
  ]) {
    const { instance } = provider({
      agentNativeCallPath: "/bridge/agent-native-call.mjs",
      run: async (command, args) => {
        if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
          return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
        }
        if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
          return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
        }
        if (command === process.execPath) return { code, stdout: "", stderr: "collection detail" };
        throw new Error("unexpected command");
      }
    });
    const result = await instance.send({
      sessionId: "session-new", workspaceId: "workspace.allowed", message: "result",
      messageId: `message-${code}`, contextId: "context", correlationId: `task-${code}`,
      idempotencyKey: `idem-${code}`
    });
    assert.equal(result.ok, true);
    assert.equal(result.result_error_code, resultErrorCode);
    if (code === 124) {
      assert.equal(result.delivery.state, "unknown");
      assert.match(result.error, /timed out/);
    } else assert.match(result.error, /collection detail/);
  }
});

test("active Codex spawned sub-agents return a typed unsupported-interaction error", async () => {
  const { instance } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
        return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      }
      if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
        return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
      }
      if (command === process.execPath) return { code: 79, stdout: "", stderr: "sub-agent is not directly writable" };
      throw new Error("unexpected command");
    }
  });
  const result = await instance.send({
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "result",
    messageId: "message-subagent", contextId: "context", correlationId: "task-subagent",
    idempotencyKey: "idem-subagent"
  });
  assert.deepEqual({ ...result, delivery: undefined }, {
    delivery: undefined,
    ok: false,
    error_code: "session_interaction_unsupported",
    error: "Codex spawned sub-agent sessions are readable but do not accept direct queued turns."
  });
});

test("active Claude sessions fail closed instead of starting a second writer", async () => {
  const claudeSession = { ...sessions[0], agent_type: "claude" };
  const { instance, calls } = provider({
    agentId: "agent.ingress.claude",
    agentType: "claude",
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (args.includes("inspect")) {
        return { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [claudeSession] }), stderr: "" };
      }
      if (args.includes("writer-status")) {
        return { code: 0, stdout: JSON.stringify({ agent: "claude", sessionId: "session-new", writers: [{ pid: 43, kind: "claude-cli" }], discovery: { complete: true } }), stderr: "" };
      }
      throw new Error("unexpected command");
    }
  });
  const result = await instance.send({
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "hello",
    messageId: "message", contextId: "context", correlationId: "task", idempotencyKey: "idem"
  });
  assert.equal(result.ok, false);
  assert.equal(result.error_code, "active_external_writer");
  assert.match(result.error, /no safe native queue transport/);
  assert.equal(calls.some((call) => call.args.includes("resume")), false);
});

test("active managed Claude sessions use the configured native inbox call", async () => {
  const claudeSession = { ...sessions[0], agent_type: "claude" };
  const calls = [];
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.claude",
    agentType: "claude",
    agentSessionPath: "/bridge/agent-session.sh",
    agentSendPath: "/bridge/agent-send.sh",
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    agentManagedInboxRoot: "/state/claude-inboxes",
    workspaceRoots: { "workspace.allowed": ["/workspace"] },
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [claudeSession] }), stderr: "" };
      if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({ agent: "claude", sessionId: "session-new", writers: [{ pid: 43, kind: "claude-desktop" }], discovery: { complete: true } }), stderr: "" };
      if (command === process.execPath) return { code: 0, stdout: "managed Claude result\n", stderr: "" };
      throw new Error("unexpected command");
    }
  });
  const result = await instance.send({
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "hello",
    messageId: "message", contextId: "context", correlationId: "task", idempotencyKey: "idem"
  });
  assert.deepEqual(result, { ok: true, reply: "managed Claude result" });
  const native = calls.find((call) => call.command === process.execPath);
  assert.ok(native.args.includes("claude"));
  assert.ok(native.args.includes("--managed-inbox-root"));
  assert.ok(native.args.includes("/state/claude-inboxes"));
  assert.equal(calls.some((call) => call.args.includes("resume")), false);
});

test("two Claude calls reuse only the writer resumed by this provider", async () => {
  const calls = [];
  let resumed = false;
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.claude", agentType: "claude",
    agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh",
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    workspaceRoots: { "workspace.allowed": ["/workspace"] },
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [{ ...sessions[0], agent_type: "claude" }] }), stderr: "" };
      if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({
        agent: "claude", sessionId: "session-new", discovery: { complete: true },
        writers: resumed ? [{ pid: 43, kind: "claude-cli" }] : []
      }), stderr: "" };
      if (args.includes("resume")) { resumed = true; return { code: 0, stdout: "mesh-claude-session-new\n", stderr: "" }; }
      if (args.includes("target-status")) return { code: 0, stdout: JSON.stringify({
        target: "mesh-claude-session-new", pane_pid: 42, writer_pid: 43
      }), stderr: "" };
      if (command === "/bridge/agent-send.sh") return { code: 0, stdout: "correlated reply\n", stderr: "" };
      throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
    }
  });
  const input = {
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "canary",
    messageId: "message-1", contextId: "context-1", correlationId: "task-1", idempotencyKey: "idem-1"
  };
  assert.deepEqual(await instance.send(input), { ok: true, reply: "correlated reply" });
  assert.deepEqual(await instance.send({ ...input, messageId: "message-2", correlationId: "task-2" }), { ok: true, reply: "correlated reply" });
  assert.equal(calls.filter((call) => call.args.includes("resume")).length, 1);
  assert.equal(calls.filter((call) => call.command === "/bridge/agent-send.sh").length, 2);
  assert.equal(calls.some((call) => call.command === process.execPath), false);
});

test("Claude recovers an exact correlated reply from its native transcript when TUI capture loses it", async () => {
  const correlationId = "task-transcript-fallback";
  const token = createHash("sha256").update(correlationId).digest("hex").slice(0, 16);
  const begin = `[[R:${token}]]`;
  const end = `[[/R:${token}]]`;
  const calls = [];
  let resumed = false;
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.claude", agentType: "claude",
    agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh",
    workspaceRoots: { "workspace.allowed": ["/workspace"] },
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [{ ...sessions[0], agent_type: "claude" }] }), stderr: "" };
      if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({ agent: "claude", sessionId: "session-new", discovery: { complete: true }, writers: resumed ? [{ pid: 43, kind: "claude-cli" }] : [] }), stderr: "" };
      if (args.includes("resume")) { resumed = true; return { code: 0, stdout: "mesh-claude-session-new\n", stderr: "" }; }
      if (args.includes("target-status")) return { code: 0, stdout: JSON.stringify({ target: "mesh-claude-session-new", pane_pid: 42, writer_pid: 43 }), stderr: "" };
      if (command === "/bridge/agent-send.sh") return { code: 66, stdout: "", stderr: "UNCORRELATED-OUTPUT" };
      if (args.includes("search")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", results: [
        { agent_type: "claude", session_id: "other-session", cwd: "/workspace/project-a", updated_at: "2026-08-30T12:00:00Z", matches: [{ event_id: "wrong", role: "assistant", timestamp: null, text: `${begin}wrong${end}` }] },
        { agent_type: "claude", session_id: "session-new", cwd: "/workspace/project-a", updated_at: "2026-08-30T12:00:01Z", matches: [{ event_id: "right", role: "assistant", timestamp: null, text: `${begin}\nexpected reply\n${end}` }] }
      ], next_cursor: null }), stderr: "" };
      throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
    }
  });
  const result = await instance.send({
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "canary",
    messageId: "message", contextId: "context", correlationId, idempotencyKey: "idem"
  });
  assert.deepEqual(result, { ok: true, reply: "expected reply" });
  assert.equal(calls.filter((call) => call.command === "/bridge/agent-send.sh").length, 1);
  assert.equal(calls.filter((call) => call.args.includes("search")).length, 1);
});

test("Claude transcript recovery keeps an uncorrelated failure when no exact assistant reply exists", async () => {
  const correlationId = "task-transcript-missing";
  const calls = [];
  let resumed = false;
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.claude", agentType: "claude",
    agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh",
    workspaceRoots: { "workspace.allowed": ["/workspace"] },
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [{ ...sessions[0], agent_type: "claude" }] }), stderr: "" };
      if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({ agent: "claude", sessionId: "session-new", discovery: { complete: true }, writers: resumed ? [{ pid: 43, kind: "claude-cli" }] : [] }), stderr: "" };
      if (args.includes("resume")) { resumed = true; return { code: 0, stdout: "mesh-claude-session-new\n", stderr: "" }; }
      if (args.includes("target-status")) return { code: 0, stdout: JSON.stringify({ target: "mesh-claude-session-new", pane_pid: 42, writer_pid: 43 }), stderr: "" };
      if (command === "/bridge/agent-send.sh") return { code: 66, stdout: "", stderr: "UNCORRELATED-OUTPUT" };
      if (args.includes("search")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", results: [
        { agent_type: "claude", session_id: "session-new", cwd: "/workspace/project-a", updated_at: "2026-08-30T12:00:01Z", matches: [{ event_id: "user", role: "user", timestamp: null, text: args[3] }] }
      ], next_cursor: null }), stderr: "" };
      throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
    }
  });
  const result = await instance.send({
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "canary",
    messageId: "message", contextId: "context", correlationId, idempotencyKey: "idem"
  });
  assert.equal(result.ok, true);
  assert.equal(result.result_error_code, "result_uncorrelated");
  assert.equal(calls.filter((call) => call.command === "/bridge/agent-send.sh").length, 1);
});

test("Claude writer or target replacement fails closed after a bridge-owned turn", async () => {
  for (const replacement of ["writer", "pane"]) {
    const calls = [];
    let resumed = false;
    let replaced = false;
    const instance = new ShellAgentSessionProvider({
      agentId: "agent.ingress.claude", agentType: "claude",
      agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh",
      agentNativeCallPath: "/bridge/agent-native-call.mjs",
      workspaceRoots: { "workspace.allowed": ["/workspace"] },
      run: async (command, args) => {
        calls.push({ command, args: [...args] });
        if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "claude", sessions: [{ ...sessions[0], agent_type: "claude" }] }), stderr: "" };
        if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({
          agent: "claude", sessionId: "session-new", discovery: { complete: true },
          writers: resumed ? [{ pid: replaced && replacement === "writer" ? 99 : 43, kind: "claude-cli" }] : []
        }), stderr: "" };
        if (args.includes("resume")) { resumed = true; return { code: 0, stdout: "mesh-claude-session-new\n", stderr: "" }; }
        if (args.includes("target-status")) return { code: 0, stdout: JSON.stringify({
          target: "mesh-claude-session-new", pane_pid: replaced && replacement === "pane" ? 98 : 42,
          writer_pid: 43
        }), stderr: "" };
        if (command === "/bridge/agent-send.sh") { replaced = true; return { code: 0, stdout: "first reply\n", stderr: "" }; }
        if (command === process.execPath) return { code: 78, stdout: "", stderr: "external writer" };
        throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
      }
    });
    const input = {
      sessionId: "session-new", workspaceId: "workspace.allowed", message: "canary",
      messageId: "message-1", contextId: "context-1", correlationId: "task-1", idempotencyKey: "idem-1"
    };
    assert.equal((await instance.send(input)).ok, true);
    const second = await instance.send({ ...input, messageId: "message-2", correlationId: "task-2" });
    assert.equal(second.ok, false, replacement);
    assert.equal(second.error_code, "active_external_writer", replacement);
    assert.equal(calls.filter((call) => call.command === "/bridge/agent-send.sh").length, 1, replacement);
  }
});

test("registry supports independent Codex and Claude providers", () => {
  const codex = provider().instance;
  const claude = provider({
    agentId: "agent.ingress.claude",
    agentType: "claude"
  }).instance;
  const registry = new AgentSessionRegistry([codex, claude]);
  assert.equal(registry.has("agent.ingress.codex"), true);
  assert.equal(registry.has("agent.ingress.claude"), true);
  assert.equal(codex.provider, "codex");
  assert.equal(claude.provider, "claude");
});

test("concurrent tasks targeting one session are serialized before prompt capture", async () => {
  let activeSends = 0;
  let maxActiveSends = 0;
  const { instance } = provider({
    run: async (command, args) => {
      if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
        return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      }
      if (command.endsWith("agent-session.sh") && args.includes("resume")) {
        return { code: 0, stdout: "mesh-codex-session-new\n", stderr: "" };
      }
      if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
        return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [] }), stderr: "" };
      }
      if (command.endsWith("agent-send.sh")) {
        activeSends += 1;
        maxActiveSends = Math.max(maxActiveSends, activeSends);
        await new Promise((resolve) => setTimeout(resolve, 10));
        activeSends -= 1;
        return { code: 0, stdout: `${args.includes("task-a") ? "A" : "B"}\n`, stderr: "" };
      }
      throw new Error("unexpected command");
    }
  });
  const base = {
    sessionId: "session-new",
    workspaceId: "workspace.allowed",
    message: "result",
    messageId: "message",
    contextId: "context",
    idempotencyKey: "idem"
  };
  const [first, second] = await Promise.all([
    instance.send({ ...base, taskId: "task-a", correlationId: "task-a" }),
    instance.send({ ...base, taskId: "task-b", correlationId: "task-b" })
  ]);
  assert.equal(maxActiveSends, 1);
  assert.deepEqual([first.reply, second.reply], ["A", "B"]);
});


test("catalog filters archive and title after authorization and before pagination", async () => {
  const metadata = [
    {...sessions[2], title:"Cache private", archived:false},
    {...sessions[0], title:"Cache archived", archived:true},
    {...sessions[1], title:"Cache unknown", archived:null, summary:"Reviewing cache", activity_status:"quiet",activity_status_source:"graph-observation",activity_observed_at:"2026-08-29T12:00:00Z",summary_source:"native-session", summary_updated_at:"2026-08-29T10:00:00Z"},
    {...sessions[0], session_id:"visible", title:"Cache current", archived:false}
  ];
  const {instance} = provider({scanLimit:4,run:async()=>({code:0,stdout:JSON.stringify({agent_type:"codex",sessions:metadata}),stderr:""})});
  const first=await instance.list({workspaceId:"workspace.allowed",title:"cache",limit:1});
  assert.equal(first.sessions[0].session_id,"session-old");
  assert.equal(first.sessions[0].archived,null);
  assert.equal(first.sessions[0].summary,"Reviewing cache");
  assert.equal(first.sessions[0].status,"discovered");
  assert.equal(first.sessions[0].activity_status,"quiet");
  assert.equal(first.sessions[0].activity_status_source,"graph-observation");
  assert.equal(first.discovery_truncated,true);
  assert.equal('cwd' in first.sessions[0],false);
  const second=await instance.list({workspaceId:"workspace.allowed",title:"cache",limit:1,cursor:first.next_cursor});
  assert.equal(second.sessions[0].session_id,"visible"); assert.equal(second.next_cursor,null);
  const archived=await instance.list({workspaceId:"workspace.allowed",archive:"only",limit:10});
  assert.deepEqual(archived.sessions.map(row=>row.title),["Cache archived"]);
  const all=await instance.list({workspaceId:"workspace.allowed",archive:"include",limit:10});
  assert.equal(all.sessions.length,3);
});

test("cloud sessions are reachable only when listed and only as delivery", async () => {
  const calls = [];
  const instance = new ShellAgentSessionProvider({
    agentType: "claude",
    agentSessionPath: "/bridge/agent-session.sh",
    agentSendPath: "/bridge/agent-send.sh",
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    meshSocket: "socket",
    workspaceRoots: { "workspace.allowed": ["/workspace"] },
    cloudSessions: { "workspace.allowed": ["session_abc123"] },
    run: async (command, args) => {
      calls.push({ command, args: [...args] });
      if (command === "ionice") return { code: 0, stdout: '{"candidates":[]}', stderr: "" };
      if (command === process.execPath) return { code: 0, stdout: JSON.stringify({ schema: "agent-mesh.transport-receipt.v1", status: "queued", agent: "claude", sessionId: "session_abc123", correlationId: "task-cloud" }), stderr: "" };
      return { code: 3, stdout: "", stderr: "not found" };
    }
  });
  const scope = { workspaceId: "workspace.allowed", sessionId: "cse_abc123" };
  assert.equal((await instance.get(scope)).session_id, "cse_abc123");
  assert.equal((await instance.status(scope)).state, "unknown");
  assert.equal(calls.filter(call => call.command === "ionice").length, 0);
  const sent = await instance.send({ ...scope, message: "hello", messageId: "m", contextId: "c", correlationId: "task-cloud", idempotencyKey: "i" });
  assert.equal(sent.ok, true);
  assert.equal(sent.delivery.state, "queued");
  assert.equal(sent.reply, undefined);
  const native = calls.find((call) => call.command === process.execPath).args;
  assert.deepEqual(native.slice(1, 8), ["--agent", "claude", "--cloud", "--delivery-only", "--receipt-exit-code", "--session", "session_abc123"]);
  assert.match(native.at(-1), /grants no approval/);
  assert.equal(await instance.get({ workspaceId: "workspace.allowed", sessionId: "cse_other" }), undefined);
});

test("urgent steers an active Codex session and returns its correlated reply", async () => {
  let native;
  const { instance } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
        return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      }
      if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
        return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
      }
      if (command === process.execPath) {
        native = args;
        return { code: 0, stdout: "correlated urgent reply", stderr: "" };
      }
      throw new Error("unexpected command");
    }
  });
  const result = await instance.send({
    sessionId: "session-new", workspaceId: "workspace.allowed", message: "stop", urgent: true,
    messageId: "message-urgent", contextId: "context", correlationId: "task-urgent", idempotencyKey: "idem-urgent"
  });
  assert.equal(result.ok, true);
  assert.equal(result.reply, "correlated urgent reply");
  assert.ok(native.includes("--steer-or-queue"));
  assert.ok(native.includes("--receipt-exit-code"));
  assert.ok(!native.includes("--delivery-only"));
});

test("status reports the script output and falls back to unknown", async () => {
  const output = { state: "busy", last_activity_at: "2026-11-01T00:00:00Z", last_step: "tool: Bash", checklist: [] };
  for (const [code, stdout, expected] of [[0, JSON.stringify(output), "busy"], [1, "", "unknown"], [0, "not json", "unknown"]]) {
    let script;
    const { instance } = provider({
      agentNativeCallPath: "/bridge/agent-native-call.mjs",
      run: async (command, args) => { script = args[0]; return { code, stdout, stderr: "" }; }
    });
    assert.equal((await instance.status({ workspaceId: "workspace.allowed", sessionId: "session-new" })).state, expected);
    assert.equal(script, "/bridge/agent-session-status.mjs");
  }
});

test("urgent with a live writer doesn't wait behind a queued send", async () => {
  let release;
  const { instance } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      if (command.endsWith("agent-session.sh") && args.includes("inspect")) {
        return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      }
      if (command.endsWith("agent-session.sh") && args.includes("writer-status")) {
        return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
      }
      if (command === process.execPath && args.includes("--steer-or-queue")) {
        return { code: 0, stdout: "correlated urgent reply", stderr: "" };
      }
      return new Promise((done) => { release = () => done({ code: 0, stdout: "late", stderr: "" }); });
    }
  });
  const base = { sessionId: "session-new", workspaceId: "workspace.allowed", message: "m", messageId: "m", contextId: "c", correlationId: "t", idempotencyKey: "i" };
  const stuck = instance.send(base);
  await new Promise((done) => setTimeout(done, 20));
  assert.equal((await instance.send({ ...base, urgent: true })).reply, "correlated urgent reply");
  release();
  await stuck;
});

for (const urgent of [true, false]) test(urgent ? "an urgent held delivery stays queued without a result" : "a non-urgent held delivery stays queued without a result", async () => {
  const { instance } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      if (command === process.execPath) return { code: 83, stdout: JSON.stringify({ schema: "agent-mesh.transport-receipt.v1", status: "queued", held: true, agent: "codex", sessionId: "session-new", correlationId: "t" }), stderr: "" };
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
    }
  });
  const result = await instance.send({ sessionId: "session-new", workspaceId: "workspace.allowed", urgent, message: "m", messageId: "m", contextId: "c", correlationId: "t", idempotencyKey: "i" });
  assert.equal(result.reply, undefined);
  assert.equal(result.delivery.state, "queued");
});

test("urgent native result timeout stays a result timeout without a second send", async () => {
  let sends = 0;
  const { instance } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      if (command === process.execPath) {
        sends++;
        assert.ok(args.includes("--steer-or-queue"));
        assert.ok(!args.includes("--delivery-only"));
        return { code: 124, stdout: "", stderr: "correlated native session result collection timed out" };
      }
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
      throw new Error("unexpected fallback");
    }
  });
  const result = await instance.send({ sessionId: "session-new", workspaceId: "workspace.allowed", urgent: true, message: "m", messageId: "m", contextId: "c", correlationId: "t", idempotencyKey: "i" });
  assert.equal(result.ok, true);
  assert.equal(result.result_error_code, "result_timeout");
  assert.equal(sends, 1);
});

for (const code of [80, 81]) test(`urgent standalone refusal ${code} never reports delivery or starts a fallback`, async () => {
  let sends = 0;
  const { instance } = provider({
    agentNativeCallPath: "/bridge/agent-native-call.mjs",
    run: async (command, args) => {
      if (command === process.execPath) {
        sends++;
        assert.ok(args.includes("--steer-or-queue"));
        return { code, stdout: "", stderr: code === 80 ? "standalone session; nothing was sent" : "ownership is unknown; nothing was sent" };
      }
      if (args.includes("inspect")) return { code: 0, stdout: JSON.stringify({ agent_type: "codex", sessions: [sessions[0]] }), stderr: "" };
      if (args.includes("writer-status")) return { code: 0, stdout: JSON.stringify({ agent: "codex", sessionId: "session-new", writers: [{ pid: 42, kind: "codex" }] }), stderr: "" };
      throw new Error("unexpected fallback");
    }
  });
  const result = await instance.send({ sessionId: "session-new", workspaceId: "workspace.allowed", urgent: true, message: "m", messageId: "m", contextId: "c", correlationId: "t", idempotencyKey: "i" });
  assert.equal(result.ok, false);
  assert.match(result.error, /nothing was sent/);
  assert.equal(sends, 1);
});

function searchProvider(overrides, respond) {
  let running = 0;
  let peak = 0;
  const calls = [];
  const run = async (command, args) => {
    if (!args.includes("search")) throw new Error(`Unexpected command: ${command} ${args.join(" ")}`);
    calls.push([...args]);
    running++;
    peak = Math.max(peak, running);
    try { return await respond(args); } finally { running--; }
  };
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.codex", agentType: "codex",
    agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh",
    workspaceRoots: { "workspace.allowed": ["/workspace"] }, run, ...overrides
  });
  return { instance, calls, peak: () => peak };
}

const searchHit = (cursor) => ({ agent_type: "codex", session_id: `session-${cursor}`, cwd: "/workspace/a",
  updated_at: "2026-08-30T12:00:00Z", matches: [transcriptEvents[0]] });

test("concurrent searches run one bridge scan at a time and reject past the queue", async () => {
  const { instance, peak } = searchProvider({ maxQueuedSearches: 2 }, async () => {
    await new Promise((resolveDelay) => setTimeout(resolveDelay, 20));
    return { code: 0, stdout: JSON.stringify({ agent_type: "codex", results: [searchHit(0)], next_cursor: null }), stderr: "" };
  });
  const input = { workspaceId: "workspace.allowed", query: "search-token", limit: 5 };
  const settled = await Promise.allSettled([1, 2, 3, 4].map(() => instance.search(input)));
  assert.equal(peak(), 1);
  assert.deepEqual(settled.map((item) => item.status), ["fulfilled", "fulfilled", "fulfilled", "rejected"]);
  assert.match(settled[3].reason.message, /busy/);
  const after = await instance.search(input);
  assert.equal(after.results.length, 1);
});

test("a failed search releases its slot for the next one", async () => {
  let first = true;
  const { instance } = searchProvider({}, async () => {
    if (first) { first = false; return { code: 1, stdout: "", stderr: "timed out" }; }
    return { code: 0, stdout: JSON.stringify({ agent_type: "codex", results: [], next_cursor: null }), stderr: "" };
  });
  const input = { workspaceId: "workspace.allowed", query: "search-token", limit: 5 };
  const [failed, next] = await Promise.allSettled([instance.search(input), instance.search(input)]);
  assert.equal(failed.status, "rejected");
  assert.equal(next.status, "fulfilled");
});

test("search stops at its wall-clock budget with a resumable cursor", async () => {
  const { instance, calls } = searchProvider({ searchBudgetMs: 0 }, async (args) => {
    const cursor = Number(args[args.indexOf("--cursor") + 1]);
    return { code: 0, stdout: JSON.stringify({ agent_type: "codex", results: [],
      next_cursor: cursor + 1, truncated: "deadline" }), stderr: "" };
  });
  const page = await instance.search({ workspaceId: "workspace.allowed", query: "search-token", limit: 5 });
  assert.equal(calls.length, 1);
  assert.deepEqual(page.results, []);
  assert.ok(page.next_cursor);
  const resumed = await instance.search({ workspaceId: "workspace.allowed", query: "search-token", limit: 5, cursor: page.next_cursor });
  assert.equal(calls.at(-1)[calls.at(-1).indexOf("--cursor") + 1], "1");
  assert.ok(resumed.next_cursor);
});

test("search budget bounds every bridge call's deadline and host timeout", async () => {
  let clock = 0;
  const seen = [];
  const run = async (command, args, options) => {
    seen.push({ timeoutMs: options.timeoutMs, deadline: Number(options.env.AGENT_WATCH_SEARCH_DEADLINE_SECONDS), at: clock });
    clock += 30_000;
    const cursor = Number(args[args.indexOf("--cursor") + 1]);
    return { code: 0, stdout: JSON.stringify({ agent_type: "codex", results: [], next_cursor: cursor + 1 }), stderr: "" };
  };
  const instance = new ShellAgentSessionProvider({
    agentId: "agent.ingress.codex", agentType: "codex",
    agentSessionPath: "/bridge/agent-session.sh", agentSendPath: "/bridge/agent-send.sh",
    workspaceRoots: { "workspace.allowed": ["/workspace"] }, run, now: () => clock, searchBudgetMs: 40_000
  });
  const page = await instance.search({ workspaceId: "workspace.allowed", query: "search-token", limit: 5 });
  assert.equal(seen.length, 2);
  for (const call of seen) {
    assert.ok(call.at + call.timeoutMs <= 40_000, `call at ${call.at} may run to ${call.at + call.timeoutMs}`);
    assert.ok(call.deadline * 1000 < call.timeoutMs);
  }
  assert.ok(page.next_cursor);
});

test("search reports incomplete coverage summed across bridge pages", async () => {
  const pages = [
    { results: [], next_cursor: 1, incomplete: { skipped_oversized_records: 1 } },
    { results: [], next_cursor: null, incomplete: { skipped_oversized_records: 2, unscoped_sessions: 1 } }
  ];
  const { instance } = searchProvider({}, async () =>
    ({ code: 0, stdout: JSON.stringify({ agent_type: "codex", ...pages.shift() }), stderr: "" }));
  const page = await instance.search({ workspaceId: "workspace.allowed", query: "search-token", limit: 5 });
  assert.deepEqual(page, { results: [], next_cursor: null, incomplete: { skipped_oversized_records: 3, unscoped_sessions: 1 } });
  const clean = searchProvider({}, async () =>
    ({ code: 0, stdout: JSON.stringify({ agent_type: "codex", results: [], next_cursor: null }), stderr: "" }));
  assert.equal("incomplete" in await clean.instance.search({ workspaceId: "workspace.allowed", query: "q", limit: 5 }), false);
});

test("malformed incomplete metadata from the bridge is rejected", async () => {
  const { instance } = searchProvider({}, async () => ({ code: 0, stdout: JSON.stringify({
    agent_type: "codex", results: [], next_cursor: null, incomplete: { secret_path: 1 } }), stderr: "" }));
  await assert.rejects(instance.search({ workspaceId: "workspace.allowed", query: "q", limit: 5 }), /malformed/);
});
