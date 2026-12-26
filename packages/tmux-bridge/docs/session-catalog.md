# Session catalog and role claims

The existing graph event stream is the canonical catalog and claim ledger. No extra owner files
are authoritative. Discovery includes Claude and Codex persisted sessions; unspecified roles remain
`unclassified` rather than inferring authority from titles. Catalog labels and runtime status are
separate: a label does not grant a lease or prove a process is running.

```sh
mesh-graph catalog backfill --agent claude
mesh-graph catalog backfill --agent codex
mesh-graph catalog register --session codex:<uuid> --role worker --project example --title "Implement search"
mesh-graph catalog update --session codex:<uuid> --status waiting
mesh-graph catalog list --project example
mesh-graph role claim --session claude:<uuid> --role director --project example
mesh-graph role heartbeat --session claude:<uuid> --role director --project example --claim-id <claim-id>
mesh-graph role check --session claude:<uuid> --role director --project example --claim-id <claim-id>
mesh-graph role release --session claude:<uuid> --role director --project example --claim-id <claim-id>
mesh-graph role list
```

Registration inspects the native transcript when the session is new. Backfill reads full transcript
history using the discovery path, keeps explicit catalog titles, and reports skipped sources. Claude
briefs following `</note>` supply the title; instruction-only Codex messages are skipped.

`director` is singleton per project. `daily` and `holding-director` are global singleton roles.
Other lowercase slug roles are supported and their explicit claims are logged per project/session.
Claims use the graph lock and one event per transition. The default TTL is 4200 seconds;
`--ttl` accepts 1 through 86400 seconds. Merely observing session activity does not renew a lease.
Heartbeat, check and release require the exact returned claim id. Expired owners are reported as
`stale` and cannot heartbeat; even a stale claim requires explicit takeover naming its claim id:

```sh
mesh-graph role claim --session codex:<uuid> --role director --project example \
  --take-over <incumbent-claim-id> --reason "Explicit handoff"
```

A takeover atomically marks the previous claim and session superseded, closes its open ledger links
and lineage edges and copies them to the successor (omitting self edges). The old token is fenced.
An explicit same-session renewal also requires the incumbent id once expired and generates a new token.
Automatic clients must never add takeover to a conflict retry. A live takeover is an operator decision.

To return a role to a superseded session after the holder releases it, run:

```sh
mesh-graph role claim --session claude:<uuid> --role director --project example \
  --reinstate --reason "Original holder resumed work"
```

Reinstatement requires an open, unarchived session and a reason. A live claim blocks it even
with `--take-over`. For a stale claim, add `--take-over <stale-claim-id>` to supersede its holder
and inherit its links and edges. A released holder keeps its catalog status and relationships.
The new claim records `reinstated: true` and the reason in the same `role.changed` event.
The restored session becomes active with a fresh token. Its old successor pointer is cleared
and earlier outgoing renewals remain in history but stop redirecting links and resume queries.

This is cooperative exclusion: consumers must acquire before starting, check the token before every
state mutation and heartbeat during work. An expired or superseded writer must stop immediately.
A claim alone cannot kill a process or make an unrelated filesystem write atomic with lease checking.
Use the Director state writer's integration for enforced checks at the write boundary.

The CLI exposes mutations locally. Existing scoped gateway queries retain their authorization
boundaries; the local catalog and claim ledger must not be exported as an unscoped remote MCP tool.

A local consumer can execute a bounded state command while holding the same graph lock as takeover:
`role run` takes the usual lease identity plus `--input -`, reading JSON `{ "argv": ["program", "arg"],
"stdin": "optional input" }` from stdin. No shell is used. It checks the exact unexpired lease and
holds the lock until the child exits (30 second timeout). The child receives guard PID and claim
markers. This local operator primitive is never exposed by the gateway. Only short state commands
belong here; the attention loop itself must not hold the graph lock.
On Linux the lock is released only after every process in the command's group has ended. If one is
still there 4 seconds after the command exits, `role run` fails and keeps the lock, with the pid and
start time of each remaining process in `graph.lock/survivors.json`. Other commands then report
`graph is busy`. The lock can be taken over once it is older than 60 seconds and none of those
processes exists any more. Age alone is enough only for a lock without that file.

Recover an invalid survivor record: if `survivors.json` is damaged or incomplete, writers fail with
`invalid survivor record` and never take the lock over. List the processes of a guarded command with
`command grep -l PROJECT_DIRECTOR_GUARD_CLAIM /proc/[0-9]*/environ 2>/dev/null`, as the user that runs them,
and end the ones that are left. A process stuck while ending may not be listed, so restart the host
if you are not sure. Then remove the `graph.lock` directory.

A session holds one outstanding role claim at a time. Release it before changing role or project;
the holder may release an expired claim with its exact token. This prevents a partial takeover from
silently fencing unrelated grants.

Catalog rows always have a readable display title. `titleSource` is `operator`, `native`, or
`unavailable`; the last case displays a temporary runtime/id label without overwriting the raw
transcript facts. A missing or encrypted brief is not a recovered title. Discovery reports
noncanonical child transcript names separately; those names are not native session UUIDs.
