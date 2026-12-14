import { SessionSelectorError } from "../adapters/agent-session-provider.js";
import { sessionDelivery, isSessionDelivery, type SessionDelivery } from "../schema/session-delivery.js";
import { MeshReadError } from "./mesh-read-error.js";
import { isPlexusServicePrincipal, PLEXUS_GRAPH_TOOLS, registerPlexusLedgerTools, type LedgerReadGrant, type PlexusLedgerReader } from "./plexus-ledger.js";
import type { PlexusReadAccess } from "./plexus-access.js";
import { registerPlexusGraphTools, type PlexusGraphReads } from "./plexus-graph.js";
import type { WorkspaceWorkerRouter } from "./workspace-worker.js";
import { randomUUID } from "crypto";
import {
  McpServer,
  createMcpHandler,
  type AuthInfo,
  type McpHttpHandler
} from "@modelcontextprotocol/server";
import { z } from "zod";

import type { DeliveryRecord } from "../schema/delivery.js";
import type { AuditEvent, AuditFilter } from "../schema/audit.js";
import type { AgentMessageEnvelopeV1 } from "../schema/envelope.js";
import type { SubmitEnvelopeResult } from "../core/gateway-service.js";
import type {
  AgentSessionPage,
  AgentSessionRegistry,
  AgentSessionSummary,
  AgentSessionSearchPage,
  AgentTranscriptPage
} from "../adapters/agent-session-provider.js";

import type { AgentSessionLiveStatus, SessionAccessProfile } from "../adapters/agent-session-provider.js";
import { MeshTaskCoordinator } from "./mesh-task-coordinator.js";
import type { MeshTaskRecord } from "./mesh-task-store.js";

const MAX_IDENTIFIER_LENGTH = 128;
const MAX_MESSAGE_LENGTH = 16_384;
const MAX_IDEMPOTENCY_KEY_LENGTH = 256;
const MAX_LABEL_LENGTH = 64;

export const MESH_MCP_TOOLS = [
  "mesh_plexus_work_items",
  "mesh_plexus_ledger_sessions",
  ...PLEXUS_GRAPH_TOOLS,
  "mesh_list_agents",
  "mesh_send",
  "mesh_delivery_status",
  "mesh_call",
  "mesh_submit",
  "mesh_task_get",
  "mesh_task_cancel",
  "mesh_thread_get",
  "mesh_agent_sessions_list",
  "mesh_agent_session_create",
  "mesh_agent_session_get",
  "mesh_session_status",
  "mesh_agent_sessions_search",
  "mesh_agent_session_transcript"
] as const;

export type MeshMcpTool = (typeof MESH_MCP_TOOLS)[number];

/**
 * The narrow gateway surface the MCP ingress needs. Keeping this separate from
 * the host binding lets a deployment select its own transport and policy.
 */
export interface MeshMcpGateway {
  submitEnvelope(input: unknown): Promise<SubmitEnvelopeResult>;
  getEnvelope(messageId: string): Promise<AgentMessageEnvelopeV1 | undefined>;
  getDelivery(messageId: string): Promise<DeliveryRecord[]>;
  listAudit(filter?: AuditFilter): Promise<AuditEvent[]>;
}

export interface MeshMcpAgent {
  id: string;
  name: string;
  provider: "codex" | "claude" | "other";
  capabilities?: string[];
}

export interface MeshMcpOptions {
  gateway: MeshMcpGateway;
  plexusLedgerReader?: PlexusLedgerReader;
  plexusGraphReads?: PlexusGraphReads;
  plexusGraphAccess?: PlexusReadAccess;
  /** Verified, request-scoped identity. Never derive this from MCP arguments. */
  principal: MeshMcpPrincipal;
  /** Explicit allow-list supplied by the deployment, never inferred from a model name. */
  agents: readonly MeshMcpAgent[];
  rateLimiter: MeshMcpRateLimiter;
  taskCoordinator?: MeshTaskCoordinator;
  sessionRegistry?: AgentSessionRegistry;
  workspaceWorkers?: WorkspaceWorkerRouter;
  /** Agents mesh_send can reach. Absent means every exposed agent, for deployments without a real transport. */
  meshSendTargets?: ReadonlySet<string>;
  now?: () => Date;
}

export interface MeshMcpPrincipal {
  /** Non-reusable server-owned authorization generation, when required by a profile. */
  authorizationRevision?: number;
  /** Opaque identity used for audit and rate limiting; do not use an email address. */
  id: string;
  kind: "user" | "service";
  requesterId: string;
  allowedTools: readonly MeshMcpTool[];
  allowedAgentIds: readonly string[];
  allowedWorkspaceIds: readonly string[];
  allowedDomainIds: readonly string[];
  ledgerReadGrants?: readonly LedgerReadGrant[];
  /** Server-verified owner role; never accepted from tool arguments or graph links. */
  plexusLedgerOwner?: boolean;
  /** Server-verified service binding; permits only explicitly granted scoped Plexus reads. */
  plexusLedgerReadDelegate?: true;
}

export interface MeshMcpRateLimiter {
  consume(principalId: string, tool: MeshMcpTool): boolean;
}

export interface MeshMcpHttpOptions extends Omit<MeshMcpOptions, "principal" | "plexusGraphAccess"> {
  resolvePrincipal(
    authInfo: AuthInfo,
    request: Request
  ): MeshMcpPrincipal | Promise<MeshMcpPrincipal>;
}

export class FixedWindowMeshMcpRateLimiter implements MeshMcpRateLimiter {
  private readonly windows = new Map<string, { startedAt: number; count: number }>();
  private readonly limits: Readonly<Record<MeshMcpTool, number>>;
  private readonly windowMs: number;
  private readonly nowMs: () => number;

  constructor(
    limits: Readonly<Record<MeshMcpTool, number>> = {
      mesh_list_agents: 60,
      mesh_plexus_work_items: 30,
      mesh_plexus_ledger_sessions: 60,
      mesh_plexus_subgraph: 30,
      mesh_plexus_changes: 60,
      mesh_send: 10,
      mesh_delivery_status: 60,
      mesh_call: 6,
      mesh_submit: 10,
      mesh_task_get: 120,
      mesh_task_cancel: 20,
      mesh_thread_get: 60,
      mesh_agent_sessions_list: 30,
      mesh_agent_session_create: 3,
      mesh_agent_session_get: 60,
      mesh_session_status: 60,
      mesh_agent_sessions_search: 20,
      mesh_agent_session_transcript: 60
    },
    windowMs = 60_000,
    nowMs: () => number = Date.now
  ) {
    this.limits = limits;
    this.windowMs = windowMs;
    this.nowMs = nowMs;
  }

