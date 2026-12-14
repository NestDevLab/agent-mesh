# MCP hub ingress

`src/mcp/mesh-mcp.ts` exposes a provider-neutral, Streamable HTTP MCP handler.
It converts a web-chat request into a normal Agent Mesh A2A `request` envelope.
The task tools add a durable MCP-facing lifecycle around that same governed
request path; they do not bypass the
gateway's context, agent, policy, idempotency, audit, or transport controls.

## Tools

| Tool | Effect |
| --- | --- |
| `mesh_list_agents` | Lists the explicit endpoints exposed by the deployment and their capabilities. |
| `mesh_send` | Transport probe for one exposed endpoint. It does not deliver to agent sessions: use `mesh_call` or `mesh_submit` with `session_id`. |
| `mesh_delivery_status` | Reads recorded delivery lifecycle events. |
| `mesh_call` | Submits a durable task and waits at most 45 seconds (40 by default) for its correlated result. On a busy session with normal priority it returns right away. A task that isn't finished keeps running and is read with `mesh_task_get`. |
| `mesh_submit` | Submits a durable task and immediately returns its handle. |
| `mesh_session_status` | Reads one session's state (`busy`, `free`, `unknown`), title, last step, checklist, mesh queue length and last activity, without the transcript. |
| `mesh_task_get` | Reads an owned task's status and result. |
| `mesh_task_cancel` | Marks an owned task cancelled and ignores a late result. |
| `mesh_thread_get` | Reads the ordered owned tasks in one context. |
| `mesh_agent_sessions_list` | Lists bounded, path-free native session metadata inside one allowed workspace. |
| `mesh_agent_session_create` | Starts a new Codex session with a host-allowed access profile and returns its native ID. |
| `mesh_agent_session_get` | Reads bounded metadata for one allowed native session. |
| `mesh_agent_sessions_search` | Searches visible user and assistant text in native transcripts. |
| `mesh_agent_session_transcript` | Reads a paginated visible transcript for one native session ID. |

The host provides a verified request-scoped principal, its exact tool, agent,
workspace, and domain scopes, a shared rate limiter, and a configured
`AgentMeshGateway`. Codex and Claude are ordinary endpoint records; no
provider-specific API is part of the MCP surface. Delivery and task state are
visible only to the principal that submitted the corresponding request.
Task state is append-only NDJSON and survives gateway restarts. Idempotency is
scoped to the principal, and tasks targeting the same agent are serialized.
Cancellation is cooperative: it makes the task terminal but does not terminate
an already-running agent process.

`mesh_call` and `mesh_submit` accept an optional `session_id`. When present,
the gateway verifies the session against the target agent and authenticated
workspace before creating the task. The task then preserves `session_id`,
`task_id`, `message_id`, and `context_id` through delivery, audit, and result
capture. A session ID is a routing coordinate, not an authorization grant.

