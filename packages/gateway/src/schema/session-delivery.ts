export const SESSION_DELIVERY_STATES = ["accepted", "queued", "delivered", "read", "refused", "unknown"] as const;
export type SessionDeliveryState = typeof SESSION_DELIVERY_STATES[number];

export interface SessionDelivery {
  state: SessionDeliveryState;
  reason_code: string;
  attempted: boolean | "unknown";
  retryable: boolean;
  timestamp: string;
  evidence_kind: string;
  diagnostic?: { exit_code: number; error_class: string };
}

export function sessionDelivery(state: SessionDeliveryState, reason_code: string,
  attempted: SessionDelivery["attempted"], retryable = false, evidence_kind = "transport_receipt",
  timestamp = new Date().toISOString()): SessionDelivery {
  return { state, reason_code, attempted, retryable, timestamp, evidence_kind };
}

export function isSessionDelivery(value: unknown): value is SessionDelivery {
  if (typeof value !== "object" || value === null) return false;
  const d = value as SessionDelivery;
  return SESSION_DELIVERY_STATES.includes(d.state) && /^[a-z][a-z0-9_]{0,63}$/.test(d.reason_code) &&
    [true, false, "unknown"].includes(d.attempted) && typeof d.retryable === "boolean" &&
    typeof d.timestamp === "string" && Number.isFinite(Date.parse(d.timestamp)) &&
    /^[a-z][a-z0-9_]{0,63}$/.test(d.evidence_kind) &&
    (d.diagnostic === undefined || (Number.isInteger(d.diagnostic.exit_code) &&
      ["TypeError", "RangeError", "SyntaxError", "ReferenceError", "URIError", "EvalError", "Error", "RuntimeError", "ProcessError"].includes(d.diagnostic.error_class)));
}

export function deliveryAdvances(from: SessionDeliveryState, to: SessionDeliveryState): boolean {
  const transitions: Record<SessionDeliveryState, readonly SessionDeliveryState[]> = {
    accepted: ["accepted", "queued", "delivered", "read", "refused", "unknown"],
    queued: ["queued", "delivered", "read", "refused", "unknown"],
    unknown: ["unknown", "queued", "delivered", "read", "refused"],
    delivered: ["delivered", "read"], read: ["read"], refused: ["refused"]
  };
  return transitions[from].includes(to);
}
