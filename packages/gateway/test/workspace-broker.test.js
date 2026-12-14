import assert from "node:assert/strict";
import test from "node:test";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { mkdtemp, mkdir, rm, symlink, readdir, readFile, writeFile, lstat } from "node:fs/promises";
import { request } from "node:http";
import { Server, Socket } from "node:net";
import { tmpdir } from "node:os";
import { resolve, join } from "node:path";
import { selectWorkspacePath } from "../dist/mcp/workspace-path-policy.js";
import { startWorkspaceBroker, claimListenPath } from "../dist/mcp/workspace-broker.js";
import { WorkspaceWorkerRouter } from "../dist/mcp/workspace-worker.js";
import { MeshTaskCoordinator } from "../dist/mcp/mesh-task-coordinator.js";
import { MeshTaskStore } from "../dist/mcp/mesh-task-store.js";
import { MeshMcpFacade } from "../dist/mcp/mesh-mcp.js";
import { sandboxArguments } from "../dist/mcp/workspace-sandbox.js";
async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), "mesh-broker-"));
  const cfg = { id: "broker.test", principalId: "owner", agentId: "agent.codex", workspaceId: "workspace.test", accessMode: "workspace-write", pathSelection: "client", provider: "codex", allowedRoots: ["/"], deniedRoots: [], codeRoot: resolve(new URL("../../..", import.meta.url).pathname), stateRoot: join(root,"state"), homeTemplate: join(root,"template"), socketPath: join(root,"control/broker.sock") };
  for (const p of [cfg.stateRoot,cfg.homeTemplate,dirname(cfg.socketPath),join(root,"project"),join(root,"other")]) await mkdir(p,{mode:0o700});
  t.after(()=>rm(root,{recursive:true,force:true}));
  return { root, cfg, destination:join(root,"project") };
}
function dirname(path) { return resolve(path,".."); }

const uncertain = " Delivery could not be confirmed. Check the session or delivery status before sending again.";
const unownedError = { code: "agent_execution_failed", message: "Agent execution failed. See private diagnostics." + uncertain };
const unavailableError = { code: "workspace_worker_unavailable", message: "The isolated workspace worker is unavailable." + uncertain };
async function providerTrap(cfg, root) {
  const source = join(root, "fixture-provider");
  await writeFile(source, "#!/bin/sh\nprintf attempted > /workspace/provider-attempt\nexit 88\n", { mode: 0o700 });
  cfg.providerBinary = { source, name: cfg.provider };
}
async function noProviderAttempt(cfg, destination) {
  await assert.rejects(readFile(join(destination, "provider-attempt")), { code: "ENOENT" });
  for (const digest of await readdir(cfg.stateRoot)) {
    await assert.rejects(readFile(join(cfg.stateRoot, digest, "control/worker-events.ndjson")), { code: "ENOENT" });
  }
}

test("client can select plain folders, but not system, credential, protected or escaping paths", async(t)=>{
  const {root,cfg,destination}=await fixture(t);
  assert.equal(selectWorkspacePath(destination,cfg,[cfg.codeRoot,cfg.stateRoot]),destination);
  await symlink(destination,join(root,"alias"));
  for(const path of ["/","/etc","/usr",cfg.stateRoot,join(root,"alias"),`${destination}/../project`]) assert.throws(()=>selectWorkspacePath(path,cfg,[cfg.stateRoot]),/denied/);
  assert.throws(()=>selectWorkspacePath(destination,{allowedRoots:[join(root,"other")],deniedRoots:[]},[]),/outside/);
});

