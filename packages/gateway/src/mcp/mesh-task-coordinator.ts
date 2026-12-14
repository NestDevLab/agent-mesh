import { sessionDelivery, type SessionDelivery } from "../schema/session-delivery.js";
import type { MeshTaskArtifact, MeshTaskRecord, MeshTaskStoreLike } from "./mesh-task-store.js";

const TERMINAL = new Set(["completed", "failed", "cancelled"]);
const EXECUTION_ERROR_CODES = new Set([
  "transport_failure",
  "workspace_worker_unavailable",
  "workspace_write_denied",
  "worker_response_uncorrelated",
  "worker_execution_failed",
  "delivery_uncertain",
  "result_no_output",
  "result_uncorrelated",
  "result_parsing_failure",
  "result_timeout",
  "result_too_large",
  "fresh_session_unsupported",
  "fresh_session_workspace_unauthorized",
  "fresh_session_create_failed"
]);

export interface MeshTaskExecutionResult {
  text?: string;
  delivery?: SessionDelivery;
  artifacts?: readonly MeshTaskArtifact[];
}

export interface MeshTaskExecutionHooks {
  bindSession(sessionId: string): Promise<void>;
  recordDelivery(delivery: SessionDelivery): Promise<void>;
}

export type MeshTaskExecutor = (task: MeshTaskRecord, hooks: MeshTaskExecutionHooks) => Promise<MeshTaskExecutionResult>;

export class MeshTaskCoordinator {
  private readonly store: MeshTaskStoreLike;
  private readonly execute: MeshTaskExecutor;
  private readonly active = new Map<string, Promise<void>>();
  private readonly targetTails = new Map<string, Promise<void>>();

  constructor(options: { store: MeshTaskStoreLike; execute: MeshTaskExecutor }) {
    this.store = options.store;
    this.execute = options.execute;
  }

  async submit(input: Parameters<MeshTaskStoreLike["create"]>[0]): Promise<{ task: MeshTaskRecord; duplicate: boolean }> {
    const created = await this.store.create(input);
    if (!TERMINAL.has(created.task.status) && created.task.status === "submitted") this.schedule(created.task);
    return created;
  }

  async call(
    input: Parameters<MeshTaskStoreLike["create"]>[0],
    waitMs: number
  ): Promise<{ task: MeshTaskRecord; duplicate: boolean }> {
    const submitted = await this.submit(input);
    const deadline = Date.now() + waitMs;
    let task = submitted.task;
    while (!TERMINAL.has(task.status) && Date.now() < deadline) {
      await new Promise((resolveWait) => setTimeout(resolveWait, Math.min(100, Math.max(1, deadline - Date.now()))));
      task = (await this.store.get(task.task_id)) ?? task;
    }
    return { task, duplicate: submitted.duplicate };
  }

  async getOwned(taskId: string, principalId: string): Promise<MeshTaskRecord> {
    const task = await this.store.get(taskId);
    if (task === undefined || task.principal_id !== principalId) {
      throw new Error("Task is not owned by the authenticated MCP principal.");
    }
    return task;
  }

  async cancel(taskId: string, principalId: string): Promise<MeshTaskRecord> {
    const task = await this.getOwned(taskId, principalId);
    if (TERMINAL.has(task.status)) return task;
    return this.store.update({ ...task, status: "cancelled", error: { code: "cancelled", message: "Cancellation requested by the MCP principal." } });
  }

  async thread(contextId: string, principalId: string): Promise<MeshTaskRecord[]> {
    return (await this.store.list()).filter(
      (task) => task.context_id === contextId && task.principal_id === principalId
    );
  }

  async sessionBinding(sessionId: string): Promise<MeshTaskRecord | undefined> {
    return (await this.store.list()).find((task) => task.session_id === sessionId);
  }

  async sessionQueueLength(sessionId: string): Promise<number> {
    return (await this.store.list()).filter((task) => task.session_id === sessionId && !TERMINAL.has(task.status)).length;
  }

