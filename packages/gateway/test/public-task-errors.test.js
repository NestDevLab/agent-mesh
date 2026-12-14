import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import './ts-extension-resolver.mjs';

const { ShellTmuxSender } = await import('../src/adapters/shell-tmux-sender.ts');
const { ShellAgentSessionProvider, AgentSessionRegistry } = await import('../src/adapters/agent-session-provider.ts');
const { TmuxTransportAdapter } = await import('../src/adapters/tmux-transport-adapter.ts');
const { AgentSessionTransportAdapter } = await import('../src/adapters/agent-session-transport-adapter.ts');
const { GatewayService } = await import('../src/core/gateway-service.ts');
const { AgentRegistry } = await import('../src/core/agent-registry.ts');
const { ContextRegistry } = await import('../src/core/context-registry.ts');
const { MeshTaskStore } = await import('../src/mcp/mesh-task-store.ts');
const { MeshTaskCoordinator } = await import('../src/mcp/mesh-task-coordinator.ts');
const { WorkspaceWorkerRouter } = await import('../src/mcp/workspace-worker.ts');
const { startIsolatedWorker } = await import('../src/mcp/workspace-worker-server.ts');
const { taskOutcome } = await import('../src/mcp/task-outcome.ts');
const { registerMeshMcpTools, executeMeshTask, recoverMeshTask, publicTask } = await import('../src/mcp/mesh-mcp.ts');

const marker = 'SYNTHETIC_PRIVATE_TRANSPORT_DIAGNOSTIC';
const nativeId = '11111111-1111-4111-8111-111111111111';
const timestamp = '2026-01-01T00:00:00.000Z';
const clock = { now: () => new Date(timestamp) };
const cases = [[4, 'result_timeout'], [65, 'result_no_output'], [66, 'result_uncorrelated'], [67, 'result_parsing_failure'], [124, 'result_timeout'], [0, 'result_too_large'], [-1, 'delivery_uncertain']];
const principal = { id: 'owner', kind: 'user', requesterId: 'agent.sender',
  allowedTools: ['mesh_call', 'mesh_submit', 'mesh_task_get', 'mesh_thread_get', 'mesh_delivery_status'],
  allowedAgentIds: ['agent.target'], allowedWorkspaceIds: ['workspace.example'], allowedDomainIds: ['domain.example'] };
const input = { principalId: 'owner', principalKind: 'user', requesterId: 'agent.sender', targetAgentId: 'agent.target',
  workspaceId: 'workspace.example', domainId: 'domain.example', contextId: 'context', message: 'hello', labels: [], idempotencyKey: 'owner:key' };