test("client-selected path requires explicit policy and is immutable on session resume",async(t)=>{
  const {cfg,destination,root}=await fixture(t);
  const router=new WorkspaceWorkerRouter([cfg]);
  const store=new MeshTaskStore({stateDir:cfg.stateRoot});
  const coordinator=new MeshTaskCoordinator({store,execute:async()=>({text:"ok"})});
  const options={gateway:{},principal:{id:"owner",kind:"user",requesterId:"requester",allowedTools:["mesh_call","mesh_submit"],allowedAgentIds:["agent.codex"],allowedWorkspaceIds:["workspace.test"],allowedDomainIds:["domain.test"]},agents:[{id:"agent.codex",name:"Codex",provider:"codex"}],rateLimiter:{consume:()=>true},taskCoordinator:coordinator,workspaceWorkers:router};
  const facade=new MeshMcpFacade(options);
  const input={targetAgentId:"agent.codex",sessionMode:"fresh",workspacePath:destination,accessMode:"workspace-write",message:"change",idempotencyKey:"first"};
  const {task}=await facade.callTask(input,1000);
  assert.equal(task.workspace_path,destination);
  const follow=await facade.callTask({targetAgentId:"agent.codex",sessionId:task.session_id,message:"test",idempotencyKey:"next"},1000);
  assert.equal(follow.task.workspace_path,destination);
  await assert.rejects(facade.submitTask({...input,sessionMode:undefined,sessionId:task.session_id,workspacePath:join(root,"other"),idempotencyKey:"bad"}),/immutable/);
  await assert.rejects(facade.submitTask({...input,workspacePath:undefined,idempotencyKey:"no-path"}),/workspace_path_required/);
  const denied=new MeshMcpFacade({...options,workspaceWorkers:new WorkspaceWorkerRouter([{...cfg,pathSelection:undefined}])});
  await assert.rejects(denied.submitTask({...input,idempotencyKey:"no-grant"}),/workspace_path_denied/);
});

test("broker launches a real isolated worker for a plain folder and rejects protected paths before launch",async(t)=>{
  const {cfg,destination,root}=await fixture(t);
  await providerTrap(cfg,root);
  const broker=await startWorkspaceBroker(cfg); t.after(()=>broker.close());
  const router=new WorkspaceWorkerRouter([cfg]);
  const task={schema:"agent-mesh.mcp-task.v1",task_id:"task-test",message_id:"m",context_id:"c",principal_id:cfg.principalId,target_agent_id:cfg.agentId,workspace_id:cfg.workspaceId,workspace_path:destination,access_mode:cfg.accessMode,worker_id:cfg.id,session_id:"11111111-1111-4111-8111-111111111111",message:"test",labels:[],idempotency_key:"first"};
  await assert.rejects(router.execute(task,{bindSession:async()=>{}}),unownedError);
  await noProviderAttempt(cfg,destination);
  const before = (await readdir(cfg.stateRoot,{recursive:true})).sort();
  assert.equal((await readdir(cfg.stateRoot)).length,1);
  await assert.rejects(router.execute({...task,task_id:"blocked",workspace_path:"/etc"},{bindSession:async()=>{}}),{code:"workspace_path_denied",message:"The selected workspace path is not permitted."+uncertain});
  assert.deepEqual((await readdir(cfg.stateRoot,{recursive:true})).sort(),before);
  await noProviderAttempt(cfg,destination);
  assert.equal((await readdir(cfg.stateRoot)).length,1);
});

test("a selected directory with shell metacharacters is mounted at a fixed path without interpolation",async(t)=>{
  const {cfg,root}=await fixture(t);
  const destination=join(root,'project with $(printf injected) "quotes"'); await mkdir(destination,{mode:0o700});
  const {spawnSync}=await import("node:child_process");
  const home=join(root,"worker-home"),temporary=join(root,"worker-tmp");await mkdir(home,{mode:0o700});await mkdir(temporary,{mode:0o700});
  const args=sandboxArguments({repository:destination,codeRoot:cfg.codeRoot,home,temporary,accessMode:"workspace-write",mountPath:"/workspace"},process.execPath,["-e","require('fs').writeFileSync('/workspace/probe','ok')"]);
  const result=spawnSync('/usr/bin/bwrap',args,{encoding:'utf8'});assert.equal(result.status,0,result.stderr);
  const {readFile}=await import("node:fs/promises");assert.equal(await readFile(join(destination,"probe"),'utf8'),'ok');
});

