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
of admitted rows cannot exceed `limit`. HTTP 422 `snapshot_too_large` means
the selection or depth needs to be reduced. The snapshot traverses only
admitted relationships. Denied neighbours, their incident edges, and their
ledger links are omitted. Domain grants apply to individual graph nodes
before aliases merge into one session. Only admitted aliases contribute
session metadata, and both original endpoints of a lineage edge must be
admitted. Excluded aliases and edges do not count toward the row limit.
Ledger links require a granted ref and a visible session. The views omit
paths, host labels, raw session summaries and link evidence.

Read changes with the returned `next_cursor`. Cursor scope includes the
principal, grants, workspace and normalized ref filter. Session seeds and
depth select the snapshot's expansion. With a ref filter, the cursor also
keeps the session membership of the returned snapshot across pages. Session
and lineage effects can match a session in that original snapshot, including
an expanded neighbour that no longer has a path to the ref, or a session
with a current open link to a selected ref. Ledger-link effects still match
the selected refs. Without a ref filter, the feed covers the authorized
workspace. Current grants and the same alias and edge endpoint rules apply
during replay. Each page returns at most `limit` events. A page may end within
a source record, in which case the next request resumes at its remaining
admitted effects.

`seq` counts admitted effects from this snapshot cursor. It starts at one
and continues on subsequent pages. `eventId` identifies an effect across
retries and page sizes, independent of other effects in its source record.
Use it to deduplicate and refresh the subgraph when its relationships change.
An empty page returns the supplied cursor unchanged, including when retained
records contain only filtered effects. The reader streams retained records
and reconstructs the graph state needed for admission.

HTTP 409 `cursor_stale` means the cursor is incompatible, predates retained
history, or belongs to a previous gateway process. Obtain a fresh snapshot.
Access and grant failures return 401 or 403, malformed queries return 400,
shared MCP rate limits return 429, and source failures return 503.
