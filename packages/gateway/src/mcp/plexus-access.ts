import type { AuthInfo } from "@modelcontextprotocol/server";
import type { MeshMcpPrincipal } from "./mesh-mcp.js";
import { MeshReadError } from "./mesh-read-error.js";

export interface PlexusReadAccess {
  auth: AuthInfo;
  resolvePrincipal: () => MeshMcpPrincipal | Promise<MeshMcpPrincipal>;
}

export function assertPlexusAssertion(auth: AuthInfo | undefined): asserts auth is AuthInfo {
  if (auth?.extra?.cloudflareAccessAlgorithm !== "RS256" ||
      typeof auth.expiresAt !== "number" || !Number.isFinite(auth.expiresAt) || auth.expiresAt <= Date.now() / 1000) {
    throw new MeshReadError("authentication_required");
  }
}

export async function readPlexusWithAccess<T>(
  access: PlexusReadAccess, principal: MeshMcpPrincipal, read: () => Promise<T>
): Promise<T> {
  assertPlexusAssertion(access.auth);
  const admitted = JSON.stringify(principal);
  try {
    return await read();
  } finally {
    assertPlexusAssertion(access.auth);
    let current: MeshMcpPrincipal;
    try { current = await access.resolvePrincipal(); }
    catch { throw new MeshReadError("denied"); }
    if (JSON.stringify(current) !== admitted) throw new MeshReadError("denied");
    assertPlexusAssertion(access.auth);
  }
}
