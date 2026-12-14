import { createCipheriv, createDecipheriv, createHash, randomBytes } from "node:crypto";
import type { AuthInfo, McpHttpHandler } from "@modelcontextprotocol/server";
import { z } from "zod";
import type { AgentSessionSummary } from "../adapters/agent-session-provider.js";
import { requireCloudflareAccess, type CloudflareAccessRequestAuthenticator } from "./cloudflare-access.js";
import { agentSessionGetSchema, agentSessionsListSchema, MeshMcpFacade, type MeshMcpHttpOptions, type MeshMcpOptions } from "./mesh-mcp.js";
import { MeshReadError } from "./mesh-read-error.js";
import { plexusLedgerSessionsSchema, plexusWorkItemsSchema, readPlexusLedgerSessions, readPlexusWorkItems } from "./plexus-ledger.js";

export const PLEXUS_BROWSER_PATH = "/api/plexus/v1";
const workItemsPath = `${PLEXUS_BROWSER_PATH}/work-items`;
const ledgerSessionsPath = `${workItemsPath}/sessions`;
const sessionsPath = `${PLEXUS_BROWSER_PATH}/sessions`;
const sessionDetailPath = /^\/api\/plexus\/v1\/sessions\/([^/]+)$/;

export function isPlexusBrowserReadPath(path: string): boolean {
  return path === workItemsPath || path === ledgerSessionsPath || path === sessionsPath || sessionDetailPath.test(path);
}

const cursor = z.string().min(1).max(4096).optional();
const pageSize = (max: number, defaultSize: number) => z.string().regex(/^[1-9][0-9]{0,2}$/)
  .transform(Number).pipe(z.number().max(max)).optional().transform(value => value ?? defaultSize);
const workQuery = plexusWorkItemsSchema.omit({ view: true, format: true }).extend({
  filter: z.string().transform((value, ctx) => {
    try { return JSON.parse(value) as unknown; }
    catch {
      ctx.addIssue({ code: "custom", message: "Invalid JSON filter" });
      return z.NEVER;
    }
  }).pipe(plexusWorkItemsSchema.shape.filter).optional(),
  sort: z.string().transform(value => value.split(",")).pipe(plexusWorkItemsSchema.shape.sort.unwrap()).optional(),
  include_closed: z.enum(["true", "false"]).transform(value => value === "true").optional(),
  limit: pageSize(200, 100), cursor
}).strict();
const ledgerSessionsQuery = plexusLedgerSessionsSchema.extend({ limit: pageSize(100, 25), cursor }).strict();
const sessionListQuery = agentSessionsListSchema.extend({ limit: pageSize(100, 25), cursor }).strict();
const sessionDetailQuery = agentSessionGetSchema.omit({ session_id: true }).partial().strict();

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

const cursorPayload = z.tuple([z.string(), z.string().optional()]);

/** The boot-local key also invalidates old cursors across gateway restarts. */
function createPager() {
  const key = randomBytes(32);
  return (principal: MeshMcpOptions["principal"], path: string, query: object, token?: string) => {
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

function expired(auth: AuthInfo): boolean {
  return typeof auth.expiresAt !== "number" || !Number.isFinite(auth.expiresAt) || auth.expiresAt <= Date.now() / 1000;
}

export function createPlexusBrowserHandler(
  options: MeshMcpHttpOptions,
  authenticator: CloudflareAccessRequestAuthenticator
): Pick<McpHttpHandler, "fetch"> {
  const pageFor = createPager();
  const handler = requireCloudflareAccess<Pick<McpHttpHandler, "fetch">>({
    async fetch(request, requestOptions) {
      const auth = requestOptions?.authInfo;
      if (auth === undefined || expired(auth)) return problem("authentication_required");
      const url = new URL(request.url);
      const path = url.pathname;
      if (!isPlexusBrowserReadPath(path)) return problem("not_found");
      if (request.method !== "GET") return problem("method_not_allowed");
      const resolve = async () => {
        try { return await options.resolvePrincipal(auth, request); }
        catch { throw new MeshReadError("denied"); }
      };
      try {
        const principal = await resolve();
        const admitted = JSON.stringify(principal);
        const scoped = { ...options, principal };
        let response: Response;
        try { response = json(await readView(scoped, pageFor, url, path)); }
        catch (error) { response = problem(error instanceof MeshReadError ? error.code : "unavailable"); }
        if (expired(auth)) return problem("authentication_required");
        if (JSON.stringify(await resolve()) !== admitted) return problem("denied");
        if (expired(auth)) return problem("authentication_required");
        return response;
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
