import { createHash } from "node:crypto";
import type { McpHttpHandler } from "@modelcontextprotocol/server";
import { z } from "zod";
import type { AgentSessionSummary } from "../adapters/agent-session-provider.js";
import { requireCloudflareAccess, type CloudflareAccessRequestAuthenticator } from "./cloudflare-access.js";
import { agentSessionGetSchema, agentSessionsListSchema, isMeshMcpPrincipal, MeshMcpFacade, type MeshMcpHttpOptions, type MeshMcpOptions } from "./mesh-mcp.js";
import { MeshReadError } from "./mesh-read-error.js";
import { assertPlexusAssertion, readPlexusWithAccess } from "./plexus-access.js";
import { createPager } from "./plexus-cursor.js";
import { graphChangesQuery, graphSnapshotQuery } from "./plexus-graph.js";
import { plexusLedgerSessionsSchema, plexusWorkItemsSchema, readPlexusLedgerSessions, readPlexusWorkItems } from "./plexus-ledger.js";

export const PLEXUS_BROWSER_PATH = "/api/plexus/v1";
const graphPath = `${PLEXUS_BROWSER_PATH}/graph`;
const graphChangesPath = `${graphPath}/changes`;
const workItemsPath = `${PLEXUS_BROWSER_PATH}/work-items`;
const ledgerSessionsPath = `${workItemsPath}/sessions`;
const sessionsPath = `${PLEXUS_BROWSER_PATH}/sessions`;
const sessionDetailPath = /^\/api\/plexus\/v1\/sessions\/([^/]+)$/;

export function isPlexusBrowserReadPath(path: string): boolean {
  return path === graphPath || path === graphChangesPath ||
    path === workItemsPath || path === ledgerSessionsPath || path === sessionsPath || sessionDetailPath.test(path);
}

const cursor = z.string().min(1).max(4096).optional();
const pageSize = (max: number, defaultSize: number) => z.string().regex(/^[1-9][0-9]{0,2}$/)
  .transform(Number).pipe(z.number().max(max)).optional().transform(value => value ?? defaultSize);
const jsonQuery = z.string().transform((value, ctx) => {
  try { return JSON.parse(value) as unknown; }
  catch {
    ctx.addIssue({ code: "custom", message: "Invalid JSON query parameter" });
    return z.NEVER;
  }
});
const workQuery = plexusWorkItemsSchema.omit({ view: true, format: true }).extend({
  filter: jsonQuery.pipe(plexusWorkItemsSchema.shape.filter).optional(),
  sort: z.string().transform(value => value.split(",")).pipe(plexusWorkItemsSchema.shape.sort.unwrap()).optional(),
  include_closed: z.enum(["true", "false"]).transform(value => value === "true").optional(),
  limit: pageSize(200, 100), cursor
}).strict();
const ledgerSessionsQuery = plexusLedgerSessionsSchema.extend({ limit: pageSize(100, 25), cursor }).strict();
const sessionListQuery = agentSessionsListSchema.extend({ limit: pageSize(100, 25), cursor }).strict();
const sessionDetailQuery = agentSessionGetSchema.omit({ session_id: true }).partial().strict();

const selection = jsonQuery.optional();
const digit = (pattern: RegExp) => z.string().regex(pattern).transform(Number).optional();
const snapshotQuery = z.strictObject({
  workspace_id: z.string().optional(), refs: selection, sessions: selection,
  limit: digit(/^[1-9][0-9]{0,2}$/), depth: digit(/^[0-2]$/)
}).pipe(graphSnapshotQuery);
const changesQuery = z.strictObject({
  workspace_id: z.string().optional(), refs: selection, cursor: z.string(), limit: digit(/^[1-9][0-9]{0,2}$/)
}).pipe(graphChangesQuery);

