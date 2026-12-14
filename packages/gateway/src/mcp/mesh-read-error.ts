type MeshReadErrorCode = "authentication_required" | "denied" | "invalid_query" | "rate_limited" | "cursor_stale" | "unavailable" | "not_found" | "snapshot_too_large";

export class MeshReadError extends Error {
  readonly code: MeshReadErrorCode;

  constructor(code: MeshReadErrorCode, message: string = code) {
    super(message);
    this.code = code;
  }
}
