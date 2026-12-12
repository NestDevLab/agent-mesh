# Plexus browser reads v1

The gateway serves the following same-origin GET routes under `/api/plexus/v1`.
Access assertions use the same issuer, audience and principal bindings as
`/agent-mesh`. Responses include `version: 1` and use `Cache-Control: no-store`.

| Route | Query | Access and response |
| --- | --- | --- |
| `/work-items` | `workspace_id`, `filter` (JSON object), `sort` (comma-separated), `include_closed` (`true` or `false`), `fallback` (`director` or `project`), `limit`, `cursor` | Owner with the exact ledger grant and the `mesh_plexus_work_items` tool. Table fields from `plexus.ledger-view/v1`, source result revision, and up to one page of authorized source error references with an overall error count. Default 100 and maximum 200 items. |
| `/work-items/sessions` | Required `ref`, optional `workspace_id`, `limit`, `cursor` | Same exact ledger and independent session grants as `mesh_plexus_ledger_sessions`. Returns graph session identities, titles, states and the authorized `owns` or `works-on` links for that ref. Default 25 and maximum 100 linked sessions. |
| `/sessions` | Required `target_agent_id`, optional `workspace_id`, `archive` (`exclude`, `include`, or `only`), `title`, `limit`, `cursor` | Same target, workspace and tool grants as `mesh_agent_sessions_list`. Returns scoped session catalog metadata and discovery coverage. Default 25 and maximum 100 sessions. |
| `/sessions/:id` | Optional `target_agent_id`, `workspace_id` | Same target, workspace and tool grants as `mesh_agent_session_get`. A separate `mesh_session_status` grant adds live state, last activity and queue length. |

Use the same workspace selection rules as the equivalent MCP call. Session
detail accepts native IDs and local graph IDs such as `codex:<uuid>`. The
gateway resolves the target from its configured providers and the caller's
agent grants. Supply `target_agent_id` when more than one eligible provider
matches. Ledger links preserve the source graph identity, including
account-qualified cloud identities. Cloud detail uses the native ID and the
gateway's configured workspace-specific provider binding. A ledger link alone
grants no access to the catalog or detail routes. The browser views carry an
explicit subset of display fields and identities. In particular, item source
fields, app thread links, session summaries, paths and live checklist text stay
outside these responses.

For collection routes, pass the returned `next_cursor` back as `cursor` with
the same query. A null cursor marks the final page. The gateway binds the opaque
cursor to the principal, current grants, route, query and result revision. A
changed result or scope, a foreign token, or a gateway restart returns HTTP
409 with `error.code` set to `cursor_stale`. Begin again without the cursor.
Requests reuse the MCP tool rate limits and recheck the principal before
returning source data. Access failures return 401 or 403, unavailable session
detail returns 404, and a shared rate limit returns 429.
