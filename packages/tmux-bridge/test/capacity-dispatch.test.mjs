import assert from "node:assert/strict";
import test from "node:test";
import { chmod, mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { spawn } from "node:child_process";

const dispatcher = new URL("../bin/mesh-capacity-dispatch.mjs", import.meta.url).pathname;
const meshSend = new URL("../bin/mesh-send.sh", import.meta.url).pathname;
const sessionBin = new URL("../bin/agent-session.sh", import.meta.url).pathname;
const spawnBin = new URL("../bin/agent-spawn.sh", import.meta.url).pathname;

test("deferred tmux work persists, exits 75, and drains in class priority", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-"));
  const state = join(dir, "queue.json"), marker = join(dir, "admit"), sends = join(dir, "sends.txt");
  const limen = join(dir, "fake-limen.sh"), sender = join(dir, "fake-send.sh");
  await writeFile(limen, `#!/bin/sh\nif [ "$1" = complete ]; then echo '{"status":"completed"}'; exit 0; fi\nclass=L1\nprev=\nfor arg in "$@"; do [ "$prev" = --class ] && class="$arg"; prev="$arg"; done\nif [ -f '${marker}' ]; then echo "{\\"decision\\":\\"admit\\",\\"retryAt\\":null,\\"decisionId\\":\\"admit-$class\\",\\"configHash\\":\\"cfg\\",\\"workClass\\":\\"$class\\",\\"concurrencyTarget\\":1,\\"reasons\\":[\\"available\\"]}"; exit 0; fi\necho "{\\"decision\\":\\"defer\\",\\"retryAt\\":0,\\"decisionId\\":\\"defer-$class\\",\\"configHash\\":\\"cfg\\",\\"workClass\\":\\"$class\\",\\"concurrencyTarget\\":0,\\"reasons\\":[\\"over_pace\\"]}"; exit 75\n`);
  await writeFile(sender, `#!/bin/sh\nprintf '%s\\n' "$1" >> '${sends}'\n`);
  await chmod(limen, 0o700); await chmod(sender, 0o700);
  for (const workClass of ["L3", "L1", "L2"]) {
    const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", `run-${workClass}`, "--class", workClass, "--", sender, workClass]);
    assert.equal(result.code, 75); assert.match(result.stderr, /waiting_capacity/);
  }
  assert.equal((await stat(state)).mode & 0o777, 0o600);
  await writeFile(marker, "admit\n");
  const drained = await run(["drain", "--state", state, "--now", "1"]);
  assert.equal(drained.code, 0);
  assert.deepEqual((await readFile(sends, "utf8")).trim().split("\n"), ["L1", "L2", "L3"]);
  const ledger = JSON.parse(await readFile(state, "utf8"));
  assert.ok(ledger.jobs.every(job => job.status === "dispatched"));
  const eventPath = `${state}.events.ndjson`;
  assert.equal((await stat(eventPath)).mode & 0o777, 0o600);
  const events = (await readFile(eventPath, "utf8")).trim().split("\n").map(line => JSON.parse(line));
  assert.ok(events.some(event => event.status === "waiting_capacity"));
  assert.ok(events.some(event => event.status === "claimed"));
  assert.equal(events.filter(event => event.status === "dispatched").length, 3);
  assert.ok(events.every(event => event.event === "limen.queue" && /^[a-f0-9]{64}$/.test(event.runHash)));
  assert.doesNotMatch(JSON.stringify(events), /run-L[123]/);
});

