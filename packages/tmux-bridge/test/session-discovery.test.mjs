import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { chmod, mkdir, mkdtemp, readFile, symlink, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { addKernelHolder } from "./fixtures/codex-writer-inventory.mjs";
import { promisify } from "node:util";

const exec = promisify(execFile);
const packageRoot = dirname(dirname(fileURLToPath(import.meta.url)));
const script = join(packageRoot, "bin", "agent-session.sh");
const writerScript = join(packageRoot, "bin", "session-writer-status.mjs");

async function run(home, args, extraEnv = {}) {
  try {
    const result = await exec(script, args, {
      env: { ...process.env, HOME: home, CODEX_NO_REMOTE: "1", ...extraEnv }
    });
    return { code: 0, stdout: result.stdout, stderr: result.stderr };
  } catch (error) {
    return {
      code: typeof error.code === "number" ? error.code : 1,
      stdout: error.stdout ?? "",
      stderr: error.stderr ?? ""
    };
  }
}

async function runWriter(home, args, extraEnv = {}) {
  try {
    const result = await exec(writerScript, args, {
      env: { ...process.env, HOME: home, ...extraEnv }
    });
    return { code: 0, stdout: result.stdout, stderr: result.stderr };
  } catch (error) {
    return { code: typeof error.code === "number" ? error.code : 1, stdout: error.stdout ?? "", stderr: error.stderr ?? "" };
  }
}

test("Codex session list and inspect expose stable JSON metadata", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-session-discovery-"));
  const dir = join(home, ".codex", "sessions", "2026", "08", "30");
  await mkdir(dir, { recursive: true });
  const newestId = "11111111-1111-4111-8111-111111111111";
  const oldestId = "22222222-2222-4222-8222-222222222222";
  const newest = join(dir, `rollout-${newestId}.jsonl`);
  const oldest = join(dir, `rollout-${oldestId}.jsonl`);
  await writeFile(newest, JSON.stringify({ type: "session_meta", payload: { cwd: "/workspace/new" } }) + "\n");
  await writeFile(oldest, JSON.stringify({ type: "session_meta", payload: { cwd: "/workspace/old" } }) + "\n");
  await utimes(oldest, new Date("2026-08-29T00:00:00Z"), new Date("2026-08-29T00:00:00Z"));
  await utimes(newest, new Date("2026-08-30T00:00:00Z"), new Date("2026-08-30T00:00:00Z"));

  const listed = await run(home, ["--agent", "codex", "list", "--json", "--limit", "1"]);
  assert.equal(listed.code, 0, listed.stderr);
  const payload = JSON.parse(listed.stdout);
  assert.equal(payload.agent_type, "codex");
  assert.deepEqual(payload.sessions.map((session) => session.session_id), [newestId]);
  assert.equal(payload.sessions[0].cwd, "/workspace/new");

  const inspected = await run(home, ["--agent", "codex", "inspect", oldestId, "--json"]);
  assert.equal(inspected.code, 0, inspected.stderr);
  assert.equal(JSON.parse(inspected.stdout).sessions[0].cwd, "/workspace/old");

  const missing = await run(home, [
    "--agent", "codex", "inspect", "33333333-3333-4333-8333-333333333333", "--json"
  ]);
  assert.equal(missing.code, 3);
});

test("Codex writer status identifies the process that owns the thread lock", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-codex-writer-"));
  const procRoot = join(home, "proc");
  const id = "55555555-5555-4555-8555-555555555555";
  const lock = join(home, ".codex", "thread-writer-locks", `${id}.lock`);
  await mkdir(dirname(lock), { recursive: true });
  await writeFile(lock, "");
  await mkdir(join(procRoot, "4242", "fd"), { recursive: true });
  await writeFile(join(procRoot, "4242", "cmdline"), "/usr/local/bin/codex\0app-server\0");
  await symlink(lock, join(procRoot, "4242", "fd", "7"));
  await symlink("/opt/mesh-bin/codex", join(procRoot, "4242", "exe"));
  await addKernelHolder(procRoot, lock, 4242, { argv: ["codex", "app-server"] });

  const status = await run(home, ["--agent", "codex", "writer-status", id, "--json"], {
    AGENT_WRITER_PROC_ROOT: procRoot
  });
  assert.equal(status.code, 0, status.stderr);
  assert.deepEqual(JSON.parse(status.stdout), {
    agent: "codex",
    sessionId: id,
    writers: [{ pid: 4242, kind: "codex", role: "app-server" }]
  });

  const occupied = await runWriter(home, ["--agent", "codex", "--session", id, "--require-free"], {
    AGENT_WRITER_PROC_ROOT: procRoot
  });
  assert.equal(occupied.code, 4);
  assert.match(occupied.stderr, /already has writer/);

  const free = await runWriter(home, [
    "--agent", "codex", "--session", "66666666-6666-4666-8666-666666666666", "--require-free"
  ], { AGENT_WRITER_PROC_ROOT: procRoot });
  assert.equal(free.code, 0, free.stderr);
});

