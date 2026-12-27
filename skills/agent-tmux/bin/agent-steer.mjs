#!/usr/bin/env node
import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { parseArgs } from "node:util";
import { withCodexAppServer } from "./codex-app-server.mjs";

const NO_ACTIVE_TURN = 3;
const STANDALONE_SESSION = 80;
const OWNERSHIP_UNKNOWN = 81;
const BEFORE_TURN = 82;
let turnAttempted = false;
let bounded = false;

try {
  const { values, positionals } = parseArgs({
    options: {
      agent: { type: "string" },
      message: { type: "string" },
      json: { type: "boolean", default: false },
      "delivery-timeout-ms": { type: "string" },
    },
    allowPositionals: true,
    strict: true,
  });
  if (!["codex", "claude"].includes(values.agent)) throw new Error("--agent must be codex or claude");
  if (values.agent === "claude") throw new Error("steer is unsupported for claude; no API injects into a running turn");
  const [sessionId] = positionals;
  if (positionals.length !== 1) throw new Error("expected steer <SESSION_ID> --message TEXT");
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(sessionId)) {
    throw new Error("SESSION_ID must be a complete UUID");
  }
  if (!values.message?.trim()) throw new Error("steer requires --message TEXT");
  const timeout = Number(process.env.AGENT_STEER_TIMEOUT_MS || 30000);
  if (!Number.isSafeInteger(timeout) || timeout < 1 || timeout > 600000) {
    throw new Error("AGENT_STEER_TIMEOUT_MS must be an integer from 1 to 600000");
  }
  bounded = values["delivery-timeout-ms"] !== undefined;
  const budget = Number(values["delivery-timeout-ms"] ?? timeout);
  if (!Number.isSafeInteger(budget) || budget < 1) throw new Error("invalid delivery timeout");
  const result = await steerCodex(sessionId, values.message, Math.min(timeout, budget));
  console.log(values.json ? JSON.stringify(result) : JSON.stringify(result, null, 2));
} catch (error) {
  console.error(`agent-steer: ${error.message}`);
  // Only a normal exit from this adapter can prove the write was never reached.
  process.exitCode = error.exitCode || 1;
  if (!turnAttempted && bounded &&
      ![NO_ACTIVE_TURN, STANDALONE_SESSION, OWNERSHIP_UNKNOWN].includes(process.exitCode)) {
    process.exitCode = BEFORE_TURN;
  }
}

async function steerCodex(threadId, text, timeout) {
  return withCodexAppServer({
    clientName: "agent-mesh-steer",
    timeout,
    timeoutMessage: "app-server steer call timed out; outcome unknown; inspect before retrying",
  }, async (request) => {
    const { thread } = await request("thread/read", { threadId, includeTurns: false });
    const { data } = await request("thread/turns/list", { threadId, limit: 1, sortDirection: "desc", itemsView: "notLoaded" });
    const [turn] = data;
    if (thread?.status?.type === "notLoaded" || turn?.status !== "inProgress") {
      // Disk turn history can say interrupted while a standalone CLI is busy.
      let ownership;
      try {
        const { stdout } = await promisify(execFile)(process.execPath, [
          fileURLToPath(new URL("./session-writer-status.mjs", import.meta.url)),
          "--agent", "codex", "--session", threadId, "--json", "--require-complete",
        ], { timeout, maxBuffer: 1024 * 1024 });
        ownership = JSON.parse(stdout);
      } catch (error) {
        // Strict discovery can return positive writer evidence alongside an incomplete inventory.
        if (error.code === 5) {
          try { ownership = JSON.parse(error.stdout); } catch { /* No trustworthy inventory. */ }
        }
      }
      if (Array.isArray(ownership?.writers) && ownership.writers.some(writer => writer.role === "cli")) {
        throw Object.assign(new Error("standalone session has a live local thread-lock owner; nothing was sent; send with agent-send.sh when idle, or interrupt with Escape as the agent-tmux guide explains"), { exitCode: STANDALONE_SESSION });
      }
      if (!Array.isArray(ownership?.writers) || ownership.discovery?.complete !== true) {
        throw Object.assign(new Error("session ownership is unknown; nothing was sent; inspect the local lock and process evidence, then retry after ownership can be verified"), { exitCode: OWNERSHIP_UNKNOWN });
      }
      throw Object.assign(new Error(`thread ${threadId} has no active turn; nothing was sent, use codex queue --thread ${threadId} --message <text> --resume`), { exitCode: NO_ACTIVE_TURN });
    }
    turnAttempted = true;
    const { turnId } = await request("turn/steer", {
      threadId,
      input: [{ type: "text", text, text_elements: [] }],
      expectedTurnId: turn.id,
    });
    return { agent: "codex", sessionId: threadId, status: "steered", turnId };
  });
}