  /** Include cancelled tasks whose executor has not returned, and queued executions. */
  async nonterminalTaskCount(): Promise<number> {
    const ids = new Set(this.active.keys());
    for (const task of await this.store.list()) {
      if (!TERMINAL.has(task.status)) ids.add(task.task_id);
    }
    for (const id of this.active.keys()) ids.add(id);
    return ids.size;
  }

  async resume(): Promise<void> {
    for (const task of await this.store.list()) {
      if (!TERMINAL.has(task.status)) this.schedule(task);
    }
  }

  private schedule(task: MeshTaskRecord): void {
    const taskId = task.task_id;
    if (this.active.has(taskId)) return;
    const targetKey = JSON.stringify([task.target_agent_id, task.session_id ?? null]);
    // urgent can't sit behind the tasks it's meant to overtake
    const urgent = task.priority === "urgent";
    const prior = (urgent ? undefined : this.targetTails.get(targetKey)) ?? Promise.resolve();
    const run = prior.catch(() => undefined).then(() => this.run(taskId));
    this.active.set(taskId, run);
    if (!urgent) this.targetTails.set(targetKey, run);
    void run.finally(() => {
      this.active.delete(taskId);
      if (this.targetTails.get(targetKey) === run) this.targetTails.delete(targetKey);
    }).catch(() => undefined);
  }

  private async run(taskId: string): Promise<void> {
    let task = await this.store.get(taskId);
    if (task === undefined || TERMINAL.has(task.status)) return;
    if (task.status === "working") {
      if (task.delivery !== undefined && task.delivery.state !== "accepted") return;
      // still working after a restart: the session and prompt may already exist, don't risk doing either twice
      await this.store.update({
        ...task,
        status: "failed",
        delivery: sessionDelivery("unknown", "executor_interrupted", "unknown"),
        error: {
          code: "delivery_uncertain",
          message: "Task execution was interrupted; delivery may have happened and is not retried."
        }
      });
      return;
    }
    task = await this.store.update({ ...task, status: "working" });
    try {
      const execution = await this.execute(task, { recordDelivery: async (delivery) => {
        const latest = await this.store.get(taskId);
        if (latest !== undefined && !TERMINAL.has(latest.status)) await this.store.update({ ...latest, delivery });
      }, bindSession: async (sessionId) => {
        if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(sessionId)) throw new Error("Invalid native session ID.");
        const latest = await this.store.get(taskId);
        if (latest === undefined || TERMINAL.has(latest.status) || latest.session_mode !== "fresh") return;
        await this.store.update({ ...latest, session_id: sessionId,
          ...(latest.session_provenance === undefined ? {} : { session_provenance: { ...latest.session_provenance, session_id: sessionId } }) });
      } });
      let latest = await this.store.get(taskId);
      if (latest === undefined || TERMINAL.has(latest.status)) return;
      if (execution.delivery !== undefined) latest = await this.store.update({ ...latest, delivery: execution.delivery });
      if (latest.delivery?.state === "refused") {
        await this.store.update({ ...latest, status: "failed", error: { code: "transport_failure", message: latest.delivery.reason_code } });
        return;
      }
      if (execution.text === undefined || latest.delivery?.state === "queued" || latest.delivery?.state === "unknown") return;
      await this.store.update({
        ...latest,
        delivery: latest.delivery === undefined || latest.delivery.state === "accepted"
          ? sessionDelivery("read", "correlated_result", true, false, "correlated_processing") : latest.delivery,
        status: "completed",
        result: { text: execution.text, artifacts: execution.artifacts ?? [] }
      });
    } catch (error) {
      const latest = await this.store.get(taskId);
      if (latest === undefined || TERMINAL.has(latest.status)) return;
      await this.store.update({
        ...latest,
        status: "failed",
        error: {
          code: executionErrorCode(error),
          message: error instanceof Error ? error.message : String(error)
        }
      });
    }
  }
}

function executionErrorCode(error: unknown): string {
  if (typeof error === "object" && error !== null && "code" in error) {
    const code = (error as { code?: unknown }).code;
    if (typeof code === "string" && EXECUTION_ERROR_CODES.has(code)) return code;
  }
  return "agent_execution_failed";
}