  consume(principalId: string, tool: MeshMcpTool): boolean {
    const now = this.nowMs();
    const key = `${principalId}:${tool}`;
    const current = this.windows.get(key);
    if (current === undefined || now - current.startedAt >= this.windowMs) {
      this.windows.set(key, { startedAt: now, count: 1 });
      return true;
    }
    if (current.count >= this.limits[tool]) {
      return false;
    }
    current.count += 1;
    return true;
  }
}

export interface MeshDispatchInput {
  targetAgentId: string;
  workspaceId?: string;
  domainId?: string;
  conversationId: string;
  message: string;
  idempotencyKey?: string;
  labels?: string[];
}

export interface MeshDispatchResult {
  messageId: string;
  duplicate: boolean;
  deliveries: DeliveryRecord[];
}

export interface MeshTaskDispatchInput {
  targetAgentId: string;
  sessionId?: string;
  /** "fresh": start a new session. Can't be combined with sessionId. */
  sessionMode?: "fresh";
  priority?: "normal" | "urgent";
  accessMode?: "read-only" | "workspace-write";
  workspacePath?: string;
  workspaceId?: string;
  domainId?: string;
  contextId?: string;
  message: string;
  idempotencyKey: string;
  labels?: string[];
}

export type SessionState = AgentSessionLiveStatus["state"];
export type MeshTaskDispatchOutput = { task: MeshTaskRecord; duplicate: boolean; sessionState: SessionState | undefined };

const DEFAULT_CALL_WAIT_SECONDS = 40;
const MAX_CALL_WAIT_SECONDS = 45;

export const CREATE_SESSION_CAPABILITY = "create_session";

export type MeshMcpErrorCode =
  | "session_mode_conflict"
  | "fresh_session_unsupported"
  | "fresh_session_workspace_unauthorized"
  | "no_transport_route";

export class MeshMcpError extends Error {
  readonly code: MeshMcpErrorCode;

  constructor(code: MeshMcpErrorCode, message: string) {
    super(`${code}: ${message}`);
    this.name = "MeshMcpError";
    this.code = code;
  }
}

/**
 * Provider-neutral A2A facade. It deliberately sends a request envelope, not
 * a "task": execution remains a separate governed flow in the mesh.
 */
export class MeshMcpFacade {
  private readonly options: MeshMcpOptions;

  constructor(options: MeshMcpOptions) {
    this.options = options;
  }

  listAgents(): readonly MeshMcpAgent[] {
    this.assertAllowed("mesh_list_agents");
    return this.options.agents
      .filter((agent) => this.options.principal.allowedAgentIds.includes(agent.id))
      .map((agent) => {
        const capabilities = (agent.capabilities ?? []).filter((capability) => capability !== CREATE_SESSION_CAPABILITY);
        const canCreate = this.options.principal.allowedWorkspaceIds.some((workspaceId) => (
          ((this.options.principal.allowedTools.includes("mesh_call") || this.options.principal.allowedTools.includes("mesh_submit")) &&
            (this.options.sessionRegistry?.freshSessionSupport(agent.id, workspaceId) === "supported" ||
             this.options.workspaceWorkers?.supports(this.options.principal.id, agent.id, workspaceId) === true)) ||
          (this.options.principal.allowedTools.includes("mesh_agent_session_create") &&
            this.options.sessionRegistry?.createSessionSupport(agent.id, workspaceId) === "supported")
        ));
        if (canCreate && !capabilities.includes(CREATE_SESSION_CAPABILITY)) capabilities.push(CREATE_SESSION_CAPABILITY);
        return {
          ...agent,
          ...(agent.capabilities === undefined && capabilities.length === 0 ? {} : { capabilities })
        };
      });
  }

  allowedScopes(): { workspaceIds: readonly string[]; domainIds: readonly string[] } {
    return {
      workspaceIds: [...this.options.principal.allowedWorkspaceIds],
      domainIds: [...this.options.principal.allowedDomainIds]
    };
  }

  async dispatch(input: MeshDispatchInput): Promise<MeshDispatchResult> {
    this.assertAllowed("mesh_send");
    const target = this.options.agents.find((agent) => agent.id === input.targetAgentId);
    if (target === undefined || !this.options.principal.allowedAgentIds.includes(target.id)) {
      throw new Error(`Target agent is not exposed through this MCP bridge: ${input.targetAgentId}`);
    }
    if (this.options.meshSendTargets !== undefined && !this.options.meshSendTargets.has(target.id)) {
      throw new MeshMcpError(
        "no_transport_route",
        `mesh_send only probes the transport and has no route to ${target.id}. To reach an agent session, use mesh_call or mesh_submit with session_id.`
      );
    }
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    const domainId = resolveScope("domain", input.domainId, this.options.principal.allowedDomainIds);

    const messageId = `mcp_${randomUUID()}`;
    const result = await this.options.gateway.submitEnvelope({
      schema: "openclaw.agent.message.v1",
      message_id: messageId,
      created_at: (this.options.now?.() ?? new Date()).toISOString(),
      workspace_id: workspaceId,
      domain_id: domainId,
      conversation_id: input.conversationId,
      from: this.options.principal.requesterId,
      to: target.id,
      intent: "request",
      ttl: 3,
      hop_count: 0,
      idempotency_key:
        input.idempotencyKey === undefined
          ? messageId
          : `${this.options.principal.id}:${input.idempotencyKey}`,
      content: { text: input.message },
      sensitivity: "private",
      redaction_state: "required",
      metadata: {
        ingress: "mcp",
        a2a_operation: "request",
        principal_id: this.options.principal.id,
        principal_kind: this.options.principal.kind
      },
      ...(input.labels === undefined ? {} : { labels: input.labels })
    });

    return {
      messageId: result.envelope.message_id,
      duplicate: result.duplicate,
      deliveries: result.deliveries
    };
  }

  async deliveryStatus(messageId: string): Promise<DeliveryRecord[]> {
    this.assertAllowed("mesh_delivery_status");
    const envelope = await this.options.gateway.getEnvelope(messageId);
    if (
      envelope === undefined ||
      envelope.from !== this.options.principal.requesterId ||
      envelope.metadata?.ingress !== "mcp" ||
      envelope.metadata?.principal_id !== this.options.principal.id
    ) {
      throw new Error("Delivery is not owned by the authenticated MCP principal.");
    }
    return this.options.gateway.getDelivery(messageId);
  }

  async submitTask(input: MeshTaskDispatchInput): Promise<MeshTaskDispatchOutput> {
    this.assertAllowed("mesh_submit");
    const task = await this.taskInput(input);
    const sessionState = await this.sessionState(task);
    return { ...(await this.coordinator().submit(task)), sessionState };
  }

  async callTask(input: MeshTaskDispatchInput, waitMs: number): Promise<MeshTaskDispatchOutput> {
    this.assertAllowed("mesh_call");
    const task = await this.taskInput(input);
    const sessionState = await this.sessionState(task);
    // a queued turn can't answer inside the wait, no point holding the caller
    const wait = sessionState === "busy" && task.priority !== "urgent" ? 0 : waitMs;
    return { ...(await this.coordinator().call(task, wait)), sessionState };
  }