async function directory(t) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-public-errors-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}
async function senderFixture(root, exit) {
  const agentSendPath = join(root, 'agent-send.sh');
  await writeFile(agentSendPath, `#!/bin/sh\nprintf '%s\\n' '${marker}' >&2\n${exit === 0 ? "printf '%s' '" + 'x'.repeat(131_073) + "'\n" : ''}exit ${exit < 0 ? 65 : exit}\n`, { mode: 0o700 });
  return new ShellTmuxSender({ agentSendPath, agentType: 'codex' });
}
async function sessionFixture(root) {
  const agentSessionPath = join(root, 'agent-session.sh');
  // Synthetic metadata only; this helper cannot access or resume a real session.
  await writeFile(agentSessionPath, `#!/bin/sh\ncase "$3" in
inspect) printf '%s\\n' '{"agent_type":"codex","sessions":[{"session_id":"${nativeId}","cwd":"/workspace/project","updated_at":"${timestamp}"}]}' ;;
writer-status) printf '%s\\n' '{"agent":"codex","sessionId":"${nativeId}","writers":[]}' ;;
resume) printf '%s\\n' 'fixture-target' ;;
*) exit 99 ;;
esac\n`, { mode: 0o700 });
  return new ShellAgentSessionProvider({ agentId: 'agent.target', agentType: 'codex', agentSessionPath,
    agentSendPath: join(root, 'agent-send.sh'), workspaceRoots: { 'workspace.example': ['/workspace'] } });
}
function gateway(root, adapter) {
  const contexts = [{ id: 'workspace.example', type: 'workspace', name: 'Example', parent_id: null,
    owner_human: 'operator', policy_profile: 'workspace_standard', status: 'active' },
  { id: 'domain.example', type: 'company', name: 'Example', parent_id: 'workspace.example',
    policy_profile: 'software_business_standard', status: 'active' }];
  const agents = ['agent.sender', 'agent.target'].map(id => ({ id, name: id, role: 'software_engineering',
    status: 'simulated', phase_1_active: true, capabilities: [], enabled_contexts: ['workspace.example', 'domain.example'] }));
  return new GatewayService({ stateDir: join(root, 'gateway'), clock, adapters: [
    ...['simulated-agent', 'discord-transcript-stub'].map(id => ({ id, dispatch: async () => ({ status: 'stubbed' }) })), adapter],
    contextRegistry: new ContextRegistry(contexts), agentRegistry: new AgentRegistry(agents) });
}
async function finish(store, coordinator, id) {
  await coordinator.resume();
  for (let n = 0; n < 300 && await coordinator.nonterminalTaskCount(); n++) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(await coordinator.nonterminalTaskCount(), 0);
  return store.get(id);
}
function tools(options) {
  const handlers = new Map();
  registerMeshMcpTools({ registerTool(name, _schema, handler) { handlers.set(name, handler); } }, {
    principal, agents: [{ id: 'agent.target', name: 'Example', provider: 'codex' }],
    rateLimiter: { consume: () => true }, ...options
  });
  assert.equal(handlers.has('mesh_task_list'), false);
  assert.equal([...handlers.keys()].some(name => name.includes('audit')), false);
  return handlers;
}
async function publicResponses(gw, store, coordinator, task) {
  const handlers = tools({ gateway: gw, taskCoordinator: coordinator });
  const responses = [await handlers.get('mesh_task_get')({ task_id: task.task_id }),
    await handlers.get('mesh_thread_get')({ context_id: task.context_id })];
  if (gw) responses.push(await handlers.get('mesh_delivery_status')({ message_id: task.message_id }));
  // Reusing the exact key exercises mesh_call/mesh_submit's public projection without another send.
  const request = { target_agent_id: 'agent.target', context_id: 'context', message: 'hello', idempotency_key: 'key', wait_seconds: 0 };
  if (!task.session_id && !task.worker_id) {
    const called = await handlers.get('mesh_call')(request);
    const submitted = await handlers.get('mesh_submit')(request);
    assert.equal(called.structuredContent?.duplicate, true);
    assert.equal(submitted.structuredContent?.duplicate, true);
    responses.push(called, submitted);
  }
  for (const response of responses) {
    assert.notEqual(response.isError, true, JSON.stringify(response));
    assert.equal(JSON.stringify(response).includes(marker), false, JSON.stringify(response));
  }
  assert.equal(JSON.stringify(publicTask(await store.get(task.task_id))).includes(marker), false);
}

