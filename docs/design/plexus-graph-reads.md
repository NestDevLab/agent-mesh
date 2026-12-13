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
principal, grants, workspace and normalized ref filter. The cursor carries
the original session seeds, depth, and snapshot size limit. Read changes
using the same ref filter. A ref seed contributes a ledger row while it
has an open link to an admitted session.

Session and lineage effects can match a member of the original ref-filtered
snapshot or a session with an open link to a selected ref. A ledger-link
effect can match any granted ref when its subject was in that snapshot.
Without a ref filter, typed effects cover the authorized workspace.
Current grants and the same alias and edge endpoint rules apply throughout.

For each retained source record that changes the scoped snapshot, replay
returns an admitted effect or a `snapshot.invalidated` event. This covers
changes to session, lineage, link and ledger rows, and transitions across
the snapshot size limit. The invalidation carries only `eventId`, `seq`,
`at` and `type`. Treat a page with events as a signal to refresh the snapshot
with its original selection. Typed events describe graph activity and can
also arrive when the snapshot payload stays the same.

Each page returns at most `limit` events. A page may end within a source
record and the next request resumes at its remaining admitted effects.
`seq` counts delivered effects from the snapshot cursor, beginning at one.
`eventId` identifies an effect across retries and page sizes. An empty page
returns the supplied cursor unchanged.

The reader streams retained records over the compacted active baseline.
It keeps current nodes, open links and active edges in memory, and skips
historical rows. It checks the snapshot generation by file identity after
reading the journal. If compaction replaces that generation during replay,
the read fails and can be retried from the supplied cursor.

HTTP 409 `cursor_stale` means the cursor is incompatible, predates retained
history, or belongs to a previous gateway process. Obtain a fresh snapshot.
Access and grant failures return 401 or 403, malformed queries return 400,
shared MCP rate limits return 429, and source failures return 503.
