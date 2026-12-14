/** Read-only thread lock ownership in the observer's Linux PID namespace. */
import { readFileSync, readdirSync, statSync } from "node:fs";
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

function processStart(pid, procRoot) {
  const text = readFileSync(`${procRoot}/${pid}/stat`, "utf8");
  const end = text.lastIndexOf(")");
  if (!text.startsWith(`${pid} (`) || end < 0) throw new Error("invalid process stat");
  const fields = text.slice(end + 1).trim().split(/\s+/);
  if (!/^[1-9]\d*$/.test(fields[19] ?? "") || fields[0] === "Z" || fields[0] === "X") {
    throw new Error("unknown process identity");
  }
  return fields[19];
}

function holdsDescriptor(pid, procRoot, key) {
  const directory = `${procRoot}/${pid}/fd`;
  for (const fd of readdirSync(directory)) {
    if (!/^\d+$/.test(fd)) continue;
    try {
      if (identity(statSync(`${directory}/${fd}`, { bigint: true })) === key) return true;
    } catch { /* Vanished or inaccessible descriptors cannot prove ownership. */ }
  }
  return false;
}

export function inspectCodexWriters(sessionId, { procRoot = "/proc", codexHome }) {
  const writers = [];
  const lockPath = resolve(codexHome, "thread-writer-locks", `${sessionId}.lock`);
  let lock;
  try { lock = statSync(lockPath, { bigint: true }); }
  catch (error) { if (error.code !== "ENOENT") return { writers, complete: false }; }
  let table;
  try { table = parseLocks(readFileSync(`${procRoot}/locks`, "utf8")); }
  catch { return { writers, complete: false }; }
  if (!lock) {
    try { statSync(lockPath, { bigint: true }); }
    catch (error) { return { writers, complete: error.code === "ENOENT" }; }
    return { writers, complete: false };
  }
  if (!lock.isFile()) return { writers, complete: false };
  let holders;
  try {
    const key = identity(lock);
    holders = table.filter(entry => !entry.waiting && entry.identity === key);
  } catch { return { writers, complete: false }; }
  // Unlisted inherited locks remain Codex's responsibility at resume time.
  let complete = true;
  for (const pid of new Set(holders.map(entry => entry.pid))) {
    try {
      if (!Number.isSafeInteger(pid) || pid <= 0) throw new Error("unknown lock holder");
      const before = processStart(pid, procRoot);
      const command = readFileSync(`${procRoot}/${pid}/cmdline`, "utf8");
      if (!command.endsWith("\0") || command[0] === "\0") throw new Error("unreadable holder command");
      const argv = command.split("\0").filter(Boolean);
      if (!argv.length) throw new Error("empty holder command");
      const exclusiveFlock = holders.some(entry => entry.pid === pid && entry.type === "FLOCK" && entry.access === "WRITE");
      const role = exclusiveFlock ? codexRole(argv) : "cli";
      if (role === "app-server" && !holdsDescriptor(pid, procRoot, identity(lock))) {
        throw new Error("app-server no longer holds the selected lock descriptor");
      }
      if (processStart(pid, procRoot) !== before) throw new Error("process identity changed");
      writers.push({ pid, kind: "codex", role });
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
