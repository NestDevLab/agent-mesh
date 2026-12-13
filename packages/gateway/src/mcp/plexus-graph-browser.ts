import type { McpHttpHandler } from "@modelcontextprotocol/server";
import { z } from "zod";
import { requireCloudflareAccess, type CloudflareAccessRequestAuthenticator } from "./cloudflare-access.js";
import { isMeshMcpPrincipal, type MeshMcpHttpOptions } from "./mesh-mcp.js";
import { MeshReadError } from "./mesh-read-error.js";
import { assertPlexusGraphAssertion, graphChangesQuery, graphSnapshotQuery, readPlexusGraphWithAccess } from "./plexus-graph.js";

export const PLEXUS_GRAPH_PATH = "/api/plexus/v1/graph";
export const PLEXUS_GRAPH_CHANGES_PATH = `${PLEXUS_GRAPH_PATH}/changes`;

const list = z.string().transform((value, ctx) => {
  try { return JSON.parse(value) as unknown; }
  catch {
    ctx.addIssue({ code: "custom", message: "Invalid JSON selection" });
    return z.NEVER;
  }
}).optional();
const digit = (pattern: RegExp) => z.string().regex(pattern).transform(Number).optional();
const snapshotQuery = z.strictObject({
  workspace_id: z.string().optional(), refs: list, sessions: list,
  limit: digit(/^[1-9][0-9]{0,2}$/), depth: digit(/^[0-2]$/)
}).pipe(graphSnapshotQuery);
const changesQuery = z.strictObject({
  workspace_id: z.string().optional(), refs: list, cursor: z.string(), limit: digit(/^[1-9][0-9]{0,2}$/)
}).pipe(graphChangesQuery);

const errors = {
  authentication_required: [401, "Cloudflare Access authentication required."],
  denied: [403, "Read is unavailable to the authenticated principal."],
  invalid_query: [400, "Invalid Plexus browser query."],
  not_found: [404, "Route not found."],
  method_not_allowed: [405, "This route accepts GET."],
  cursor_stale: [409, "Cursor is stale or incompatible. Fetch a new graph snapshot."],
  snapshot_too_large: [422, "Graph exceeds the snapshot limit. Narrow the selection or reduce the depth."],
  rate_limited: [429, "Read rate limit exceeded."],
  unavailable: [503, "Plexus data is unavailable."]
} as const;

function json(body: object, status = 200, headers?: Record<string, string>): Response {
  return Response.json({ version: 1, ...body }, { status, headers: { "cache-control": "no-store", ...headers } });
}

function problem(code: keyof typeof errors): Response {
  const [status, message] = errors[code];
  return json({ error: { code, message } }, status, status === 405 ? { allow: "GET" } : undefined);
}

function parseQuery<S extends z.ZodType>(schema: S, url: URL): z.output<S> {
  const query = Object.fromEntries(url.searchParams);
  if (url.search.length > 8192 || Object.keys(query).length !== url.searchParams.size) {
    throw new MeshReadError("invalid_query");
  }
  const parsed = schema.safeParse(query);
  if (!parsed.success) throw new MeshReadError("invalid_query");
  return parsed.data;
}

export function createPlexusGraphBrowserHandler(
  options: MeshMcpHttpOptions,
  authenticator: CloudflareAccessRequestAuthenticator
): Pick<McpHttpHandler, "fetch"> {
  const handler = requireCloudflareAccess<Pick<McpHttpHandler, "fetch">>({
    async fetch(request, requestOptions) {
      const auth = requestOptions?.authInfo;
      const url = new URL(request.url);
      const path = url.pathname;
      try {
        assertPlexusGraphAssertion(auth);
        if (path !== PLEXUS_GRAPH_PATH && path !== PLEXUS_GRAPH_CHANGES_PATH) return problem("not_found");
        if (request.method !== "GET") return problem("method_not_allowed");
        const resolve = async () => {
          try {
            const principal = await options.resolvePrincipal(auth, request);
            if (!isMeshMcpPrincipal(principal)) throw new Error();
            return principal;
          } catch { throw new MeshReadError("denied"); }
        };
        const principal = await resolve();
        const scoped = { ...options, principal };
        const result = await readPlexusGraphWithAccess({ auth, resolvePrincipal: resolve }, principal, async () => {
          const reads = options.plexusGraphReads;
          if (reads === undefined) throw new MeshReadError("unavailable");
          return path === PLEXUS_GRAPH_PATH
            ? reads.snapshot(scoped, parseQuery(snapshotQuery, url))
            : reads.changes(scoped, parseQuery(changesQuery, url));
        });
        return json(result);
      } catch (error) {
        return problem(error instanceof MeshReadError ? error.code : "unavailable");
      }
    }
  }, authenticator);
  const fetch = handler.fetch;
  handler.fetch = async (request) => {
    const response = await fetch(request);
    return response.status === 401 ? problem("authentication_required") : response;
  };
  return handler;
}
