import { createHmac, randomBytes } from "node:crypto";
import type { AuthInfo, McpServer } from "@modelcontextprotocol/server";
import { z } from "zod";
import { validItemRef } from "./item-ref.js";
import { MeshReadError } from "./mesh-read-error.js";
import type { MeshMcpOptions, MeshMcpPrincipal } from "./mesh-mcp.js";
import { createPager } from "./plexus-cursor.js";
import { PLEXUS_GRAPH_TOOLS, validLedgerReadGrants } from "./plexus-ledger.js";
type GraphTool = (typeof PLEXUS_GRAPH_TOOLS)[number];
export type GraphOperation = "subgraph" | "changes";
export type ExactGraphScope = {
  exact: { refs: readonly string[]; sessions: readonly string[]; domains: readonly string[] };
  handleKey: string;
};

export interface PlexusGraphReader {
  readGraph(operation: GraphOperation, input: object, scope: ExactGraphScope): Promise<unknown>;
}

export interface PlexusGraphAccess {
  auth: AuthInfo;
  resolvePrincipal: () => MeshMcpPrincipal | Promise<MeshMcpPrincipal>;
}

export function assertPlexusGraphAssertion(auth: AuthInfo | undefined): asserts auth is AuthInfo {
  if (auth?.extra?.cloudflareAccessAlgorithm !== "RS256" ||
      typeof auth.expiresAt !== "number" || !Number.isFinite(auth.expiresAt) || auth.expiresAt <= Date.now() / 1000) {
    throw new MeshReadError("authentication_required");
  }
}

export async function readPlexusGraphWithAccess<T>(
  access: PlexusGraphAccess, principal: MeshMcpPrincipal, read: () => Promise<T>
): Promise<T> {
  assertPlexusGraphAssertion(access.auth);
  const admitted = JSON.stringify(principal);
  try {
    return await read();
  } finally {
    assertPlexusGraphAssertion(access.auth);
    let current: MeshMcpPrincipal;
    try { current = await access.resolvePrincipal(); }
    catch { throw new MeshReadError("denied"); }
    if (JSON.stringify(current) !== admitted) throw new MeshReadError("denied");
    assertPlexusGraphAssertion(access.auth);
  }
}