test("Claude session discovery uses the same provider-neutral JSON contract", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-claude-discovery-"));
  const id = "44444444-4444-4444-8444-444444444444";
  const dir = join(home, ".claude", "projects", "-workspace-claude");
  await mkdir(dir, { recursive: true });
  await writeFile(join(dir, `${id}.jsonl`), "{}\n");
  const listed = await run(home, ["--agent", "claude", "list", "--json"]);
  assert.equal(listed.code, 0, listed.stderr);
  const payload = JSON.parse(listed.stdout);
  assert.equal(payload.agent_type, "claude");
  assert.equal(payload.sessions[0].session_id, id);
  assert.match(payload.sessions[0].cwd, /workspace\/claude$/);
});

test("native transcript read and search expose only visible Codex and Claude turns", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-native-transcript-"));
  const codexId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const codexDir = join(home, ".codex", "sessions", "2026", "09", "15");
  await mkdir(codexDir, { recursive: true });
  await writeFile(join(codexDir, `rollout-${codexId}.jsonl`), [
    { type: "session_meta", payload: { cwd: "/workspace/codex" } },
    { type: "event_msg", timestamp: "2026-09-15T10:00:00Z", payload: { type: "user_message", message: "find codex-token" } },
    { type: "event_msg", timestamp: "2026-09-15T10:00:01Z", payload: { type: "agent_reasoning", text: "private thought" } },
    { type: "event_msg", timestamp: "2026-09-15T10:00:02Z", payload: { type: "agent_message", message: "codex answer", phase: "final" } }
  ].map(JSON.stringify).join("\n") + "\n");

  const claudeId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const claudeDir = join(home, ".claude", "projects", "-workspace-claude");
  await mkdir(claudeDir, { recursive: true });
  await writeFile(join(claudeDir, `${claudeId}.jsonl`), [
    { type: "user", cwd: "/workspace/claude", timestamp: "2026-09-15T11:00:00Z", message: { content: "find claude-token" } },
    { type: "assistant", cwd: "/workspace/claude", timestamp: "2026-09-15T11:00:01Z", message: { stop_reason: "end_turn", content: [
      { type: "thinking", thinking: "private thought" },
      { type: "text", text: "claude answer" }
    ] } }
  ].map(JSON.stringify).join("\n") + "\n");

  for (const [agent, id, token] of [["codex", codexId, "codex-token"], ["claude", claudeId, "claude-token"]]) {
    const transcript = await run(home, ["--agent", agent, "transcript", id, "--json", "--limit", "1"]);
    assert.equal(transcript.code, 0, transcript.stderr);
    const first = JSON.parse(transcript.stdout);
    assert.equal(first.events.length, 1);
    assert.equal(first.events[0].role, "user");
    assert.ok(Number.isInteger(first.next_cursor));
    assert.doesNotMatch(transcript.stdout, /private thought/);

    const second = await run(home, ["--agent", agent, "transcript", id, "--json", "--cursor", String(first.next_cursor), "--limit", "10"]);
    assert.equal(JSON.parse(second.stdout).events[0].role, "assistant");

    const searched = await run(home, ["--agent", agent, "search", token, "--json"]);
    const results = JSON.parse(searched.stdout);
    assert.equal(results.agent_type, agent);
    assert.equal(results.results[0].session_id, id);
    assert.equal(results.results[0].matches[0].role, "user");
    assert.equal("path" in results.results[0], false);
    assert.doesNotMatch(searched.stdout, /private thought/);
  }
});