test("provider auth is an individual read-only file and its source home is not exposed",async(t)=>{
  const {cfg,root,destination}=await fixture(t);
  const {writeFile,readFile}=await import('node:fs/promises');
  const {spawnSync}=await import('node:child_process');
  const auth=join(root,'approved-auth.json');await writeFile(auth,'demo',{mode:0o600});
  const home=join(root,'auth-home'),temporary=join(root,'auth-tmp');await mkdir(home,{mode:0o700});await mkdir(temporary,{mode:0o700});
  const script=`const fs=require('fs');if(fs.readFileSync('/home/worker/.codex/auth.json','utf8')!=='demo')throw Error('missing auth');try{fs.writeFileSync('/home/worker/.codex/auth.json','changed');throw Error('auth writable')}catch(e){if(e.message==='auth writable')throw e;}if(fs.existsSync(${JSON.stringify(auth)}))throw Error('source exposed');`;
  const args=sandboxArguments({repository:destination,codeRoot:cfg.codeRoot,home,temporary,accessMode:'workspace-write',readOnlyFiles:[{source:auth,target:'.codex/auth.json'}]},process.execPath,['-e',script]);
  const result=spawnSync('/usr/bin/bwrap',args,{encoding:'utf8'});assert.equal(result.status,0,result.stderr);assert.equal(await readFile(auth,'utf8'),'demo');
});

for (const provider of ["codex", "claude"]) test(`${provider} broker starts a real isolated worker with a deep state root`, async t => {
  const { cfg, destination, root } = await fixture(t);
  cfg.provider = provider;
  await providerTrap(cfg, root);
  cfg.stateRoot = join(root, "s".repeat(60 - Buffer.byteLength(root) - 1));
  await mkdir(cfg.stateRoot, { mode: 0o700 });
  assert.equal(Buffer.byteLength(cfg.stateRoot), 60);
  const broker = await startWorkspaceBroker(cfg); t.after(() => broker.close());
  const task = { schema: "agent-mesh.mcp-task.v1", task_id: "deep-task", message_id: "m", context_id: "c", principal_id: cfg.principalId, target_agent_id: cfg.agentId, workspace_id: cfg.workspaceId, workspace_path: destination, access_mode: cfg.accessMode, worker_id: cfg.id, session_id: "11111111-1111-4111-8111-111111111111", message: "test", labels: [], idempotency_key: "deep" };
  // An unowned resume reaches the real worker policy; no provider is invoked.
  await assert.rejects(new WorkspaceWorkerRouter([cfg]).execute(task, { bindSession: async () => {} }), unownedError);
  await noProviderAttempt(cfg, destination);
  const [digest] = await readdir(cfg.stateRoot);
  const child = JSON.parse(await readFile(join(cfg.stateRoot, digest, "worker.json"), "utf8"));
  assert.equal(child.socketPath, join(cfg.stateRoot, digest, "control/s"));
  assert.equal(Buffer.byteLength(child.socketPath), 103);
  assert.equal(child.repository, destination);
});

test("broker refuses an overlong derived socket before creating child state", async t => {
  const { cfg, destination, root } = await fixture(t);
  cfg.stateRoot = join(root, "s".repeat(65 - Buffer.byteLength(root) - 1));
  await mkdir(cfg.stateRoot, { mode: 0o700 });
  const broker = await startWorkspaceBroker(cfg); t.after(() => broker.close());
  const task = { schema: "agent-mesh.mcp-task.v1", task_id: "long-task", principal_id: cfg.principalId, target_agent_id: cfg.agentId, workspace_id: cfg.workspaceId, workspace_path: destination, access_mode: cfg.accessMode, worker_id: cfg.id };
  await assert.rejects(new WorkspaceWorkerRouter([cfg]).execute(task, { bindSession: async () => {} }), unavailableError);
  assert.deepEqual(await readdir(cfg.stateRoot), []);
});