  private async sessionState(task: { targetAgentId: string; workspaceId: string; sessionId?: string; workerId?: string }): Promise<SessionState | undefined> {
    if (task.sessionId === undefined || task.workerId !== undefined) return undefined;
    try {
      return (await this.sessions(task.targetAgentId).status(task.targetAgentId, { workspaceId: task.workspaceId, sessionId: task.sessionId })).state;
    } catch {
      return "unknown";
    }
  }

  targetProvider(agentId: string): string {
    return this.allowedTarget(agentId).provider;
  }

  async getSessionStatus(input: { targetAgentId: string; workspaceId?: string; sessionId: string }) {
    this.assertAllowed("mesh_session_status");
    const target = this.allowedTarget(input.targetAgentId);
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    const scope = { workspaceId, sessionId: await this.resolveSession(target.id, workspaceId, input.sessionId) };
    const session = await sessionLookup(async () => this.sessions(target.id).get(target.id, scope));
    if (session === undefined) throw new Error("Agent session is not available in the authenticated workspace.");
    const live = await this.sessions(target.id).status(target.id, scope);
    return {
      session_id: session.session_id,
      title: session.title ?? null,
      state: live.state,
      last_step: live.last_step,
      checklist: live.checklist,
      last_activity_at: live.last_activity_at ?? session.last_activity_at ?? null,
      queue_length: await this.options.taskCoordinator?.sessionQueueLength(scope.sessionId) ?? 0
    };
  }

  async getTask(taskId: string): Promise<MeshTaskRecord> {
    this.assertAllowed("mesh_task_get");
    return this.coordinator().getOwned(taskId, this.options.principal.id);
  }

  async cancelTask(taskId: string): Promise<MeshTaskRecord> {
    this.assertAllowed("mesh_task_cancel");
    return this.coordinator().cancel(taskId, this.options.principal.id);
  }

  async getThread(contextId: string): Promise<MeshTaskRecord[]> {
    this.assertAllowed("mesh_thread_get");
    return this.coordinator().thread(contextId, this.options.principal.id);
  }

  async listAgentSessions(input: {
    targetAgentId: string;
    workspaceId?: string;
    cursor?: string;
    limit: number;
    archive?: "exclude" | "include" | "only";
    title?: string;
    includeRevision?: boolean;
  }): Promise<AgentSessionPage> {
    this.assertAllowed("mesh_agent_sessions_list");
    const target = this.allowedTarget(input.targetAgentId);
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    return this.sessions(target.id).list(target.id, {
      workspaceId,
      cursor: input.cursor,
      limit: input.limit,
      archive: input.archive,
      title: input.title,
      ...(input.includeRevision === true ? { includeRevision: true } : {})
    });
  }

  async getAgentSession(input: {
    targetAgentId: string;
    workspaceId?: string;
    sessionId: string;
  }): Promise<AgentSessionSummary> {
    this.assertAllowed("mesh_agent_session_get");
    const target = this.allowedTarget(input.targetAgentId);
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    const session = await sessionLookup(async () => this.sessions(target.id).get(target.id, {
      workspaceId,
      sessionId: await this.resolveSession(target.id, workspaceId, input.sessionId)
    }));
    if (session === undefined) {
      throw new Error("Agent session is not available in the authenticated workspace.");
    }
    return session;
  }

  async searchAgentSessions(input: {
    targetAgentId: string;
    workspaceId?: string;
    query: string;
    cursor?: string;
    limit: number;
  }): Promise<AgentSessionSearchPage> {
    this.assertAllowed("mesh_agent_sessions_search");
    const target = this.allowedTarget(input.targetAgentId);
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    return this.sessions(target.id).search(target.id, {
      workspaceId,
      query: input.query,
      cursor: input.cursor,
      limit: input.limit
    });
  }

  async getAgentSessionTranscript(input: {
    targetAgentId: string;
    workspaceId?: string;
    sessionId: string;
    cursor?: string;
    limit: number;
  }): Promise<AgentTranscriptPage> {
    this.assertAllowed("mesh_agent_session_transcript");
    const target = this.allowedTarget(input.targetAgentId);
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    const transcript = await sessionLookup(async () => this.sessions(target.id).transcript(target.id, {
      workspaceId,
      sessionId: await this.resolveSession(target.id, workspaceId, input.sessionId),
      cursor: input.cursor,
      limit: input.limit
    }));
    if (transcript === undefined) {
      throw new Error("Agent session is not available in the authenticated workspace.");
    }
    return transcript;
  }

  async createAgentSession(input: {
    targetAgentId: string;
    workspaceId?: string;
    accessProfile: SessionAccessProfile;
  }): Promise<AgentSessionSummary> {
    this.assertAllowed("mesh_agent_session_create");
    const target = this.allowedTarget(input.targetAgentId);
    const workspaceId = resolveScope("workspace", input.workspaceId, this.options.principal.allowedWorkspaceIds);
    const support = this.options.sessionRegistry?.createSessionSupport(target.id, workspaceId) ?? "unsupported";
    if (support !== "supported") throw new MeshMcpError(
      support === "workspace_unauthorized" ? "fresh_session_workspace_unauthorized" : "fresh_session_unsupported",
      `Session creation is not configured for ${target.id} in ${workspaceId}.`
    );
    return this.sessions(target.id).create(target.id, { workspaceId, accessProfile: input.accessProfile });
  }

  private async resolveSession(agentId: string, workspaceId: string, selector: string): Promise<string> {
    const authorize = async (id: string) => {
      const binding = await this.options.taskCoordinator?.sessionBinding(id);
      return binding === undefined || (binding.principal_id === this.options.principal.id && binding.target_agent_id === agentId && binding.workspace_id === workspaceId);
    };
    const sessionId = this.options.sessionRegistry === undefined ? selector
      : await this.sessions(agentId).resolve(agentId, { workspaceId, sessionId: selector, authorize });
    const binding = await this.options.taskCoordinator?.sessionBinding(sessionId);
    if (binding !== undefined && (binding.principal_id !== this.options.principal.id || binding.target_agent_id !== agentId || binding.workspace_id !== workspaceId)) {
      throw new Error("session_selector_unknown");
    }
    return sessionId;
  }

