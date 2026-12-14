import { isSessionDelivery, sessionDelivery, type SessionDelivery } from "../schema/session-delivery.js";
import { createServer } from "node:http";
import { appendFile, readFile, chmod } from "node:fs/promises";
import { appendFileSync, createReadStream, readFileSync, openSync, closeSync, constants, statSync, realpathSync } from "node:fs";
import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { ShellAgentSessionProvider, type AgentSessionProvider } from "../adapters/agent-session-provider.js";
import type { MeshTaskRecord } from "./mesh-task-store.js";
import { validateWorkerRoute, type WorkspaceWorkerRoute } from "./workspace-worker.js";
import { canonicalDirectory, providerCompanionFile, sandboxArguments, assertSandboxMounts, contains, type WorkspaceSandboxConfig } from "./workspace-sandbox.js";

export interface IsolatedWorkerConfig extends WorkspaceWorkerRoute, WorkspaceSandboxConfig {
  provider: "claude" | "codex";
  /** Dedicated private control directory, outside repository, home and source tree. */
  control: string;
}
interface Receipt { delivery?: SessionDelivery; taskId: string; workerId: string; accessMode: string; sessionId?: string; text?: string; error?: string }
interface Entry { delivery?: SessionDelivery; requestSessionId?: string; taskId: string; input: string; sessionId: string; status: "started" | "finished"; receipt?: Receipt }

/** Kept alive inside one OS mount namespace; all bridge commands and tmux descendants inherit it. */
export async function startIsolatedWorker(config: IsolatedWorkerConfig, provider: AgentSessionProvider) {
  validateWorkerRoute(config);
  const journal = resolve(config.control, "worker-events.ndjson");
  const entries = new Map<string, Entry>();
  try {
    for (const line of (await readFile(journal, "utf8")).split("\n").filter(Boolean)) {
      const entry = JSON.parse(line) as Entry;
      entries.set(entry.taskId, entry);
    }
  } catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
  let tail = Promise.resolve();
  const save = async (entry: Entry) => {
    await appendFile(journal, `${JSON.stringify({ ...entry, principalId: config.principalId, workspaceId: config.workspaceId, accessMode: config.accessMode, at: new Date().toISOString() })}\n`, { mode: 0o600, flush: true });
    entries.set(entry.taskId, entry);
  };
  const execute = async (task: MeshTaskRecord, recoverOnly = false): Promise<Receipt> => {
    const base = { taskId: task.task_id, workerId: config.id, accessMode: config.accessMode };
    if (task.schema !== "agent-mesh.mcp-task.v1" || task.principal_id !== config.principalId || task.target_agent_id !== config.agentId ||
        (task.workspace_path !== undefined && task.workspace_path !== config.repository) || task.workspace_id !== config.workspaceId || task.access_mode !== config.accessMode || task.worker_id !== config.id ||
        typeof task.message !== "string" || task.message.length > 100_000 || typeof task.task_id !== "string" ||
        typeof task.session_id !== "string" || !/^[0-9a-f-]{36}$/.test(task.session_id)) return { ...base, error: "workspace_write_denied: worker policy mismatch." };
    const prior = entries.get(task.task_id);
    const requestSessionId = recoverOnly && task.session_id === prior?.sessionId ? prior.requestSessionId ?? task.session_id : task.session_id;
    const input = createHash("sha256").update(JSON.stringify([task.task_id, task.principal_id, task.target_agent_id, task.workspace_id, task.workspace_path, task.worker_id, task.access_mode, requestSessionId, task.session_mode, task.message_id, task.context_id, task.message, task.idempotency_key])).digest("hex");
    if (prior !== undefined) {
      if (prior.input !== input) return { ...base, error: "Worker task idempotency conflict." };
      return prior.receipt ?? { ...base, sessionId: prior.sessionId, delivery: sessionDelivery("unknown", "worker_interrupted", "unknown"), error: "delivery_uncertain: interrupted task is not replayed." };
    }
    if (recoverOnly) return { ...base, delivery: sessionDelivery("unknown", "worker_no_record", "unknown"), error: "delivery_uncertain: no durable worker result." };
    if (task.session_mode !== "fresh" && ![...entries.values()].some((e) => e.sessionId === task.session_id)) return { ...base, error: "Session is not owned by this isolated worker." };
    if (task.session_mode === "fresh" && [...entries.values()].some((e) => e.sessionId === task.session_id)) return { ...base, error: "Fresh session already exists." };
    await save({ taskId: task.task_id, input, requestSessionId, sessionId: task.session_id, delivery: sessionDelivery("accepted", "worker_admitted", false, false, "worker_admission"), status: "started" });
    let receipt: Receipt;
    try {
      const result = await provider.send({ sessionId: task.session_id, workspaceId: task.workspace_id,
        message: config.mountPath === undefined ? task.message : `The owner-selected destination is mounted at /workspace. Use /workspace as the working directory; host paths are not available.\n\n${task.message}`, messageId: task.message_id, contextId: task.context_id, taskId: task.task_id,
        correlationId: task.task_id, idempotencyKey: task.idempotency_key,
        ...(task.session_mode === "fresh" ? { sessionMode: "fresh" as const } : {}) });
      const delivery = isSessionDelivery(result.delivery) ? result.delivery : typeof result.reply === "string" && result.reply.trim()
        ? sessionDelivery("read", "worker_correlated_result", true, false, "correlated_processing")
        : sessionDelivery("unknown", "worker_no_evidence", "unknown");
      receipt = { ...base, sessionId: result.session_id ?? task.session_id, delivery,
        ...(result.result_error_code !== undefined ? { error: result.result_error_code }
          : result.reply !== undefined ? { text: result.reply }
          : result.delivery !== undefined ? { error: `delivery_receipt_only: ${delivery.state}; no reply through this task. Do not resend.` } : { error: result.error_code ?? "delivery_uncertain" }) };
    } catch { receipt = { ...base, sessionId: task.session_id, delivery: sessionDelivery("unknown", "worker_interrupted", "unknown"), error: "delivery_uncertain: see private worker diagnostics." }; }
    await save({ taskId: task.task_id, input, requestSessionId, sessionId: receipt.sessionId!, delivery: receipt.delivery, status: "finished", receipt });
    return receipt;
  };
  const server = createServer(async (req, res) => {
    if (req.method !== "POST" || !["/execute", "/recover"].includes(req.url ?? "")) { res.writeHead(404).end(); return; }
    try {
      let size = 0; const chunks: Buffer[] = [];
      for await (const chunk of req) { size += chunk.length; if (size > 1_048_576) throw new Error("Request too large."); chunks.push(chunk); }
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as { task: MeshTaskRecord };
      const run = tail.then(() => execute(body.task, req.url === "/recover"));
      tail = run.then(() => undefined, () => undefined);
      const receipt = await run;
      res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(receipt));
    } catch { res.writeHead(400).end(JSON.stringify({ error: "Invalid worker request." })); }
  });
  // Never unlink a pre-existing socket: it might belong to a live worker.
  await new Promise<void>((ok, fail) => { server.once("error", fail); server.listen(config.socketPath, ok); });
  await chmod(config.socketPath, 0o600);
  return server;
}

