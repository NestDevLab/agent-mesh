import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { ShellTmuxSender } from "../dist/adapters/shell-tmux-sender.js";
import { ShellAgentSessionProvider, AgentSessionRegistry } from "../dist/adapters/agent-session-provider.js";
import { TmuxTransportAdapter } from "../dist/adapters/tmux-transport-adapter.js";
import { AgentSessionTransportAdapter } from "../dist/adapters/agent-session-transport-adapter.js";
import { AgentRegistry } from "../dist/core/agent-registry.js";
import { ContextRegistry } from "../dist/core/context-registry.js";
import { GatewayService } from "../dist/core/gateway-service.js";
import { MeshTaskStore } from "../dist/mcp/mesh-task-store.js";
import { MeshTaskCoordinator } from "../dist/mcp/mesh-task-coordinator.js";
import { executeMeshTask, publicTask } from "../dist/mcp/mesh-mcp.js";

const diagnostic = "SYNTHETIC_UNCORRELATED_STDERR";
const sessionId = "33333333-3333-4333-8333-333333333333";
const quote = value => `'${value.replaceAll("'", "'\\''")}'`;

for (const transport of ["tmux", "session-fallback"]) {
  for (const exitCode of [4, 124]) {
    test(`${transport} exit ${exitCode}: public timeout text excludes sender stderr`, async t => {
      const directory = await mkdtemp(join(tmpdir(), "task-timeout-text-"));
      t.after(() => rm(directory, { recursive: true, force: true }));
      const repository = join(directory, "repository");
      await mkdir(repository);
      const attempts = join(directory, "attempts");
      const sendScript = join(directory, "fake-send.sh");
      await writeFile(sendScript, `#!/bin/sh\nprintf 'attempt\\n' >> ${quote(attempts)}\nprintf '%s\\n' ${quote(diagnostic)} >&2\nexit ${exitCode}\n`, { mode: 0o700 });

      let adapter;
      if (transport === "tmux") {
        adapter = new TmuxTransportAdapter({
          sender: new ShellTmuxSender({ agentSendPath: sendScript, agentType: "codex" }),
          stateDir: join(directory, "dispatch"),
          routes: [{ target_agent_id: "agent.worker", tmux_target: "synthetic-target", enable_real_send: true, allow_mcp_ingress: true }]
        });
      } else {
        // This helper can only emit fixture metadata; resume returns a synthetic target.
        const sessionScript = join(directory, "fake-session.cjs");
        const summary = { agent_type: "codex", sessions: [{ session_id: sessionId, cwd: repository, updated_at: "2026-01-01T00:00:00Z" }] };
        await writeFile(sessionScript, `#!${process.execPath}\nconst command = process.argv[4];\nif (command === 'inspect') console.log(${JSON.stringify(JSON.stringify(summary))});\nelse if (command === 'writer-status') console.log(${JSON.stringify(JSON.stringify({ agent: "codex", sessionId, writers: [] }))});\nelse if (command === 'resume') console.log('synthetic-target');\nelse process.exit(99);\n`, { mode: 0o700 });
        adapter = new AgentSessionTransportAdapter(new AgentSessionRegistry([
          new ShellAgentSessionProvider({ agentId: "agent.worker", agentType: "codex", agentSessionPath: sessionScript,
            agentSendPath: sendScript, workspaceRoots: { "workspace.example": [repository] } })
        ]));
      }

      const contextRegistry = new ContextRegistry([
        { id: "workspace.example", type: "workspace", name: "Example", parent_id: null, owner_human: "operator", policy_profile: "workspace_standard", status: "active" },
        { id: "domain.example", type: "company", name: "Example", parent_id: "workspace.example", policy_profile: "software_business_standard", status: "active" }
      ]);
      const agentRegistry = new AgentRegistry(["agent.requester", "agent.worker"].map(id => ({
        id, name: id, role: "software_engineering", status: "simulated", phase_1_active: true,
        capabilities: [], enabled_contexts: ["workspace.example", "domain.example"]
      })));
      const gateway = new GatewayService({ stateDir: join(directory, "gateway"), contextRegistry, agentRegistry, adapters: [
        ...["simulated-agent", "discord-transcript-stub"].map(id => ({ id, dispatch: async () => ({ status: "stubbed" }) })), adapter
      ] });
      const store = new MeshTaskStore({ stateDir: join(directory, "tasks") });
      const coordinator = new MeshTaskCoordinator({ store, execute: (task, hooks) => executeMeshTask(gateway, task, () => new Date(), { ...hooks, resultWaitMs: 0 }) });
      const { task } = await coordinator.call({
        principalId: "principal.example", principalKind: "user", requesterId: "agent.requester", targetAgentId: "agent.worker",
        workspaceId: "workspace.example", domainId: "domain.example", message: "A synthetic request", labels: [], idempotencyKey: "synthetic-request",
        ...(transport === "session-fallback" ? { sessionId } : {})
      }, 2_000);

      assert.equal(task.status, "failed");
      assert.equal(await coordinator.nonterminalTaskCount(), 0);
      assert.equal(await readFile(attempts, "utf8"), "attempt\n");
      const audit = await gateway.listAudit({ type: "delivery.updated", message_id: task.message_id });
      const record = audit.find(event => event.details.adapter_id === adapter.id);
      assert.equal(record.details.adapter_details.correlation_id, task.task_id);
      assert.equal(record.details.adapter_details.result_error, diagnostic);
      assert.equal(record.details.adapter_details.result_error_code, "result_timeout");
      const response = { task: publicTask(task) };
      assert.equal(response.task.error.code, "result_timeout");
      assert.equal(response.task.error.message, "Agent result collection timed out.");
      assert.equal(JSON.stringify(response).includes(diagnostic), false);
    });
  }
}
