import { isSessionDelivery, sessionDelivery, type SessionDelivery } from "../schema/session-delivery.js";
import type { MeshTaskArtifact } from "./mesh-task-store.js";

export interface TaskOutcome {
  status: "completed" | "failed";
  delivery: SessionDelivery;
  text?: string;
  artifacts?: readonly MeshTaskArtifact[];
  error?: { code: string; message: string };
  sessionId?: string;
  pendingResult?: boolean;
}

const MESSAGES: Record<string, string> = {
  result_no_output: "Agent produced no textual result.",
  result_uncorrelated: "Agent output was produced but did not match the task correlation ID.",
  result_parsing_failure: "Agent output was correlated but could not be parsed.",
  result_timeout: "Agent result collection timed out.",
  result_too_large: "Agent result exceeds the MCP task result limit.",
  fresh_session_unsupported: "The agent provider does not support fresh session creation.",
  fresh_session_workspace_unauthorized: "Fresh session creation is not configured for the task workspace.",
  fresh_session_create_failed: "The provider session could not be created; no other session was used.",
  delivery_uncertain: "Delivery is uncertain. Do not resend; this task will not retry the attempt."
};
const ERRORS = new Set([...Object.keys(MESSAGES), "transport_failure", "workspace_worker_unavailable", "workspace_write_denied", "worker_response_uncorrelated", "worker_execution_failed", "agent_execution_failed"]);
const NATIVE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** A caller must establish correlation before classifying a durable record. No I/O or clock reads. */
export function taskOutcome(record: Record<string, unknown>): TaskOutcome {
  const receipt = isSessionDelivery(record.delivery) ? record.delivery : undefined;
  const typed = receipt !== undefined;
  const stamp = typeof record.timestamp === "string" && Number.isFinite(Date.parse(record.timestamp)) ? record.timestamp
    : receipt !== undefined ? receipt.timestamp : "1970-01-01T00:00:00.000Z";
  let delivery: SessionDelivery = receipt !== undefined ? receipt
    : record.status === "delivered" || record.status === "read" ? sessionDelivery("delivered", "transport_delivered", true, false, "transport_receipt", stamp)
    : record.status === "queued" || record.status === "waiting_capacity" ? sessionDelivery("queued", "transport_queued", false, false, "transport_receipt", stamp)
    : ["stubbed", "expired", "refused"].includes(String(record.status)) ? sessionDelivery("refused", "transport_unavailable", false, false, "transport_receipt", stamp)
    : sessionDelivery("unknown", record.interrupted ? "executor_interrupted" : "transport_failure", "unknown", false, "transport_receipt", stamp);
  const native = typeof record.native_id === "string" && NATIVE_ID.test(record.native_id) ? { sessionId: record.native_id } : {};
  const fail = (code: string, message?: string, pendingResult = false): TaskOutcome => {
    let detail = message ?? MESSAGES[code] ?? code;
    if (code === "result_timeout" && !/do not resend/i.test(detail)) detail += " Do not resend; delivery evidence is retained.";
    return { status: "failed", delivery, error: { code, message: detail }, ...native, ...(pendingResult ? { pendingResult: true } : {}) };
  };
  const error = typeof record.error === "string" && !record.error.startsWith("delivery_receipt_only:") ? record.error : undefined;
  const candidate = record.result_error_code ?? record.error_code ?? (error === undefined ? undefined : error.split(":")[0]);
  if (typeof candidate === "string" && candidate !== "delivery_receipt_only") return fail(ERRORS.has(candidate) ? candidate : "agent_execution_failed", typeof record.result_error === "string" ? record.result_error : error);
  if (typeof record.reason === "string" && record.reason.startsWith("fresh_session_") && ERRORS.has(record.reason)) return fail(record.reason);
  if (delivery.state === "refused") return fail("transport_failure", delivery.reason_code === "bridge_version_mismatch"
    ? "Native bridge version mismatch. Install the gateway and configured bridge from the same release; --receipt-exit-code is required."
    : delivery.reason_code);
  if (typeof record.reply === "string" && record.reply.trim()) {
    if (record.reply.length > 131_072) return fail("result_too_large");
    if (delivery.state !== "read") delivery = { ...delivery, state: "read", reason_code: "correlated_result", attempted: true, retryable: false, timestamp: stamp, evidence_kind: "correlated_processing" };
    return { status: "completed", delivery, text: record.reply, artifacts: (record.artifacts as readonly MeshTaskArtifact[] | undefined) ?? [], ...native };
  }
  if (delivery.state === "queued" || delivery.state === "accepted" && delivery.evidence_kind !== "gateway_admission") {
    return { status: "completed", delivery, text: `Request ${delivery.state} (${delivery.reason_code}); no reply comes back through this task. Do not resend.`, artifacts: [], ...native };
  }
  if (delivery.state === "delivered" || delivery.state === "read") return fail(typeof record.reply === "string" ? "result_no_output" : "result_timeout", undefined, true);
  if (record.status === "failed" && !typed) return fail("transport_failure", "Agent transport did not deliver the request: failed.");
  if (delivery.state === "accepted") delivery = sessionDelivery("unknown", record.interrupted ? "executor_interrupted" : "execution_uncertain", "unknown", false, "transport_receipt", stamp);
  return fail("delivery_uncertain");
}
