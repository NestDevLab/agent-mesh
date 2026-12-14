/** Read-only inventory of native Codex processes holding one thread lock. */
import { execFileSync } from "node:child_process";
import { existsSync, lstatSync, realpathSync, readdirSync, readFileSync, readlinkSync, statSync } from "node:fs";
import { basename, dirname, resolve } from "node:path";

function readLockAcl(path) {
  return execFileSync("getfacl", ["--numeric", "--omit-header", "--absolute-names", "--", path],
    { encoding: "utf8", timeout: 1000, maxBuffer: 64 * 1024 });
}

// A protected exe link falls back to argv[0], never to a command in wrapper arguments.
function isCodexProcess(procPath, argv) {
  try { return basename(readlinkSync(`${procPath}/exe`).replace(/ \(deleted\)$/, "")) === "codex"; }
  catch { return argv.length ? basename(argv[0]) === "codex" : undefined; }
}

function credentials(procPath) {
  const status = readFileSync(`${procPath}/status`, "utf8");
  const field = name => {
    const lines = status.match(new RegExp(`^${name}:[^\\n]*$`, "gm"));
    if (lines?.length !== 1) throw new Error("incomplete process credentials");
    return lines[0].slice(name.length + 1).trim();
  };
  const ids = (name, count) => {
    const text = field(name);
    if (!/^\d+(?:\s+\d+)*$/.test(text)) throw new Error("invalid process credentials");
    const values = text.split(/\s+/).map(Number);
    if (count !== undefined && values.length !== count || !values.every(Number.isSafeInteger)) throw new Error("invalid process credentials");
    return values;
  };
  const uids = ids("Uid", 4), gids = ids("Gid", 4);
  const groupText = field("Groups");
  const groups = groupText ? ids("Groups") : [];
  const caps = field("CapEff");
  if (!/^[\da-f]+$/i.test(caps)) throw new Error("invalid process capabilities");
  return { uids, groups: new Set([...gids, ...groups]), privileged: uids.includes(0) || !/^0+$/.test(caps) };
}

// Only a proven DAC denial excludes an unreadable process. ACL uncertainty stays unknown.
function cannotAccessLock(procPath, lockPath, readAcl, aclCache) {
  try {
    const identity = credentials(procPath);
    if (identity.privileged) return false;
    const actual = realpathSync(lockPath);
    const denied = (path, needed) => {
      const info = statSync(path);
      if (identity.uids.includes(info.uid)) return false;
      if ((info.mode & needed) !== 0) return false;
      const groupBits = (info.mode >> 3) & needed;
      if (groupBits === 0) return true;
      if (!aclCache.has(path)) {
        try { aclCache.set(path, readAcl(path)); } catch { aclCache.set(path, undefined); }
      }
      const acl = aclCache.get(path);
      if (typeof acl !== "string") return false;
      const entries = new Map();
      const bits = text => (text[0] === "r" ? 4 : 0) | (text[1] === "w" ? 2 : 0) | (text[2] === "x" ? 1 : 0);
      for (const raw of acl.split("\n")) {
        const line = raw.split("#", 1)[0].trim();
        if (!line || line.startsWith("default:")) continue;
        const match = /^(user|group|other|mask):([0-9]*):([r-][w-][x-])$/.exec(line);
        if (!match || ["other", "mask"].includes(match[1]) && match[2]) return false;
        const principal = match[2] ? Number(match[2]) : undefined;
        if (principal !== undefined && !Number.isSafeInteger(principal)) return false;
        const key = `${match[1]}:${principal ?? ""}`;
        if (entries.has(key)) return false;
        entries.set(key, bits(match[3]));
      }
      if (!["user:", "group:", "other:"].every(key => entries.has(key))) return false;
      const extended = [...entries.keys()].some(key => /^(?:user|group):[0-9]+$/.test(key));
      if (extended && !entries.has("mask:")) return false;
      const mask = entries.get("mask:") ?? 7;
      if (entries.get("user:") !== ((info.mode >> 6) & 7) || entries.get("other:") !== (info.mode & 7) ||
          (entries.get("mask:") ?? entries.get("group:")) !== ((info.mode >> 3) & 7)) return false;
      const allowed = uid => {
        const named = entries.get(`user:${uid}`);
        if (named !== undefined) return named & mask;
        let group = 0, matched = false;
        if (identity.groups.has(info.gid)) { group |= entries.get("group:"); matched = true; }
        for (const [key, value] of entries) {
          if (/^group:[0-9]+$/.test(key) && identity.groups.has(Number(key.slice(6)))) { group |= value; matched = true; }
        }
        return matched ? group & mask : entries.get("other:");
      };
      return identity.uids.every(uid => (allowed(uid) & needed) === 0);
    };
    for (let path = dirname(actual); ; path = dirname(path)) {
      if (denied(path, 1)) return true;
      if (path === dirname(path)) break;
    }
    // Linux permits flock on a read-only descriptor, so exclude only if neither read nor write is available.
    return denied(actual, 6);
  } catch { return false; }
}

export function inspectCodexWriters(sessionId, { procRoot = "/proc", codexHome, readAcl = readLockAcl }) {
  const writers = [], aclCache = new Map();
  let complete = true, entries, lock;
  const lockPath = resolve(codexHome, "thread-writer-locks", `${sessionId}.lock`);
  try { entries = readdirSync(procRoot, { withFileTypes: true }); }
  catch { return { writers, complete: false }; }
  try { lock = lstatSync(lockPath); }
  catch (error) { return { writers, complete: error.code === "ENOENT" }; }
  for (const entry of entries) {
    if (!entry.isDirectory() || !/^\d+$/.test(entry.name)) continue;
    const procPath = `${procRoot}/${entry.name}`;
    let argv = [];
    try { argv = readFileSync(`${procPath}/cmdline`, "utf8").split("\0").filter(Boolean); } catch { /* exe may still identify the native binary. */ }
    const codex = isCodexProcess(procPath, argv);
    if (codex === false) continue;
    let ownsLock = false, unreadable = false;
    try {
      for (const fd of readdirSync(`${procPath}/fd`)) {
        try {
          const fdPath = `${procPath}/fd/${fd}`;
          if (resolve(readlinkSync(fdPath)) === lockPath) {
            const held = statSync(fdPath);
            if (held.dev !== lock.dev || held.ino !== lock.ino) { unreadable = true; continue; }
            ownsLock = true;
            break;
          }
        } catch (error) {
          if (error.code !== "ENOENT" && error.code !== "ESRCH") unreadable = true;
        }
      }
    } catch { unreadable = true; }
    if (ownsLock && codex === undefined) unreadable = true;
    if (ownsLock && codex === true) writers.push({ pid: Number(entry.name), kind: "codex", role: codexRole(argv) });
    if (unreadable && existsSync(procPath) && !cannotAccessLock(procPath, lockPath, readAcl, aclCache)) complete = false;
  }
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
  const start = argv.findIndex(value => basename(value) === "codex");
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