for (const route of ['tmux', 'session', 'broker']) for (const [exit, code] of cases) for (const recovered of [false, true]) {
  test(`${route} exit ${exit}/${code}, recovered=${recovered}: stderr stays private`, async t => {
    const root = await directory(t);
    const sender = await senderFixture(root, exit);
    let sends = 0;
    const counted = { send: async request => { sends++; const result = await sender.send(request);
      if (exit === 0) assert.equal(result.reply.length, 131_073);
      else assert.equal(result.error.includes(marker), true);
      if (exit < 0) throw Error(result.error);
      return result; } };
    const store = new MeshTaskStore({ stateDir: join(root, 'tasks'), clock });
    let gw, execute, recover, taskInput = input;
    if (route === 'broker') {
      const config = { id: 'worker.example', principalId: 'owner', agentId: 'agent.target', workspaceId: 'workspace.example',
        accessMode: 'workspace-write', socketPath: join(root, 'worker.sock'), control: root, repository: '/workspace', provider: 'codex' };
      const server = await startIsolatedWorker(config, { send: request => counted.send({ ...request, tmux_target: 'fixture-target' }) });
      t.after(() => new Promise(resolve => server.close(resolve)));
      const router = new WorkspaceWorkerRouter([config]);
      taskInput = { ...input, workerId: config.id, accessMode: 'workspace-write', sessionMode: 'fresh', sessionProvider: 'codex' };
      execute = (task, hooks) => router.execute(task, hooks);
      recover = task => router.recover(task);
    } else {
      const adapter = route === 'tmux' ? new TmuxTransportAdapter({ sender: counted, stateDir: join(root, 'tmux'), clock,
        routes: [{ target_agent_id: 'agent.target', tmux_target: 'fixture-target', enable_real_send: true, allow_mcp_ingress: true }] })
        : new AgentSessionTransportAdapter(new AgentSessionRegistry([await (async () => {
          const provider = await sessionFixture(root);
          if (exit < 0) { const send = provider.send.bind(provider); provider.send = async request => {
            const result = await send(request); assert.equal(result.error.includes(marker), true); throw Error(result.error);
          }; }
          return provider;
        })()]));
      gw = gateway(root, adapter);
      if (route === 'session') taskInput = { ...input, sessionId: nativeId };
      execute = (task, hooks) => executeMeshTask(gw, task, clock.now, { ...hooks, resultWaitMs: 0 });
      recover = task => recoverMeshTask(gw, task);
    }
    const { task } = await store.create(taskInput);
    if (recovered) {
      const working = await store.update({ ...task, status: 'working' });
      await execute(working, { recordDelivery: async () => {}, bindSession: async () => {} });
    }
    let recoverySends = 0;
    const coordinator = new MeshTaskCoordinator({ store, execute: recovered ? async () => { recoverySends++; throw Error('recovery send'); } : execute, recover });
    const terminal = await finish(store, coordinator, task.task_id);
    assert.equal(terminal.status, 'failed');
    assert.equal(terminal.error.code, code);
    if (gw) {
      assert.equal(JSON.stringify(await gw.listAudit({ message_id: task.message_id })).includes(marker), exit > 0);
      // Both raw audits and the injected stderr remain private; delivery records contain no adapter details.
      assert.equal(JSON.stringify(await gw.getDelivery(task.message_id)).includes(marker), false);
    }
    if (route !== 'session') assert.equal(sends, 1);
    assert.equal(recoverySends, 0);
    await publicResponses(gw, store, coordinator, terminal);
    if (route !== 'session') assert.equal(sends, 1);
  });
}

for (const recovered of [false, true]) test(`thrown exception is fixed, recovered=${recovered}`, async t => {
  const root = await directory(t);
  const store = new MeshTaskStore({ stateDir: root, clock });
  const { task } = await store.create(input);
  if (recovered) await store.update({ ...task, status: 'working' });
  const coordinator = new MeshTaskCoordinator({ store,
    execute: async () => { throw Error(marker); },
    recover: async () => taskOutcome({ error: marker, timestamp }) });
  const terminal = await finish(store, coordinator, task.task_id);
  assert.equal(terminal.error.code, 'agent_execution_failed');
  await publicResponses(undefined, store, coordinator, terminal);
});

test('all codes, legacy records and normalized callback errors use fixed public messages', async t => {
  const root = await directory(t);
  const codes = ['result_no_output', 'result_uncorrelated', 'result_parsing_failure', 'result_timeout', 'result_too_large',
    'fresh_session_unsupported', 'fresh_session_workspace_unauthorized', 'fresh_session_create_failed', 'delivery_uncertain',
    'transport_failure', 'workspace_worker_unavailable', 'workspace_write_denied', 'worker_response_uncorrelated',
    'worker_execution_failed', 'agent_execution_failed', 'cancelled', 'unknown', '__proto__', 'toString'];
  for (const code of codes) {
    const clean = taskOutcome({ error_code: code, timestamp });
    const dirty = taskOutcome({ error_code: code, result_error: marker, error: `${code}: ${marker}`, stderr: marker, timestamp });
    assert.deepEqual(dirty.error, clean.error);
    if (['unknown', '__proto__', 'toString'].includes(code)) assert.equal(dirty.error.code, 'agent_execution_failed');
    const store = new MeshTaskStore({ stateDir: join(root, code), clock });
    const { task } = await store.create(input);
    await store.update({ ...task, status: 'failed', error: { code, message: marker } });
    const coordinator = new MeshTaskCoordinator({ store, execute: async () => ({}) });
    await publicResponses(undefined, store, coordinator, task);
  }
  const store = new MeshTaskStore({ stateDir: join(root, 'normalized'), clock });
  const { task } = await store.create(input);
  const coordinator = new MeshTaskCoordinator({ store, execute: async () => ({ status: 'failed',
    delivery: { state: 'unknown', reason_code: 'fixture', attempted: 'unknown', retryable: false, timestamp, evidence_kind: 'transport_receipt' },
    error: { code: 'result_timeout', message: marker } }) });
  assert.equal(JSON.stringify(await finish(store, coordinator, task.task_id)).includes(marker), false);
});
