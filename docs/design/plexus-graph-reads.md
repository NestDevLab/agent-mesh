# Plexus graph reads v1

The gateway exposes two same-origin GET routes. Responses use `version: 1`
and `Cache-Control: no-store`. Requests use an expiring RS256 Cloudflare
Access assertion for the Agent Mesh audience and the same principal binding as
`/agent-mesh`.

| Route | Query | Equivalent MCP tool |
| --- | --- | --- |
| `/api/plexus/v1/graph` | `workspace_id`, `refs` and/or `sessions`, `depth` 0–2 (default 1), `limit` 1–200 (default 100) | `mesh_plexus_subgraph` |
| `/api/plexus/v1/graph/changes` | `workspace_id`, the snapshot's `refs` if supplied, `cursor`, `limit` 1–200 (default 100) | `mesh_plexus_changes` |

Pass arrays of up to 20 refs and/or qualified graph session IDs. Use JSON
arrays in HTTP query parameters such as `refs=["fixture:item-a"]`.
Either transport can continue the other's cursor. A single
workspace grant supplies the default workspace. Each route checks its own
tool grant, the exact workspace's ledger and session grants, and any allowed
graph domains. Service principals also require explicit Plexus read
delegation. Graph grants are independent of session catalog access.

Snapshots return `sessions`, `ledgers`, `links`, `edges` and a
`next_cursor` at the head of the same graph projection. The combined number
of returned rows cannot exceed `limit`. HTTP 422 `snapshot_too_large` means
the selection or depth needs to be reduced. A denied neighbour may appear
as an opaque, principal- and workspace-specific placeholder without its
identity or incident edges. Ledger links require a granted ref and a visible
session. The views omit paths, host labels, raw session summaries and
link evidence.

Read changes with the returned `next_cursor`. Cursor scope includes the
principal, grants, workspace and normalized ref filter. Session seeds and
depth select the snapshot's expansion. The feed carries ordered changes for
the corresponding authorized workspace and optional ref filter. Use
`eventId` to deduplicate and refresh the subgraph when its relationships
change. A replay batch can exceed the requested page size to keep a single
source event's effects together. Store the returned cursor even for an
empty batch. A cursor can advance across events the caller cannot see.
The reader streams retained history to reconstruct graph state for replay.

HTTP 409 `cursor_stale` means the cursor is incompatible, predates retained
history, or belongs to a previous gateway process. Obtain a fresh snapshot.
Access and grant failures return 401 or 403, malformed queries return 400,
shared MCP rate limits return 429, and source failures return 503.
