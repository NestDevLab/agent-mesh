/** Read-only thread lock ownership in the observer's Linux PID namespace. */
import { readFileSync, statSync } from "node:fs";
import { basename, resolve } from "node:path";

function identity(lock) {
  // Linux dev_t uses split major/minor fields; /proc/locks prints each in hex.
  const major = ((lock.dev >> 8n) & 0xfffn) | ((lock.dev >> 32n) & 0xfffff000n);
  const minor = (lock.dev & 0xffn) | ((lock.dev >> 12n) & 0xffffff00n);
  return `${major}:${minor}:${lock.ino}`;
}

function parseLocks(text) {
  return text.split("\n").filter(line => line.trim()).map(line => {
    const match = /^\d+:\s+(?:(->)\s+)?(POSIX|FLOCK|OFDLCK|LEASE)\s+(?:ADVISORY|MANDATORY|ACTIVE|BREAKING|BREAKER)\s+(READ|WRITE|UNLCK)\s+(-?\d+)\s+([\da-f]+):([\da-f]+):(\d+)\s+\d+\s+(?:EOF|\d+)\s*$/i.exec(line);
    if (!match) throw new Error("unparseable kernel lock table");
    return { waiting: Boolean(match[1]), type: match[2].toUpperCase(), access: match[3].toUpperCase(), pid: Number(match[4]),
      identity: `${BigInt(`0x${match[5]}`)}:${BigInt(`0x${match[6]}`)}:${BigInt(match[7])}` };
  });
}

export function inspectCodexWriters(sessionId, { procRoot = "/proc", codexHome }) {
  const writers = [];
  const lockPath = resolve(codexHome, "thread-writer-locks", `${sessionId}.lock`);
  let lock;
  try { lock = statSync(lockPath, { bigint: true }); }
  catch (error) { return { writers, complete: error.code === "ENOENT" }; }
  if (!lock.isFile()) return { writers, complete: false };
  let holders;
  try {
    const key = identity(lock);
    holders = parseLocks(readFileSync(`${procRoot}/locks`, "utf8"))
      .filter(entry => !entry.waiting && entry.identity === key);
  } catch { return { writers, complete: false }; }
  // An inherited flock can remain held after its recorded PID vanishes from this view.
  let complete = holders.length > 0;
  for (const pid of new Set(holders.map(entry => entry.pid))) {
    try {
      if (!Number.isSafeInteger(pid) || pid <= 0) throw new Error("unknown lock holder");
      const command = readFileSync(`${procRoot}/${pid}/cmdline`, "utf8");
      if (!command.endsWith("\0") || command[0] === "\0") throw new Error("unreadable holder command");
      const argv = command.split("\0").filter(Boolean);
      if (!argv.length) throw new Error("empty holder command");
      const exclusiveFlock = holders.some(entry => entry.pid === pid && entry.type === "FLOCK" && entry.access === "WRITE");
      writers.push({ pid, kind: "codex", role: exclusiveFlock ? codexRole(argv) : "cli" });
    } catch {
      // A flock can outlive its listed PID when a child inherits the descriptor.
      complete = false;
    }
  }
  try {
    if (identity(statSync(lockPath, { bigint: true })) !== identity(lock)) return { writers: [], complete: false };
  } catch { return { writers: [], complete: false }; }
  return { writers: writers.sort((left, right) => left.pid - right.pid), complete };
}

function codexRole(argv) {
  const valueOptions = new Set([
    "-c", "--config", "-m", "--model", "-p", "--profile", "-C", "--cd", "-s", "--sandbox",
    "-a", "--ask-for-approval", "-i", "--image", "--remote", "--enable", "--disable", "--local-provider",
  ]);
  const flagOptions = new Set([
    "--oss", "--search", "--full-auto", "--dangerously-bypass-approvals-and-sandbox", "--no-alt-screen",
  ]);
  const start = basename(argv[0]) === "codex" ? 0
    : /^(?:node|nodejs)$/.test(basename(argv[0])) && basename(argv[1] ?? "") === "codex" ? 1 : -1;
  if (start < 0) return "cli";
  for (let i = start + 1; i < argv.length; i++) {
    const token = argv[i];
    if (token === "--") return "cli";
    if (valueOptions.has(token)) { i++; continue; }
    if (token.startsWith("--") && token.includes("=") && valueOptions.has(token.split("=", 1)[0])) continue;
    if (flagOptions.has(token)) continue;
    if (token.startsWith("-")) return "cli";
    return token === "app-server" ? "app-server" : "cli";
  }
  return "cli";
}
