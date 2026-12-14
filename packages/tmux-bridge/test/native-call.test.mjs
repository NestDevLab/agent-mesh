import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { chmod, mkdir, mkdtemp, readFile, writeFile, appendFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { promisify } from "node:util";

const exec = promisify(execFile);
const commsTestRoot = await mkdtemp(join(tmpdir(), 'mesh-native-comms-'));
process.env.MESH_COMMS_STATE = join(commsTestRoot, 'comms');
process.env.AGENT_FALLBACK_STATE = join(commsTestRoot, 'fallback');
test.after(() => rm(commsTestRoot, { recursive: true, force: true }));
const packageRoot = dirname(dirname(fileURLToPath(import.meta.url)));
const nativeCall = join(packageRoot, "bin", "agent-native-call.mjs");
const sessionId = "66666666-6666-4666-8666-666666666666";

async function fixture(mode = "success") {
  const root = await mkdtemp(join(tmpdir(), "mesh-native-call-"));
  const transcript = join(root, "sessions", `rollout-${sessionId}.jsonl`);
  await mkdir(dirname(transcript), { recursive: true });
  await writeFile(transcript, JSON.stringify({ type: "session_meta", payload: { id: sessionId } }) + "\n");
  const codex = join(root, "fake-codex.mjs");
  const rotatedTranscript = join(root, "sessions", `rollout-rotated-${sessionId}.jsonl`);
  const decoyTranscript = join(root, "sessions", `rollout-decoy-${sessionId}.jsonl`);
  await writeFile(codex, `#!/usr/bin/env node
import { appendFile, writeFile } from "node:fs/promises";
const args = process.argv.slice(2);
const message = args[args.indexOf("--message") + 1];
const anchor = message.match(/\\[MESH:[^\\]]+\\]/)?.[0];
const begin = message.match(/\\[\\[R:[^\\]]+\\]\\]/)?.[0];
const end = message.match(/\\[\\[\\/R:[^\\]]+\\]\\]/)?.[0];
const lines = [];
lines.push({ type: "response_item", payload: { type: "message", role: "assistant", content: [{ type: "output_text", text: "stale" }] } });
lines.push({ type: "event_msg", payload: { type: "task_complete" } });
if (${JSON.stringify(mode)} !== "uncorrelated") lines.push({ type: "response_item", payload: { type: "message", role: "user", content: [{ type: "input_text", text: anchor }] } });
if (${JSON.stringify(mode)} === "success" || ${JSON.stringify(mode)} === "rotation" || ${JSON.stringify(mode)} === "split-rotation") {
  lines.push({ type: "response_item", payload: { type: "message", role: "assistant", phase: "commentary", content: [{ type: "output_text", text: "intermediate" }] } });
  lines.push({ type: "event_msg", payload: { type: "agent_message", message: begin + " MULTI\\nLINE " + end } });
  lines.push({ type: "response_item", payload: { type: "message", role: "assistant", phase: "final_answer", content: [{ type: "output_text", text: begin + " MULTI\\nLINE " + end }] } });
}
if (${JSON.stringify(mode)} === "fallback") lines.push({ type: "response_item", payload: { type: "message", role: "assistant", phase: "final_answer", content: [{ type: "output_text", text: "MESH_CORRELATION_OK" }] } });
if (${JSON.stringify(mode)} === "uncorrelated") lines.push({ type: "response_item", payload: { type: "message", role: "assistant", phase: "final_answer", content: [{ type: "output_text", text: "plain output" }] } });
if (${JSON.stringify(mode)} === "parsing") lines.push({ type: "response_item", payload: { type: "message", role: "assistant", phase: "final_answer", content: [{ type: "output_text", text: begin + " broken" }] } });
lines.push({ type: "event_msg", payload: { type: "task_complete" } });
if (${JSON.stringify(mode)} === "rotation" || ${JSON.stringify(mode)} === "split-rotation") {
  await writeFile(process.env.DECOY_TRANSCRIPT, JSON.stringify({ type: "session_meta", payload: { id: "77777777-7777-4777-8777-777777777777" } }) + "\\n");
  if (${JSON.stringify(mode)} === "split-rotation") {
    await appendFile(process.env.TRANSCRIPT, JSON.stringify(lines.find((line) => line.payload?.role === "user")) + "\\n");
  }
  await writeFile(process.env.ROTATED_TRANSCRIPT, [
    JSON.stringify({ type: "session_meta", payload: { id: process.env.SESSION_ID } }),
    ...lines.map((line) => JSON.stringify(line))
  ].join("\\n") + "\\n");
} else {
  await appendFile(process.env.TRANSCRIPT, lines.map((line) => JSON.stringify(line)).join("\\n") + "\\n");
}
`);
  await chmod(codex, 0o755);
  return { root, transcript, rotatedTranscript, decoyTranscript, codex };
}

async function invoke(mode, extra = []) {
  const value = await fixture(mode);
  try {
    const result = await exec(process.execPath, [nativeCall,
      "--agent", "codex", "--session", sessionId,
      "--correlation-id", "task-native-test", "--timeout", "1", "--message", "Return result", ...extra
    ], { env: {
      ...process.env,
      MESH_COMMS_STATE: join(value.root, "comms"),
      CODEX_BIN: value.codex,
      CODEX_SESSION_ROOT: join(value.root, "sessions"),
      TRANSCRIPT: value.transcript,
      ROTATED_TRANSCRIPT: value.rotatedTranscript,
      DECOY_TRANSCRIPT: value.decoyTranscript,
      SESSION_ID: sessionId,
      AGENT_NATIVE_CALL_POLL_MS: "10"
    } });
    return { code: 0, stdout: result.stdout, stderr: result.stderr };
  } catch (error) {
    return { code: error.code, stdout: error.stdout ?? "", stderr: error.stderr ?? "" };
  }
}

test("native Codex queue ignores an earlier completion and returns correlated multiline output", async () => {
  const result = await invoke("success");
  assert.equal(result.code, 0, result.stderr);
  assert.equal(result.stdout, "MULTI\nLINE\n");
});

test("native Codex queue accepts the final answer when the anchored turn omits optional markers", async () => {
  const result = await invoke("fallback");
  assert.equal(result.code, 0, result.stderr);
  assert.equal(result.stdout, "MESH_CORRELATION_OK\n");
});

test("native Codex queue follows transcript rotation and ignores mismatched session metadata", async () => {
  const result = await invoke("rotation");
  assert.equal(result.code, 0, result.stderr);
  assert.equal(result.stdout, "MULTI\nLINE\n");
});

test("native Codex queue requires the unique anchor in each replayed rollover transcript", async () => {
  const result = await invoke("split-rotation");
  assert.equal(result.code, 0, result.stderr);
  assert.equal(result.stdout, "MULTI\nLINE\n");
});

test("native Codex queue distinguishes empty, queued-turn timeout, and parsing failures", async () => {
  const empty = await invoke("empty");
  assert.equal(empty.code, 65, empty.stderr);
  const uncorrelated = await invoke("uncorrelated");
  assert.equal(uncorrelated.code, 124, uncorrelated.stderr);
  assert.match(uncorrelated.stderr, /queued turn did not start/);
  const parsing = await invoke("parsing");
  assert.equal(parsing.code, 67, parsing.stderr);
});

test("native Codex queue reports spawned sub-agents as readable but not directly writable", async () => {
  const value = await fixture("success");
  await writeFile(value.codex, `#!/usr/bin/env node
console.error("thread/queue/add failed: direct app-server input is not allowed for multi-agent v2 sub-agents");
process.exit(1);
`);
  await chmod(value.codex, 0o755);
  let result;
  try {
    await exec(process.execPath, [nativeCall,
      "--agent", "codex", "--session", sessionId,
      "--correlation-id", "task-native-subagent", "--timeout", "1", "--message", "Return result"
    ], { env: {
      ...process.env,
      MESH_COMMS_STATE: join(value.root, "comms"),
      CODEX_BIN: value.codex,
      CODEX_SESSION_ROOT: join(value.root, "sessions"),
    } });
    assert.fail("spawned sub-agent unexpectedly accepted a direct queued turn");
  } catch (error) {
    result = { code: error.code, stderr: error.stderr ?? "" };
  }
  assert.equal(result.code, 79, result.stderr);
  assert.match(result.stderr, /readable but do not accept direct queued turns/);
});

test("native Claude Desktop call returns a structured non-delivery blocker", async () => {
  const root = await mkdtemp(join(tmpdir(), "mesh-native-claude-blocker-"));
  const procRoot = join(root, "proc");
  const pid = 8442;
  await mkdir(join(procRoot, String(pid)), { recursive: true });
  await writeFile(
    join(procRoot, String(pid), "cmdline"),
    `/tmp/.claude/remote/ccd-cli/2.1.255\0--output-format\0stream-json\0`,
  );
  const claude = join(root, "fake-claude.mjs");
  await writeFile(claude, `#!/usr/bin/env node
import { appendFile } from "node:fs/promises";
await appendFile(process.env.CLAUDE_CALL_LOG, process.argv.slice(2).join(" ") + "\\n");
console.log(JSON.stringify([{ pid: ${pid}, kind: "interactive", sessionId: "${sessionId}" }]));
`);
  await chmod(claude, 0o755);
  const log = join(root, "calls.log");
  await writeFile(log, "");

  let result;
  try {
    await exec(process.execPath, [nativeCall,
      "--agent", "claude", "--session", sessionId,
      "--correlation-id", "task-claude-test", "--message", "Visible request",
    ], { env: {
      ...process.env,
      MESH_COMMS_STATE: join(root, "comms"),
    CLAUDE_BIN: claude,
      CLAUDE_CALL_LOG: log,
      AGENT_WRITER_PROC_ROOT: procRoot,
    } });
    assert.fail("Claude Desktop relay unexpectedly reported delivery");
  } catch (error) {
    result = { code: error.code, stdout: error.stdout ?? "", stderr: error.stderr ?? "" };
  }
  assert.equal(result.code, 78, result.stderr);
  const blocker = JSON.parse(result.stdout);
  assert.equal(blocker.schemaVersion, 1);
  assert.equal(blocker.status, "blocked");
  assert.equal(blocker.reason, "claude_managed_inbox_root_missing");
  assert.equal(blocker.delivery.attempted, false);
  assert.equal(blocker.delivery.visibleUserTurn, false);
  assert.deepEqual(blocker.ownership.writers, [
    { pid, kind: "claude-desktop", source: "claude-agents" },
  ]);
  assert.equal(await (await import("node:fs/promises")).readFile(log, "utf8"), "agents --json\n");
});

for (const writerKind of ["desktop", "cli"]) {
for (const deliveryOnly of [false, true]) {
for (const replyTool of deliveryOnly ? [false] : [false, true]) {
test(`managed Claude ${writerKind} inbox ${deliveryOnly ? "acknowledges delivery without a result" : replyTool ? "takes a marked reply from a messaging tool" : "returns a correlated result"}`, async (t) => {
  const root = await mkdtemp(join(tmpdir(), "mesh-native-claude-managed-"));
  const procRoot = join(root, "proc");
  const ownerPid = 8552;
  const watcherPid = 9552;
  const inboxRoot = join(root, "inboxes");
  const inbox = join(inboxRoot, `${sessionId}.jsonl`);
  const transcriptRoot = join(root, "projects", "-workspace-demo");
  const transcript = join(transcriptRoot, `${sessionId}.jsonl`);
  await mkdir(join(procRoot, String(ownerPid)), { recursive: true });
  await mkdir(join(procRoot, String(watcherPid)), { recursive: true });
  await mkdir(inboxRoot, { recursive: true });
  await mkdir(transcriptRoot, { recursive: true });
  await writeFile(join(procRoot, String(ownerPid), "cmdline"), writerKind === "desktop"
    ? "/tmp/.claude/remote/ccd-cli/2.1.255\0--output-format\0stream-json\0"
    : `claude\0--resume\0${sessionId}\0`);
  await writeFile(join(procRoot, String(watcherPid), "cmdline"), `node\0/opt/agent-inbox-watch.mjs\0--inbox\0${inbox}\0--follow\0`);
  await writeFile(inbox, "");
  await writeFile(transcript, JSON.stringify({ type: "summary", sessionId }) + "\n");
  const claude = join(root, "fake-claude.mjs");
  await writeFile(claude, `#!/usr/bin/env node
console.log(JSON.stringify([{ pid: ${ownerPid}, kind: "interactive", sessionId: "${sessionId}" }]));
`);
  await chmod(claude, 0o755);

  const correlationId = "task-claude-managed";
  const token = createHash("sha256").update(correlationId).digest("hex").slice(0, 16);
  const child = spawn(process.execPath, [nativeCall,
    "--agent", "claude", "--session", sessionId,
    "--correlation-id", correlationId, "--timeout", "5", "--message", "Visible request",
    "--managed-inbox-root", inboxRoot,
    ...(deliveryOnly ? ["--delivery-only"] : []),
  ], { env: {
    ...process.env,
    MESH_COMMS_STATE: join(root, "comms"),
    CLAUDE_BIN: claude,
    CLAUDE_SESSION_ROOT: join(root, "projects"),
    AGENT_WRITER_PROC_ROOT: procRoot,
    AGENT_NATIVE_CALL_POLL_MS: "10",
  } });
  const completed = new Promise((resolveExit) => child.on("exit", resolveExit));
  t.after(() => { if (child.exitCode === null) child.kill(); });
  let stdout = "";
  let stderr = "";
  child.stdout.on("data", (chunk) => { stdout += chunk; });
  child.stderr.on("data", (chunk) => { stderr += chunk; });

  const deadline = Date.now() + 3000;
  let delivered = "";
  while (Date.now() < deadline && child.exitCode === null) {
    delivered = await readFile(inbox, "utf8");
    if (delivered.includes("agent-mesh.monitor-inbox.v1")) break;
    await new Promise((resolveDelay) => setTimeout(resolveDelay, 20));
  }
  delivered = await readFile(inbox, "utf8");
  assert.match(delivered, /agent-mesh\.monitor-inbox\.v1/, stderr);
  if (deliveryOnly) {
    assert.equal(await completed, 0, stderr);
    assert.equal(JSON.parse(stdout).status, "queued");
    assert.equal(JSON.parse(delivered).prompt, "Visible request");
    return;
  }
  assert.match(delivered, /temporary bridge/);
  await appendFile(transcript, [
    { type: "user", message: { content: `AGENT_MESH_INBOX {"prompt":"[MESH:${token}]"}` } },
    ...(replyTool ? [{ type: "assistant", message: { stop_reason: "tool_use", content: [
      { type: "tool_use", name: "SendMessage", input: { to: "peer", message: `Please answer: [[R:${token}]] ... [[/R:${token}]]` } },
      { type: "tool_use", name: "SendMessage", input: { to: "peer", message: `[[R:${token}]] CLAUDE_MANAGED_OK [[/R:${token}]]` } }
    ] } }] : []),
    { type: "assistant", message: { stop_reason: "end_turn", content: [] } },
    { type: "assistant", message: { stop_reason: "end_turn", content: [
      { type: "text", text: `[[R:${token}]] CLAUDE_MANAGED_OK [[/R:${token}]]` }
    ] } }
  ].map(JSON.stringify).join("\n") + "\n");
  const code = await completed;
  assert.equal(code, 0, stderr);
  assert.equal(stdout, "CLAUDE_MANAGED_OK\n");
});

}
}

}


test("Codex queues wake by default and allow an explicit hold without claiming execution", async () => {
  for (const flags of [[], ["--resume"], ["--no-resume"]]) {
    const resume = !flags.includes("--no-resume");
    const value = await fixture("success");
    const log = join(value.root, "queue-args.json");
    await writeFile(value.codex, `#!/usr/bin/env node
import {writeFile} from 'node:fs/promises';
await writeFile(${JSON.stringify(log)}, JSON.stringify(process.argv.slice(2)));
console.error('synthetic resume diagnostic');
`);
    await chmod(value.codex, 0o755);
    const result = await exec(process.execPath, [nativeCall, "--agent", "codex", "--session", sessionId,
      "--correlation-id", "resume-fixture", "--delivery-only", ...flags, "--message", "Continue"],
      {env: {...process.env, MESH_COMMS_STATE: join(value.root, "comms"),
      CODEX_BIN: value.codex, CODEX_SESSION_ROOT: join(value.root, "sessions")}});
    const args = JSON.parse(await readFile(log, "utf8"));
    const ack = JSON.parse(result.stdout);
    assert.equal(args.includes("--resume"), resume);
    assert.equal(args.filter(arg => arg === "queue").length, 1);
    assert.equal(args[args.indexOf("--message") + 1], "Continue");
    assert.equal(ack.schema, "agent-mesh.transport-receipt.v1");
    assert.equal(ack.status, "queued");
    assert.equal(ack.resumeRequested, resume ? true : undefined);
    assert.equal(ack.resumeVerified, resume ? false : undefined);
    assert.equal(ack.resumeDiagnostic, resume ? true : undefined);
  }
});


test("native resume flags are mutually exclusive before delivery", async () => {
  await assert.rejects(exec(process.execPath, [nativeCall, "--agent", "codex", "--session", sessionId,
    "--correlation-id", "conflict", "--message", "Continue", "--resume", "--no-resume"]),
    error => error.code === 2 && /mutually exclusive/.test(error.stderr));
});


test("receipt exit negotiation leaves a collected reply on exit zero", async () => {
  const result = await invoke("success", ["--receipt-exit-code"]);
  assert.equal(result.code, 0, result.stderr);
  assert.equal(result.stdout, "MULTI\nLINE\n");
});