They also accept `session_mode: "fresh"`, which starts a new provider session
instead of continuing one; see [Fresh sessions](#fresh-sessions). Omitting both
fields keeps the static route. When `context_id` is omitted the gateway mints
one, and it is excluded from the idempotency comparison, so an exact replay
returns the original task.

`mesh_call` and `mesh_submit` accept `priority`. `normal` (the default) requests
the session's next turn. `urgent` needs `session_id` and attempts to steer a
running Codex turn. A correlated reply is returned when collected; a queue/hold
or steer acknowledgement alone completes with a receipt and no later reply
through the task. Collector timeouts remain `result_timeout` and never trigger
a second send. Claude sessions cannot be interrupted. `delivery` reports the
actual evidence; a busy session alone proves no queue admission. Results carry
`session_state` and a `next_action` describing the task outcome.

### Capability discovery

`mesh_list_agents` returns each exposed agent's configured `capabilities`.
The gateway adds `create_session` to an agent when its session provider has
fresh sessions configured for at least one of the caller's workspaces. Callers should check for it before sending
`session_mode: "fresh"`; the tool call still enforces it.

## Serving safely

For standalone Linux service installation and boot-safe runtime directories, see
[Systemd deployment](systemd-deployment.md). Fleet orchestration is optional.

Mount `createMeshMcpHandler(options).fetch` at `/mcp` using a Streamable HTTP
host. The handler fails closed unless the host passes validated `AuthInfo` and
the configured resolver maps it to a principal. Keep it behind an OAuth-aware
reverse proxy and validate the proxy assertion at the origin. The optional
Cloudflare Access adapter validates signature, issuer, audience, expiry, and an
explicit user or service binding. Do not expose the endpoint directly to the
public Internet without authentication, request limits, and TLS. The handler
rejects legacy MCP traffic and does not start a listener by itself.

## Modular profiles

The HTTP host keeps Agent Mesh as the communication core while exposing
separate least-privilege MCP profiles on one hostname:

| Path | Surface |
| --- | --- |
| `/agent-mesh` | Existing governed A2A request and delivery tools. |
| `/google-workspace` | Read-only Drive search/list/read, Sheets metadata/ranges, Gmail search, and Calendar event listing. |
| `/memory` | Governed AMF tools granted to a dedicated MCP principal. |
| `/workspace` | Aggregated Agent Mesh and Google Workspace tools plus memory availability. |

Each enabled path has its own Cloudflare Access audience. Set
`AGENT_MESH_MCP_WORKSPACE_AUDIENCE`,
`AGENT_MESH_MCP_GOOGLE_WORKSPACE_AUDIENCE`, and
`AGENT_MESH_MCP_MEMORY_AUDIENCE` to enable the corresponding optional profile.
The original `AGENT_MESH_MCP_AUDIENCE` remains mandatory and applies only to
`/agent-mesh`.

Google account addresses and OAuth client selection live in the protected
runtime configuration under `googleWorkspace.accounts`. Access bindings must
also name `allowedGoogleAccounts` (`work`, `personal`, or both). The adapter
executes the absolute `gog` binary without a shell, forces JSON and
non-interactive mode, caps result counts, time, and output size, and exposes no
Google mutation command.

The Google Workspace profile exposes:

| Tool | Read-only behavior |
| --- | --- |
| `google_drive_search` | Full-text search with source metadata and `next_page_token`. |
| `google_drive_list` | Bounded folder listing with `next_page_token`. |
| `google_drive_read` | Reads Docs, PDF, and text-compatible content by ID; returns Sheets metadata and directs range reads to the dedicated tool. |
| `google_sheets_metadata` | Lists spreadsheet title, locale, timezone, sheet names, IDs, and grid sizes. |
| `google_sheets_read_range` | Reads an explicit A1 range as formatted values, raw values, or formulas. |
| `google_gmail_search` | Bounded Gmail thread search without message or label mutation. |
| `google_calendar_events` | Bounded event listing without calendar mutation. |

Text and PDF reads use `start_char` and `max_chars` continuation fields. Every
Drive content response carries the account alias, source ID, name, MIME type,
modification time, link, retrieval time, and a reminder that source timestamps
do not prove every statement is currently true. Unsupported binary formats are
reported without returning their bytes. OAuth failures use the stable
`oauth_reconnect_required` code and do not expose provider diagnostics or
credentials.

Do not point the memory profile at an existing human or harness credential.
Activate it only after provisioning a dedicated MCP principal with explicit
vault, scope, purpose, and operation grants. `memoryRecall.operatorComplete`
selects the AMF interactive MCP handoff and exposes canonical search/read,
proposal/status, document search/read/upsert/tombstone, and bounded Fabric
status. Canonical memory remains proposal-only and document writes retain AMF
revision and idempotency enforcement. The legacy `governedWrite` profile keeps
its revisioned `memory_upsert` compatibility surface and must not be combined
with `operatorComplete`. Until a dedicated handoff exists, keep
`AGENT_MESH_MCP_MEMORY_STATE=setup_required`; the status tool makes that
boundary visible without pretending the backend is connected.

## Delegated agent ingress

A real Codex or Claude route is declared under `tmuxIngress` in the protected
runtime configuration. Omit the block and the gateway keeps its stock adapters,
so every `mesh_send` stays simulated:

```json
"tmuxIngress": {
  "agentSendPath": "/opt/nestdev/tmux-bridge/bin/agent-send.sh",
  "agentType": "codex",
  "meshSocket": "mesh-ingress",
  "timeoutSeconds": 180,
  "routes": [
    {
      "target_agent_id": "agent.ingress.codex",
      "tmux_target": "mesh-codex-ingress",
      "enable_real_send": true,
      "allow_mcp_ingress": true
    }
  ]
}
```

`enable_real_send` and `allow_mcp_ingress` are independent gates and both
default to false: an existing real tmux route does not accept MCP-originated
prompts until it says so. A route may only name an agent the same config
declares, so a typo fails startup instead of creating an unaudited path.

The MCP caller never receives a shell. It submits a prompt, and a local agent
executes under its own sandbox and approval policy. `mesh_call` returns the
correlated reply directly when it completes within the wait bound;
`mesh_task_get` retrieves the terminal outcome later if the task is still
processing. Receipt-only tasks return no later reply. `mesh_send` and `mesh_delivery_status`
remain transport diagnostics, and when `tmuxIngress` is declared `mesh_send`
rejects any target without an MCP-enabled route, except simulated agents. Point a route at a dedicated, least-privilege
ingress session — never at an operator session.

Keep this route off any profile that also reads untrusted content. A caller
holding both `/workspace` Gmail and Drive reads and a live agent route can be
steered by text it reads, which turns an injected document into execution on
the host. Expose the agent route through `/agent-mesh` and the Google reads
through `/google-workspace`, as separate connectors.

## Native session discovery and targeting

Session targeting reuses each provider's durable session store and CLI resume
contract; Agent Mesh does not implement a second Codex or Claude session
manager. Configure the generic host bridge separately from the static tmux
route:

```json
"agentSessions": {
  "agentSessionPath": "/opt/mesh/tmux-bridge/bin/agent-session.sh",
  "agentSendPath": "/opt/mesh/tmux-bridge/bin/agent-send.sh",
  "agentNativeCallPath": "/opt/mesh/tmux-bridge/bin/agent-native-call.mjs",
  "agentManagedInboxRoot": "/var/lib/agent-mesh/claude-managed-inboxes",
  "meshSocket": "mesh-ingress",
  "timeoutSeconds": 180,
  "scanLimit": 500,
  "providers": [
    {
      "target_agent_id": "agent.ingress.codex",
      "agent_type": "codex",
      "workspace_roots": {
        "workspace.example": ["/srv/workspaces/example"]
      }
    },
    {
      "target_agent_id": "agent.ingress.claude",
      "agent_type": "claude",
      "workspace_roots": {
        "workspace.example": ["/srv/workspaces/example"]
      }
    }
  ]
}
```

Grant all four session tools independently in the principal binding. Listing
returns only session ID, logical agent/provider, workspace, discovery status,
and update time. Transcript reads and search results expose only normalized
`user` and `assistant` text with stable event IDs and timestamps; host paths,
reasoning, context records, and tool payloads remain inside the provider bridge.
A discovered session is not claimed to have a free writer. The bridge checks
the live writer immediately before a prompt is sent. An active Codex session
uses Codex's native queue and collects the result only after the uniquely marked
user turn. A session without a writer uses the existing resume/tmux transport.
Codex spawned sub-agent transcripts remain readable and searchable by exact ID,
but current app-server builds reject direct queued turns to those child IDs; the
gateway reports `session_interaction_unsupported` instead of implying a retryable
transport failure. Output from a turn that was already active before the queued
anchor is ignored; if the queued turn does not start before the result deadline,
the accepted request reports `result_timeout`, not `result_uncorrelated`.

An active Claude session is writable when the current gateway process can prove
it resumed the same CLI writer in the same single, unattached tmux pane. Each
reuse rechecks the unique Claude writer PID, its pane ancestry, and the pane
PID; the sender still refuses a busy TUI or occupied composer. This ownership
proof is process-local and disappears on gateway restart. Otherwise Claude is
writable only when the deployment explicitly owns its background inbox
transport. If Claude's TUI omits result text and the terminal collector reports
`result_uncorrelated`, the gateway checks the same authorized session's native
assistant transcript for one exact correlated marker pair. It returns that
reply only when the unique, nonempty match exists; otherwise the typed failure
is preserved. This fallback never sends another prompt.

Managed inbox files are named
`<session-id>.jsonl` under `agentManagedInboxRoot`; delivery additionally
requires exactly one known Claude CLI or Desktop writer and one bound live
supervisor lock (or an explicitly managed legacy inbox reader). The supervisor
lock records the harness and supervisor PID/start identities, so readiness does
not depend on a transient child-reader process during retries. An expired owner
is not ready; its supervisor exits and a replacement owner can claim the lock.
The native call appends a correlated peer request and waits for the matching
final transcript turn. Inbox records are never user approval and cannot expand
the receiver's permissions or mandate. Any other active Claude session remains
readable but fails with `active_external_writer`; the gateway never starts a
second writer or injects terminal keystrokes into an unproven target.

The mailbox root must belong to the harness user and have no group/other write
permission; unsafe roots fail open without activation. Claude SessionStart and
UserPromptSubmit hooks can prepare the mailbox and request a silent background
watcher. The prompt hook is a silent no-op while its owner-bound supervisor is
alive. Set `AGENT_MESH_INBOX_DISABLED=1` for noninteractive/automation launches.
The supervisor adopts the legacy `.cursors/<session-id>.json` when available;
otherwise first activation starts at EOF. It owns its cursor and advances only
after flushing the entire batch, preserving unread messages across owner exit.
See [session inbox hooks](../../tmux-bridge/docs/session-inbox-hooks.md) for the
ownership, cut-over and fail-open contract. Codex inbox hooks are disabled until
a matching producer exists; native Codex queue delivery is unchanged.

Static `tmuxIngress` remains unchanged for dedicated ingress sessions. A task
without `session_id` continues to use that route. A task with `session_id` uses
only `agent-session-transport` as its authoritative result transport, while
the existing simulation and transcript audit adapters remain intact.

## Fresh sessions

`session_mode: "fresh"` asks the target agent's session provider to start a new
session, deliver the message as its first turn, and collect the correlated
result. It is opt-in per provider and per workspace, and currently supported
for Claude only: Claude accepts a caller-chosen `--session-id`, so the task is
bound to its session before anything launches. Codex assigns the id after
launch; use `mesh_agent_session_create` for Codex instead.

For a configured Codex provider, `mesh_agent_session_create` launches an empty
session and returns its verified native session ID. It defaults to `read-only`.
The caller must explicitly set `access_profile: "full-access"`, and the host
must enable that profile in `fresh_session.access_profiles`. Unknown profiles
and unauthorized workspaces are rejected before launch. Existing sessions are
never changed. The returned ID can be used with session tools and later turns.
The gateway checks the new tmux pane, resolves one native ID from the bridge's
launch record, verifies one Codex writer belongs to that pane, and checks the
session cwd against the configured workspace roots. Failed identity or ownership
checks retire only the newly named target.

```json
{
  "target_agent_id": "agent.ingress.codex",
  "workspace_id": "workspace.example",
  "access_profile": "full-access"
}
```

The Codex provider uses the same trusted `fresh_session.workspace_cwd` map and
adds `"access_profiles": ["read-only", "full-access"]` when full access is
permitted. It must also set `full_access_socket` to a distinct, already running
host tmux server whose mount namespace can write the intended workspace. The
gateway checks that the server exists, has a different mount namespace, and
sees a writable workspace mount before launch; otherwise it fails closed. This keeps its own
read-only systemd filesystem boundary and existing session policies intact.
With `access_profiles` absent, only read-only is allowed.

```json
{
  "target_agent_id": "agent.ingress.claude",
  "workspace_id": "workspace.example",
  "session_mode": "fresh",
  "message": "Reply with nonce XYZ",
  "idempotency_key": "fresh-nonce-xyz"
}
```

The result is the normal task handle. `session_id` is the new session, and
`session_provenance` records its origin, provider, agent, and session identity.
`model` and `effort` are `"unknown"`: the launch does not pin them and they are
never inferred from the endpoint name. Later turns address the same session
with `session_id`.

Enable Claude fresh tasks on the provider with a trusted working directory per
workspace. Each directory must lie inside that workspace's `workspace_roots`;
the runtime config is rejected when it is read otherwise:

```json
{
  "target_agent_id": "agent.ingress.claude",
  "agent_type": "claude",
  "workspace_roots": { "workspace.example": ["/srv/workspaces/example"] },
  "fresh_session": {
    "workspace_cwd": { "workspace.example": "/srv/workspaces/example/agent-inbox" }
  }
}
```

The caller never supplies a command, binary, path, or working directory; the
MCP schema has no such fields and unknown arguments are dropped. The gateway
mints the session UUID and runs the bridge's own launcher:
`agent-session.sh --agent claude new <workspace_cwd> mesh-claude-<uuid> -- --session-id <uuid>`
with `MESH_STRICT_READY=1`, so a TUI that never becomes ready fails and its new
target is retired. Before sending, it requires exactly one Claude CLI writer for
that session inside the new, unattached pane, then delivers through the same
correlated result-marker path as other session turns.

| Condition | Outcome |
| --- | --- |
| `session_mode: "fresh"` together with `session_id` | Rejected: `session_mode_conflict` |
| Agent without fresh sessions configured | Rejected: `fresh_session_unsupported` |
| Workspace allowed to the principal but not configured for fresh sessions | Rejected: `fresh_session_workspace_unauthorized` |
| Launch, readiness, or writer ownership fails | Task `failed`: `fresh_session_create_failed`; no other session is used |
| Prompt not delivered | Task `failed`: `transport_failure` |
| Result missing, uncorrelated, or late | Task `failed` with the usual `result_*` code |
| Gateway restarts while the task is `working` | Recover a durable correlated reply first; otherwise close from retained delivery evidence without re-running |

The session UUID is minted once, when the task is created. A replay with the
same `idempotency_key` and input returns that task and session and starts
nothing new; the launch itself is also idempotent because an existing target
with that name is reused rather than relaunched. A session created before a
delivery failure or cancellation stays running and is not reused by another
task.

Session profiles (for example a read-only reviewer and a write-enabled
implementer) are not implemented yet. When added, they must be server-side
allowlisted launch profiles that the caller can only select by name.

### Codex delivery guarantees

Native session calls preserve the original writer for active sessions. Cold
Codex resume explicitly restores the last recorded model, reasoning effort,
approval policy, sandbox settings, and working directory instead of inheriting
bridge or app-server defaults. Missing or unsupported policy fails before launch.
Gateway-driven resume requires a ready TUI and never submits to a leftover shell.

Task ordering is per agent/session pair; a slow session does not block unrelated
sessions. Cancellation remains cooperative and does not release that session's
execution slot while its previous executor is still running. Native result
collection follows matching transcript rollover and distinguishes accepted
requests with result timeouts/parsing errors from transport rejection. Consumers
must retain the task handle and must not resend an accepted request merely
because its result could not be collected.

## Isolated writable sessions

`mesh_call` and `mesh_submit` accept `access_mode` (default `read-only`; opt-in `workspace-write`).
See [workspace-write-sessions.md](workspace-write-sessions.md) for exact policy, worker confinement,
configuration, activation, rollback and acceptance limits. No repository is enabled implicitly.

### Read-only Plexus ledger joins

`mesh_plexus_work_items` delegates filtering and multi-key sorting to the existing
`plexus.workItems` core. `mesh_plexus_ledger_sessions` delegates owns/works-on
relations to `plexus.ledgerSessions`. Neither endpoint writes the ledger, graph,
group store or consumer cursors. Only exact authorized refs are dispatched to storage-owned `query`, per scheme and batches of at most 200 that also fit the actual JSON-encoded request byte limit (including escaping), bounded by the protocol and optional adapter/configuration `maxRequestBytes`; adapters must advertise `query`. Missing, malformed, or incompatible responses fail closed without a broad-read fallback. Full scalar fields (including empty/long values) and canonical `sourceRevision` are preserved. Work-item fields are read through the configured
storage-owned adapter on every call; the gateway has no metadata store.

Before core filtering or sorting, each row must have the protocol's required
`ref`, single-line `title`, normalized `status` and timezone-qualified ISO
`updatedAt`. Optional canonical metadata is validated and unknown envelope keys
are discarded. `sortKeys` contains at most 128 named finite numeric ranks;
complete scalar `fields` retain empty, null and long values without the legacy
1,024-character limit. Source-provided top-level aliases `priority`, `size`,
`project` (strings) and `waiting_joseph` (boolean) are validated and preserved
without rewriting raw fields. Invalid metadata rejects the complete read.

If the dispatcher rejects a query response solely for exceeding its output byte
limit, the reader discards that attempt and bisects its exact ref batch. Each
successful sub-batch is validated independently before aggregation. Other errors
and oversized singleton responses fail without retry or a broader query. These
reads have per-item source revisions; the adapter protocol provides no atomic
cross-batch snapshot token. Failed attempts contribute no rows to the result.

The complete ephemeral result has a separate resource budget:
`plexusLedger.maxResultBytes` defaults to 128 MiB and accepts 1 KiB through
256 MiB. The collector and subprocess buffer enforce the same budget. Results
above it fail atomically; no fields or refs are truncated and no partial page is
returned. Grant cardinality (up to 10,000 refs) is an authorization bound, not a
promise of unlimited result volume. A synthetic 10,000-row read with 6,000 scalar
characters per row exercises the default budget beyond the former 16 MiB limit.

Enable `plexusLedger: { "bridgeRoot": "/opt/mesh/bin" }` in private runtime
configuration. The trusted directory contains `plexus.mjs`, `mesh-graph.mjs` and
`mesh-ledger.py`. Tools stay denied without a static principal `ledgerReadGrants`
entry containing `workspace_id`, exact `ledger_refs`, and independently granted
`session_ids`; optional `group_refs` exposes only those group links. Each exact
ref list admits up to 10,000 entries, so authorization is not limited by the
200-item response page. Duplicate workspace grants and incompatible refs fail
explicitly. Refs use the versioned Unicode 15.0 item-reference contract (up to 512 Unicode code points, printable non-whitespace item component, scheme permitting dot and plus);
there is no normalization, truncation, prefix grant or authority inferred from a
link. Existing group grants and item leases remain separate.

The user path is owner-only. Configure the owner's opaque verified principal ID
as `plexusLedger.ownerPrincipalId` in private runtime configuration. Only that
user principal can discover or invoke the tools through the user path; workspace/ref grants alone do
not confer ownership. The server reloads the owner designation for every request
and checks it before any graph or adapter read. Tool arguments cannot nominate an
owner. Core `workItems` still rejects callers with a scope; the wrapper does not
expose an alternate path for scoped callers.

Optional work-item arguments are `workspace_id`, `filter`, `sort` (an array such
as `["due:asc", "priority:asc", "size:asc"]`), `include_closed`, `limit` (1–200),
and `cursor`. Core owns field operators and ordering, including missing values.
Authorization restricts both ledger rows and graph identities before core user
predicates execute. Pagination occurs afterwards. Cursors bind the principal,
exact grant, query and ephemeral result fingerprint; revocation or source changes
invalidate the old cursor. No metadata or cursor state is persisted. Source item
`updatedAt`, `graph_revision`, `grant_revision` and `result_revision` are distinct;
the result fingerprint does not claim to be a canonical source revision.

Runtime authorization is reloaded for every request, so changing or revoking a
configured grant is checked on the next page as well. Responses omit machine
paths from the ledger-sessions view. Native identities and cloud links require
independent session grants, and group links grant no visibility or lease.


### Explicit read-only service delegation

An Access service identity may expose the two Plexus reads only through an explicit
runtime binding with `kind: "service"`, `plexusLedgerReadDelegate: true`, nonempty
`ledgerReadGrants`, and the individual read tools in `allowedTools`. The flag is
rejected on users, without grants, with any other allowed tool, or with a nonempty
`allowedGoogleAccounts` list. An omitted or empty Google account list grants no Google access. Delegation does
not set `plexusLedgerOwner` or change the existing user owner pin. The principal is
still derived from the verified service assertion's `common_name`; never bind a
browser-provided selector.
Verified user assertions (email present) still require a nonempty `sub`. For service
assertions without email, a nonempty `common_name` remains mandatory; a nonempty
`sub` is retained as subject. Only an absent or empty-string `sub` allows
`common_name` to supply the subject; a present non-string `sub` is rejected. Origin
signature, issuer, audience and expiry validation and the nonempty identity-subject
check remain unchanged.


Delegation is confined across **every MCP profile**, even when their Access
audiences are identical. The `/agent-mesh` endpoint and `workspace` hub expose only
`mesh_plexus_work_items` and `mesh_plexus_ledger_sessions`. The `google-workspace`
and `memory` hubs register no tools for a delegated service. In particular, no
Google tool, memory recall or operator-complete tool, or `memory_backend_status`
is exposed, regardless of injected account grants or the configured memory runner.
Direct calls to unregistered tools are denied without invoking any runner.

The enable flag is not the service profile discriminator. A service declaring
Plexus tools or `ledgerReadGrants` (including an empty list) remains reserved for
Plexus even without the flag. The Access principal resolver denies that identity
when `plexusLedgerReadDelegate` is absent, before any mesh or hub tool dispatch.
The hub, mesh registration and facade also confine this declared scope if a
principal is injected directly. Nonempty Google account grants and unrelated
mesh tools are invalid for this reserved scope, even after disabling the flag.
Removing only the flag is therefore a read revocation, not a transition into an
implicit memory/Google profile. Removing the entire binding separately denies the
same verified credential without invalidating unrelated bindings. Service profile
reclassification is a separate privilege change: do not erase all Plexus scope
metadata as a revocation recipe; revoke the flag or remove the binding instead.


The mesh registration early return and facade mutation guard remain independent
lines of confinement, including when an injected principal has an extra tool. Each invocation rechecks delegation, allowed tools,
workspace and exact ledger/session/group grants. Removing the delegate flag or a
grant denies the next request; no write tool is added. Service credentials identify
the application server, not its end user. A consuming application must enforce its
own Space/user authorization before releasing any complete result, and configure
separate workspace/grant boundaries where visibility differs.

No Access policy, service token, binding or runtime restart is provisioned by this
source change. Keep service tokens server-side and send them to Access, which still
must supply a signature/audience/expiry-verified assertion to the origin.


### Versioned ledger views

The existing `mesh_plexus_work_items` tool accepts `view: "plexus.ledger-view/v1"`
with `format: "json" | "md"` and `fallback: "director" | "project"`. This mode requires
an authenticated user owner on every request, before any ledger read. Existing service
read delegation retains its original query contract. The versioned response follows
`packages/tmux-bridge/schemas/plexus-ledger-view-v1.schema.json` and the shared CLI
`mesh-graph query view`. Both use the Plexus join, sorter, filters and Markdown renderer.

`plexusLedger.viewConfig` optionally points to a private view profile. Project aliases,
thread mappings, Director fallbacks, display labels and ranks belong there. A profile
revision change invalidates outstanding cursors. Markdown responses include the versioned
JSON page in `structuredContent`, including `next_cursor`. Exact ledger, session and group grants
are applied before predicates and pagination. Group membership grants no visibility.
Raw scalar ledger fields remain intact, and missing relationships remain explicit nulls.


### User-only Plexus profile (candidate)

The opt-in `/oikuma` profile requires both `AGENT_MESH_MCP_OIKUMA_AUDIENCE`
and `AGENT_MESH_MCP_OIKUMA_AUTH_JOURNAL`. It accepts signed, unexpired user
assertions for the dedicated audience and exposes only the two Plexus read tools.
Service identities are denied. This change does not activate or deploy the route.

The authorization journal is the sole binding, owner and grant authority for this
profile; ordinary runtime bindings do not update it. Initialize and update it
with `node packages/gateway/scripts/update-authorization.mjs JOURNAL < UPDATE.json`
after building the gateway. The update document contains `expectedRevision`
(initially 0), `policy: {bindings, ownerPrincipalId}`, and optional
`revokeAssertionDigests` (SHA-256 hex digests, never assertions). Use synthetic
values when documenting the policy. The parent directory must already exist,
be private and writable only by the operator; the gateway needs read access.

Every grant/binding change, revocation and restore appends a new revision under
an exclusive writer lock and an exact revision comparison. Restore a previous
policy by submitting its contents against the current revision; never restore,
truncate, replace or rotate the journal with an older copy. Runtime configuration
rollback must preserve it. No other policy writer is supported for this profile.
A partial append, unexpected writer lock or revision conflict stops the update;
inspect it without a blind retry or lock removal. Archive/back up the complete
history independently of runtime releases. Journal loss or corruption requires
operator recovery before this profile can serve again. The process rejects
observed regression; arbitrary out-of-band storage rollback across a restart
is outside this cooperative protocol and must be prevented by storage ownership.

Authorization is checked before admission and again before any buffered bytes
are released. A changed revision discards the result even when the policy was
revoked and restored between observations. Cursor policy includes that revision.
Local assertion revocation persists across policy restores and process instances,
so an otherwise valid assertion is denied before its expiry without upstream
reads. Revoked digests cannot be removed by the update API. This is gateway-local
revocation; it does not claim online qualification of provider-side Access session
revocation. Signature and expiry verification remain mandatory.

Before enabling the profile, independently qualify that the upstream proxy does
not expose `/oikuma` externally. No assertion or user payload may be logged.

## Session selectors and delivery evidence

Session-taking tools resolve a selector once, through the selected provider,
prior to session authorization, task binding, queue selection and idempotency.
Accepted selectors are native UUIDs, `local_<uuid>`, `session_…`, `cse_…`, and
`https://claude.ai/code/session_…` (or its `cse_…` form). The native metadata and
Plexus catalogue used by `session-link-sources.py` supply the aliases; no alias
store is created. PID/Desktop metadata and the graph are checked first; a hit
opens no transcript when it supplies local evidence. Unconfigured IDs use a
bounded fallback: newest transcripts first, 32 KiB head plus 32 KiB tail per
file, 1 MiB total. Missing evidence stays `session_selector_unknown`.

An explicitly configured cloud ID first requires a complete negative local
check. That check streams transcripts at nice level 19 and idle I/O priority,
with a 60-second helper deadline and 65-second gateway bound. Concurrent checks
share in-flight work. A private in-memory checkpoint records file identity,
size, mtime/ctime and catalogue successors; later checks stat the sources and
reread only new or changed contents. The checkpoint crosses the helper's stdin
and is capped at 10 MiB. It is never a new persistent store. A failed check drops
the checkpoint. Principal and workspace checks still apply to admission.

Admission fixes the task destination. Immediately before a cloud send, the
provider refreshes the local check without redirecting or authorizing a local
recipient. Any local evidence refuses the saved cloud send with
`destination_changed`, attempted false. A removed route or incomplete/failed
check refuses it with `destination_unverified`, attempted false and retryable.
A new task must resolve and authorize any replacement destination normally.
Already-authorized reads also keep their canonical destination.

Both modes validate metadata/graph shapes and skip malformed records. Limits are
256 KiB per metadata file, 8 MiB metadata total, 32 MiB for the graph, 20,000
paths per source and 32 candidates. The graph cap accommodates the measured
approximately 14.5 MiB catalogue. Bounded helper work has a four-second deadline;
its gateway lookup, candidate inspection and authorization share ten seconds.
A complete check scans oversized non-bridge transcript lines without retaining
them; an oversized record containing bridge evidence fails safely. There is no
new alias store. Any found local evidence, including denied evidence, wins.
Graph selections use the same provider resolver and exact graph grants, retaining
qualified graph identities. Unknown or unauthorized selectors return
`session_selector_unknown`; unsupported syntax (including `cshk_`) returns
`session_selector_unsupported`; multiple authorized matches return
`session_selector_ambiguous`. Neither errors nor aliases disclose unauthorized
candidates or grant access to another workspace, principal or worker binding.

New tasks carry a `delivery` record independently of task/result status:
`state`, `reason_code`, `attempted` (`true`, `false`, or `"unknown"`), `retryable`,
`timestamp`, and `evidence_kind`. Older records and `transport_failure` errors
remain readable. There is no inferred receipt when reading an old record.

| State | Evidence |
| --- | --- |
| accepted | Gateway admission or correlated native steer acceptance |
| queued | Native queue acknowledgement, a communications hold, or capacity deferral |
| delivered | Recipient input/transport observation, separate from the result |
| read | Correlated processing output; never human comprehension |
| refused | Proven no-send refusal; a busy composer uses `session_busy`, retryable |
| unknown | Uncertain attempt, mismatched receipt, or interrupted executor |

A proven held/queued or native steer acknowledgement completes the task with a
short receipt explicitly saying no reply comes back through this task. That text
is a transport receipt, never an assistant reply. An uncertain attempt fails with
`delivery_uncertain`; a collector timeout fails with `result_timeout`, retaining
its established delivery state and explicitly telling the caller not to resend.
A refusal fails with `transport_failure`. Receipt-only working records reach the
same terminal outcomes on restart without executing again. An interrupted gateway
admission alone proves no send and becomes uncertain. Task and maintenance drain
counts therefore return to zero when receipt processing finishes.

One pure `taskOutcome` function classifies correlated durable records for live
gateway execution, audit recovery, and broker execute/recover. It retains delivery,
collector errors and a verified native ID together; the coordinator only persists
that normalized outcome. `waiting_capacity` without a structured receipt is
reconstructed as queued. `delivery_receipt_only` is a compatibility message, never
a collector error. The live collector may wait for a result; recovery never sends.
The outcome table checks complete terminal-record parity for both routes, including
all collector codes and fresh native identity. No duplicate classification runs
in the recovery path.

Public task errors use only the fixed code/message list in `task-outcome.ts`,
including when reading older task records. Unknown codes become
`agent_execution_failed`. Transport stderr, collector diagnostic text and
exception messages stay out of public task errors; raw adapter diagnostics remain
in private audits, which are not exposed as MCP tools.

Do not enable a capacity limit on a route until recovery also reads its durable
delivery record after a stop between the delivery write and the audit write.
That crash boundary is not fixed here: audit-only recovery can still report an
unknown outcome while a capacity item remains pending.

Before closing a working task after restart, the coordinator reads durable,
exactly correlated delivery audits or the broker journal through `/recover`.
A saved reply, delivery `read`, native fresh-session binding and task completion
are persisted together in one task update. Receipt-only audit/journal evidence
also restores its verified fresh native binding with the terminal receipt in one
write. A durable reply takes precedence over a later receipt-only audit.
Recovery never invokes execution.
Without a durable reply it retains the no-resend terminal outcome. Stale broker
evidence cannot downgrade stronger delivery proof. Recovery of a broker journal
retains the original request session identity across later native-ID binding.
The gateway reads the initial durable task event when requesting broker recovery,
so journals written by earlier brokers also match the original request hash.

The workspace broker protocol and journal carry the optional `delivery` object;
the gateway records it before interpreting results/errors. Receipt-only replies
also carry a safe `delivery_receipt_only` legacy error saying no reply comes back
through the task and not to resend. Older routers terminate with that clear error,
including after an older broker replays the journal. New routers use the valid
structured delivery instead of that compatibility error. Older peers keep
correlated text replies; without evidence their outcome is `unknown`, including
old queued/refused/error responses. The read-only recovery RPC is scoped by the
same worker grant and request identity, has a five-second timeout and does not
write a new journal entry. An uncertain capacity dispatch also closes its queue
item and retains the claim, so draining it cannot send again.

The gateway and bridge must come from the same release, including upgrade and
rollback. Before the first native send, the gateway runs only the configured
helper's `--help` and requires it to list `--receipt-exit-code`. The probe does
not address a session. A successful capability check is shared/cached per process
and helper path; failed checks are not cached. A missing/unsupported helper is
refused with `bridge_version_mismatch`, attempted false, and an operator message
to install the matching gateway/bridge release. There is no legacy protocol
selection or retry of a native send.

The gateway opts into `--receipt-exit-code` on native calls. The bridge then
signals a transport receipt with exit 83 and
`schema: "agent-mesh.transport-receipt.v1"`; both framing and identity are checked.
On reply-capable calls exit 0 always carries the result, even if its JSON uses
the reserved schema or other receipt-shaped fields. Delivery-only calls require
the versioned schema: unsupported stdout is unknown, never a reply. CLI callers
without the option retain their existing exit codes. A framed receipt with
mismatched routing/correlation is unknown. The tmux bridge uses exit
82 for pre-paste correlation rejection: refused, attempted false. Exit 66 keeps
its post-submit collector-error meaning; the known old pre-paste error text is
also treated as a no-send refusal for compatibility with older bridges.

The external queue owns deferred delivery. This change adds no background observer
or return route. Result timeouts/parsing failures preserve delivery evidence.
Cached gate acceptance alone proves neither delivery nor processing. Retries or
fallback require proven no-send conditions and a separately authorized request,
never just a failed collector. Terminal results and receipts survive stale updates.

Writer inspection retries once only after an unexpected subprocess crash and
strictly before sending. Ownership refusals and sends are not retried. Task delivery
and the diagnostic log retain the same sanitized diagnostic: exit code, allowlisted
error class, errno-style code (or `UNKNOWN`), and the basename/line of the first
allowlisted script stack frame when present. No message text, raw stderr or paths
are retained. The cause of earlier exceptions remains unknown.

Persistent delivery/dispatch events retain the legacy status vocabulary for
rollback readers. Precise new semantics are stored in the separate `delivery`
object: `read` uses legacy `delivered`; `accepted`, `refused`, and `unknown` use
legacy `stubbed`. A tmux queued receipt also uses legacy `stubbed` so the previous
adapter deduplicates it instead of sending again. Event types follow the stored
legacy status. Terminal task statuses remain unchanged. The release-reader fixture
pins source from the rollback release and checks replay, validation and restart
without resending. Legacy `stubbed` is a compatibility marker; clients use the
`delivery` object for the precise outcome.

The lightweight session status reader first inspects a 1 MiB transcript tail. If
that contains no recognized turn state, it looks back at most 8 MiB before returning
unknown. It never revives a prior active turn past an observed completion or
abort; an older start beyond that budget can still be unknown.
