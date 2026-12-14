import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtemp, writeFile, readFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { pathToFileURL } from 'node:url';
import './ts-extension-resolver.mjs';
const { taskOutcome, publicTaskError } = await import('../src/mcp/task-outcome.ts');
const { MeshTaskStore } = await import('../src/mcp/mesh-task-store.ts');
const { MeshTaskCoordinator } = await import('../src/mcp/mesh-task-coordinator.ts');
const { registerMeshMcpTools, publicTask } = await import('../src/mcp/mesh-mcp.ts');
const { WorkspaceWorkerRouter } = await import('../src/mcp/workspace-worker.ts');
const { SessionSelectorError } = await import('../src/adapters/agent-session-provider.ts');
const { MeshReadError } = await import('../src/mcp/mesh-read-error.ts');

const stamp = '2026-01-01T00:00:00.000Z';
const marker = 'SYNTHETIC_PRIVATE_TASK_READ';
const input = { principalId: 'owner', principalKind: 'user', requesterId: 'agent.sender', targetAgentId: 'agent.target',
  workspaceId: 'workspace.example', domainId: 'domain.example', message: 'hello', labels: [], idempotencyKey: 'key' };
const names = ['mesh_task_get', 'mesh_thread_get', 'mesh_task_cancel', 'mesh_call', 'mesh_submit', 'mesh_delivery_status'];
const args = { task_id: 'task', context_id: 'context', message_id: 'message', target_agent_id: 'agent.target', message: 'hello', idempotency_key: 'key' };
async function dir(t) {
  const root = await mkdtemp(join(tmpdir(), 'mesh-task-boundary-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}
function handlers(coordinator, gateway = {}) {
  const tools = new Map();
  registerMeshMcpTools({ registerTool(name, _schema, callback) { tools.set(name, callback); } }, {
    gateway, taskCoordinator: coordinator, rateLimiter: { consume: () => true },
    principal: { id: 'owner', kind: 'user', requesterId: 'agent.sender', allowedTools: names,
      allowedAgentIds: ['agent.target'], allowedWorkspaceIds: ['workspace.example'], allowedDomainIds: ['domain.example'] },
    agents: [{ id: 'agent.target', provider: 'codex', name: 'Example' }]
  });
  return tools;
}
for (const name of names) for (const kind of ['ENOTDIR', 'marker']) test(`${name}: unexpected ${kind} stays private`, async t => {
  const root = await dir(t);
  const file = join(root, marker); await writeFile(file, 'not a directory');
  let original;
  try { await readFile(join(file, 'child')); } catch (error) { original = error; }
  assert.equal(original.code, 'ENOTDIR');
  if (kind === 'marker') original = Object.assign(new Error(`workspace_path_denied: ${marker}`), { code: 'workspace_path_denied' });
  const fail = async () => {
    if (kind === 'ENOTDIR') {
      try { return await readFile(join(file, 'child')); } catch (error) { original = error; throw error; }
    }
    throw original;
  };
  const tools = handlers({ getOwned: fail, thread: fail, cancel: fail, call: fail, submit: fail }, { getEnvelope: fail });
  const logged = [];
  const prior = console.error; console.error = (...values) => logged.push(values);
  let response;
  try { response = await tools.get(name)(args); } finally { console.error = prior; }
  assert.equal(response.isError, true);
  assert.equal(response.structuredContent.error_code, 'internal_error');
  assert.equal(response.content[0].text, 'Task request could not be completed. See private service diagnostics.');
  const encoded = JSON.stringify(response);
  for (const text of [marker, root, 'ENOTDIR', 'workspace_path_denied']) assert.equal(encoded.includes(text), false, encoded);
  assert.equal(logged.some(values => values.includes(original)), true, 'original exception must reach the private service log');
});

for (const error of [new MeshReadError('denied', 'Task belongs to another principal.'), new SessionSelectorError('session_selector_ambiguous', true)]) {
  test(`typed deliberate error remains actionable: ${error.code}`, async () => {
    const tools = handlers({ getOwned: async () => { throw error; } });
    const response = await tools.get('mesh_task_get')(args);
    assert.equal(response.isError, true);
    assert.equal(response.structuredContent.error_code, error.code);
    assert.equal(response.content[0].text, error.message);
    if (error instanceof SessionSelectorError) assert.equal(response.structuredContent.retryable, true);
  });
}

test('workspace input refusal is explicitly typed and keeps its stable code', async () => {
  const router = new WorkspaceWorkerRouter([]);
  let deliberate;
  try { router.authorize({ principalId: 'owner', agentId: 'agent.target', workspaceId: 'workspace.example', accessMode: 'workspace-write' }); }
  catch (error) { deliberate = error; }
  assert.equal(deliberate.code, 'workspace_write_denied');
  const response = await handlers({ submit: async () => { throw deliberate; } }).get('mesh_submit')(args);
  assert.equal(response.structuredContent.error_code, 'workspace_write_denied');
  assert.match(response.content[0].text, /explicit principal\/agent\/workspace grant/);
});

const codes = ['transport_failure', 'workspace_worker_unavailable', 'worker_execution_failed', 'agent_execution_failed',
  'fresh_session_unsupported', 'fresh_session_workspace_unauthorized', 'fresh_session_create_failed', 'result_too_large'];
for (const attempted of [false, true, 'unknown']) for (const code of codes) test(`certainty ${code}, attempted=${attempted}: live/recovered/legacy`, async t => {
  const root = await dir(t);
  const delivery = { state: attempted === false ? 'refused' : 'unknown', reason_code: 'fixture', attempted,
    retryable: false, timestamp: stamp, evidence_kind: 'transport_receipt' };
  const outcome = taskOutcome({ delivery, error_code: code, timestamp: stamp });
  for (const mode of ['live', 'recovered', 'legacy']) {
    const store = new MeshTaskStore({ stateDir: join(root, mode) });
    const { task } = await store.create(input);
    let sends = 0;
    if (mode === 'legacy') await store.update({ ...task, status: 'failed', error: { code, message: 'did not deliver' }, delivery });
    else {
      if (mode === 'recovered') await store.update({ ...task, status: 'working' });
      const coordinator = new MeshTaskCoordinator({ store, execute: async () => { sends++; return outcome; }, recover: async () => outcome });
      await coordinator.resume();
      for (let n = 0; n < 200 && await coordinator.nonterminalTaskCount(); n++) await new Promise(resolve => setTimeout(resolve, 5));
      assert.equal(await coordinator.nonterminalTaskCount(), 0);
    }
    const result = publicTask(await store.get(task.task_id));
    assert.equal(result.error.code, code);
    if (attempted === false) assert.match(result.error.message, /request was not sent/i);
    else {
      assert.match(result.error.message, /Delivery could not be confirmed/);
      assert.match(result.error.message, /Check the session or delivery status before sending again/);
      assert.doesNotMatch(result.error.message, /did not deliver|was not sent|no fallback was used/);
    }
    if (mode !== 'live') assert.equal(sends, 0);
    assert.deepEqual(result.error, publicTaskError(code, delivery));
  }
});

test('actual 190d3ec worker transport_failure has no no-send proof, live/recovered/legacy', async t => {
  const root = await dir(t);
  const fixture = JSON.parse(await readFile(new URL('./fixtures/legacy-worker-190d3ec.json', import.meta.url), 'utf8'));
  await writeFile(join(root, 'workspace-worker.ts'), fixture.router);
  await writeFile(join(root, 'legacy-server.ts'), fixture.serverImports + fixture.serverApi);
  const { startIsolatedWorker } = await import(pathToFileURL(join(root, 'legacy-server.ts')).href);
  const config = { id: 'worker.example', principalId: 'owner', agentId: 'agent.target', workspaceId: 'workspace.example',
    accessMode: 'workspace-write', socketPath: join(root, 'worker.sock'), control: root, repository: '/workspace', provider: 'codex' };
  let sends = 0;
  const server = await startIsolatedWorker(config, { send: async () => { sends++; return { ok: false }; } });
  t.after(() => new Promise(resolve => server.close(resolve)));
  const router = new WorkspaceWorkerRouter([config]);
  const store = new MeshTaskStore({ stateDir: join(root, 'tasks') });
  const { task } = await store.create({ ...input, workerId: config.id, accessMode: 'workspace-write', sessionMode: 'fresh', sessionProvider: 'codex' });
  const live = await router.execute(task, { bindSession: async () => {}, recordDelivery: async () => {} });
  assert.equal(live.error.code, 'transport_failure');
  assert.equal(live.delivery.attempted, 'unknown');
  assert.match(live.error.message, /Delivery could not be confirmed/);
  // The actual old worker has no /recover; read-only recovery must not call /execute.
  const working = await store.update({ ...task, status: 'working', delivery: live.delivery });
  const coordinator = new MeshTaskCoordinator({ store, execute: async () => { throw Error('must not send'); }, recover: task => router.recover(task) });
  await coordinator.resume();
  for (let n = 0; n < 200 && await coordinator.nonterminalTaskCount(); n++) await new Promise(resolve => setTimeout(resolve, 5));
  const recovered = publicTask(await store.get(task.task_id));
  assert.equal(recovered.error.code, 'delivery_uncertain');
  assert.match(recovered.error.message, /Delivery could not be confirmed/);
  const legacy = publicTask({ ...working, status: 'failed', delivery: undefined, error: { code: 'transport_failure', message: 'did not deliver' } });
  assert.match(legacy.error.message, /Delivery could not be confirmed/);
  assert.equal(sends, 1);
});
