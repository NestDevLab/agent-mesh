import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, mkdir, writeFile, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";
import "./ts-extension-resolver.mjs";
const { DeliveryStore } = await import("../src/core/delivery-store.ts");
const { TmuxDispatchStore } = await import("../src/core/tmux-dispatch-store.ts");
const { MeshTaskStore } = await import("../src/mcp/mesh-task-store.ts");
const { MeshTaskCoordinator } = await import("../src/mcp/mesh-task-coordinator.ts");
const release = JSON.parse(await readFile(new URL("./fixtures/session-delivery-rollback-190d3ec.json", import.meta.url), "utf8"));

test("release readers accept new receipts with legacy stored statuses and do not resume terminal tasks", async t => {
  const root = await mkdtemp(join(tmpdir(), "mesh-rollback-fixture-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  // Use exact release code, not a reconstruction of its validator/replay logic.
  for (const [name, source] of Object.entries(release.files)) {
    const path = join(root, "release", `${name}.ts`);
    await mkdir(dirname(path), { recursive: true });
    await writeFile(path, source);
  }
  await writeFile(join(root, "package.json"), '{"type":"module"}');
  const load = name => import(pathToFileURL(join(root, "release", `${name}.ts`)).href);
  const oldDelivery = await load("core/delivery-store");
  const oldTmux = await load("core/tmux-dispatch-store");
  const oldTask = await load("mcp/mesh-task-store");
  const oldCoordinator = await load("mcp/mesh-task-coordinator");
  const oldSchema = await load("schema/delivery");
  const stateDir = join(root, "state");
  const deliveryStore = new DeliveryStore({ stateDir });
  const tmuxStore = new TmuxDispatchStore({ stateDir });
  const tasks = new MeshTaskStore({ stateDir });
  const now = new Date().toISOString();
  const states = ["accepted", "queued", "delivered", "read", "refused", "unknown"];
  for (const state of states) {
    const delivery = { state, reason_code: "native_fixture", attempted: true, retryable: false, timestamp: now, evidence_kind: "transport_receipt" };
    await deliveryStore.append({ id: state, message_id: state, adapter_id: "tmux-transport", target_agent_id: "agent.example", status: state, delivery, attempts: 1, max_attempts: 1, created_at: now, updated_at: now });
    await tmuxStore.append({ id: state, message_id: state, adapter_id: "tmux-transport", target_agent_id: "agent.example", tmux_target: "example", idempotency_key: state, status: state, delivery, sender_called: true, reason: "fixture", created_at: now });
    const coordinator = new MeshTaskCoordinator({ store: tasks, execute: async () => ({ delivery }) });
    await coordinator.call({ principalId: "owner", principalKind: "user", requesterId: "agent.sender", targetAgentId: "agent.example", workspaceId: "workspace.example", domainId: "domain.example", message: "hello", labels: [], idempotencyKey: state }, 1000);
    for (let n = 0; n < 100 && await coordinator.nonterminalTaskCount(); n++) await new Promise(resolve => setTimeout(resolve, 10));
  }
  const { recoverStartupState } = await load("core/recovery-summary");
  const recovery = await recoverStartupState({ stateDir });
  assert.equal(recovery.gateway.recovered.delivery_events, states.length);
  assert.deepEqual(recovery.gateway.warnings, []);
  const releaseDelivery = new oldDelivery.DeliveryStore({ stateDir });
  const records = await releaseDelivery.list();
  assert.equal(records.length, states.length);
  for (const record of records) assert.equal(oldSchema.validateDeliveryRecord(record).ok, true, record.status);
  assert.deepEqual(records.map(x => x.delivery.state), states);
  const oldTmuxRecords = await new oldTmux.TmuxDispatchStore({ stateDir }).list();
  assert.deepEqual(oldTmuxRecords.map(x => x.delivery.state), states);
  for (const record of oldTmuxRecords) {
    assert.ok(["delivered", "failed", "stubbed", "waiting_capacity"].includes(record.status), record.status);
    // The release adapter deduplicates all records except failed/waiting_capacity.
    assert.ok(record.status !== "failed" && record.status !== "waiting_capacity");
  }
  const releaseTasks = new oldTask.MeshTaskStore({ stateDir });
  assert.equal((await releaseTasks.list()).length, states.length);
  let resends = 0;
  const releaseCoordinator = new oldCoordinator.MeshTaskCoordinator({ store: releaseTasks, execute: async () => { resends++; return { text: "unexpected" }; } });
  await releaseCoordinator.resume();
  assert.equal(await releaseCoordinator.nonterminalTaskCount(), 0);
  assert.equal(resends, 0);
  for (const record of (await readFile(join(stateDir, "delivery-events.ndjson"), "utf8")).trim().split("\n").map(JSON.parse)) assert.equal(record.event_type, `delivery.${record.data.status}`);
});