const identifier = z.string().min(1).max(320);
const sessionId = z.string().regex(/^(?:(?:codex|claude):[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|claude-cloud:[a-z][a-z0-9-]{0,63}:(?:session|cse)_[A-Za-z0-9]{1,128})$/);
const refId = z.string().refine(validItemRef);
const selection = {
  workspace_id: z.string().min(1).max(128).optional(),
  refs: z.array(refId).min(1).max(20).optional()
};
const limit = z.number().int().min(1).max(200).default(100);
const depth = z.number().int().min(0).max(2).default(1);
export const graphSnapshotQuery = z.strictObject({
  ...selection, sessions: z.array(sessionId).min(1).max(20).optional(), limit, depth
}).refine(value => value.refs !== undefined || value.sessions !== undefined);
export const graphChangesQuery = z.strictObject({
  ...selection, cursor: z.string().min(1).max(4096), limit
});

const sourceCursor = z.string().min(1).max(2048);
const title = z.string().transform(value => value.slice(0, 512));
const sessionSummary = z.object({
  sessionId, harness: identifier, title: title.optional(), status: identifier.nullable().optional(),
  attention: identifier.nullable().optional(), lastSeenAt: identifier.nullable().optional()
});
const edge = z.object({ id: identifier, from: sessionId, to: sessionId, type: identifier });
const snapshot = z.object({
  cursor: sourceCursor,
  sessions: z.array(sessionSummary),
  ledgers: z.array(z.object({ ref: refId, title: title.optional() })),
  links: z.array(z.object({
    id: identifier, session: sessionId, ref: refId, role: identifier, since: identifier
  })),
  edges: z.array(edge)
});
const eventFields = { eventId: z.string().min(1).max(1024), seq: z.number().int().positive(), at: identifier };
const event = z.discriminatedUnion("type", [
  z.object({ ...eventFields, type: z.literal("snapshot.invalidated") }),
  z.object({ ...eventFields, type: z.enum(["session.created", "session.updated", "session.removed", "session.ended"]), session: sessionId }),
  z.object({ ...eventFields, type: z.literal("session.state_changed"), session: sessionId, status: identifier, attention: identifier.nullable() }),
  z.object({ ...eventFields, type: z.literal("resume.changed"), session: sessionId, resumable: z.boolean().nullable() }),
  z.object({ ...eventFields, type: z.literal("session.renewed"), from: sessionId, to: sessionId }),
  z.object({ ...eventFields, type: z.enum(["edge.added", "edge.ended"]), edgeId: identifier, kind: identifier,
    from: sessionId, to: z.union([sessionId, refId]), ref: refId.optional() })
]);
const changes = z.object({ reset: z.boolean(), events: z.array(event), cursor: sourceCursor });

const normalize = (refs: string[] | undefined) => refs === undefined ? undefined : [...new Set(refs)].sort();

export class PlexusGraphReads {
  private readonly pageFor = createPager();
  private readonly handleKey = randomBytes(32);
  private readonly reader: PlexusGraphReader;

  constructor(reader: PlexusGraphReader) {
    this.reader = reader;
  }

  async snapshot(options: MeshMcpOptions, input: z.output<typeof graphSnapshotQuery>) {
    const { refs, workspace, scope } = this.admit(options, PLEXUS_GRAPH_TOOLS[0], input);
    const page = this.pageFor(options.principal, PLEXUS_GRAPH_TOOLS[1], { workspace, refs });
    const data = await this.reader.readGraph("subgraph", {
      refs, sessions: input.sessions, depth: input.depth, limit: input.limit, includeCursor: true
    }, scope);
    if (z.object({ tooLarge: z.literal(true) }).safeParse(data).success) throw new MeshReadError("snapshot_too_large");
    const { cursor, ...view } = snapshot.parse(data);
    if (view.sessions.length + view.ledgers.length + view.links.length + view.edges.length > input.limit) {
      throw new MeshReadError("snapshot_too_large");
    }
    return { version: 1, ...view, next_cursor: page.next(cursor) };
  }

  async changes(options: MeshMcpOptions, input: z.output<typeof graphChangesQuery>) {
    const { refs, workspace, scope } = this.admit(options, PLEXUS_GRAPH_TOOLS[1], input);
    const page = this.pageFor(options.principal, PLEXUS_GRAPH_TOOLS[1], { workspace, refs }, input.cursor);
    const data = changes.parse(await this.reader.readGraph("changes", {
      sinceCursor: page.position, refs, limit: input.limit
    }, scope));
    if (data.reset) throw new MeshReadError("cursor_stale");
    if (data.events.length > input.limit || (data.events.length > 0 && data.cursor === page.position)) {
      throw new MeshReadError("unavailable");
    }
    return { version: 1, events: data.events,
      next_cursor: data.events.length === 0 ? input.cursor : page.next(data.cursor) };
  }

  private admit(options: MeshMcpOptions, tool: GraphTool, input: z.output<typeof graphSnapshotQuery> | z.output<typeof graphChangesQuery>) {
    const { principal, rateLimiter } = options;
    if (!principal.allowedTools.includes(tool) ||
      (principal.kind === "service" && principal.plexusLedgerReadDelegate !== true)) throw new MeshReadError("denied");
    const grants = principal.ledgerReadGrants;
    if (!validLedgerReadGrants(grants, principal.allowedWorkspaceIds)) throw new MeshReadError("denied");
    const workspace = input.workspace_id ?? (grants.length === 1 ? grants[0]?.workspace_id : undefined);
    const grant = grants.find(value => value.workspace_id === workspace);
    if (grant === undefined) throw new MeshReadError("denied");
    if (!rateLimiter.consume(principal.id, tool)) throw new MeshReadError("rate_limited");
    return {
      refs: normalize(input.refs), workspace,
      scope: {
        exact: { refs: grant.ledger_refs, sessions: grant.session_ids, domains: principal.allowedDomainIds },
        handleKey: createHmac("sha256", this.handleKey).update(JSON.stringify([principal.id, grant.workspace_id])).digest("hex")
      }
    };
  }
}

export function registerPlexusGraphTools(server: McpServer, options: MeshMcpOptions): void {
  const { plexusGraphReads: reads, plexusGraphAccess: access, principal } = options;
  if (reads === undefined || access === undefined) return;
  const [snapshotTool, changesTool] = PLEXUS_GRAPH_TOOLS;
  const annotations = { readOnlyHint: true, destructiveHint: false, openWorldHint: false };
  if (options.principal.allowedTools.includes(snapshotTool)) server.registerTool(snapshotTool, {
    description: "Read a bounded Plexus subgraph and start a scoped change cursor.",
    annotations, inputSchema: graphSnapshotQuery
  }, input => graphResult(() => readPlexusGraphWithAccess(access, principal, () => reads.snapshot(options, input))));
  if (options.principal.allowedTools.includes(changesTool)) server.registerTool(changesTool, {
    description: "Read authorized Plexus graph changes using the opaque cursor from a scoped snapshot.",
    annotations, inputSchema: graphChangesQuery
  }, input => graphResult(() => readPlexusGraphWithAccess(access, principal, () => reads.changes(options, input))));
}

async function graphResult(read: () => Promise<object>) {
  try {
    const data = await read();
    return { content: [{ type: "text" as const, text: JSON.stringify(data) }], structuredContent: data as Record<string, unknown> };
  } catch (error) {
    const code = error instanceof MeshReadError ? error.code : "unavailable";
    return { isError: true as const, content: [{ type: "text" as const, text: code }] };
  }
}
