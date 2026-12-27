# Local session link verification

`mesh-graph links verify [--apply] [--json]` inspects every graph node with a
classified catalog role, and every cloud identity. It follows explicit
`supersededBy` and renewal chains. Cycles, ambiguous or absent successors are
reported as dead. Unclassified local nodes are excluded; roles are never inferred
from titles or stale claims.

Claude evidence priority is the newest transcript `bridgeSessionId`, a live
process metadata file, then the newest matching Desktop record. `cse_` IDs are
normalized to `session_` links. Desktop archive evidence is preserved. Cloud
identities supply their own link when no Desktop record matches. This preserves
the registered identity and does not prove remote availability. Bridge-spawn directories alone contain no authoritative local
session association and do not establish a working link.

Codex checks `~/.codex/state_5.sqlite` plus the files listed in `codex_state_dbs`
in `~/.config/agent-mesh/links.json`. Use a JSON array of absolute paths or
`~/` paths. `CODEX_STATE_DBS` replaces that array with an OS path-separated list.
Empty entries are ignored. `CODEX_STATE_DB` selects a single database exclusively.
All opens are read-only. After a query fails, the verifier skips that store for
the rest of the run.

An active thread wins over archived copies. If no row matches, a complete search
yields `dead` and any unavailable store yields `missing`. An absent default store
counts as unavailable, so unmatched threads stay `missing` unless `CODEX_STATE_DB`
selects an available store. A resolved Codex target can retain only its own thread
identity. If the successor chain fails, the original node's identity determines
which link it can retain.

Missing Claude bridge evidence yields `missing`. A newly resolved or replaced link
yields `changed`, subsequent matching checks yield `ok`. `archived` reflects native
metadata. Claude `ok` means a locally evidenced link, not authenticated remote
reachability: this command makes no network calls and never restarts Remote Control.

Without `--apply` the graph is unchanged. Apply appends replayable node events
containing `sessionLink` with checked/changed timestamps and a `session-link:` ref
through existing graph links. Historical refs stay in the link event history.
Claude missing/dead/archived outcomes retain the last known link from `sessionLink.link`,
then current `session-link:session_*` refs (authoritative open graph links when
migrated, node refs otherwise). Migrated refs prefer the newest `since` timestamp
with a stable identity tie-break; legacy refs use lexical order. An observed link
is also retained when neither store has prior evidence. Retained links carry
`lastKnown: true` in JSON results and persisted metadata; status and reason remain
as observed. Fresh successful observations clear `lastKnown`. Consumers must
consult `sessionLink.status`; a retained URL is not remote reachability proof. No node is closed, archived or granted a role.

JSON output includes `checkedAt`, `applied` and `results`, each with node/session,
resolved session, role/project, status, evidence source, reason and successor chain.
Malformed configuration and Claude source errors fail the command.

Source roots use the existing `CLAUDE_SESSION_ROOT`,
`CLAUDE_SESSION_METADATA_ROOT`, `CODEX_STATE_DB`, and `CODEX_STATE_DBS` environment variables, plus
`CLAUDE_DESKTOP_SESSION_ROOT` for Desktop records. Defaults derive from the current
user home. Fixtures must isolate the home directory and all native roots.

## Self observation and catalog metadata

`links verify --session <exact-session-id>` restricts both native reads and graph
writes to nodes of that classified session. The JSON `session` field echoes the
requested scope (null for a full scan). Unknown or unclassified requested sessions
fail before native reads or graph writes. Successor resolution stays available.

`catalog register|update --label-only --role director --project <slug>` declares
metadata without acquiring, replacing or renewing any role claim. It permits
multiple native Directors to be catalogued for one project. An existing live claim
on the same identity still prevents conflicting role/project metadata. Operational
state writers continue to require their exact active claim token.

## Cloud catalog labels

`catalog register|update` accepts an existing `claude-cloud:<scope>:<native-id>`
identity. Use `cloud register` first for a new attested cloud identity. Cloud
catalog operations change only role/project/title/status metadata, never native
adoption, activity, transport state or leases. `role claim|heartbeat|check|release`
accepts the same exact cloud identity once it is registered; any other cloud form is
refused. Cloud summary and runtime mutation options are refused.

`catalog list` includes cloud identities with the same role/project/archive filters.
When stored evidence exists, each row includes `sessionLink` with `link`, `status`,
`lastKnown` and `checkedAt`; listing never probes or fabricates fresh link evidence.