test("session admission requires exactly one complete routing form", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-parse-"));
  const common = ["submit", "--state", join(dir, "queue.json"), "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "parse", "--class", "L2", "--lifecycle", "session", "--session", "session", "--target", "target"];
  try {
    for (const route of [
      ["--profile", "profile", "--model", "model", "--effort", "high"],
      ["--model", "model"],
      ["--effort", "high"],
      [],
    ]) {
      const result = await run([...common, ...route, "--", "true"]);
      assert.equal(result.code, 2, `${route.join(" ")} should be rejected`);
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("exact model and effort admission preserves native binding and session lifecycle without top-level provider", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-exact-"));
  const state = join(dir, "queue.json"), limen = join(dir, "fake-limen.sh"), launcher = join(dir, "fake-launch.sh");
  const seenArgs = join(dir, "limen-args.txt"), seenRoute = join(dir, "route.json"), target = `mesh-exact-gone-${process.pid}`;
  await writeFile(limen, `#!/bin/sh
printf '%s\\n' "$@" >> '${seenArgs}'
if [ "$1" = admit ]; then
  echo '{"decision":"admit","model":"requested-model","nativeModel":"native-model","effort":"high","decisionId":"exact-1","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"requested-model","nativeModel":"native-model","effort":"high","capacityCostBase":null}}}'
  exit 0
fi
if [ "$1" = complete ]; then echo '{"status":"completed"}'; exit 0; fi
exit 2
`);
  await writeFile(launcher, `#!/bin/sh
printf '%s\\n' "$MESH_LIMEN_ROUTE" > '${seenRoute}'
exit 0
`);
  await chmod(limen, 0o700); await chmod(launcher, 0o700);
  try {
    const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "exact-run", "--class", "L2", "--lifecycle", "session", "--session", "exact-session", "--target", target, "--model", "requested-model", "--effort", "high", "--", launcher]);
    assert.equal(result.code, 0, result.stderr);
    const args = await readFile(seenArgs, "utf8");
    assert.match(args, /--model\nrequested-model/);
    assert.doesNotMatch(args, /--target/);
    assert.match(args, /--effort\nhigh/);
    const route = JSON.parse(await readFile(seenRoute, "utf8"));
    assert.equal(route.nativeModel, "native-model");
    assert.equal(route.model, "requested-model");
    assert.deepEqual(route.candidate, { key: "0123456789abcdef0123456789abcdef", model: "requested-model", nativeModel: "native-model", effort: "high", capacityCostBase: null });
    const ledger = JSON.parse(await readFile(state, "utf8"));
    assert.equal(ledger.sessions[0].status, "completed");
    assert.equal(ledger.sessions[0].provider, "codex");
    assert.equal(ledger.sessions[0].nativeModel, "native-model");
    assert.equal(ledger.sessions[0].effort, "high");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("an explicit exact-session defer waits instead of launching", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-exact-wait-"));
  const state = join(dir, "queue.json"), limen = join(dir, "fake-limen.sh"), marker = join(dir, "launched");
  const launcher = join(dir, "launcher.sh");
  await writeFile(limen, `#!/bin/sh
echo '{"decision":"defer","provider":"codex","model":"requested-model","nativeModel":"native-model","effort":"high","state":"over_pace","retryAt":123,"decisionId":"defer-1","configHash":"cfg","reasons":["over_pace"]}'
exit 75
`);
  await writeFile(launcher, `#!/bin/sh
touch '${marker}'
`);
  await chmod(limen, 0o700); await chmod(launcher, 0o700);
  try {
    const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "exact-wait", "--class", "L2", "--lifecycle", "session", "--session", "exact-wait", "--target", "target", "--model", "requested-model", "--effort", "high", "--", launcher]);
    assert.equal(result.code, 75, result.stderr);
    assert.match(result.stderr, /waiting_capacity/);
    await assert.rejects(stat(marker));
    const ledger = JSON.parse(await readFile(state, "utf8"));
    assert.equal(ledger.jobs[0].status, "waiting_capacity");
    assert.equal(ledger.jobs[0].options.lifecycle, "session");
    assert.equal(ledger.sessions.length, 0);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("force overrides only a soft exact defer and leaves the session unleased", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-force-"));
  const state = join(dir, "queue.json"), limen = join(dir, "fake-limen.sh"), launcher = join(dir, "launcher.sh");
  const commands = join(dir, "limen-commands.txt"), route = join(dir, "route.json");
  const requested = { provider: "codex", model: "requested-model", nativeModel: "native-model", effort: "high" };
  const original = {
    schemaVersion: 1,
    decision: "defer",
    retryAt: 123,
    decisionId: "a".repeat(64),
    configHash: "b".repeat(64),
    workClass: "L2",
    reasons: ["over_pace"],
    model: "requested-model",
    nativeModel: "native-model",
    effort: "high",
    candidate: { key: "0123456789abcdef0123456789abcdef", model: "requested-model", effort: "high", capacityCostBase: null },
  };
  const response = { ...original, provider: "codex", state: "over_pace", candidate: { ...original.candidate, nativeModel: "native-model" }, lease: { ignored: true }, unsafeObservation: "omit-me" };
  await writeFile(limen, `#!/bin/sh
printf '%s\\n' "$1" >> '${commands}'
if [ "$1" = admit ]; then
  echo '${JSON.stringify(response)}'
  exit 75
fi
exit 2
`);
  await writeFile(launcher, `#!/bin/sh
printf '%s\\n' "$MESH_LIMEN_ROUTE" > '${route}'
exit 0
`);
  await chmod(limen, 0o700); await chmod(launcher, 0o700);
  try {
    const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "forced-run", "--class", "L2", "--lifecycle", "session", "--session", "forced-session", "--target", `mesh-force-gone-${process.pid}`, "--model", "requested-model", "--effort", "high", "--force", "--", launcher]);
    assert.equal(result.code, 0, result.stderr);
    const routed = JSON.parse(await readFile(route, "utf8"));
    assert.equal(routed.unleased, true);
    assert.equal(routed.nativeModel, "native-model");
    assert.equal(routed.effort, "high");
    assert.equal("candidate" in routed, false, "an override must not manufacture a lease");
    assert.equal("lease" in routed, false, "an override must not manufacture a lease");
    assert.deepEqual(routed.requestedCandidate, requested);
    assert.deepEqual(routed.originalDefer, original);
    const ledger = JSON.parse(await readFile(state, "utf8"));
    assert.equal(ledger.sessions[0].status, "completed");
    assert.equal(ledger.sessions[0].unleased, true);
    assert.equal("leased" in ledger.sessions[0], false);
    assert.equal("candidate" in ledger.sessions[0], false);
    assert.equal("lease" in ledger.sessions[0], false);
    assert.deepEqual(ledger.sessions[0].requestedCandidate, requested);
    assert.deepEqual(ledger.sessions[0].originalDefer, original);
    const events = (await readFile(`${state}.events.ndjson`, "utf8")).trim().split("\n").map(line => JSON.parse(line));
    const lifecycle = events.filter(event => ["capacity_overridden", "dispatched", "session_active", "completed"].includes(event.status));
    assert.deepEqual(lifecycle.map(event => event.status), ["capacity_overridden", "dispatched", "session_active", "completed"]);
    for (const event of lifecycle) {
      assert.equal("candidate" in event, false);
      assert.equal("lease" in event, false);
      assert.equal(event.decisionId, original.decisionId);
      assert.equal(event.configHash, original.configHash);
      assert.equal(event.workClass, original.workClass);
      assert.deepEqual(event.requestedCandidate, requested);
      assert.deepEqual(event.originalDefer, original);
      assert.equal("lease" in event.originalDefer, false);
    }
    assert.deepEqual((await readFile(commands, "utf8")).trim().split("\n"), ["admit"]);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("unleased monitor completion reloads validated provenance from session state", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-unleased-monitor-"));
  const state = join(dir, "queue.json"), events = join(dir, "events.ndjson");
  const requested = { provider: "codex", model: "requested-model", nativeModel: "native-model", effort: "high" };
  const original = {
    schemaVersion: 1,
    decision: "defer",
    retryAt: null,
    decisionId: "c".repeat(64),
    configHash: "d".repeat(64),
    workClass: "L2",
    reasons: ["reserve_projection"],
    model: "requested-model",
    nativeModel: "native-model",
    effort: "high",
    candidate: { key: "fedcba9876543210fedcba9876543210", model: "requested-model", effort: "high", capacityCostBase: 2 },
  };
  await writeFile(state, `${JSON.stringify({ schemaVersion: 1, jobs: [], sessions: [{ runId: "monitor-run", target: "missing-target", provider: "codex", harness: "codex", workClass: "L2", model: "requested-model", nativeModel: "native-model", effort: "high", policy: "policy", unleased: true, requestedCandidate: requested, originalDefer: original, status: "active" }] })}\n`);
  try {
    const result = await run(["monitor", "--state", state, "--events", events, "--limen", "missing-limen", "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "monitor-run", "--class", "L2", "--session", "monitor-session", "--target", `mesh-monitor-gone-${process.pid}`, "--model", "requested-model", "--native-model", "native-model", "--effort", "high", "--unleased"]);
    assert.equal(result.code, 0, result.stderr);
    const completed = JSON.parse((await readFile(events, "utf8")).trim());
    assert.equal(completed.status, "completed");
    assert.equal("candidate" in completed, false);
    assert.equal("lease" in completed, false);
    assert.equal(completed.decisionId, original.decisionId);
    assert.equal(completed.configHash, original.configHash);
    assert.deepEqual(completed.requestedCandidate, requested);
    assert.deepEqual(completed.originalDefer, original);
    assert.equal("lease" in completed.originalDefer, false);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("force rejects hard and incomplete Limen defers without launching", async () => {
  for (const mode of ["hard", "incomplete"]) {
    const dir = await mkdtemp(join(tmpdir(), `mesh-capacity-force-${mode}-`));
    const state = join(dir, "queue.json"), limen = join(dir, "fake-limen.sh"), marker = join(dir, "launched"), launcher = join(dir, "launcher.sh");
    const response = mode === "hard"
      ? { decision: "defer", provider: "codex", model: "requested-model", nativeModel: "native-model", effort: "high", state: "policy_denied", reasons: ["policy_denied"] }
      : { decision: "defer", provider: "codex", model: "requested-model", effort: "high", state: "over_pace", reasons: ["over_pace"] };
    await writeFile(limen, `#!/bin/sh
echo '${JSON.stringify(response)}'
exit 75
`);
    await writeFile(launcher, `#!/bin/sh
touch '${marker}'
`);
    await chmod(limen, 0o700); await chmod(launcher, 0o700);
    try {
      const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", `force-${mode}`, "--class", "L2", "--lifecycle", "session", "--session", `force-${mode}`, "--target", `mesh-force-${mode}-${process.pid}`, "--model", "requested-model", "--effort", "high", "--force", "--", launcher]);
      assert.equal(result.code, 2, `${mode} defer must not be forced`);
      await assert.rejects(stat(marker));
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  }
});

test("completion preserves the admission session lineage", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-session-"));
  const state = join(dir, "queue.json"), argsFile = join(dir, "complete-args.txt");
  const limen = join(dir, "fake-limen.sh"), sender = join(dir, "fake-send.sh");
  await writeFile(limen, `#!/bin/sh\nif [ "$1" = complete ]; then printf '%s\\n' "$@" > '${argsFile}'; echo '{"status":"completed"}'; exit 0; fi\necho '{"decision":"admit","retryAt":null,"decisionId":"d","configHash":"c","workClass":"L2","concurrencyTarget":1,"reasons":["available"]}'\n`);
  await writeFile(sender, "#!/bin/sh\nexit 0\n");
  await chmod(limen, 0o700); await chmod(sender, 0o700);
  const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "private-run", "--class", "L2", "--session", "session-1", "--", sender]);
  assert.equal(result.code, 0, result.stderr);
  assert.match(await readFile(argsFile, "utf8"), /--session\nsession-1/);
  const events = await readFile(`${state}.events.ndjson`, "utf8");
  assert.doesNotMatch(events, /private-run|session-1/);
});

test("router exit 3 stops a targeted profile once, while child exit 3 remains a command failure", async t => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-route-target-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const state = join(dir, "queue.json"), limen = join(dir, "limen"), calls = join(dir, "calls");
  const args = ["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "claude", "--harness", "codex", "--run-id", "target", "--class", "L2", "--profile", "review", "--"];
  await writeFile(limen, `#!/bin/sh
echo "$@" >> '${calls}'
echo '{"decision":"defer","reasons":["no_eligible_candidate"],"lease":null}'
exit 3
`, { mode: 0o700 });
  const rejected = await run([...args, "touch", join(dir, "launched")]);
  assert.equal(rejected.code, 3, rejected.stderr);
  assert.match(rejected.stderr, /no_eligible_candidate/);
  const callsMade = (await readFile(calls, "utf8")).trim().split("\n");
  assert.equal(callsMade.length, 1);
  assert.match(callsMade[0], /^route .*--harness codex .*--target claude\b/);
  await assert.rejects(stat(state), { code: "ENOENT" });
  await assert.rejects(stat(join(dir, "launched")), { code: "ENOENT" });

  await writeFile(limen, `#!/bin/sh
echo '{"decision":"route","provider":"claude","model":"test","nativeModel":"test","effort":"high","lease":{}}'
`);
  const child = await run([...args, "sh", "-c", "exit 3"]);
  assert.equal(child.code, 3, child.stderr);
  assert.doesNotMatch(child.stderr, /no_eligible_candidate/);
  assert.match(await readFile(`${state}.events.ndjson`, "utf8"), /command_exit_3/);
});

test("a queued profile ends when the router has no eligible model", async t => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-route-drain-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const state = join(dir, "queue.json"), limen = join(dir, "limen"), launched = join(dir, "launched");
  await writeFile(limen, `#!/bin/sh
echo '{"decision":"defer","retryAt":1,"reasons":["over_pace"],"lease":null}'
exit 75
`, { mode: 0o700 });
  const queued = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "queued", "--class", "L2", "--profile", "review", "--", "touch", launched]);
  assert.equal(queued.code, 75, queued.stderr);
  await writeFile(limen, `#!/bin/sh
echo '{"decision":"defer","reasons":["no_eligible_candidate"],"lease":null}'
exit 3
`);
  const drained = await run(["drain", "--state", state]);
  assert.equal(drained.code, 1, drained.stderr);
  const [job] = JSON.parse(await readFile(state, "utf8")).jobs;
  assert.equal(job.status, "failed");
  assert.equal(job.exitCode, 3);
  assert.match(job.reason, /no_eligible_candidate/);
  await assert.rejects(stat(launched), { code: "ENOENT" });
});

test("profile routing records a candidate lease and closes a disappeared session", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-route-"));
  const state = join(dir, "queue.json"), seenRoute = join(dir, "route.json");
  const limen = join(dir, "fake-limen.sh"), launcher = join(dir, "fake-launch.sh");
  await writeFile(limen, `#!/bin/sh
if [ "$1" = route ]; then
  printf '%s\\n' "$@" > '${seenRoute}'
  echo '{"decision":"route","provider":"codex","model":"gpt-5.6-terra","nativeModel":"gpt-5.6-terra","effort":"high","decisionId":"route-1","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"gpt-5.6-terra","effort":"high","capacityCostBase":null}}}'
  exit 0
fi
if [ "$1" = renew ]; then echo '{"status":"renewed","expiresAt":999}'; exit 0; fi
if [ "$1" = complete ]; then echo '{"status":"completed","candidate":{"key":"0123456789abcdef0123456789abcdef","model":"gpt-5.6-terra","effort":"high","capacityCostBase":null}}'; exit 0; fi
exit 2
`);
  await writeFile(launcher, `#!/bin/sh
node -e 'const r=JSON.parse(process.env.MESH_LIMEN_ROUTE); if (r.model !== "gpt-5.6-terra" || r.nativeModel !== "gpt-5.6-terra" || r.effort !== "high") process.exit(2)'
`);
  await chmod(limen, 0o700); await chmod(launcher, 0o700);
  const result = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "session-run", "--class", "L2", "--profile", "implementation.spec-defined", "--lifecycle", "session", "--session", "mesh-gone", "--target", "mesh-gone", "--renew-ms", "10", "--", launcher]);
  assert.equal(result.code, 0, result.stderr);
  assert.match(await readFile(seenRoute, "utf8"), /--profile\nimplementation\.spec-defined/);
  assert.match(await readFile(seenRoute, "utf8"), /--target\ncodex/);
  await new Promise(resolve => setTimeout(resolve, 200));
  const ledger = JSON.parse(await readFile(state, "utf8"));
  assert.deepEqual(ledger.sessions[0].candidate, { key: "0123456789abcdef0123456789abcdef", model: "gpt-5.6-terra", effort: "high", capacityCostBase: null });
  assert.equal(ledger.sessions[0].status, "completed");
  const events = await readFile(`${state}.events.ndjson`, "utf8");
  assert.match(events, /session_active/);
  assert.match(events, /"completed"/);
  assert.match(events, /capacityCostBase/);
});