  private async taskInput(rawInput: MeshTaskDispatchInput) {
    const target = this.allowedTarget(rawInput.targetAgentId);
    const workspaceId = resolveScope("workspace", rawInput.workspaceId, this.options.principal.allowedWorkspaceIds);
    const input = rawInput.sessionId === undefined ? rawInput : { ...rawInput, sessionId: await this.resolveSession(target.id, workspaceId, rawInput.sessionId) };
    const binding = input.sessionId === undefined ? undefined : await this.options.taskCoordinator?.sessionBinding(input.sessionId);
    if (binding !== undefined && (binding.principal_id !== this.options.principal.id || binding.target_agent_id !== target.id || binding.workspace_id !== workspaceId)) {
      throw new Error("Session access denied: principal, agent or workspace mismatch.");
    }
    if (binding?.worker_id !== undefined && this.options.workspaceWorkers === undefined) throw new Error("workspace_worker_unavailable: session worker configuration is missing.");
    const workspacePath = input.workspacePath ?? binding?.workspace_path;
    if (binding !== undefined && workspacePath !== binding.workspace_path) throw new Error("Session workspace path is immutable.");
    const accessMode = input.accessMode ?? binding?.access_mode ?? "read-only";
    if (binding !== undefined && accessMode !== (binding.access_mode ?? "read-only")) throw new Error("Session access mode is immutable.");
    const workerId = this.options.workspaceWorkers?.authorize({ principalId: this.options.principal.id,
      agentId: target.id, workspaceId, workspacePath, accessMode, sessionMode: input.sessionMode, sessionId: input.sessionId, binding });
    if (workspacePath !== undefined && workerId === undefined) throw new Error("workspace_path_denied: no client-selected path worker grant.");
    if (accessMode === "workspace-write" && workerId === undefined) throw new Error("workspace_write_denied: no authorized isolated worker.");
    if (input.priority === "urgent" && input.sessionId === undefined) {
      throw new MeshMcpError("session_mode_conflict", "priority \"urgent\" needs a session_id: there is no running turn to steer otherwise.");
    }
    if (input.sessionMode === "fresh") {
      if (input.sessionId !== undefined) {
        throw new MeshMcpError("session_mode_conflict", "session_id cannot be combined with session_mode \"fresh\".");
      }
      const support = workerId === undefined ? (this.options.sessionRegistry?.freshSessionSupport(target.id, workspaceId) ?? "unsupported") : "supported";
      if (support === "unsupported") {
        throw new MeshMcpError("fresh_session_unsupported", `Target agent cannot create fresh sessions: ${target.id}`);
      }
      if (support === "workspace_unauthorized") {
        throw new MeshMcpError(
          "fresh_session_workspace_unauthorized",
          `Fresh sessions are not configured for workspace: ${workspaceId}`
        );
      }
    }
    if (input.sessionId !== undefined && workerId === undefined) {
      const session = await sessionLookup(async () => this.sessions(target.id).get(target.id, {
        workspaceId,
        sessionId: input.sessionId!
      }));
      if (session === undefined) {
        throw new Error("Agent session is not available in the authenticated workspace.");
      }
    }
    return {
      ...(input.contextId === undefined ? {} : { contextId: input.contextId }),
      accessMode,
      ...(workspacePath === undefined ? {} : { workspacePath }),
      ...(workerId === undefined ? {} : { workerId }),
      principalId: this.options.principal.id,
      principalKind: this.options.principal.kind,
      requesterId: this.options.principal.requesterId,
      targetAgentId: target.id,
      ...(input.sessionId === undefined ? {} : { sessionId: input.sessionId }),
      ...(input.sessionMode === "fresh" ? { sessionMode: "fresh" as const, sessionProvider: target.provider } : {}),
      ...(input.priority === "urgent" ? { priority: "urgent" as const } : {}),
      workspaceId,
      domainId: resolveScope("domain", input.domainId, this.options.principal.allowedDomainIds),
      message: input.message,
      labels: input.labels ?? [],
      idempotencyKey: `${this.options.principal.id}:${input.idempotencyKey}`
    };
  }

  private allowedTarget(targetAgentId: string): MeshMcpAgent {
    const target = this.options.agents.find((agent) => agent.id === targetAgentId);
    if (target === undefined || !this.options.principal.allowedAgentIds.includes(target.id)) {
      throw new MeshReadError("denied", `Target agent is not exposed through this MCP bridge: ${targetAgentId}`);
    }
    return target;
  }

  private sessions(targetAgentId: string): AgentSessionRegistry {
    if (this.options.sessionRegistry === undefined || !this.options.sessionRegistry.has(targetAgentId)) {
      throw new Error(`Agent session access is not configured: ${targetAgentId}`);
    }
    return this.options.sessionRegistry;
  }

  private coordinator(): MeshTaskCoordinator {
    if (this.options.taskCoordinator === undefined) throw new Error("Mesh task execution is not configured.");
    return this.options.taskCoordinator;
  }

  private assertAllowed(tool: MeshMcpTool): void {
    if (isPlexusServicePrincipal(this.options.principal) ||
        !this.options.principal.allowedTools.includes(tool)) {
      throw new MeshReadError("denied", `MCP principal is not allowed to use ${tool}.`);
    }
    if (!this.options.rateLimiter.consume(this.options.principal.id, tool)) {
      throw new MeshReadError("rate_limited", `Rate limit exceeded for ${tool}.`);
    }
  }
}

const identifierSchema = z.string().min(1).max(MAX_IDENTIFIER_LENGTH);
const dispatchInputSchema = z.object({
  target_agent_id: identifierSchema,
  workspace_id: identifierSchema.optional(),
  domain_id: identifierSchema.optional(),
  conversation_id: identifierSchema,
  message: z.string().min(1).max(MAX_MESSAGE_LENGTH),
  idempotency_key: z.string().min(1).max(MAX_IDEMPOTENCY_KEY_LENGTH).optional(),
  labels: z.array(z.string().min(1).max(MAX_LABEL_LENGTH)).max(20).optional()
});

const deliveryStatusSchema = z.object({
  message_id: identifierSchema
});

const taskDispatchInputSchema = z.object({
  target_agent_id: identifierSchema,
  session_id: z.string().min(1).max(2048).optional(),
  session_mode: z.enum(["fresh"]).optional(),
  access_mode: z.enum(["read-only", "workspace-write"]).optional().describe("Defaults to read-only for new sessions. workspace-write requires an explicit owner grant and isolated worker. Existing sessions retain their original mode; explicit changes are rejected."),
  workspace_id: identifierSchema.optional(),
  workspace_path: z.string().min(1).max(2048).optional().describe("Canonical absolute destination directory for an explicitly enabled client-selected path worker. Fixed for the lifetime of the session."),
  domain_id: identifierSchema.optional(),
  context_id: identifierSchema.optional(),
  message: z.string().min(1).max(MAX_MESSAGE_LENGTH),
  idempotency_key: z.string().min(1).max(MAX_IDEMPOTENCY_KEY_LENGTH),
  labels: z.array(z.string().min(1).max(MAX_LABEL_LENGTH)).max(20).optional(),
  priority: z.enum(["normal", "urgent"]).optional().describe("normal (default) queues for the session's next turn. urgent attempts to steer the running Codex turn. A collected result is returned here; an acknowledgement alone completes with a receipt and no later reply. Claude sessions cannot be interrupted. Check task.delivery for the actual outcome; a receipt-only task does not return a later reply. Needs session_id.")
});