for (const legacy of [false, true]) test(`broker refuses an existing ${legacy ? "legacy" : "compact"} endpoint without overwriting`, async t => {
  const { cfg, destination } = await fixture(t);
  const digest = createHash("sha256").update(JSON.stringify([cfg.id, cfg.principalId, cfg.agentId, cfg.workspaceId, cfg.accessMode, destination])).digest("hex").slice(0, 32);
  const control = join(cfg.stateRoot, digest, "control"); await mkdir(control, { recursive: true, mode: 0o700 });
  const socket = join(control, legacy ? "worker.sock" : "s"); await writeFile(socket, "retained endpoint", { mode: 0o600 });
  const retained = await lstat(socket);
  const broker = await startWorkspaceBroker(cfg); t.after(() => broker.close());
  const task = { schema: "agent-mesh.mcp-task.v1", task_id: "existing-task", principal_id: cfg.principalId, target_agent_id: cfg.agentId, workspace_id: cfg.workspaceId, workspace_path: destination, access_mode: cfg.accessMode, worker_id: cfg.id };
  await assert.rejects(new WorkspaceWorkerRouter([cfg]).execute(task, { bindSession: async () => {} }), unavailableError);
  assert.equal(await readFile(socket, "utf8"), "retained endpoint");
  const after = await lstat(socket);
  for (const key of ["dev", "ino", "size", "mode", "mtimeMs"]) assert.equal(after[key], retained[key]);
  for (const path of ["worker.json", "home-ready", "control/worker-events.ndjson"]) {
    await assert.rejects(readFile(join(cfg.stateRoot, digest, path)), { code: "ENOENT" });
  }
});

async function staleSocket(path) {
  const { spawn } = await import("node:child_process");
  const child = spawn(process.execPath, ["-e", `require("net").createServer().listen(${JSON.stringify(path)}, () => process.send("up"))`], { stdio: ["ignore", "ignore", "inherit", "ipc"] });
  await new Promise((ok, fail) => { child.once("message", ok); child.once("exit", fail); });
  const exited = new Promise((ok) => child.once("exit", ok)); child.kill("SIGKILL"); await exited;
}
function ping(socketPath) {
  return new Promise((ok, fail) => { const req = request({ socketPath, path: "/", method: "GET" }, (res) => { res.resume(); ok(res.statusCode); }); req.once("error", fail); req.end(); });
}

test("broker reclaims a listen socket left behind by an unclean exit", async t => {
  const { cfg } = await fixture(t);
  await staleSocket(cfg.socketPath);
  assert.equal((await lstat(cfg.socketPath)).isSocket(), true);
  const broker = await startWorkspaceBroker(cfg); t.after(() => broker.close());
  assert.equal(await ping(cfg.socketPath), 404);
  assert.equal((await lstat(cfg.socketPath)).mode & 0o777, 0o600);
});

test("broker refuses a listen socket that a live broker still serves", async t => {
  const { cfg } = await fixture(t);
  const first = await startWorkspaceBroker(cfg); t.after(() => first.close());
  await assert.rejects(startWorkspaceBroker(cfg), /already starting or running/);
  assert.equal(await ping(cfg.socketPath), 404);
});

test("broker never removes a non-socket file at its listen path", async t => {
  const { cfg } = await fixture(t);
  await writeFile(cfg.socketPath, "not a socket", { mode: 0o600 });
  await assert.rejects(startWorkspaceBroker(cfg), /does not own/);
  assert.equal(await readFile(cfg.socketPath, "utf8"), "not a socket");
});

test("concurrent starters on a stale socket leave exactly one live broker", async t => {
  const { cfg } = await fixture(t);
  await staleSocket(cfg.socketPath);
  const results = await Promise.allSettled([startWorkspaceBroker(cfg), startWorkspaceBroker(cfg), startWorkspaceBroker(cfg)]);
  for (const result of results) if (result.status === "fulfilled") t.after(() => result.value.close());
  assert.equal(results.filter((result) => result.status === "fulfilled").length, 1);
  assert.equal(await ping(cfg.socketPath), 404);
});