test("agent-spawn uses a routed native rendering and closes its lease after the agent process disappears", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-route-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), state = join(dir, "queue.json"), limen = join(bin, "limen"), codex = join(bin, "fake-codex"), launchArgs = join(dir, "codex-args.txt");
  const socket = `mesh-route-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-route-${process.pid}`;
  await mkdir(bin); await mkdir(agents);
  await writeFile(limen, `#!/bin/sh\nif [ "$1" = route ]; then echo '{"decision":"route","provider":"codex","model":"governed-model","nativeModel":"native-model","effort":"high","decisionId":"route-1","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"governed-model","effort":"high","capacityCostBase":null}}}'; exit 0; fi\nif [ "$1" = renew ]; then echo '{"status":"renewed","expiresAt":999}'; exit 0; fi\nif [ "$1" = complete ]; then echo '{"status":"completed","candidate":{"key":"0123456789abcdef0123456789abcdef","model":"governed-model","effort":"high","capacityCostBase":null}}'; exit 0; fi\nexit 2\n`);
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"\nAGENT_ALIVE_PROCESS_PATTERN="^(fake-codex|sleep)$"\nAGENT_SUBMIT_KEY="Enter"\nAGENT_PROMPT_CHAR="FAKE>"\nAGENT_WORKING_PATTERN="WORKING"\nAGENT_IDLE_PATTERN="FAKE>"\nAGENT_RESUME_CMD="fake-codex"\nAGENT_HAS_CWD_PICKER="false"\nAGENT_PICKER_PATTERN=""\nAGENT_NEW_CMD="fake-codex"\nAGENT_SESSION_DIR="${dir}"\nAGENT_SESSION_CWD_EXTRACTOR='printf "?\\n"'\nAGENT_SUPPORTS_MODEL="true"\nAGENT_MODEL_ARGS=(--model "{VALUE}")\nAGENT_MODEL_PASSTHRU_PATTERNS=()\nAGENT_SUPPORTS_EFFORT="true"\nAGENT_EFFORT_ARGS=(--effort "{VALUE}")\nAGENT_EFFORT_PASSTHRU_PATTERNS=()\n`);
  await writeFile(codex, `#!/bin/sh\nprintf '%s\\n' "$*" > '${launchArgs}'\nprintf 'FAKE>\\n'\nsleep 2\n`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_CAPACITY_STATE: state, MESH_TMUX_SOCKET: socket, MESH_LEASE_RENEW_MS: "10", AGENT_MESH_AGENTS_DIR: agents };
  try {
    const launched = await runCommand(spawnBin, ["--agent", "codex", "--profile", "implementation.spec-defined", "--limen-config", "policy", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    assert.equal(launched.stdout.trim(), target);
    await waitFor(async () => (await readFile(launchArgs, "utf8")).length > 0);
    assert.match(await readFile(launchArgs, "utf8"), /--model native-model/);
    assert.match(await readFile(launchArgs, "utf8"), /--effort high/);
    const opened = JSON.parse(await readFile(state, "utf8"));
    assert.deepEqual(opened.sessions[0].candidate, { key: "0123456789abcdef0123456789abcdef", model: "governed-model", effort: "high", capacityCostBase: null });
    await waitFor(async () => (await readFile(`${state}.events.ndjson`, "utf8")).includes("lease_renewed"));
    await waitFor(async () => JSON.parse(await readFile(state, "utf8")).sessions[0]?.status === "completed", 3_000);
    assert.equal((await runCommand("tmux", ["-L", socket, "has-session", "-t", target], env)).code, 0, "the tmux shell remains after the agent process exits");
    const events = await readFile(`${state}.events.ndjson`, "utf8");
    assert.match(events, /session_active/);
    assert.match(events, /"completed"/);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("Claude keeps an unsupported effort as route metadata without passing a fake effort flag", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-claude-exact-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), state = join(dir, "queue.json"), limen = join(bin, "limen"), claude = join(bin, "fake-claude");
  const launchArgs = join(dir, "claude-args.txt"), routeFile = join(dir, "claude-route.json");
  const socket = `mesh-claude-exact-${process.pid}-${Date.now()}`, target = `mesh-claude-exact-${process.pid}`;
  await mkdir(bin); await mkdir(agents);
  await writeFile(limen, `#!/bin/sh
if [ "$1" = admit ]; then echo '{"decision":"admit","provider":"claude","model":"requested-model","nativeModel":"native-claude","effort":"high","decisionId":"claude-exact-1","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"requested-model","nativeModel":"native-claude","effort":"high","capacityCostBase":null}}}'; exit 0; fi
if [ "$1" = renew ]; then echo '{"status":"renewed","expiresAt":999}'; exit 0; fi
if [ "$1" = complete ]; then echo '{"status":"completed"}'; exit 0; fi
exit 2
`);
  await writeFile(join(agents, "claude.conf"), `AGENT_BIN="fake-claude"
AGENT_ALIVE_PROCESS_PATTERN="^(fake-claude|sleep)$"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="FAKE>"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN="FAKE>"
AGENT_RESUME_CMD="fake-claude"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-claude"
AGENT_SESSION_DIR="${dir}"
AGENT_SESSION_CWD_EXTRACTOR='printf "?\\n"'
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="false"
AGENT_EFFORT_ARGS=()
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  await writeFile(claude, `#!/bin/sh
printf '%s\\n' "$*" > '${launchArgs}'
printf '%s\\n' "$MESH_LIMEN_ROUTE" > '${routeFile}'
printf 'FAKE>\\n'
sleep 0.5
`);
  await chmod(limen, 0o700); await chmod(claude, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_CAPACITY_STATE: state, MESH_TMUX_SOCKET: socket, MESH_LEASE_RENEW_MS: "20", AGENT_MESH_AGENTS_DIR: agents };
  try {
    const launched = await runCommand(spawnBin, ["--agent", "claude", "--model", "requested-model", "--effort", "high", "--limen-config", "policy", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    assert.equal(launched.stdout.trim(), target);
    await waitFor(async () => (await readFile(launchArgs, "utf8")).length > 0);
    assert.match(await readFile(launchArgs, "utf8"), /--model native-claude/);
    assert.doesNotMatch(await readFile(launchArgs, "utf8"), /--effort/);
    const route = JSON.parse(await readFile(routeFile, "utf8"));
    assert.equal(route.effort, "high");
    assert.equal(route.nativeModel, "native-claude");
    await waitFor(async () => JSON.parse(await readFile(state, "utf8")).sessions[0]?.status === "completed", 3_000);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session remains fail-open when Limen is unavailable before launch", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-fail-open-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), config = join(dir, "config");
  const launchArgs = join(dir, "codex-args.txt"), launchEvents = join(dir, "launch-events.jsonl");
  const socket = `mesh-fail-open-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-fail-open-${process.pid}`;
  await mkdir(bin); await mkdir(agents); await mkdir(join(config, "limen"), { recursive: true });
  await writeFile(join(config, "limen", "codex-shadow-policy-v2.json"), "{}\n");
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"\nAGENT_SUBMIT_KEY="Enter"\nAGENT_PROMPT_CHAR="FAKE>"\nAGENT_WORKING_PATTERN="WORKING"\nAGENT_IDLE_PATTERN="FAKE>"\nAGENT_RESUME_CMD="fake-codex"\nAGENT_HAS_CWD_PICKER="false"\nAGENT_PICKER_PATTERN=""\nAGENT_NEW_CMD="fake-codex"\nAGENT_SESSION_DIR="${dir}"\nAGENT_DEFAULT_PROFILE="developer"\nAGENT_SUPPORTS_MODEL="true"\nAGENT_MODEL_ARGS=(--model "{VALUE}")\nAGENT_MODEL_PASSTHRU_PATTERNS=()\nAGENT_SUPPORTS_EFFORT="true"\nAGENT_EFFORT_ARGS=(--effort "{VALUE}")\nAGENT_EFFORT_PASSTHRU_PATTERNS=()\n`);
  const codex = join(bin, "fake-codex");
  await writeFile(codex, `#!/bin/sh\nprintf '%s|%s\\n' "$*" "\${MESH_LIMEN_ROUTE:-}" > '${launchArgs}'\nprintf 'FAKE>\\n'\nsleep 2\n`);
  await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: join(bin, "missing-limen"), MESH_LIMEN_ROUTE: "", MESH_TMUX_SOCKET: socket, AGENT_MESH_AGENTS_DIR: agents, XDG_CONFIG_HOME: config, MESH_LAUNCH_RECORD_FILE: launchEvents };
  try {
    const launched = await runCommand(sessionBin, ["--agent", "codex", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    assert.equal(launched.stdout.trim(), target);
    assert.match(launched.stderr, /Limen governed launch unavailable/);
    await waitFor(async () => (await readFile(launchArgs, "utf8")).length > 0);
    assert.doesNotMatch(await readFile(launchArgs, "utf8"), /\{\"provider\"/);
    const record = JSON.parse((await readFile(launchEvents, "utf8")).trim());
    assert.equal(record.origin, "tmux-bridge");
    assert.equal(record.profile, "developer");
    assert.equal(record.route.status, "unavailable");
    assert.equal(record.model, null);
    assert.equal(record.effort, null);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session routes an unqualified Codex launch through the developer profile", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-default-route-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), config = join(dir, "config");
  const limen = join(bin, "limen"), codex = join(bin, "fake-codex");
  const limenArgs = join(dir, "limen-args.txt"), launchArgs = join(dir, "codex-args.txt");
  const launchEvents = join(dir, "launch-events.jsonl"), state = join(dir, "queue.json");
  const socket = `mesh-default-route-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-default-route-${process.pid}`;
  await mkdir(bin); await mkdir(agents); await mkdir(join(config, "limen"), { recursive: true });
  await writeFile(join(config, "limen", "codex-shadow-policy-v2.json"), "{}\n");
  await writeFile(limen, `#!/bin/sh
printf '%s\n' "$@" >> '${limenArgs}'
if [ "$1" = route ]; then
  echo '{"decision":"route","provider":"codex","model":"policy-model","nativeModel":"native-model","effort":"medium","decisionId":"route-default","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"policy-model","nativeModel":"native-model","effort":"medium","capacityCostBase":null}}}'
  exit 0
fi
if [ "$1" = complete ]; then echo '{"status":"completed"}'; exit 0; fi
exit 2
`);
  await writeFile(codex, `#!/bin/sh
printf '%s\n' "$*" > '${launchArgs}'
printf 'FAKE>\n'
while :; do sleep 1; done
`);
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"
AGENT_ALIVE_PROCESS_PATTERN="^fake-codex$"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="FAKE>"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN="FAKE>"
AGENT_RESUME_CMD="fake-codex"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-codex"
AGENT_SESSION_DIR="${dir}"
AGENT_DEFAULT_PROFILE="developer"
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="true"
AGENT_EFFORT_ARGS=(--effort "{VALUE}")
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_TMUX_SOCKET: socket, MESH_CAPACITY_STATE: state, MESH_LEASE_RENEW_MS: "20", AGENT_MESH_AGENTS_DIR: agents, XDG_CONFIG_HOME: config, MESH_LAUNCH_RECORD_FILE: launchEvents };
  try {
    const launched = await runCommand(sessionBin, ["--agent", "codex", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    assert.equal(launched.stdout.trim(), target);
    assert.match(await readFile(limenArgs, "utf8"), /--profile\ndeveloper/);
    assert.match(await readFile(launchArgs, "utf8"), /--model native-model --effort medium/);
    const record = JSON.parse((await readFile(launchEvents, "utf8")).trim());
    assert.equal(record.profile, "developer");
    assert.equal(record.route.status, "routed");
    assert.equal(record.model, "native-model");
    assert.equal(record.effort, "medium");
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session treats an exact admit without a lease as degraded and launches once", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-degraded-admit-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), limen = join(bin, "limen"), launches = join(dir, "launches");
  const socket = `mesh-degraded-admit-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-degraded-admit-${process.pid}`;
  await mkdir(bin); await mkdir(agents);
  await writeFile(limen, `#!/bin/sh
if [ "$1" = admit ]; then
  echo '{"decision":"admit","provider":"codex","model":"requested-model","nativeModel":"native-model","effort":"high","decisionId":"degraded-1","configHash":"cfg","lease":null}'
  exit 0
fi
exit 2
`);
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="FAKE>"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN="FAKE>"
AGENT_RESUME_CMD="fake-codex"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-codex"
AGENT_SESSION_DIR="${dir}"
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="true"
AGENT_EFFORT_ARGS=(--effort "{VALUE}")
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  const codex = join(bin, "fake-codex");
  await writeFile(codex, `#!/bin/sh
printf 'launched\n' >> '${launches}'
printf 'FAKE>\n'
while :; do sleep 1; done
`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_TMUX_SOCKET: socket, MESH_CAPACITY_STATE: join(dir, "queue.json"), AGENT_MESH_AGENTS_DIR: agents };
  try {
    const launched = await runCommand(sessionBin, ["--agent", "codex", "--model", "requested-model", "--effort", "high", "--limen-config", "policy", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    assert.equal(launched.stdout.trim(), target);
    assert.match(launched.stderr, /limen degraded admission: exact admit returned no candidate lease/);
    assert.match(launched.stderr, /Limen governed launch unavailable \(exit=69\)/);
    await waitFor(async () => (await readFile(launches, "utf8")).trim().length > 0);
    assert.equal((await readFile(launches, "utf8")).trim().split("\n").length, 1);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session retains one governed target after post-launch completion failure", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-post-launch-complete-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), limen = join(bin, "limen"), launches = join(dir, "launches"), commands = join(dir, "limen-commands");
  const socket = `mesh-post-launch-complete-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-post-launch-complete-${process.pid}`;
  await mkdir(bin); await mkdir(agents);
  await writeFile(limen, `#!/bin/sh
printf '%s\n' "$1" >> '${commands}'
if [ "$1" = route ]; then
  echo '{"decision":"route","provider":"codex","model":"requested-model","nativeModel":"native-model","effort":"high","decisionId":"route-1","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"requested-model","nativeModel":"native-model","effort":"high","capacityCostBase":null}}}'
  exit 0
fi
if [ "$1" = complete ]; then exit 3; fi
exit 2
`);
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"
AGENT_ALIVE_PROCESS_PATTERN="^fake-codex$"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="NEVER"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN=".*"
AGENT_RESUME_CMD="fake-codex"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-codex"
AGENT_SESSION_DIR="${dir}"
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="true"
AGENT_EFFORT_ARGS=(--effort "{VALUE}")
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  const codex = join(bin, "fake-codex");
  await writeFile(codex, `#!/bin/sh
printf 'launched\n' >> '${launches}'
exit 0
`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_TMUX_SOCKET: socket, MESH_CAPACITY_STATE: join(dir, "queue.json"), AGENT_MESH_AGENTS_DIR: agents };
  try {
    const launched = await runCommand(sessionBin, ["--agent", "codex", "--profile", "implementation.spec-defined", "--limen-config", "policy", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    const outputTargets = launched.stdout.trim().split("\n");
    assert.ok(outputTargets.length > 0 && outputTargets.every(line => line === target), launched.stdout);
    assert.match(launched.stderr, /governed launch ended after target creation; retaining existing session/);
    assert.doesNotMatch(launched.stderr, /no session was launched/);
    assert.deepEqual((await readFile(commands, "utf8")).trim().split("\n"), ["route", "complete"]);
    assert.equal((await readFile(launches, "utf8")).trim().split("\n").length, 1);
    const sessions = await runCommand("tmux", ["-L", socket, "list-sessions", "-F", "#{session_name}"], env);
    assert.deepEqual(sessions.stdout.trim().split("\n").filter(name => name === target), [target]);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session force reconciliation precedes post-launch rejection", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-force-post-launch-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), limen = join(bin, "limen"), launches = join(dir, "launches"), commands = join(dir, "limen-commands");
  const state = join(dir, "queue.json"), events = `${state}.events.ndjson`;
  const socket = `mesh-force-post-launch-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-force-post-launch-${process.pid}`;
  const defer = { schemaVersion: 1, decision: "defer", retryAt: null, decisionId: "a".repeat(64), configHash: "b".repeat(64), workClass: "L2", reasons: ["over_pace"], provider: "codex", model: "requested-model", nativeModel: "native-model", effort: "high", candidate: { key: "0123456789abcdef0123456789abcdef", model: "requested-model", effort: "high", capacityCostBase: null } };
  await mkdir(bin); await mkdir(agents);
  await writeFile(limen, `#!/bin/sh
printf '%s\n' "$1" >> '${commands}'
if [ "$1" = admit ]; then
  echo '${JSON.stringify(defer)}'
  exit 75
fi
exit 2
`);
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"
AGENT_ALIVE_PROCESS_PATTERN="^fake-codex$"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="NEVER"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN=".*"
AGENT_RESUME_CMD="fake-codex"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-codex"
AGENT_SESSION_DIR="${dir}"
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="true"
AGENT_EFFORT_ARGS=(--effort "{VALUE}")
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  const codex = join(bin, "fake-codex");
  await writeFile(codex, `#!/bin/sh
printf 'launched\n' >> '${launches}'
rm -f '${events}'
mkdir '${events}'
exit 0
`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_TMUX_SOCKET: socket, MESH_CAPACITY_STATE: state, AGENT_MESH_AGENTS_DIR: agents };
  try {
    const launched = await runCommand(sessionBin, ["--agent", "codex", "--model", "requested-model", "--effort", "high", "--force", "--limen-config", "policy", "new", dir, target], env);
    assert.equal(launched.code, 0, launched.stderr);
    const outputTargets = launched.stdout.trim().split("\n");
    assert.ok(outputTargets.length > 0 && outputTargets.every(line => line === target), launched.stdout);
    assert.match(launched.stderr, /governed launch ended after target creation; retaining existing session/);
    assert.doesNotMatch(launched.stderr, /no override was launched/);
    assert.deepEqual((await readFile(commands, "utf8")).trim().split("\n"), ["admit"]);
    assert.equal((await readFile(launches, "utf8")).trim().split("\n").length, 1);
    const sessions = await runCommand("tmux", ["-L", socket, "list-sessions", "-F", "#{session_name}"], env);
    assert.deepEqual(sessions.stdout.trim().split("\n").filter(name => name === target), [target]);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session fails closed on Limen hard rejection with and without force", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-hard-reject-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), limen = join(bin, "limen"), launchArgs = join(dir, "launched");
  const socket = `mesh-hard-reject-${process.pid}-${Date.now()}`;
  await mkdir(bin); await mkdir(agents);
  await writeFile(limen, `#!/bin/sh
if [ "$1" = route ]; then echo invalid-payload; exit 0; fi
if [ "$1" = admit ]; then echo policy-rejected >&2; exit 2; fi
exit 2
`);
  const codex = join(bin, "fake-codex");
  await writeFile(codex, `#!/bin/sh
touch '${launchArgs}'
`);
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="FAKE>"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN="FAKE>"
AGENT_RESUME_CMD="fake-codex"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-codex"
AGENT_SESSION_DIR="${dir}"
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="true"
AGENT_EFFORT_ARGS=(--effort "{VALUE}")
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_TMUX_SOCKET: socket, AGENT_MESH_AGENTS_DIR: agents };
  try {
    const rejectedPayload = await runCommand(sessionBin, ["--agent", "codex", "--profile", "implementation.spec-defined", "--limen-config", "policy", "new", dir, `mesh-hard-payload-${process.pid}`], env);
    assert.equal(rejectedPayload.code, 2, rejectedPayload.stderr);
    assert.match(rejectedPayload.stderr, /no session was launched/);
    await assert.rejects(stat(launchArgs));

    const rejectedPolicy = await runCommand(sessionBin, ["--agent", "codex", "--model", "gpt-5.6-luna", "--effort", "xhigh", "--force", "--limen-config", "policy", "new", dir, `mesh-hard-policy-${process.pid}`], env);
    assert.equal(rejectedPolicy.code, 2, rejectedPolicy.stderr);
    assert.match(rejectedPolicy.stderr, /no override was launched/);
    await assert.rejects(stat(launchArgs));
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

test("post-dispatch evidence failure never converts a delivered command into a retry", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-evidence-"));
  const state = join(dir, "queue.json"), events = join(dir, "events.ndjson");
  const limen = join(dir, "fake-limen.sh"), sender = join(dir, "fake-send.sh");
  await writeFile(limen, "#!/bin/sh\nif [ \"$1\" = complete ]; then echo '{\"status\":\"completed\"}'; exit 0; fi\necho '{\"decision\":\"admit\",\"decisionId\":\"d\",\"configHash\":\"c\",\"workClass\":\"L2\",\"reasons\":[\"available\"]}'\n");
  await writeFile(sender, `#!/bin/sh\nrm '${events}'\nmkdir '${events}'\nexit 0\n`);
  await chmod(limen, 0o700); await chmod(sender, 0o700);
  const result = await run(["submit", "--state", state, "--events", events, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "one-shot", "--class", "L2", "--", sender]);
  assert.equal(result.code, 0);
  assert.match(result.stderr, /evidence unavailable after dispatch/);
});

test("uncertain post-dispatch state is quarantined and never automatically redelivered", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-uncertain-"));
  const state = join(dir, "queue.json"), lock = `${state}.lock`, marker = join(dir, "admit"), sends = join(dir, "sends.txt");
  const limen = join(dir, "fake-limen.sh"), sender = join(dir, "fake-send.sh");
  await writeFile(limen, `#!/bin/sh\nif [ "$1" = complete ]; then echo '{"status":"completed"}'; exit 0; fi\nif [ -f '${marker}' ]; then echo '{"decision":"admit","decisionId":"d","configHash":"c","workClass":"L3","reasons":["available"]}'; exit 0; fi\necho '{"decision":"defer","retryAt":0,"decisionId":"w","configHash":"c","workClass":"L3","reasons":["over_pace"]}'; exit 75\n`);
  await writeFile(sender, `#!/bin/sh\nprintf 'sent\\n' >> '${sends}'\nmkdir '${lock}'\nexit 0\n`);
  await chmod(limen, 0o700); await chmod(sender, 0o700);
  const submitted = await run(["submit", "--state", state, "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "uncertain", "--class", "L3", "--", sender]);
  assert.equal(submitted.code, 75);
  await writeFile(marker, "admit\n");
  const first = await run(["drain", "--state", state, "--now", "1"]);
  assert.equal(first.code, 1);
  assert.match(first.stdout, /dispatch_unknown/);
  await rm(lock, { recursive: true });
  const second = await run(["drain", "--state", state, "--now", "2"]);
  assert.equal(second.code, 0);
  assert.equal((await readFile(sends, "utf8")).trim().split("\n").length, 1);
  const events = await readFile(`${state}.events.ndjson`, "utf8");
  assert.match(events, /dispatch_unknown/);
});

test("invalid Limen protocol never delivers a prompt", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-"));
  const limen = join(dir, "bad-limen.sh"), sender = join(dir, "send.sh"), sent = join(dir, "sent");
  await writeFile(limen, "#!/bin/sh\necho nope\n"); await writeFile(sender, `#!/bin/sh\ntouch '${sent}'\n`);
  await chmod(limen, 0o700); await chmod(sender, 0o700);
  const result = await run(["submit", "--state", join(dir, "queue.json"), "--limen", limen, "--policy", "policy", "--provider", "codex", "--harness", "codex", "--run-id", "run-bad", "--class", "L3", "--", sender]);
  assert.equal(result.code, 2); await assert.rejects(stat(sent));
});

test("mesh send prefers the dedicated broker policy before queueing L3 work", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-policy-"));
  const config = join(dir, "config"), state = join(dir, "state"), bin = join(dir, "bin");
  const policy = join(config, "limen", "codex-broker-policy-v2.json");
  const shadowPolicy = join(config, "limen", "codex-shadow-policy-v2.json");
  const legacyPolicy = join(config, "limen", "codex-shadow-policy.json");
  const registry = join(dir, "registry.json"), limen = join(bin, "limen"), tmux = join(bin, "tmux");
  const argsFile = join(dir, "limen-args.txt");
  await mkdir(join(config, "limen"), { recursive: true });
  await mkdir(bin, { recursive: true });
  await writeFile(policy, "{}\n");
  await writeFile(shadowPolicy, "{}\n");
  await writeFile(legacyPolicy, "{}\n");
  await writeFile(registry, JSON.stringify({ agents: [{ name: "codex", agent_type: "codex", tmux_target: "mesh-codex-main", status: "online" }] }));
  await writeFile(tmux, "#!/bin/sh\nexit 0\n");
  await writeFile(limen, `#!/bin/sh\nprintf '%s\\n' "$@" > '${argsFile}'\necho '{"decision":"defer","retryAt":0,"decisionId":"defer-L3","configHash":"cfg","workClass":"L3","concurrencyTarget":0,"reasons":["over_pace"]}'\nexit 75\n`);
  await chmod(tmux, 0o700); await chmod(limen, 0o700);
  const result = await runCommand(meshSend, ["--to", "codex", "--class", "L3", "--run-id", "run-auto-policy", "--profile", "implementation.spec-defined", "background work"], {
    ...process.env,
    PATH: `${bin}:${process.env.PATH}`,
    MESH_REGISTRY: registry,
    XDG_CONFIG_HOME: config,
    XDG_STATE_HOME: state,
    LIMEN_BIN: limen,
  });
  assert.equal(result.code, 75);
  assert.match(result.stderr, /waiting_capacity/);
  assert.match(await readFile(argsFile, "utf8"), new RegExp(`--config\\n${policy.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
});

test("mesh send falls back to the additive v2 shadow policy during migration", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-policy-"));
  const config = join(dir, "config"), state = join(dir, "state"), bin = join(dir, "bin");
  const policy = join(config, "limen", "claude-shadow-policy-v2.json");
  const legacyPolicy = join(config, "limen", "claude-shadow-policy.json");
  const registry = join(dir, "registry.json"), limen = join(bin, "limen"), tmux = join(bin, "tmux");
  const argsFile = join(dir, "limen-args.txt");
  await mkdir(join(config, "limen"), { recursive: true });
  await mkdir(bin, { recursive: true });
  await writeFile(policy, "{}\n");
  await writeFile(legacyPolicy, "{}\n");
  await writeFile(registry, JSON.stringify({ agents: [{ name: "claude", agent_type: "claude", tmux_target: "mesh-claude-main", status: "online" }] }));
  await writeFile(tmux, "#!/bin/sh\nexit 0\n");
  await writeFile(limen, `#!/bin/sh\nprintf '%s\\n' "$@" > '${argsFile}'\necho '{"decision":"defer","retryAt":0,"decisionId":"defer-L2","configHash":"cfg","workClass":"L2","concurrencyTarget":0,"reasons":["over_pace"]}'\nexit 75\n`);
  await chmod(tmux, 0o700); await chmod(limen, 0o700);
  const result = await runCommand(meshSend, ["--to", "claude", "--class", "L2", "--run-id", "run-v2-shadow-policy", "--profile", "implementation.spec-defined", "background work"], {
    ...process.env,
    PATH: `${bin}:${process.env.PATH}`,
    MESH_REGISTRY: registry,
    XDG_CONFIG_HOME: config,
    XDG_STATE_HOME: state,
    LIMEN_BIN: limen,
  });
  assert.equal(result.code, 75);
  assert.match(result.stderr, /waiting_capacity/);
  assert.match(await readFile(argsFile, "utf8"), new RegExp(`--config\\n${policy.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
});

test("mesh send falls back to the legacy provider policy during migration", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-policy-"));
  const config = join(dir, "config"), state = join(dir, "state"), bin = join(dir, "bin");
  const policy = join(config, "limen", "claude-shadow-policy.json");
  const registry = join(dir, "registry.json"), limen = join(bin, "limen"), tmux = join(bin, "tmux");
  const argsFile = join(dir, "limen-args.txt");
  await mkdir(join(config, "limen"), { recursive: true });
  await mkdir(bin, { recursive: true });
  await writeFile(policy, "{}\n");
  await writeFile(registry, JSON.stringify({ agents: [{ name: "claude", agent_type: "claude", tmux_target: "mesh-claude-main", status: "online" }] }));
  await writeFile(tmux, "#!/bin/sh\nexit 0\n");
  await writeFile(limen, `#!/bin/sh\nprintf '%s\\n' "$@" > '${argsFile}'\necho '{"decision":"defer","retryAt":0,"decisionId":"defer-L2","configHash":"cfg","workClass":"L2","concurrencyTarget":0,"reasons":["over_pace"]}'\nexit 75\n`);
  await chmod(tmux, 0o700); await chmod(limen, 0o700);
  const result = await runCommand(meshSend, ["--to", "claude", "--class", "L2", "--run-id", "run-legacy-policy", "--profile", "implementation.spec-defined", "background work"], {
    ...process.env,
    PATH: `${bin}:${process.env.PATH}`,
    MESH_REGISTRY: registry,
    XDG_CONFIG_HOME: config,
    XDG_STATE_HOME: state,
    LIMEN_BIN: limen,
  });
  assert.equal(result.code, 75);
  assert.match(result.stderr, /waiting_capacity/);
  assert.match(await readFile(argsFile, "utf8"), new RegExp(`--config\\n${policy.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
});

test("the dispatcher still runs when invoked through a symlinked release path", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-capacity-symlink-"));
  try {
    const release = join(dir, "current");
    await symlink(dirname(dirname(dispatcher)), release);
    const result = await runCommand(process.execPath, [join(release, "bin", "mesh-capacity-dispatch.mjs"), "unknown-command"], process.env);
    assert.equal(result.code, 2);
    assert.match(result.stderr, /usage: mesh-capacity-dispatch\.mjs/);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("agent-session fails closed when a governed launch leaves no live target", async () => {
  const dir = await mkdtemp(join(tmpdir(), "mesh-session-no-target-"));
  const bin = join(dir, "bin"), agents = join(dir, "agents"), config = join(dir, "config");
  const limen = join(bin, "limen"), codex = join(bin, "fake-codex");
  const socket = `mesh-no-target-${process.pid}-${Date.now()}`;
  const target = `mesh-codex-no-target-${process.pid}`;
  await mkdir(bin); await mkdir(agents); await mkdir(join(config, "limen"), { recursive: true });
  await writeFile(join(config, "limen", "codex-shadow-policy-v2.json"), "{}\n");
  await writeFile(limen, `#!/bin/sh
if [ "$1" = route ]; then
  echo '{"decision":"route","provider":"codex","model":"policy-model","nativeModel":"native-model","effort":"medium","decisionId":"route-gone","configHash":"cfg","lease":{"expiresAt":999,"candidate":{"key":"0123456789abcdef0123456789abcdef","model":"policy-model","nativeModel":"native-model","effort":"medium","capacityCostBase":null}}}'
  exit 0
fi
if [ "$1" = complete ]; then echo '{"status":"completed"}'; exit 0; fi
exit 2
`);
  await writeFile(codex, "#!/bin/sh\nprintf 'FAKE>\\n'\nsleep 5\n");
  await writeFile(join(agents, "codex.conf"), `AGENT_BIN="fake-codex"
AGENT_ALIVE_PROCESS_PATTERN="^not-a-live-agent$"
AGENT_SUBMIT_KEY="Enter"
AGENT_PROMPT_CHAR="FAKE>"
AGENT_WORKING_PATTERN="WORKING"
AGENT_IDLE_PATTERN="FAKE>"
AGENT_RESUME_CMD="fake-codex"
AGENT_HAS_CWD_PICKER="false"
AGENT_PICKER_PATTERN=""
AGENT_NEW_CMD="fake-codex"
AGENT_SESSION_DIR="${dir}"
AGENT_DEFAULT_PROFILE="developer"
AGENT_SUPPORTS_MODEL="true"
AGENT_MODEL_ARGS=(--model "{VALUE}")
AGENT_MODEL_PASSTHRU_PATTERNS=()
AGENT_SUPPORTS_EFFORT="true"
AGENT_EFFORT_ARGS=(--effort "{VALUE}")
AGENT_EFFORT_PASSTHRU_PATTERNS=()
`);
  await chmod(limen, 0o700); await chmod(codex, 0o700);
  const env = { ...process.env, PATH: `${bin}:${process.env.PATH}`, LIMEN_BIN: limen, MESH_TMUX_SOCKET: socket, MESH_STRICT_READY: "1", MESH_CAPACITY_STATE: join(dir, "queue.json"), MESH_LEASE_RENEW_MS: "20", AGENT_MESH_AGENTS_DIR: agents, XDG_CONFIG_HOME: config, MESH_LAUNCH_RECORD_FILE: join(dir, "launch-events.jsonl") };
  try {
    const launched = await runCommand(sessionBin, ["--agent", "codex", "new", dir, target], env);
    assert.notEqual(launched.code, 0);
    assert.equal(launched.stdout.trim(), "");
    assert.match(launched.stderr, /governed launch reported success but target '.+' does not exist/);
  } finally {
    await runCommand("tmux", ["-L", socket, "kill-server"], env);
    await rm(dir, { recursive: true, force: true });
  }
});

function run(args) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [dispatcher, ...args], { stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "", stderr = "";
    child.stdout.on("data", chunk => { stdout += chunk; }); child.stderr.on("data", chunk => { stderr += chunk; });
    child.on("error", reject); child.on("close", code => resolve({ code, stdout, stderr }));
  });
}

function runCommand(command, args, env) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { env, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "", stderr = "";
    child.stdout.on("data", chunk => { stdout += chunk; }); child.stderr.on("data", chunk => { stderr += chunk; });
    child.on("error", reject); child.on("close", code => resolve({ code, stdout, stderr }));
  });
}

async function waitFor(check, timeoutMs = 1_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try { if (await check()) return; } catch {}
    await new Promise(resolve => setTimeout(resolve, 20));
  }
  throw new Error("timed out waiting for session lifecycle update");
}