test("Claude writer status resolves a Desktop owner from the supported agents inventory", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-claude-writer-inventory-"));
  const procRoot = join(home, "proc");
  const id = "77777777-7777-4777-8777-777777777777";
  const pid = 7331;
  await mkdir(join(procRoot, String(pid)), { recursive: true });
  await writeFile(
    join(procRoot, String(pid), "cmdline"),
    `/tmp/.claude/remote/ccd-cli/2.1.255\0--output-format\0stream-json\0`,
  );
  const claude = join(home, "claude");
  await writeFile(claude, `#!/bin/sh
printf '[{"pid":${pid},"kind":"interactive","sessionId":"${id}","name":"Desktop session"}]\\n'
`);
  await chmod(claude, 0o755);

  const status = await run(home, ["--agent", "claude", "writer-status", id, "--json"], {
    AGENT_WRITER_PROC_ROOT: procRoot,
    CLAUDE_BIN: claude,
  });
  assert.equal(status.code, 0, status.stderr);
  assert.deepEqual(JSON.parse(status.stdout), {
    agent: "claude",
    sessionId: id,
    state: "owned",
    writers: [{ pid, kind: "claude-desktop", source: "claude-agents" }],
    discovery: { complete: true, source: "claude-agents" },
  });
});

test("Claude resume refuses an inventory-owned Desktop session before creating tmux state", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-claude-resume-owner-"));
  const procRoot = join(home, "proc");
  const agentsDir = join(home, "agents");
  const binDir = join(home, "bin");
  const id = "88888888-8888-4888-8888-888888888888";
  const pid = 8441;
  await mkdir(join(procRoot, String(pid)), { recursive: true });
  await mkdir(agentsDir, { recursive: true });
  await mkdir(binDir, { recursive: true });
  await writeFile(
    join(procRoot, String(pid), "cmdline"),
    `/tmp/.claude/remote/ccd-cli/2.1.255\0--output-format\0stream-json\0`,
  );
  const claude = join(binDir, "claude");
  await writeFile(claude, `#!/bin/sh
printf '[{"pid":${pid},"kind":"interactive","sessionId":"${id}"}]\\n'
`);
  await chmod(claude, 0o755);
  const tmuxLog = join(home, "tmux.log");
  const tmux = join(binDir, "tmux");
  await writeFile(tmux, `#!/bin/sh
printf '%s\\n' "$*" >> "$TMUX_LOG"
case "$*" in *has-session*) exit 1;; esac
exit 0
`);
  await chmod(tmux, 0o755);
  await writeFile(join(agentsDir, "claude.conf"), `
AGENT_PROMPT_CHAR="❯"
AGENT_WORKING_PATTERN="working"
AGENT_IDLE_PATTERN="idle"
AGENT_RESUME_CMD="claude --resume {SESSION_ID}"
AGENT_NEW_CMD="claude"
AGENT_HAS_CWD_PICKER="false"
AGENT_SESSION_DIR="${home}/sessions"
AGENT_SESSION_CWD_EXTRACTOR='printf cwd'
AGENT_REQUIRE_FREE_SESSION_WRITER="true"
AGENT_SUPPORTS_MODEL="false"
AGENT_MODEL_ARGS=()
AGENT_SUPPORTS_EFFORT="false"
AGENT_EFFORT_ARGS=()
`);
  await writeFile(tmuxLog, "");

  const resumed = await run(home, ["--agent", "claude", "resume", id, "owned-desktop"], {
    AGENT_MESH_AGENTS_DIR: agentsDir,
    AGENT_WRITER_PROC_ROOT: procRoot,
    CLAUDE_BIN: claude,
    PATH: `${binDir}:${process.env.PATH}`,
    TMUX_LOG: tmuxLog,
    MESH_TMUX_SOCKET: "mesh-owned-test",
  });
  assert.equal(resumed.code, 4, resumed.stderr);
  assert.match(resumed.stderr, /already has writer/);
  assert.doesNotMatch(await readFile(tmuxLog, "utf8"), /new-session/);
});