const workItem = z.object({
  ref: z.string(), title: z.string().nullable(), status: z.string().nullable(), state: z.string().nullable(),
  updatedAt: z.string().nullable(), due: z.string().nullable(), project: z.string().nullable(),
  projectName: z.string().nullable(), domain: z.string().nullable(), assignee: z.string().nullable(),
  priority: z.union([z.string(), z.number(), z.boolean()]).nullable(),
  size: z.union([z.string(), z.number(), z.boolean()]).nullable(), waitingOnOwner: z.boolean().nullable()
});
const ledgerSession = z.object({
  session: z.string().min(1), harness: z.string(), title: z.string().nullable(), status: z.string().nullable(),
  links: z.array(z.object({ ref: z.string(), role: z.enum(["owns", "works-on"]) }))
});

const errors = {
  authentication_required: [401, "Cloudflare Access authentication required."],
  denied: [403, "Read is unavailable to the authenticated principal."],
  invalid_query: [400, "Invalid Plexus browser query."],
  not_found: [404, "Session or route not found."],
  method_not_allowed: [405, "This route accepts GET."],
  cursor_stale: [409, "Cursor is stale or incompatible. Restart from the first page."],
  snapshot_too_large: [422, "Graph exceeds the snapshot limit. Narrow the selection or reduce the depth."],
  rate_limited: [429, "Read rate limit exceeded."],
  unavailable: [503, "Plexus data is unavailable."]
} as const;

function json(body: object, status = 200, headers?: Record<string, string>): Response {
  return Response.json({ version: 1, ...body }, { status, headers: { "cache-control": "no-store", ...headers } });
}

