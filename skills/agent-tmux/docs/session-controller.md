# Global session controller

`bin/session-controller.py` is the single deterministic user-service loop. It calls
no model on a quiet cycle. Project Directors run only on external input: they must
not create cron jobs, recurring automations, event timers, or self-renewal loops.

Plexus role `global-controller` is globally unique, including across projects and
runtimes. Register an existing native session, claim with `--project global`, and
put its exact session and claim IDs in private configuration. Never use a local
Director claim for this process. The controller heartbeats the global claim, maintains only already-active project Director leases with the fenced `role maintain` operation, and
runs observation/enqueue inside `role run`; takeover fences the old dispatcher.
A local nonblocking lock also rejects duplicate processes using the same state.
Restart never silently steals an expired or superseded claim: inspect and use an
explicit named native takeover only when authorized.

Configuration (private paths, identities and repository names stay outside source):

```json
{
  "session": "codex:<native-uuid>",
  "claim_id": "<exact-global-claim>",
  "owner_project": "global",
  "mesh_bin": "<installed-bridge-bin>",
  "state": "<private-state>/controller.json",
  "mode_file": "<fallback-state>/mode",
  "managed_inbox_root": "<managed-inbox-root>",
  "interval": 60,
  "follower_config": "<private-follower-scope.json>",
  "projects": [{
    "id": "example",
    "cwd": "<project-root>",
    "director_state": "<project-state.json>",
    "ledger": ["<ledger-root>/*.md"],
    "event_files": ["<project-controller-inbox.jsonl>"],
    "shared_event_files": ["<follow-root>/global-controller/outbox.jsonl"],
    "repositories": ["example/project"]
  }]
}
```

Event files contain newline-terminated JSON objects. Dedicated project inputs may
omit `project`; shared files require an explicit project or a follower `ref` with
that project in the native catalog. Bootstrap starts at complete EOF. Partial rows
stay unread; truncation and malformed rows are errors. Ledger baselines do not wake
models; later changed/deleted/new files do. The one controller invokes the existing
read-only follower for one bounded observation pass, including worker turn results.
PR/CI snapshots use read-only `gh pr list`. These adapters run outside the short
Plexus lock; all enqueue attempts are fenced under the exact claim.

Open `threads.*.wait.until` deadlines create events. Project inactivity never
creates a wake: cadence belongs to each item's schedule. Activity timestamps,
lease renewals, polling timestamps and recap watermarks do not trigger this loop.
The obsolete inactivity fields `activity_at`, `started_at`, `last_input_at` and
`safety_requested_at` are removed from project state on observation.

Pending legacy recap and inactivity safety observations move into
`retired_pending` receipts with their full payloads and a retirement reason.
A safety observation retires with reason `inactivity-wake-removed`; the existing
legacy recap reason remains unchanged. Items named in an unknown `dispatching`
batch remain intact, including mixed batches of safety and other observations.
They require explicit reconciliation before any further delivery. A confirmed
queued batch is acknowledged as before. After a confirmed refusal, the next
observation retires its obsolete items and retains other pending work.

This loop never schedules or sends a Director recap. A single global recap at
08:30/13:30/18:30 Europe/Amsterdam belongs to the existing host digest workflow,
which supplies the model-written cross-project text and delivery policy. Do not
add a second sender or enable this loop as a substitute for that integration.

Routine new digests receive one bounded `codex exec --sandbox read-only` triage,
with schema-constrained output and no worker/schedule/message authorization. The
Codex CLI keeps its configured model routing. Quiet digests are acknowledged
without waking a Director. Actionable routine digests and judgment/deadline
events go only to the affected project's currently claimed Director in the runtime
selected by the authoritative fallback mode file. Claude mode routes to Claude;
Codex mode routes to Codex. An absent, ambiguous or expired claim blocks delivery
and retains pending work. Mode changes must use the existing fallback handover
protocol; the controller does not infer quota from a probe or overwrite mode files.
The existing return watchdog may remain separate until its own controlled migration.

Every message starts with a fixed data-only prefix. Observations are durable before
delivery. Native queue acknowledgement advances pending work, not task completion.
An interrupted enqueue leaves `dispatching` as an explicit unknown outcome and
refuses blind retries: inspect the correlation ID in the recipient transcript,
then stop the service and run the controller with `--reconcile <project>
--correlation-id controller-<id> --confirmed-outcome queued|refused` under the same
active claim. This reconciles only the named batch; restart the service afterward. Never delete the cursor
to recover. Per-project errors appear in `last_cycle.errors` and the service journal.

Install a user unit only after reviewed source rollout and a private rollback receipt
containing old unit/config contents plus prior active/enabled states:

```ini
[Unit]
Description=Global deterministic session controller
[Service]
Type=simple
ExecStart=<python> <installed-bin>/session-controller.py --config <private-config>
Restart=on-failure
RestartSec=30
[Install]
WantedBy=default.target
```

Verify a fresh cycle, exclusive claim, real native delivery and recipient receipt
before disabling a project's old self-ticks. Migrate one project at a time. Keep
old job definitions in the rollback receipt, but do not leave them active alongside
the controller. Rollback stops the controller first, restores previous unit/config
and schedules, then releases only its own exact Plexus claim. `--once --observe-only`
collects and persists inputs without triage or delivery, but still requires the claim.

Each normal controller cycle runs the installed `mesh-comms.py sync` once after
acquiring the fallback mode guard, before the first Plexus `role run`. The gate
owns fallback-mode/hold interpretation and scoped queue restoration. Sync and its
replay never run under the Plexus graph lock. Sync failure stops the cycle before
triage or enqueue. Observe-only cycles and explicit receipt reconciliation never
run sync. Deploy the communications-switch module before enabling this hook.