test("Claude writer status reports unknown instead of free when inventory fails", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-claude-writer-unknown-"));
  const procRoot = join(home, "proc");
  await mkdir(procRoot, { recursive: true });
  const claude = join(home, "claude");
  await writeFile(claude, "#!/bin/sh\nexit 1\n");
  await chmod(claude, 0o755);

  const status = await run(home, [
    "--agent", "claude", "writer-status", "99999999-9999-4999-8999-999999999999", "--json",
  ], { AGENT_WRITER_PROC_ROOT: procRoot, CLAUDE_BIN: claude });
  assert.equal(status.code, 5, status.stderr);
  assert.deepEqual(JSON.parse(status.stdout), {
    agent: "claude",
    sessionId: "99999999-9999-4999-8999-999999999999",
    state: "unknown",
    writers: [],
    discovery: {
      complete: false,
      source: "claude-agents",
      issues: ["claude_agents_unavailable"],
    },
  });
});

test("session discovery returns an empty page when the provider store does not exist", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-empty-discovery-"));
  const listed = await run(home, ["--agent", "codex", "list", "--json"]);
  assert.equal(listed.code, 0, listed.stderr);
  assert.deepEqual(JSON.parse(listed.stdout), { agent_type: "codex", sessions: [], discovery_truncated: false, metadata_available: true });
});


test("indexed native archived and database-only sessions survive active-tree enumeration", async () => {
  const home=await mkdtemp(join(tmpdir(),"mesh-archived-catalog-"));
  const state=join(home,"graph");
  const db=join(home,"state.sqlite");
  const id="11111111-1111-4111-8111-111111111111";
  const dbOnly="22222222-2222-4222-8222-222222222222";
  const archived=join(home,".codex","archived_sessions");
  await mkdir(archived,{recursive:true});
  await writeFile(join(archived,`rollout-${id}.jsonl`),JSON.stringify({type:"session_meta",payload:{cwd:"/workspace/archived"}})+"\n");
  await exec("python3",["-c",`import sqlite3,sys
c=sqlite3.connect(sys.argv[1]);c.execute('create table threads(id,name,title,cwd,source,thread_source,archived,is_pinned,updated_at_ms,created_at_ms)')
for i in sys.argv[2:]: c.execute('insert into threads values(?,?,?,?,?,?,?,?,?,?)',(i,'Archived task','','/workspace/archived','vscode','cli',1,0,1790000000000,1790000000000))
c.commit()`,db,id,dbOnly]);
  const env={...process.env,HOME:home,CODEX_SESSION_ROOT:archived,CODEX_STATE_DB:db,MESH_DOMAIN_ROOTS_FILE:"",MESH_GRAPH_STATE:state,XDG_STATE_HOME:join(home,"state")};
  await exec(process.execPath,[join(packageRoot,"bin","mesh-graph.mjs"),"--state",state,"discover","--agent","codex","--json"],{env});
  const listed=await run(home,["--agent","codex","list","--json"],env);
  assert.equal(listed.code,0,listed.stderr);
  const rows=JSON.parse(listed.stdout).sessions;
  assert.deepEqual(rows.map(row=>row.session_id).sort(),[id,dbOnly]);
  assert.ok(rows.every(row=>row.archived===true && row.archive_source==='native'));
  const get=await run(home,["--agent","codex","inspect",dbOnly,"--json"],env);
  assert.equal(get.code,0,get.stderr); assert.equal(JSON.parse(get.stdout).sessions[0].archived,true);
});

test("require-free refuses an unheld present Codex lock without changing default JSON", async () => {
  const home = await mkdtemp(join(tmpdir(), "mesh-codex-unknown-"));
  const id = "55555555-5555-4555-8555-555555555555";
  const procRoot = join(home, "proc");
  const lock = join(home, ".codex", "thread-writer-locks", `${id}.lock`);
  await mkdir(dirname(lock), { recursive: true });
  await writeFile(lock, "");
  await mkdir(procRoot);
  await writeFile(join(procRoot, "locks"), "");
  const args = ["--agent", "codex", "--session", id, "--json"];
  const env = { AGENT_WRITER_PROC_ROOT: procRoot };
  const normal = await runWriter(home, args, env);
  assert.equal(normal.code, 0);
  assert.deepEqual(JSON.parse(normal.stdout), { agent: "codex", sessionId: id, writers: [] });
  const strict = await runWriter(home, [...args, "--require-free"], env);
  assert.equal(strict.code, 5);
  assert.match(strict.stderr, /ownership is unknown/);
});