const taskCallInputSchema = taskDispatchInputSchema.extend({
  wait_seconds: z.number().int().min(1).max(120).optional().describe(`Seconds to wait for the task outcome (reply or receipt). Default ${DEFAULT_CALL_WAIT_SECONDS}, capped at ${MAX_CALL_WAIT_SECONDS}.`)
});

const taskIdSchema = z.object({ task_id: identifierSchema });
const threadSchema = z.object({ context_id: identifierSchema });
export const agentSessionsListSchema = z.object({
  archive: z.enum(["exclude", "include", "only"]).optional(),
  title: z.string().min(1).max(512).optional(),
  target_agent_id: identifierSchema,
  workspace_id: identifierSchema.optional(),
  cursor: z.string().min(1).max(512).optional(),
  limit: z.number().int().min(1).max(100).optional()
});
const agentSessionCreateSchema = z.object({
  target_agent_id: identifierSchema,
  workspace_id: identifierSchema.optional(),
  access_profile: z.enum(["read-only", "full-access"]).default("read-only")
});
export const agentSessionGetSchema = z.object({
  target_agent_id: identifierSchema,
  workspace_id: identifierSchema.optional(),
  session_id: z.string().min(1).max(2048)
});
const sessionStatusSchema = agentSessionGetSchema;
const agentSessionsSearchSchema = z.object({
  target_agent_id: identifierSchema,
  workspace_id: identifierSchema.optional(),
  query: z.string().min(1).max(512),
  cursor: z.string().min(1).max(512).optional(),
  limit: z.number().int().min(1).max(100).optional()
});
const agentSessionTranscriptSchema = z.object({
  target_agent_id: identifierSchema,
  workspace_id: identifierSchema.optional(),
  session_id: z.string().min(1).max(2048),
  cursor: z.string().min(1).max(512).optional(),
  limit: z.number().int().min(1).max(100).optional()
});

/** Creates a fresh MCP server instance for one HTTP serving unit. */
export function createMeshMcpServer(options: MeshMcpOptions): McpServer {
  const server = new McpServer({ name: "agent-mesh-bridge", version: "0.9.0" });
  registerMeshMcpTools(server, options);
  return server;
}