async function main() {
  if (process.argv[2] === "--inside") {
    const config = JSON.parse(Buffer.from(process.argv[3]!, "base64url").toString()) as IsolatedWorkerConfig;
    // Read through EOF because a procfs read can return short.
    let mounts = "";
    for await (const chunk of createReadStream("/proc/self/mountinfo", { encoding: "utf8" })) mounts += chunk;
    assertSandboxMounts(config, mounts);
    for (const file of config.readOnlyFiles ?? []) {
      if (file.jsonKeys === undefined) continue;
      const projected = JSON.parse(await readFile(resolve("/home/worker", file.target), "utf8")) as Record<string, unknown>;
      if (JSON.stringify(Object.keys(projected).sort()) !== JSON.stringify([...file.jsonKeys].sort())) throw new Error("Unexpected credential categories in isolated provider binding.");
    }
    const bin = resolve(config.codeRoot, "packages/tmux-bridge/bin");
    const provider = new ShellAgentSessionProvider({ agentId: config.agentId, agentType: config.provider,
      agentSessionPath: resolve(bin, "agent-session.sh"), agentSendPath: resolve(bin, "agent-send.sh"),
      agentNativeCallPath: resolve(bin, "agent-native-call.mjs"),
      workspaceRoots: { [config.workspaceId]: [config.mountPath ?? config.repository] }, freshSessionCwds: { [config.workspaceId]: config.mountPath ?? config.repository },
      ...(config.provider === "codex" ? { freshTaskSessions: true } : {}),
      isolatedAccessMode: config.accessMode, meshSocket: "mesh-isolated", timeoutSeconds: 240,
      onDiagnostic: (event) => appendFileSync(resolve(config.control, "provider-diagnostics.ndjson"),
        `${JSON.stringify({ schema: "agent-mesh.provider-diagnostic.v1", ...event, at: new Date().toISOString() })}\n`, { mode: 0o600, flush: true }) });
    await startIsolatedWorker(config, provider);
    return;
  }
  const config = JSON.parse(await readFile(process.argv[2]!, "utf8")) as IsolatedWorkerConfig;
  validateWorkerRoute(config);
  if (!["claude", "codex"].includes(config.provider)) throw new Error("Unknown worker provider.");
  canonicalDirectory(config.control);
  if (dirname(config.socketPath) !== config.control) throw new Error("Worker socket must be in the private control directory.");
  for (const path of [config.repository, config.codeRoot, config.home, config.temporary, config.control]) {
    if (contains("/usr", path) || contains(path, "/usr")) throw new Error("Worker data must be separate from runtime mounts.");
  }
  for (const path of [config.home, config.temporary, config.control]) {
    const info = statSync(path);
    if (info.uid !== process.getuid?.() || (info.mode & 0o077) !== 0) throw new Error("Worker private directories require owner-only permissions.");
  }
  // No shell and no inherited host environment, credentials, app-server or tmux sockets.
  const args = sandboxArguments(config, process.execPath, [fileURLToPath(import.meta.url), "--inside", Buffer.from(JSON.stringify(config)).toString("base64url")]);
  // Pin every approved source directory before namespace creation (avoid symlink/rename races).
  const directories = [config.repository, config.codeRoot, config.home, config.temporary, config.control];
  const companion = providerCompanionFile(config);
  const sources = [...directories, ...(companion === undefined ? [] : [companion.source]), realpathSync(process.execPath), ...(config.providerBinary === undefined ? [] : [config.providerBinary.source]), ...(config.readOnlyFiles ?? []).map((file) => file.source)];
  const descriptors = sources.map((path) => openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | (directories.includes(path) ? constants.O_DIRECTORY : 0)));
  for (let i = 0; i < sources.length; i++) {
    if (realpathSync(`/proc/self/fd/${descriptors[i]}`) !== sources[i]) throw new Error("Worker mount changed while pinning its directory.");
  }
  if (companion !== undefined && createHash("sha256").update(readFileSync(descriptors[sources.indexOf(companion.source)]!)).digest("hex") !== config.providerCompanion!.sha256) {
    throw new Error("Pinned provider companion identity mismatch.");
  }
  for (let i = 0; i < args.length - 2; i++) {
    if (args[i] === "--bind" || args[i] === "--ro-bind") {
      const index = sources.indexOf(args[i + 1]!);
      if (index >= 0) { args[i] = args[i] === "--bind" ? "--bind-fd" : "--ro-bind-fd"; args[i + 1] = String(index + 3); }
    }
  }
  const projections = (config.readOnlyFiles ?? []).filter((file) => file.jsonKeys !== undefined).map((file) => ({ fd: sources.indexOf(file.source) + 3, keys: file.jsonKeys }));
  const projectionScript = `import os,sys,json
try:
 spec=json.loads(sys.argv[1])
 for item in spec['projections']:
  fd=item['fd']
  with os.fdopen(os.dup(fd),'r') as f: original=json.load(f)
  selected={key:original[key] for key in item['keys']}
  memory=os.memfd_create('mesh-provider-auth',0)
  os.write(memory,json.dumps(selected).encode());os.lseek(memory,0,0)
  os.dup2(memory,fd,inheritable=True);os.close(memory)
  for index in range(len(spec['args'])-1):
   if spec['args'][index]=='--ro-bind-fd' and spec['args'][index+1]==str(fd): spec['args'][index]='--ro-bind-data'
 os.execve('/usr/bin/bwrap',['bwrap']+spec['args'],{})
except Exception:
 sys.stderr.write('Provider authentication projection failed.\\n');sys.exit(1)
`;
  const executable = projections.length === 0 ? "/usr/bin/bwrap" : "/usr/bin/python3";
  const launchArgs = projections.length === 0 ? args : ["-c", projectionScript, JSON.stringify({ args, projections })];
  const child = spawn(executable, launchArgs, { stdio: ["inherit", "inherit", "inherit", ...descriptors], env: {} });
  for (const fd of descriptors) closeSync(fd);
  child.on("error", (error) => { console.error(error.message); process.exitCode = 1; if (process.connected) process.disconnect(); });
  child.on("exit", (code) => { process.exitCode = code ?? 1; if (process.connected) process.disconnect(); });
  for (const signal of ["SIGINT", "SIGTERM"] as const) process.on(signal, () => child.kill(signal));
  if (process.channel !== undefined) process.once("disconnect", () => child.kill("SIGTERM"));
}
if (process.argv[1] !== undefined && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((error) => { console.error(error.message); process.exitCode = 1; });
}