function problem(code: keyof typeof errors, path?: string): Response {
  const [status, defaultMessage] = errors[code];
  const message = code === "cursor_stale" && path === graphChangesPath
    ? "Cursor is stale or incompatible. Fetch a new graph snapshot." : defaultMessage;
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

function sessionView(session: AgentSessionSummary) {
  return {
    id: `${session.provider}:${session.session_id}`,
    session_id: session.session_id,
    agent_id: session.agent_id,
    provider: session.provider,
    workspace_id: session.workspace_id,
    title: session.title ?? null,
    status: session.status,
    catalog_status: session.catalog_status ?? null,
    activity_status: session.activity_status ?? null,
    updated_at: session.updated_at,
    last_activity_at: session.last_activity_at ?? null,
    archived: session.archived ?? null
  };
}

async function sessionDetail(options: MeshMcpOptions, facade: MeshMcpFacade, url: URL, segment: string) {
  const query = parseQuery(sessionDetailQuery, url);
  let id: string;
  try { id = decodeURIComponent(segment); }
  catch { throw new MeshReadError("invalid_query"); }
  const match = /^(?:(codex|claude):)?([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|(?:session|cse)_[A-Za-z0-9]+)$/.exec(id);
  const sessionId = match?.[2];
  if (!sessionId || !agentSessionGetSchema.shape.session_id.safeParse(sessionId).success) throw new MeshReadError("invalid_query");
  if (!options.principal.allowedTools.includes("mesh_agent_session_get")) throw new MeshReadError("denied");
  const provider = match[1] ?? (/^(session|cse)_/.test(sessionId) ? "claude" : undefined);
  const agents = options.agents.filter(agent => options.principal.allowedAgentIds.includes(agent.id) &&
    options.sessionRegistry?.has(agent.id) && (provider === undefined || agent.provider === provider));
  const agent = query.target_agent_id === undefined
    ? (agents.length === 1 ? agents[0] : undefined)
    : agents.find(candidate => candidate.id === query.target_agent_id);
  if (agent === undefined) {
    throw new MeshReadError(query.target_agent_id === undefined && agents.length > 1 ? "invalid_query" : "denied");
  }
  const input = { targetAgentId: agent.id, workspaceId: query.workspace_id, sessionId };
  try {
    const session = await facade.getAgentSession(input);
    let live;
    if (options.principal.allowedTools.includes("mesh_session_status")) {
      const status = await facade.getSessionStatus(input);
      live = { state: status.state, last_activity_at: status.last_activity_at, queue_length: status.queue_length };
    }
    return { session: sessionView(session), ...(live === undefined ? {} : { live }) };
  } catch (error) {
    if (error instanceof MeshReadError) throw error;
    // Provider errors can contain private paths or distinguish absent from out-of-scope sessions.
    throw new MeshReadError("not_found");
  }
}

async function readView(options: MeshMcpOptions, pageFor: ReturnType<typeof createPager>, url: URL, path: string) {
  if (path === graphPath || path === graphChangesPath) {
    const reads = options.plexusGraphReads;
    if (reads === undefined) throw new MeshReadError("unavailable");
    return path === graphPath
      ? reads.snapshot(options, parseQuery(snapshotQuery, url))
      : reads.changes(options, parseQuery(changesQuery, url));
  }
  const facade = new MeshMcpFacade(options);
  if (path === workItemsPath) {
    const { cursor, ...query } = parseQuery(workQuery, url);
    const page = pageFor(options.principal, path, query, cursor);
    const data = await readPlexusWorkItems(options, {
      ...query, cursor: page.position, view: "plexus.ledger-view/v1", format: "json"
    });
    const errors = z.array(z.object({ ref: z.string() })).parse(data.errors);
    return {
      source_schema: data.schema, items: z.array(workItem).parse(data.items),
      count: data.count, total: data.total, result_revision: data.result_revision,
      error_count: errors.length, errors: errors.slice(0, query.limit).map(({ ref }) => ({ ref, code: "source_error" })),
      next_cursor: page.next(data.next_cursor)
    };
  }
  if (path === ledgerSessionsPath) {
    const { cursor, limit, ...query } = parseQuery(ledgerSessionsQuery, url);
    const page = pageFor(options.principal, path, { ...query, limit }, cursor);
    const data = await readPlexusLedgerSessions(options, query);
    const rows = z.array(ledgerSession).parse(data.sessions.filter((row: { session?: string }) => row.session !== undefined));
    const revision = createHash("sha256").update(JSON.stringify(rows)).digest("hex");
    page.checkRevision(revision);
    const offset = Number(page.position ?? 0);
    const sessions = rows.slice(offset, offset + limit);
    const end = offset + sessions.length;
    return { ref: query.ref, sessions, next_cursor: page.next(end < rows.length ? String(end) : null, revision) };
  }
  if (path === sessionsPath) {
    const { cursor, ...query } = parseQuery(sessionListQuery, url);
    const page = pageFor(options.principal, path, query, cursor);
    const result = await facade.listAgentSessions({
      targetAgentId: query.target_agent_id, workspaceId: query.workspace_id, archive: query.archive,
      title: query.title, limit: query.limit, cursor: page.position, includeRevision: true
    });
    page.checkRevision(result.result_revision);
    if (result.sessions.length > query.limit || (result.next_cursor !== null &&
        (result.result_revision === undefined || result.next_cursor === page.position))) {
      throw new MeshReadError("unavailable");
    }
    return {
      sessions: result.sessions.map(sessionView),
      discovery_truncated: result.discovery_truncated, catalog_available: result.catalog_available,
      next_cursor: page.next(result.next_cursor, result.result_revision)
    };
  }
  return sessionDetail(options, facade, url, sessionDetailPath.exec(path)![1]!);
}

export function createPlexusBrowserHandler(
  options: MeshMcpHttpOptions,
  authenticator: CloudflareAccessRequestAuthenticator
): Pick<McpHttpHandler, "fetch"> {
  const pageFor = createPager();
  return requireCloudflareAccess<Pick<McpHttpHandler, "fetch">>({
    async fetch(request, requestOptions) {
      const auth = requestOptions?.authInfo;
      const url = new URL(request.url);
      const path = url.pathname;
      try {
        assertPlexusAssertion(auth);
        if (!isPlexusBrowserReadPath(path)) return problem("not_found");
        if (request.method !== "GET") return problem("method_not_allowed");
        const resolvePrincipal = async () => {
          try {
            const principal = await options.resolvePrincipal(auth, request);
            if (isMeshMcpPrincipal(principal)) return principal;
          } catch { /* Do not expose binding errors. */ }
          throw new MeshReadError("denied");
        };
        const principal = await resolvePrincipal();
        return await readPlexusWithAccess({ auth, resolvePrincipal }, principal, async () =>
          json(await readView({ ...options, principal }, pageFor, url, path)));
      } catch (error) {
        return problem(error instanceof MeshReadError ? error.code : "unavailable", path);
      }
    }
  }, authenticator, undefined, () => problem("authentication_required"));
}
