import { createCipheriv, createDecipheriv, createHash, randomBytes } from "node:crypto";
import { z } from "zod";
import type { MeshMcpPrincipal } from "./mesh-mcp.js";
import { MeshReadError } from "./mesh-read-error.js";

const cursorPayload = z.tuple([z.string(), z.string().optional()]);

/** The boot-local key also invalidates old cursors across gateway restarts. */
export function createPager() {
  const key = randomBytes(32);
  return (principal: MeshMcpPrincipal, path: string, query: object, token?: string) => {
    const scope = createHash("sha256").update(JSON.stringify([principal, path, query])).digest();
    let previous: z.output<typeof cursorPayload> | undefined;
    if (token !== undefined) {
      try {
        const bytes = Buffer.from(token, "base64url");
        if (bytes.length <= 28 || bytes.toString("base64url") !== token) throw new Error();
        const cipher = createDecipheriv("aes-256-gcm", key, bytes.subarray(0, 12));
        cipher.setAAD(scope);
        cipher.setAuthTag(bytes.subarray(12, 28));
        const plain = Buffer.concat([cipher.update(bytes.subarray(28)), cipher.final()]);
        previous = cursorPayload.parse(JSON.parse(plain.toString("utf8")));
      } catch {
        throw new MeshReadError("cursor_stale");
      }
    }
    return {
      position: previous?.[0],
      checkRevision(revision: string | undefined) {
        if (previous !== undefined && previous[1] !== revision) throw new MeshReadError("cursor_stale");
      },
      next(position: string | null, revision?: string): string | null {
        if (position === null) return null;
        const nonce = randomBytes(12);
        const cipher = createCipheriv("aes-256-gcm", key, nonce);
        cipher.setAAD(scope);
        const body = Buffer.concat([cipher.update(JSON.stringify(revision === undefined ? [position] : [position, revision])), cipher.final()]);
        return Buffer.concat([nonce, cipher.getAuthTag(), body]).toString("base64url");
      }
    };
  };
}