## Item schedule registry

The existing guarded controller step also reserves timed item occurrences. There
is no additional daemon. `schedule_state` optionally sets the private registry
directory; by default it is `$XDG_STATE_HOME/agent-mesh/schedules` (or the standard
user state directory when unset). Definitions, next-run cursors and immutable run
identities live in separate SQLite tables. Run state changes preserve the record.
The store checks private directory/database ownership and modes, serializes writes
with SQLite transactions, and assigns one stable key to each entry/occurrence.

Use the local administration CLI (JSON output is available for every command):

```sh
agent-mesh schedule add --file definition.json --json
agent-mesh schedule list --json
agent-mesh schedule show example --json
agent-mesh schedule pause example --json
agent-mesh schedule resume example --json
agent-mesh schedule run example --request-id request-1 --json
agent-mesh schedule remove example --json
node bin/mesh-graph.mjs query schedules --schedule-state '<private-registry>'
```

`--state <private-registry>` selects a registry for each schedule subcommand.
List/show and the Plexus query only read; they do not initialize missing state.
The query exposes managed and external entries, their next run, last attempt,
last delivery, last verified success, last outcome, latest run and total run
count. List/query never load the complete history. Show returns the most recent
50 records by default; `show example --limit 100` selects 1..1000 recent records.
All records stay on disk. Removal
retires the definition without deleting history or allowing identity reuse.
Repeat a manual request with the same request ID to recover its original run key.
A new request ID represents a distinct intentional run.

Example definition (local time uses the IANA timezone database):

```json
{
  "id": "example",
  "name": "Item progress check",
  "purpose": "Observe progress for the referenced item",
  "item_ref": "tracker:ITEM-42",
  "trigger": {"kind": "local", "time": "02:30", "timezone": "Europe/Amsterdam"},
  "owner": "operator",
  "kind": "managed",
  "enabled": true,
  "paused": false,
  "catchup_window": 3600,
  "max_attempts": 3,
  "backoff_seconds": 60
}
```

Other trigger shapes are `{"kind":"interval","seconds":600,"anchor":0}`
(Unix seconds, anchored independently of polling) and
`{"kind":"event","source":"adapter:changes"}` (declares an adapter source;
this timed-entry implementation does not consume event sources). Optional
`harness` (`claude` or `codex`) and `model_hint` are preferences only. Every entry
belongs to an item; its destination is that item's lead group, never a stored
session ID. `owner` is one accountable actor. Item-scoped operational responsible
claims and their resolver belong to a subsequent change.

Consequently every runnable timed or manual occurrence currently stays `pending`
with `undeliverable: no responsible`. Reserving a run neither attempts delivery
nor increments attempts. There is no Director fallback, model start or native
send for these entries. Existing project observations and routing are unchanged.
Manual and timed reservations share the same run-record path and admission rules;
manual administration cannot dispatch or bypass the controller's role fence.

A local time inside a DST gap advances to the first valid minute. A folded time
runs at its first occurrence, once. After downtime, the controller coalesces to
one latest occurrence: within `catchup_window` it stays pending; outside that
window a missed record is retained. The next interval remains on its original
anchor. When a newer timed trigger is recorded, older never-attempted timed
pending runs become terminal `superseded`; manual and attempted runs are retained.
Only the latest timed occurrence can be admitted, even if an older proven refusal
still has a backoff receipt. Exhausted retries are terminal `exhausted`.

Paused triggers are recorded at their coalesced occurrence time as terminal
`suppressed: paused`, and the cursor advances. Pausing also suppresses existing
pending runs, so they cannot be delivered late after resume. In-flight, unknown
and delivered runs are never superseded or cancelled by pause. Resume records any
remaining paused triggers before resuming; it starts from the next occurrence,
without paused catch-up. Disabled and retired definitions do not admit runs.

The internal admission API commits `dispatching` before any future enqueue.
Restarting an uncertain dispatch never makes it eligible again. Only a proven
pre-enqueue refusal allows bounded exponential backoff; unknown results remain
unknown and acknowledged delivery is distinct from verified success. A success
transition requires separate verification evidence after a delivery receipt.
This API does not itself call a transport and has no CLI bypass; future responsible
routing must invoke it only under the existing controller fence. No attempt is
currently made while the responsible resolver is absent.

Use `kind: external` with a required `reason` to describe a separately owned
scheduler. It is listed with next-run information but never executed by this
controller. Actual host exception definitions belong in private registry data,
not this public source tree. No host jobs or recap workflows migrate with this
change. A stopped-controller alarm requires an independently deployed observer;
it is outside this controller and source change.

On initial observation, existing event files baseline at their complete EOF.
Each configured event pattern has its own baseline: files present when that
pattern is first configured start at complete EOF. Files appearing later under a
known pattern start at byte zero, preserving their first complete rows. Adding a
new pattern never replays its historical files. Legacy state without pattern identities preserves existing file offsets and
conservatively baselines unseen files at EOF on its first upgraded observation.
Old file cursors cannot prove which wildcard was configured previously. Thus
files already present at migration do not replay, while files appearing after
migration under those now-known patterns start at zero. Incomplete rows still
wait for the next cycle.

Registry errors appear in `last_cycle.errors` without preventing existing project
observations. Entry errors include the schedule ID; an entry savepoint preserves
other entries and their reservations. A registry-wide error is reported with
component `schedules`. Read-only callers receive explicit errors for invalid state;
no error is silently treated as a successful cycle.
