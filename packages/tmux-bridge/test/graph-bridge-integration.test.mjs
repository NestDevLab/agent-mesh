import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { chmod, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const exec = promisify(execFile);
const packageRoot = dirname(dirname(fileURLToPath(import.meta.url)));
const sessionBin = join(packageRoot, "bin", "agent-session.sh");
const sendBin = join(packageRoot, "bin", "mesh-send.sh");
const graphBin = join(packageRoot, "bin", "mesh-graph.mjs");

async function run(command, args, environment) {
  try {
    const result = await exec(command, args, { env: environment });
    return { code: 0, stdout: result.stdout, stderr: result.stderr };
  } catch (error) {
    return { code: typeof error.code === "number" ? error.code : 1, stdout: error.stdout ?? "", stderr: error.stderr ?? "" };
  }
}

test("bridge lifecycle registers generated nodes, reconciliation, and delegated sends", async () => {
  const root = await mkdtemp(join(tmpdir(), "mesh-graph-bridge-"));
  const agents = join(root, "agents");
  const sessions = join(root, "sessions");
  const state = join(root, "state");
  const launchEvents = join(root, "launch-events.jsonl");
  const codexDb = join(root, "state_5.sqlite");
  const socket = `mesh-graph-bridge-${process.pid}-${Date.now()}`;
  // Session admission accepts runtime providers only. The temporary config
  // therefore models a Codex runtime while exposing a graph-worker alias.
  const agent = "codex";
  const target = `mesh-${agent}-main`;
  const parentTarget = "mesh-parent";
  const proc = join(root, "proc");
  const environment = {
    ...process.env,
    AGENT_MESH_AGENTS_DIR: agents,
    MESH_GRAPH_STATE: state,
    MESH_GRAPH_DISABLE: "0",
    MESH_GRAPH_PARENT_TARGET: parentTarget,
    MESH_LAUNCH_RECORD_FILE: launchEvents,
    CODEX_STATE_DB: codexDb,
    CODEX_HOME: root,
    AGENT_WRITER_PROC_ROOT: proc,
    MESH_TMUX_SOCKET: socket,
    XDG_CONFIG_HOME: join(root, "config"),
    MESH_WORK_CLASS: "L1",
    AGENT_POLL_INTERVAL: "0.1",
    AGENT_IDLE_ROUNDS: "2",
  };

  try {
    await mkdir(agents);
    await mkdir(sessions);
    await writeFile(join(agents, `${agent}.conf`), [
      'AGENT_BIN="bash"',
      'AGENT_SUBMIT_KEY="Enter"',
      'AGENT_PROMPT_CHAR="GRAPH>"',
      'MESH_AGENT_NAME="graph-worker"',
      'MESH_AGENT_CAPABILITIES="graph"',
      'AGENT_WORKING_PATTERN="__graph_never_working__"',
      'AGENT_IDLE_PATTERN="GRAPH>"',
      'AGENT_CONFIRM_FAST_IDLE="true"',
      'AGENT_ALIVE_PROCESS_PATTERN="^bash$"',
      'AGENT_RESUME_CMD="env PS1=\'GRAPH> \' bash --noprofile --norc -i"',
      'AGENT_HAS_CWD_PICKER="false"',
      'AGENT_PICKER_PATTERN=""',
      'AGENT_NEW_CMD="env PS1=\'GRAPH> \' bash --noprofile --norc -i"',
      `AGENT_SESSION_DIR="${sessions}"`,
      "AGENT_SESSION_CWD_EXTRACTOR='printf \"%s\\n\" \"/graph/workspace\"; :'",
    ].join("\n") + "\n");

    const parent = await run(process.execPath, [graphBin, "--state", state, "add", "--agent", "claude", "--tmux-target", parentTarget, "--summary", "PO", "--json"], environment);
    assert.equal(parent.code, 0, parent.stderr);

    const launched = await run(sessionBin, ["--agent", agent, "--profile", "developer", "--limen-config", "missing-policy", "new", root, target], {
      ...environment,
      LIMEN_BIN: join(root, "missing-limen"),
    });
    assert.equal(launched.code, 0, launched.stderr);
    assert.equal(launched.stdout.trim(), target);

    const launch = JSON.parse((await readFile(launchEvents, "utf8")).trim());
    const created = launch.launchedAtMs + 1;
    const timestamp = created.toString(16).padStart(12, "0");
    const runtimeUuid = `${timestamp.slice(0, 8)}-${timestamp.slice(8)}-7555-8555-555555555555`;
    const pane = await run("tmux", ["-L", socket, "display-message", "-p", "-t", target, "#{pane_pid}"], environment);
    assert.equal(pane.code, 0, pane.stderr);
    assert.match(pane.stdout.trim(), /^[1-9][0-9]*$/);
    const processDir = join(proc, pane.stdout.trim());
    await mkdir(processDir, { recursive: true });
    await writeFile(join(processDir, "cmdline"), "codex\0--remote\0unix://test\0");
    await writeFile(join(processDir, "environ"), `CODEX_HOME=${root}\0`);
    const title = await run("tmux", ["-L", socket, "select-pane", "-t", target, "-T", `${runtimeUuid.slice(0, 29)}...`], environment);
    assert.equal(title.code, 0, title.stderr);
    const createDb = await run("python3", ["-c", `
import sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.executescript("""
CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT NOT NULL, created_at INTEGER NOT NULL, created_at_ms INTEGER);
CREATE TABLE thread_spawn_edges (parent_thread_id TEXT NOT NULL, child_thread_id TEXT NOT NULL PRIMARY KEY, status TEXT NOT NULL);
""")
connection.execute("INSERT INTO threads(id, cwd, created_at, created_at_ms) VALUES(?, ?, ?, ?)", (sys.argv[2], sys.argv[4], int(sys.argv[3]) // 1000, int(sys.argv[3])))
connection.commit()
`, codexDb, runtimeUuid, String(created), launch.cwd], environment);
    assert.equal(createDb.code, 0, createDb.stderr);

    const delivered = await run(sendBin, [
      "--to", "graph-worker", "--target", target,
      "--from", "po", "--from-agent", "claude", "--from-target", parentTarget,
      "--intent", "request", "{ echo 'mesh graph delivery'; }", "10",
    ], environment);
    assert.equal(delivered.code, 0, delivered.stderr);

    const graph = await run(process.execPath, [graphBin, "--state", state, "show", "--json"], environment);
    assert.equal(graph.code, 0, graph.stderr);
    const payload = JSON.parse(graph.stdout);
    const worker = payload.nodes.find((node) => node.tmuxTarget === target);
    const parentNode = payload.nodes.find((node) => node.tmuxTarget === parentTarget);
    assert.ok(worker);
    assert.equal(worker.runtimeUuid, runtimeUuid);
    assert.equal(worker.roleProfile, "developer");
    assert.ok(payload.edges.some((edge) => edge.from === parentNode.id && edge.to === worker.id && edge.type === "spawned-by"));
    assert.ok(payload.edges.some((edge) => edge.from === parentNode.id && edge.to === worker.id && edge.type === "delegates-to"));
    assert.match(await readFile(join(state, "events.jsonl"), "utf8"), /node\.upserted/);
    const launchRecords = (await readFile(launchEvents, "utf8")).trim().split("\n").map(line => JSON.parse(line));
    const resolutions = launchRecords.filter(event => event.event === "launch.thread_resolved");
    assert.equal(resolutions.length, 1);
    assert.equal(resolutions[0].threadId, runtimeUuid);
    assert.equal(resolutions[0].reason, "pane_title");
  } finally {
    await run("tmux", ["-L", socket, "kill-server"], environment);
    await rm(root, { recursive: true, force: true });
  }
});