/** Registers the Agent Mesh surface on a standalone or aggregated MCP server. */
export function registerMeshMcpTools(server: McpServer, options: MeshMcpOptions): void {
  registerPlexusLedgerTools(server, options);
  registerPlexusGraphTools(server, options);
  if (isPlexusServicePrincipal(options.principal)) return;
  const facade = new MeshMcpFacade(options);

  if (options.principal.allowedTools.includes("mesh_list_agents")) server.registerTool(
    "mesh_list_agents",
    {
      title: "List Agent Mesh endpoints",
      description: "Lists the agent endpoints explicitly exposed by this bridge.",
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false
      },
      inputSchema: z.object({})
    },
    async () => result({ agents: facade.listAgents(), allowed_scopes: facade.allowedScopes() })
  );

  if (options.principal.allowedTools.includes("mesh_send")) server.registerTool(
    "mesh_send",
    {
      title: "Probe the Agent Mesh transport",
      description: "Transport diagnostic only: records a request to an exposed endpoint and reports its delivery. It does not deliver to an agent session or run anything. To reach a session, use mesh_call or mesh_submit with session_id.",
      annotations: {
        readOnlyHint: false,
        destructiveHint: true,
        idempotentHint: false,
        openWorldHint: true
      },
      inputSchema: dispatchInputSchema
    },
    async (input) => {
      try {
        return result(
          await facade.dispatch({
            targetAgentId: input.target_agent_id,
            workspaceId: input.workspace_id,
            domainId: input.domain_id,
            conversationId: input.conversation_id,
            message: input.message,
            idempotencyKey: input.idempotency_key,
            labels: input.labels
          })
        );
      } catch (error) {
        return errorResult(error);
      }
    }
  );

  if (options.principal.allowedTools.includes("mesh_delivery_status")) server.registerTool(
    "mesh_delivery_status",
    {
      title: "Read Agent Mesh delivery status",
      description: "Returns the recorded delivery lifecycle for a previously sent request.",
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false
      },
      inputSchema: deliveryStatusSchema
    },
    async ({ message_id }) => {
      try {
        return result({ messageId: message_id, deliveries: await facade.deliveryStatus(message_id) });
      } catch (error) {
        return errorResult(error);
      }
    }
  );

  if (options.principal.allowedTools.includes("mesh_call")) server.registerTool(
    "mesh_call",
    {
      title: "Call an Agent Mesh agent",
      description: "Sends a message to an agent session (pass session_id) or a new one (session_mode \"fresh\") and waits up to 45 seconds for the reply. If the session is busy it returns right away. When task.status is not final, use mesh_task_get with the returned task_id for its terminal outcome. Receipt-only tasks return no later reply. Do not send the message again.",
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: true },
      inputSchema: taskCallInputSchema
    },
    async (input) => {
      try {
        const output = await facade.callTask(taskInput(input), Math.min(input.wait_seconds ?? DEFAULT_CALL_WAIT_SECONDS, MAX_CALL_WAIT_SECONDS) * 1000);
        return result(dispatchResult(output, input.priority, facade.targetProvider(input.target_agent_id)));
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_submit")) server.registerTool(
    "mesh_submit",
    {
      title: "Submit an Agent Mesh task",
      description: "Sends a message like mesh_call but never waits: it returns right away with task_id and session_state. Use mesh_task_get for the terminal outcome (reply or receipt). Receipt-only tasks return no later reply. Do not resend. Accepts the same session_id or session_mode \"fresh\" selection as mesh_call.",
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: true },
      inputSchema: taskDispatchInputSchema
    },
    async (input) => {
      try {
        const output = await facade.submitTask(taskInput(input));
        return result(dispatchResult(output, input.priority, facade.targetProvider(input.target_agent_id)));
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_task_get")) server.registerTool(
    "mesh_task_get",
    {
      title: "Read an Agent Mesh task",
      description: "Reads the status and correlated result of a task owned by the authenticated principal.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: taskIdSchema
    },
    async ({ task_id }) => {
      try { return result({ task: publicTask(await facade.getTask(task_id)) }); }
      catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_task_cancel")) server.registerTool(
    "mesh_task_cancel",
    {
      title: "Cancel an Agent Mesh task",
      description: "Requests cooperative cancellation of a task owned by the authenticated principal.",
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: true },
      inputSchema: taskIdSchema
    },
    async ({ task_id }) => {
      try { return result({ task: publicTask(await facade.cancelTask(task_id)) }); }
      catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_thread_get")) server.registerTool(
    "mesh_thread_get",
    {
      title: "Read an Agent Mesh thread",
      description: "Returns the ordered task conversation owned by the authenticated principal for one context.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: threadSchema
    },
    async ({ context_id }) => {
      try { return result({ context_id, tasks: (await facade.getThread(context_id)).map(publicTask) }); }
      catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_agent_sessions_list")) server.registerTool(
    "mesh_agent_sessions_list",
    {
      title: "List Agent Mesh sessions",
      description: "Lists provider sessions visible inside one authenticated workspace without exposing transcripts or host paths.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: agentSessionsListSchema
    },
    async (input) => {
      try {
        return result(await facade.listAgentSessions({
          targetAgentId: input.target_agent_id,
          workspaceId: input.workspace_id,
          cursor: input.cursor,
          limit: input.limit ?? 25,
          archive: input.archive,
          title: input.title
        }));
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_agent_session_create")) server.registerTool(
    "mesh_agent_session_create",
    {
      title: "Create an Agent Mesh session",
      description: "Creates a new Codex session in a configured workspace. Defaults to read-only; full-access must be requested explicitly and enabled by the host.",
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: false, openWorldHint: false },
      inputSchema: agentSessionCreateSchema
    },
    async (input) => {
      try {
        const session = await facade.createAgentSession({
          targetAgentId: input.target_agent_id,
          workspaceId: input.workspace_id,
          accessProfile: input.access_profile
        });
        return result({ session, access_profile: input.access_profile });
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_session_status")) server.registerTool(
    "mesh_session_status",
    {
      title: "Check whether a session is busy",
      description: "Light status of one session, without its transcript: state (busy, free or unknown), thread title, last step or checklist, last activity, and queue_length (mesh tasks not finished yet for this session). Use it before mesh_call to know whether the reply will take a while.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: sessionStatusSchema
    },
    async (input) => {
      try {
        return result(await facade.getSessionStatus({
          targetAgentId: input.target_agent_id,
          workspaceId: input.workspace_id,
          sessionId: input.session_id
        }));
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_agent_session_get")) server.registerTool(
    "mesh_agent_session_get",
    {
      title: "Read an Agent Mesh session",
      description: "Reads bounded metadata for one provider session visible inside the authenticated workspace.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: agentSessionGetSchema
    },
    async (input) => {
      try {
        return result({ session: await facade.getAgentSession({
          targetAgentId: input.target_agent_id,
          workspaceId: input.workspace_id,
          sessionId: input.session_id
        }) });
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_agent_sessions_search")) server.registerTool(
    "mesh_agent_sessions_search",
    {
      title: "Search Agent Mesh session transcripts",
      description: "Searches visible user and assistant text in provider-native transcripts inside one authenticated workspace.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: agentSessionsSearchSchema
    },
    async (input) => {
      try {
        return result(await facade.searchAgentSessions({
          targetAgentId: input.target_agent_id,
          workspaceId: input.workspace_id,
          query: input.query,
          cursor: input.cursor,
          limit: input.limit ?? 25
        }));
      } catch (error) { return errorResult(error); }
    }
  );

  if (options.principal.allowedTools.includes("mesh_agent_session_transcript")) server.registerTool(
    "mesh_agent_session_transcript",
    {
      title: "Read an Agent Mesh session transcript",
      description: "Reads a bounded page of visible user and assistant turns for one provider-native session.",
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
      inputSchema: agentSessionTranscriptSchema
    },
    async (input) => {
      try {
        return result(await facade.getAgentSessionTranscript({
          targetAgentId: input.target_agent_id,
          workspaceId: input.workspace_id,
          sessionId: input.session_id,
          cursor: input.cursor,
          limit: input.limit ?? 50
        }));
      } catch (error) { return errorResult(error); }
    }
  );

}

function taskInput(input: z.infer<typeof taskDispatchInputSchema>): MeshTaskDispatchInput {
  return {
    targetAgentId: input.target_agent_id,
    sessionId: input.session_id,
    sessionMode: input.session_mode,
    accessMode: input.access_mode,
    workspacePath: input.workspace_path,
    workspaceId: input.workspace_id,
    domainId: input.domain_id,
    contextId: input.context_id,
    message: input.message,
    idempotencyKey: input.idempotency_key,
    labels: input.labels,
    priority: input.priority
  };
}

function dispatchResult(output: MeshTaskDispatchOutput, priority: "normal" | "urgent" | undefined, provider: string) {
  const running = !["completed", "failed", "cancelled"].includes(output.task.status);
  const busy = output.sessionState === "busy";
  const notSteerable = priority === "urgent" && provider !== "codex";
  return {
    duplicate: output.duplicate,
    task: publicTask(output.task),
    ...(output.sessionState === undefined ? {} : { session_state: output.sessionState }),
    ...(output.task.delivery?.state === "queued" ? { delivery: "queued" } : {}),
    ...(notSteerable ? { priority_note: "Claude sessions cannot be interrupted. Check task.delivery for the actual outcome; a receipt-only task does not return a later reply." } : {}),
    ...(!running && ["accepted", "queued"].includes(output.task.delivery?.state ?? "") ? { next_action: "No reply comes back through this task. Do not resend." } : {}),
    ...(running ? { next_action: `${busy ? "The session is busy. " : ""}Not finished yet. Call mesh_task_get with task_id ${output.task.task_id} later for the terminal outcome; it may be a receipt without a reply. Don't send the message again.` } : {})
  };
}

export function publicTask(task: MeshTaskRecord) {
  return {
    task_id: task.task_id,
    context_id: task.context_id,
    message_id: task.message_id,
    agent_id: task.target_agent_id,
    ...(task.session_id === undefined ? {} : { session_id: task.session_id }),
    ...(task.session_mode === undefined ? {} : { session_mode: task.session_mode }),
    ...(task.session_provenance === undefined ? {} : { session_provenance: { ...task.session_provenance } }),
    access_mode: task.access_mode ?? "read-only",
    ...(task.workspace_path === undefined ? {} : { workspace_path: task.workspace_path }),
    status: task.status,
    ...(task.delivery === undefined ? {} : { delivery: task.delivery }),
    created_at: task.created_at,
    updated_at: task.updated_at,
    message: task.message,
    ...(task.result === undefined ? {} : { result: task.result }),
    ...(task.error === undefined ? {} : { error: task.error })
  };
}

export async function executeMeshTask(
  gateway: MeshMcpGateway,
  task: MeshTaskRecord,
  now: () => Date = () => new Date(),
  options: {
    bindSession?: (sessionId: string) => Promise<void>;
    recordDelivery?: (delivery: SessionDelivery) => Promise<void>;
    resultWaitMs?: number;
    resultPollMs?: number;
    sleep?: (ms: number) => Promise<void>;
  } = {}
) {
  const submitted = await gateway.submitEnvelope({
    schema: "openclaw.agent.message.v1",
    message_id: task.message_id,
    created_at: task.created_at || now().toISOString(),
    workspace_id: task.workspace_id,
    domain_id: task.domain_id,
    conversation_id: task.context_id,
    from: task.requester_id,
    to: task.target_agent_id,
    intent: "request",
    ttl: 3,
    hop_count: 0,
    idempotency_key: task.idempotency_key,
    content: { text: task.message },
    trace_id: task.context_id,
    correlation_id: task.task_id,
    task_id: task.task_id,
    sensitivity: "private",
    redaction_state: "required",
    metadata: {
      ingress: "mcp",
      a2a_operation: "task",
      principal_id: task.principal_id,
      principal_kind: task.principal_kind,
      task_id: task.task_id,
      ...(task.session_id === undefined ? {} : { session_id: task.session_id }),
      ...(task.session_mode === undefined ? {} : { session_mode: task.session_mode }),
      ...(task.priority === undefined ? {} : { priority: task.priority })
    },
    ...(task.labels.length === 0 ? {} : { labels: [...task.labels] })
  });
  const transportAdapterId = task.session_id === undefined ? "tmux-transport" : "agent-session-transport";
  const transport = [...submitted.deliveries].reverse()
    .find((delivery) => delivery.adapter_id === transportAdapterId);
  if (task.session_mode === "fresh" && options.bindSession !== undefined) {
    for (const event of await gateway.listAudit({ type: "delivery.updated", message_id: task.message_id })) {
      const details = event.details.adapter_details as Record<string, unknown> | undefined;
      if (event.details.adapter_id === transportAdapterId && details?.correlation_id === task.task_id && typeof details.resolved_session_id === "string") await options.bindSession(details.resolved_session_id);
    }
  }
  const audits = await gateway.listAudit({ type: "delivery.updated", message_id: task.message_id });
  const adapter = [...audits].reverse().find(event => event.details.adapter_id === transportAdapterId &&
    (event.details.adapter_details as Record<string, unknown> | undefined)?.correlation_id === task.task_id)?.details.adapter_details as Record<string, unknown> | undefined;
  const state = transport?.status;
  const receipt = isSessionDelivery(adapter?.delivery) ? adapter.delivery
    : state === "delivered" || state === "read" ? sessionDelivery("delivered", "transport_delivered", true)
    : state === "queued" || state === "waiting_capacity" ? sessionDelivery("queued", "transport_queued", false)
    : state === "stubbed" || state === "expired" || state === "refused" ? sessionDelivery("refused", "transport_unavailable", false)
    : sessionDelivery("unknown", "transport_failure", "unknown");
  await options.recordDelivery?.(receipt);
  if (typeof adapter?.result_error_code === "string" && isResultErrorCode(adapter.result_error_code)) {
    const code = adapter.result_error_code;
    throw new MeshTaskExecutionError(code, resultErrorMessage(code) +
      (code === "result_timeout" ? " Do not resend; delivery evidence is retained." : ""));
  }
  if (["accepted", "queued", "unknown"].includes(receipt.state)) {
    // Collection and delivery are independent; the coordinator closes receipt-only tasks.
    if (adapter?.delivery !== undefined || state === "queued" || state === "waiting_capacity") return { delivery: receipt };
  }
  if (receipt.state === "refused" || transport === undefined || !["delivered", "read"].includes(transport.status)) {
    const freshFailure = task.session_mode === "fresh"
      ? await freshSessionFailure(gateway, task.message_id, transportAdapterId) : undefined;
    if (freshFailure !== undefined) throw new MeshTaskExecutionError(freshFailure, freshSessionFailureMessage(freshFailure));
    if (receipt.state === "refused" && adapter?.delivery !== undefined) return { delivery: receipt };
    throw new MeshTaskExecutionError("transport_failure", `Agent transport did not deliver the request: ${transport?.status ?? "missing"}.`);
  }
  const deadline = Date.now() + (options.resultWaitMs ?? 2_000);
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  let observedEmpty = false;
  let observedUncorrelated = false;
  do {
    const audits = await gateway.listAudit({ type: "delivery.updated", message_id: task.message_id });
    for (const event of [...audits].reverse()) {
      const details = event.details.adapter_details;
      if (typeof details !== "object" || details === null) continue;
      const adapter = details as Record<string, unknown>;
      if (event.details.adapter_id !== transportAdapterId) continue;
      if (adapter.correlation_id !== task.task_id) {
        if (typeof adapter.reply === "string" || typeof adapter.result_error_code === "string") observedUncorrelated = true;
        continue;
      }
      if (typeof adapter.result_error_code === "string") {
        const code = adapter.result_error_code;
        if (isResultErrorCode(code)) {
          throw new MeshTaskExecutionError(code, (typeof adapter.result_error === "string" ? adapter.result_error : resultErrorMessage(code)) + (code === "result_timeout" ? " Do not resend; delivery evidence is retained." : ""));
        }
      }
      if (typeof adapter.reply === "string") {
        if (adapter.reply.trim().length === 0) {
          observedEmpty = true;
          continue;
        }
        if (adapter.reply.length > 131_072) throw new MeshTaskExecutionError("result_too_large", "Agent result exceeds the MCP task result limit.");
        await options.recordDelivery?.(sessionDelivery("read", "correlated_result", true, false, "correlated_processing"));
        return { text: adapter.reply, artifacts: [] };
      }
    }
    if (Date.now() >= deadline) break;
    await sleep(Math.min(options.resultPollMs ?? 50, Math.max(1, deadline - Date.now())));
  } while (true);
  if (observedUncorrelated) throw new MeshTaskExecutionError("result_uncorrelated", "Agent output was produced with a correlation ID that does not match the task.");
  if (observedEmpty) throw new MeshTaskExecutionError("result_no_output", "Agent produced no textual result for the correlated task.");
  throw new MeshTaskExecutionError("result_timeout", "The result collector did not persist a correlated result before the grace period expired. Do not resend; delivery evidence is retained.");
}

/** Read durable evidence only. Never submits or redispatches an envelope. */
export async function recoverMeshTask(gateway: MeshMcpGateway, task: MeshTaskRecord) {
  const adapterId = task.session_id === undefined ? "tmux-transport" : "agent-session-transport";
  let receiptOnly: { delivery: SessionDelivery; sessionId?: string } | undefined;
  for (const event of [...await gateway.listAudit({ type: "delivery.updated", message_id: task.message_id })].reverse()) {
    const details = event.details.adapter_details as Record<string, unknown> | undefined;
    if (event.details.adapter_id === adapterId && details?.correlation_id === task.task_id &&
        isSessionDelivery(details.delivery) && !(typeof details.reply === "string" && details.reply.trim())) {
      receiptOnly ??= { delivery: details.delivery, ...(typeof details.resolved_session_id === "string" ? { sessionId: details.resolved_session_id } : {}) };
    }
    if (event.details.adapter_id === adapterId && details?.correlation_id === task.task_id &&
        typeof details.reply === "string" && details.reply.trim() && details.reply.length <= 131_072) {
      return { text: details.reply, delivery: sessionDelivery("read", "durable_correlated_result", true, false, "correlated_processing"),
        ...(typeof details.resolved_session_id === "string" ? { sessionId: details.resolved_session_id } : {}) };
    }
  }
  return receiptOnly;
}

type ResultErrorCode = "result_no_output" | "result_uncorrelated" | "result_parsing_failure" | "result_timeout";
type FreshSessionFailureCode =
  | "fresh_session_unsupported"
  | "fresh_session_workspace_unauthorized"
  | "fresh_session_create_failed";
type ExecutionErrorCode = ResultErrorCode | FreshSessionFailureCode | "delivery_uncertain" | "transport_failure" | "result_too_large";

const FRESH_SESSION_FAILURES: readonly string[] = [
  "fresh_session_unsupported",
  "fresh_session_workspace_unauthorized",
  "fresh_session_create_failed"
];

async function freshSessionFailure(
  gateway: MeshMcpGateway,
  messageId: string,
  adapterId: string
): Promise<FreshSessionFailureCode | undefined> {
  const audits = await gateway.listAudit({ type: "delivery.updated", message_id: messageId });
  for (const event of [...audits].reverse()) {
    if (event.details.adapter_id !== adapterId) continue;
    const details = event.details.adapter_details;
    if (typeof details !== "object" || details === null) continue;
    const reason = (details as Record<string, unknown>).reason;
    if (typeof reason === "string" && FRESH_SESSION_FAILURES.includes(reason)) return reason as FreshSessionFailureCode;
    return undefined;
  }
  return undefined;
}

function freshSessionFailureMessage(code: FreshSessionFailureCode): string {
  const messages: Record<FreshSessionFailureCode, string> = {
    fresh_session_unsupported: "The agent provider does not support fresh session creation.",
    fresh_session_workspace_unauthorized: "Fresh session creation is not configured for the task workspace.",
    fresh_session_create_failed: "The provider session could not be created; no other session was used."
  };
  return messages[code];
}

class MeshTaskExecutionError extends Error {
  readonly code: ExecutionErrorCode;

  constructor(code: ExecutionErrorCode, message: string) {
    super(message);
    this.name = "MeshTaskExecutionError";
    this.code = code;
  }
}

function isResultErrorCode(value: string): value is ResultErrorCode {
  return ["result_no_output", "result_uncorrelated", "result_parsing_failure", "result_timeout"].includes(value);
}

function resultErrorMessage(code: ResultErrorCode): string {
  const messages: Record<ResultErrorCode, string> = {
    result_no_output: "Agent produced no textual result.",
    result_uncorrelated: "Agent output was produced but did not match the task correlation ID.",
    result_parsing_failure: "Agent output was correlated but could not be parsed.",
    result_timeout: "Agent result collection timed out."
  };
  return messages[code];
}

async function sessionLookup<T>(read: () => Promise<T | undefined>): Promise<T> {
  try {
    const value = await read();
    if (value !== undefined) return value;
  } catch (error) {
    if (error instanceof SessionSelectorError) throw error;
  }
  throw new SessionSelectorError("session_selector_unknown");
}

function resolveScope(kind: "workspace" | "domain", supplied: string | undefined, allowed: readonly string[]): string {
  if (supplied !== undefined) {
    assertScope(kind, supplied, allowed);
    return supplied;
  }
  if (allowed.length !== 1) throw new MeshReadError(allowed.length === 0 ? "denied" : "invalid_query", `${kind} must be specified because the MCP principal has multiple allowed scopes.`);
  return allowed[0];
}

/**
 * Streamable-HTTP handler for the MCP endpoint. The hosting boundary must
 * authenticate requests before passing verified auth information to it.
 */
export function createMeshMcpHandler(options: MeshMcpHttpOptions): McpHttpHandler {
  const principalKey = "meshPrincipal";
  const handler = createMcpHandler((context) => {
    const principal = context.authInfo?.extra?.[principalKey];
    if (!isMeshMcpPrincipal(principal)) {
      throw new Error("Verified MCP principal is missing.");
    }
    const { authInfo, requestInfo } = context;
    const plexusGraphAccess = authInfo && requestInfo ? {
      auth: authInfo,
      resolvePrincipal: () => options.resolvePrincipal(authInfo, requestInfo)
    } : undefined;
    return createMeshMcpServer({ ...options, principal, plexusGraphAccess });
  }, {
    legacy: "reject",
    responseMode: "json"
  });
  const fetch = handler.fetch;
  handler.fetch = async (request, requestOptions) => {
    if (requestOptions?.authInfo === undefined) {
      return jsonError(401, "MCP authentication required.");
    }
    try {
      const principal = await options.resolvePrincipal(requestOptions.authInfo, request);
      if (!isMeshMcpPrincipal(principal)) {
        return jsonError(403, "MCP principal is invalid.");
      }
      return fetch(request, {
        ...requestOptions,
        authInfo: {
          ...requestOptions.authInfo,
          extra: { ...requestOptions.authInfo.extra, [principalKey]: principal }
        }
      });
    } catch {
      return jsonError(403, "MCP principal is not authorized.");
    }
  };
  return handler;
}

function assertScope(kind: string, value: string, allowed: readonly string[]): void {
  if (!allowed.includes(value)) {
    throw new MeshReadError("denied", `${kind} is not allowed for the authenticated MCP principal: ${value}`);
  }
}

export function isMeshMcpPrincipal(value: unknown): value is MeshMcpPrincipal {
  if (typeof value !== "object" || value === null) return false;
  const principal = value as Partial<MeshMcpPrincipal>;
  return (
    typeof principal.id === "string" &&
    principal.id.length > 0 &&
    (principal.kind === "user" || principal.kind === "service") &&
    typeof principal.requesterId === "string" &&
    Array.isArray(principal.allowedTools) &&
    Array.isArray(principal.allowedAgentIds) &&
    Array.isArray(principal.allowedWorkspaceIds) &&
    Array.isArray(principal.allowedDomainIds)
  );
}

function jsonError(status: number, message: string): Response {
  return new Response(JSON.stringify({ error: message }), {
    status,
    headers: { "content-type": "application/json" }
  });
}

function result(value: unknown) {
  return {
    content: [{ type: "text" as const, text: JSON.stringify(value) }],
    structuredContent: value as Record<string, unknown>
  };
}

function errorResult(error: unknown) {
  const message = error instanceof Error ? error.message : "Unknown Agent Mesh MCP error";
  return {
    content: [{ type: "text" as const, text: message }],
    ...(/^session_selector_(unknown|ambiguous|unsupported)$/.test(message) ? { structuredContent: { error_code: message, ...(typeof error === "object" && error !== null && "retryable" in error ? { retryable: error.retryable === true } : {}) } } : {}),
    isError: true
  };
}