test("a closed broker releases its start lock", async t => {
  const { cfg } = await fixture(t);
  await (await startWorkspaceBroker(cfg)).close();
  const again = await startWorkspaceBroker(cfg); t.after(() => again.close());
  assert.equal(await ping(cfg.socketPath), 404);
});

function startLockPath(socketPath) {
  const key = createHash("sha256").update(socketPath).digest("hex");
  return `\0agent-mesh-workspace-broker:${key}`;
}

test("broker closes while a lock client leaves its connection open", { timeout: 10_000 }, async t => {
  const { cfg } = await fixture(t);
  const broker = await startWorkspaceBroker(cfg);
  const client = new Socket({ allowHalfOpen: true });
  let closed;
  t.after(async () => {
    client.destroy();
    await (closed ?? broker.close());
  });
  const signal = AbortSignal.timeout(5000);
  const connected = once(client, "connect", { signal });
  const ended = once(client, "end", { signal });
  client.connect(startLockPath(cfg.socketPath));
  await Promise.all([
    connected.then(() => (closed = broker.close())),
    ended,
  ]);
  assert.equal(client.writable, true);
});

test("failed broker startup closes a connection accepted by the start lock", { timeout: 10_000 }, async t => {
  const { cfg } = await fixture(t);
  await writeFile(cfg.socketPath, "occupied", { mode: 0o600 });
  const lockPath = startLockPath(cfg.socketPath);
  const client = new Socket({ allowHalfOpen: true });
  t.after(() => client.destroy());
  const listen = Server.prototype.listen;
  t.mock.method(Server.prototype, "listen", function (path, ...args) {
    if (path !== lockPath) return listen.call(this, path, ...args);
    // Let startup reach its failure path only after the lock accepts the client.
    const [onListening] = args;
    this.once("connection", () => onListening.call(this));
    return listen.call(this, path, () => client.connect(path));
  });
  await Promise.all([
    assert.rejects(startWorkspaceBroker(cfg), /does not own/),
    once(client, "end", { signal: AbortSignal.timeout(5000) }),
  ]);
  assert.equal(client.writable, true);
});

test("a socket replaced by a live listener during inspection is not removed", async t => {
  const { cfg } = await fixture(t);
  await staleSocket(cfg.socketPath);
  const { createServer } = await import("node:http");
  const live = createServer((req, res) => res.writeHead(204).end()); t.after(() => live.close());
  const { unlink } = await import("node:fs/promises");
  await assert.rejects(claimListenPath(cfg.socketPath, async () => {
    await unlink(cfg.socketPath);
    await new Promise((ok) => live.listen(cfg.socketPath, ok));
  }), /changed during inspection/);
  assert.equal(await ping(cfg.socketPath), 204);
});

test("a socket replaced by a regular file during inspection is not removed", async t => {
  const { cfg } = await fixture(t);
  await staleSocket(cfg.socketPath);
  const { unlink } = await import("node:fs/promises");
  await assert.rejects(claimListenPath(cfg.socketPath, async () => {
    await unlink(cfg.socketPath);
    await writeFile(cfg.socketPath, "replacement", { mode: 0o600 });
  }), /changed during inspection/);
  assert.equal(await readFile(cfg.socketPath, "utf8"), "replacement");
});

test("a probe error other than a refused connection keeps the socket", { skip: process.getuid?.() === 0 }, async t => {
  const { cfg } = await fixture(t);
  await staleSocket(cfg.socketPath);
  const { chmod } = await import("node:fs/promises");
  await chmod(cfg.socketPath, 0o000);
  await assert.rejects(startWorkspaceBroker(cfg), /EACCES/);
  assert.equal((await lstat(cfg.socketPath)).isSocket(), true);
});
