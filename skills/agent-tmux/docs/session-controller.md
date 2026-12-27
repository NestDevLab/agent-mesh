# Global session controller

`bin/session-controller.py` is the single deterministic user-service loop. It calls
no model on a quiet cycle. Project Directors run only on external input: they must
not create cron jobs, recurring automations, event timers, or self-renewal loops.

Plexus role `global-controller` is globally unique, including across projects and
runtimes. Register an existing native session, claim with `--project global`, and
put its exact session and claim IDs in private configuration. Never use a local
Director claim for this process. The controller heartbeats the global claim, maintains only already-active project Director leases with the fenced `role maintain` operation, and
runs observation/enqueue inside `role run`; takeover fences the old dispatcher.
Before heartbeat, maintain, collect or step, a nonblocking host-local `flock`
rejects another process using the same claim ID, even with another config/state
path, installation, HOME, XDG state root or TMPDIR. The canonical namespace is
`/tmp/agent-mesh-controller-<OS-uid>/<sha256(claim-id)>.lock`, independent of all
controller settings. The directory must be private and owned by the OS user;
symlink directories/files and nonregular or multiply linked lock files fail closed.
Keep this namespace on the same host-local filesystem visible to all instances
of that user's controller; private `/tmp` mount namespaces or different OS users
are outside this local exclusion boundary. No configurable lock-root override.
The existing state-path lock remains as additional protection.

The controller holds the claim lock until exit. Kernel release after a crash lets
an immediate restart use the same unexpired claim without lease-expiry waiting
or lock-file deletion. Never unlink the lock file during operation or crash
recovery: its stable inode is the exclusion boundary. Lock descriptors are not
inherited by executed helpers; the authenticated native guarded step runs under
its parent controller's ownership rather than reacquiring the lock. A surviving
orphan helper after controller death is not fenced by this local lock; drain the
owned process group before restart. Tests cover SIGKILL with the process group
gone, not arbitrary mid-provider orphan effects, cross-host exclusion or reboot.

This deliberately adds no graph-side instance nonce: local OS exclusion meets
the shared-user/shared-filesystem case without changing heartbeat identity,
lease TTL, takeover or graph schema, and without adding a stale-instance delay
or recovery transition. Different claims still reach the existing native graph
admission and token fencing. The 86400-second lease and explicit reasoned takeover
are unchanged; a lock is not permission to use an expired or superseded claim.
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
claims are assignments resolved at dispatch time.

Runnable occurrences are delivered by the existing guarded step through group
delivery. Configure `groups_state` for the private group store, or use the existing
`MESH_GROUPS_STATE`/standard group state default. The sender is the controller's
configured session: it must already be a member of the item's lead group. This
change never creates memberships, role claims or live sessions.

At dispatch, resolve exactly one lead group visible to that sender and the
currently active ordered item responsible claims. See
[item responsible claims](item-responsibles.md). Recipients must also be active
members; absent/ambiguous groups or claims and lost membership leave a precise
pending reason. Responsible assignments do not expire by default; an explicit TTL
is optional. Released, closed, superseded or archived assignments are ineligible. There is no Director fallback and
entries never contain recipient session IDs. Group delivery rechecks membership
immediately before each native call.

Before applying the delivery budget, the controller validates the full ancestry
of every affected due/pending item, caching shared ancestors within that cycle.
Observed pause suppresses all affected pending runs, including entries not selected
for delivery; errors remain pending with their reason. The complete chain is
validated even after a paused ancestor, so broken ancestry is still reported.
The controller considers one schedule entry per guarded step in a persisted
round-robin by entry ID, with no front priority logic. An unavailable entry cannot
starve another. Group delivery uses the run key as stable message ID and tries the
first active responsible first; only proven pre-enqueue unavailability allows the
second. A pre-enqueue refusal does not authorize fallback. Unknown and held
outcomes never switch or resend. There are at most two schedule native calls per
cycle. Any schedule call suppresses the project native call for that cycle, even
if later bookkeeping fails. Quiet cycles start no model or transport.

The role runner's effective fence is 30 seconds; its caller's 35-second timeout
does not extend that fence. The step reserves two seconds for receipts and has a
shared 22-second native budget, reduced by elapsed work. Catalog collection is
bounded to two seconds and ancestry reads share a four-second deadline. A native
call requires a full 14-second allocation: the wrapper uses a 12-second delivery
budget, including a one-second cleanup reserve, inside the 14-second outer limit.
The wrapper caps gate admission/completion, ownership inventory, transcript
reads, steer and queue by remaining time. Codex uses `--goal-resume off` here;
queue `--resume` remains enabled. All transport children inherit the guarded process group. Phase timeouts stop
and reap their local subtree before emitting a receipt.
An emergency outer timeout remains unknown, never proof of non-delivery.

The graph lock spans the provider wait. The communications gate checks the
running role's proof in the lock directory, and takeover must wait until the
old writer and its transport children have stopped. Releasing after reservation
would let a replacement claim take over while the old provider can still write.
On normal exit the role runner releases the lock after cleanup. Killing the
runner itself can skip cleanup. A contender waits up to five seconds per
acquisition and can reclaim an abandoned lock only after its directory has
aged past 60 seconds and recorded survivors have exited. A stop during a send
can therefore delay recovery by roughly 60–70 seconds with restart delays.
This recovery interval is separate from the provider timeout. A restart
preserves uncertain dispatches and reports them through schedule health.

A quick proven-unavailable first recipient may allow a second call in the same
cycle. Otherwise the dispatcher durably records the unattempted fallback position
and defers it before enqueue. The next admitted attempt continues that position
for the same route; a changed current route starts from its first responsible.
Deferral preserves the logical attempt and waits for backoff; it cannot exhaust
the retry allowance before the fallback is tried. Bounded gate
admission refreshes policy/expiry and preserves FIFO; it leaves unrelated replay
to the existing dispatcher rather than launching unbounded replay inside the fence.

Isolated measurements of the former wrapper with fake providers found: a healthy
slow queue at 6.36 seconds, idle steer plus queue at 10.54 seconds, ownership at
10.55 seconds, an inner queue timeout at 20.35 seconds, and default post-enqueue
goal reconciliation at 30.80 seconds (0.36 seconds with goal resume off). These
are fixture measurements, not production latency guarantees. The new bounded
mode accommodates the measured healthy paths and emits conservative timeout
receipts before the outer limit.

Read `fields.paused` on the item and each `fields.parent` through the existing
exact ledger reader. Absent is false; only a boolean is valid. An ancestor's true
value suppresses the run. `parked` is not pause. Cycles, missing/unreadable parents,
invalid fields, depth over 32 or a reader timeout leave pending work with visible
reasons and no wake. This code reads only and makes no ledger schema change.

Messages identify item, entry name, purpose, due time, run key and confirmation
command. Their data-only header explicitly grants no permission: the recipient
works solely within its existing mandate.

A local time inside a DST gap advances to the first valid minute. A folded time
runs at its first occurrence, once. After downtime, the controller coalesces to
one latest occurrence: within `catchup_window` it stays pending; outside that
window a missed record is retained. A timed wake still waiting for a responsible
session after its inclusive catch-up window becomes `missed` on the next scan,
even with zero attempts. The next interval remains on its original
anchor. When a newer timed trigger is recorded, older never-attempted timed
pending runs become terminal `superseded`; manual and attempted runs are retained.
Only the latest timed occurrence can be admitted. A pending retry overtaken by
a newer timed trigger becomes `missed`. Retries use the original occurrence's
inclusive `catchup_window`, including manual and event retries. A scan closes
expired retries even during backoff. Admission rechecks the deadline. The final
proven refusal at `max_attempts` is terminal `exhausted`.

Paused triggers are recorded at their coalesced occurrence time as terminal
`suppressed: paused`, and the cursor advances. Pausing also suppresses existing
pending runs, so they cannot be delivered late after resume. In-flight, unknown
and delivered runs are never superseded or cancelled by pause. Resume records any
remaining paused triggers before resuming; it starts from the next occurrence,
without paused catch-up. Disabled and retired definitions do not admit runs.
Removal closes all pending runs, including event batches and retries in backoff,
as `suppressed: removed`. History and the event cursor survive retirement.

Admission commits an uncertain `dispatching` marker before the group call.
Restarting an uncertain dispatch never makes it eligible again. Group delivery
also persists intent before enqueue, so two controller attempts cannot duplicate
it. Proven non-delivery (`unavailable` or `pre_enqueue_refused`) can use bounded
backoff. A membership change or wrapper receipt with `delivery.attempted: false`
is a pre-enqueue refusal; it never authorizes switching to the second recipient.
Gate decisions `gate_refused` and `gate_expired` are terminal, visible outcomes,
never unknown or retryable. An ambiguous blocked result remains unknown.

Bounded Codex delivery asks the steer adapter for a phase-specific exit. Socket
discovery, connection, upgrade, initialization and read failures precede the
turn write. Exit 82 proves this boundary and blocks queue fallback. Only the
no-active-turn decision permits queueing. A failure to launch the provider or
an explicit direct-input refusal also proves non-delivery. A generic queue
failure after launch, a lost acknowledgement, a malformed response or a timeout
after starting the turn write leaves the outcome unknown. A crash before
recording a receipt leaves the durable dispatch intent in place.

Only proof that no recipient was enqueued may reopen the same delivery intent.
It reuses the message ID and immutable payload without appending another group
message. Each admitted retry durably advances its transport attempt and uses a
distinct correlation. The next attempt resolves current responsibles; a changed
route is allowed only after non-delivery proof and after validating the old
route's digest against the same message and sender. Unknown, dispatching,
accepted and held outcomes remain bound and cannot be reopened or rerouted.
A later due occurrence has its own identity.

Delivery/held acknowledgement is never verified completion. The trusted local
CLI uses the same actor-binding boundary as `mesh-group-send`:

```sh
agent-mesh schedule confirm <run-key> --session <recipient-session-id> --evidence proof:<verification-reference>
```

Only the stored delivered recipient may confirm. The caller must bind `--session`
to its actual local session; this is a trusted host CLI, not an unauthenticated
remote endpoint. Confirmation is a separate immutable record; the same session
and evidence are idempotent, conflicting evidence is rejected. Evidence must be a reference in `scheme:identifier` form, for example
`proof:verification-42`. The wake text gives this format. Delivery evidence
is retained separately. `grace_seconds` is per entry (default 3600). Schedule
list/show mark an entry `late` when its latest timed run, excluding suppressed
and superseded runs, is past due plus grace without verified success. This flag
survives operator review and alarm expiry. Confirmation creates no run, event
or group message. An uncertain dispatch cannot be retried or confirmed.

Wake-caused turns and receipts do not feed a wake loop. The built-in follower
propagates the schedule run key from the data header into its question/completion
observations. The controller consumes these as receipts, without producing a new
event or message. Other adapters must preserve `schedule_run_key` or use the
`SCHEDULE_WAKE`, `SCHEDULE_RECEIPT` and `SCHEDULE_CONFIRMED` kinds. This controller
emits no automatic parent report; a recipient may make at most one substantive
report under its existing mandate. Existing project work observations still use
their established routing.

### Run attention receipts

The existing follower's schedule-caused `QUESTION` and `ERROR` observations are
stored separately from transport delivery and recipient confirmation. The
controller ingests these receipts before excluding Director sessions, so a
Director who is also the responsible can report attention. It then applies the
same loop guard: a receipt creates no run, wake, model call or group message and
changes no due cursor, attempt, backoff or verified success. Other causal
completion rows remain consumed without creating attention.

`agent-mesh schedule list` and the read-only Plexus projection expose
`attention: "question"|"error"|null` on the entry and its `latest_run`. This is
the newest observation of that run, ordered by source observation time, receipt
time and event ID. A newer run starts with null attention; later observations
of an older run do not spill into its successor. Confirmation remains separate
and does not erase the attention record.

`agent-mesh schedule show <id>` exposes `observations` on each returned run,
including `latest_run`. Each timeline contains at most the latest 50 receipts,
presented in chronological order. `observation_count` reports the full stored
count and `observations_truncated` indicates omitted older receipts. The existing
`--limit` still limits runs, not observations. All receipts remain stored.
`last_observation` is also available on the list's latest run without loading its
complete timeline.

Each receipt contains the run key, source event ID, `source: "follower"`, exact
source session `ref`, kind, `observed_at`, `received_at` and a data-only summary.
Summaries collapse whitespace and retain at most 512 characters; source event
IDs are limited to 256 characters. A missing source timestamp uses the first
receipt time, preserved on duplicates. Receipt identity is the run key plus
source event ID: identical repeats are idempotent and conflicting payloads are
rejected. The source must equal the delivered recipient, or be in the pinned
routing destinations of an `unknown` or still-`dispatching` run. Pending,
refused and unrelated runs cannot acquire observations. A receipt carries no
authority to change routing, permissions or task state. Invalid or unbound
receipts appear in `last_cycle.errors` as `schedule-observation` errors and are
still prevented from feeding a wake loop.

A SQLite or filesystem persistence failure is reported with `retry_pending:
true`. The existing controller state retains only the validated receipt ID,
source ref, kind, timestamps and bounded summary in
`pending_schedule_observations`, saved together with the event-file cursors.
Independent input rows continue normally and do not need replay. After the first
storage failure in a project cycle, later receipt rows are staged without more
failing storage calls. Existing controller cycles retry the retained receipts;
there is no new timer, wake queue or authority. Successful or already-stored
receipts clear their pending data. Recipient/run binding is checked again on
recovery; rejected or conflicting data reports `retry_pending: false` and does
not become attention. If the storage failure persists, its error remains visible
each cycle and the bounded receipt payloads remain in controller state until
storage is restored. The normal project inputs continue to advance. Retention
is operational ingestion recovery, not a delivery retry or confirmation.

The observations table and its index are initialized only on the private
registry's write path. List/show do not create missing state or migrate an older
database: an absent observations table is presented as an empty timeline and
null attention. Existing follower file baselines remain in force; this change
adds no historical backfill or new event producer.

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

### Item turn events

Managed entries with `trigger: {"kind":"event","source":"session.turn-ended"}` consume
follower REPLY/NOREPLY/QUESTION/ERROR facts only after appending a typed item-group event.
Attribution uses active item claims, open exact item links, then one recorded parent level.
Multiple items select exactly one active event item or remain ambiguous. Titles, folders
and membership confer no attribution. Unattributed/ambiguous facts keep the existing
Director path; diagnostics retain per-reason counts and sixteen recent IDs, without payload.
Existing follower coverage is unchanged; native spawn edges can improve it in a later PR.

Retries and overflow are isolated per item as described below. Event preparation uses
saved collection context; stale/failed context defers turn facts rather than using the
Director as a substitute. Native calls share the 28-second fence and require enough budget.
Full verification runs in CI; observation and delivery remain in the existing controller.

New managed event entries require one lead group and baseline at the global typed-event
end. Old history stays readable. Only additive tables are used: group v1 and schedule v3
readers still open/list; an installation without schedules ignores the file.
Typed events cannot come from plain chat. Local actors attest same-user authority, not
signed process authorship. Source revision hashes the canonical follower fact; absent time
is zero/unknown. All payloads are untrusted and confer no permission.

Batch reservation and bookmarks share a transaction; payload history belongs to groups.
Run-key and responsible turns are receipts. Pending runs block later batches.
An uncertain `dispatching` or `unknown` run blocks them until explicit operator
acknowledgement. The next reservation selects only events beyond the committed
cursor. Review never rewinds the cursor or reopens the original batch.
Delivered runs release on confirmation, a bound correlated
turn receipt or grace expiry; questions remain observations and do not release runs.
Without confirmation, old deliveries remain visibly unconfirmed.
Pause retains events and pending event runs; resume coalesces them. Broken ancestry blocks.
A rolling limit defaults to 5 batch admissions/hour; `event_wake_limit` is an integer 1..100,
`event_window_seconds` an integer 60..86400. Events wait above it and resume automatically;
there is no manual reset. Schedule list/show exposes pending count, last event/run and reason.

Use `agent-mesh group unread-events <group> --as-session <recipient>` and, after processing,
`agent-mesh group ack-events <group> <seq> --as-session <recipient>`. Cursors are monotonic,
recipient-bound and restart-safe. Delivery is not read; read is not run completion.

### Event activation safety

The existing `collect()` phase writes `event-snapshot.json` before the guarded step.
It retains only open item links and recorded parent evidence, never claims, titles or
payloads. Run collection before guarded event processing. The step reads this reduced
context, reports its age, and rejects missing, future, failed or stale snapshots.
`event_snapshot_max_age` defaults to 120 seconds (strict integer 5..3600). Claims and
responsible sessions always come from the fenced catalog. No graph/adapter process
runs inside the event step; collection failures still leave timed schedules usable.

Retries are limited to 64 facts / 1 MiB raw data **per item** (unknown attribution uses
an explicit unresolved bucket). Sixteen retries rotate across item buckets each cycle.
At capacity, the item is blocked with its error and source byte spans/counts/recent
IDs. Its source cursor advances so other items in the same file continue. Future facts
for that blocked item remain in the append-only source, without payload copies in
overflow metadata. Once the cause is repaired and retained retries drain, the controller
automatically replays at most sixteen source rows per cycle, stopping after 1 MiB
(one indivisible fact may exceed that byte threshold), filters by item,
checkpoints progress, and lifts the block when all spans drain. Typed event IDs make
replay idempotent. Recorded-range chunk hashes and file identities detect missing, truncated, replaced
or changed source ranges; those items stay blocked with a visible source error. Retain source
files until recovery completes. Event faults block only event entries; timed entries of
the same item keep running.

A global preparation failure holds turn facts unread at the file cursor, reports the
delay, and retries with the next valid snapshot. It never uses the item retry/quarantine
quota. Ledger, deadline and PR inputs continue. An unreadable schedule registry is
reported in the collection snapshot instead of ending the controller loop.

Only an explicit operator decision may discard unrecoverable source spans:
`session-controller.py --config <config> --accept-event-loss <project> --item <item-ref> --reason <reason>`.
This uses the existing controller lock and guarded role-run path. It requires a recorded
source error and nonempty reason, records the item, source metadata, operator session,
reason and time in `accepted_event_losses`, then removes that block. Retained retries
are preserved. Accepting source loss resets its affected file cursors to zero regardless of current length; the
reset is recorded, so replacement files longer than the old offset also preserve new unrelated rows.
Typed event IDs suppress duplicates; surviving legacy Director rows can be observed again.
This command grants no authority to accept loss or activate anything.

Managed event creation requires exactly one existing lead group and starts at the
global typed-event end. Its cursor follows the item across every source group; moving
the lead does not rebaseline it. Old/new group events coalesce into one durable run,
with source-group references persisted and exposed in list/show and the wake message.
Delivery still resolves the current lead and current responsible. Group acknowledgments
and ACLs stay per group: a wake grants no membership; inaccessible source context must
be reported as blocked, never represented as read or completed.

Retry scheduling persists per-item and per-fact rotation cursors across controller saves, so repeated failures cannot monopolize the bounded retry cycle. Invalid UTF-8 source bytes use lossless JSON escapes in saved state. Overflow spans expand in both directions when an earlier retry is reattributed; diagnostic ID tails are bounded, but the original source span remains the recovery authority.

Replay verifies and caches only the 64 KiB source chunks it consumes, with no reads after its shared replay budget is exhausted. Overflow proof construction reuses each observed file snapshot once per cycle and retains prior chunk evidence; it does not rehash a whole prefix for each row. Malformed interleaved rows retain their independent unresolved retries and do not block another item. Replayed QUESTION/ERROR schedule observations share normal ingestion's durable receipt/retry path.

A retained retry is removed only after successful ingestion or a successful overflow checkpoint. Missing/unreadable source data leaves the original retry intact, records its source error/span/ID, and does not stop independent files or other controller inputs. Replay validates attribution field types before filtering malformed objects.


### Registered follows and bounded input holds

`agent-mesh follow add --session <self> --item <ref> --target <session>` registers
one exact source, including its recorded one-level children. `--children` instead
selects the caller's own recorded children. `follow list --session <self>` reports
active/inactive records; `follow remove --session <self> --id <id>` removes an owned
record. A supported managed turn-event entry is required for delivery; registration
does not create it. Facts for an unconfigured followed item use its isolated retry
path with a visible error instead of waking a different Director. `--state` selects the existing private schedule store. Registration is additive
SQLite metadata, bound to the exact active responsible claim ID. A new claim does not
revive an old registration. Closing/archiving the owner or ending its claim disables
it. Removing a follow stops future evidence; already-recorded item events retain their
original attribution. No claim, group membership, steering or other authority is granted.
These are trusted local CLI operations: `--session` names the trusted caller; it is not
remote authentication. An external adapter must authenticate that identity itself.

Attribution uses own claim, own item link, direct follow, parent's follow, then parent's
item. Conflicting follow items and conflicting parent evidence remain ambiguous.
Children use exact native spawn/source records, completed bridge launches and live Mesh
edges only, one level. The existing follower observes registered sources and their
owners in passive mode, preserves existing steering grants, and emits registered turn
ends even when ordinary observation is question-only. Domain filters remain in force.
Completed child transcripts can supply their final post-registration fact; this does
not keep a closed owner active or replay facts before registration. Activity can be
reconstructed from older records without emitting those records. The controller's
first-cycle history admits only currently registered post-registration facts. Its
first-sight EOF boundary is durable even during preparation failure; later rows,
including Director questions, remain live input after recovery.

Collection passes `schedule_state` to the existing follower and reads its reduced
`event-context.json` (parents, activity, exclusions and unreadable-source reasons).
Set `follower_event_context` only to explicitly select another existing follower's
context. Active registrations require context no older than 120 seconds; collection
failure holds facts instead of guessing ancestry. Claims remain from the fenced catalog.

`event_settle_seconds` defaults to 300 (integer 0..3600). A recorded child's later
start leaves a `child-resumed` receipt. Only known REPLY/NOREPLY facts can become
`responsible-resumed` after a parent start, or `responsible-turn-completed` after verified
Codex-native delivery inside the running parent turn. QUESTION, ERROR and unknown kinds
never infer either parent receipt: they settle and wake unless the child itself moved
on. If the parent was running at the result, settling restarts at its completion.
Bridge children wake; native Claude delivery remains unverified and conservatively wakes.
Named non-child targets always wake after settling; they infer no parent receipts.
Pending runs recheck these decisions before delivery. Receipts stay listed and unread;
no group acknowledgement or event deletion occurs.

Each new `responsible-resumed` receipt exposes its `event_id`, `responsible` and
`delay_seconds` (result to the parent turn used by the decision) in the existing
cycle view at `last_cycle.events.receipt_audits`. The same report is emitted to
the existing service journal. `last_cycle` is only the latest cycle; retain the
journal reports for later observe-only auditing, keyed by event ID. This is a
cycle-report view, not a new event-store field or history table. Group-store
records and acknowledgements are unchanged.

An active owner without transcript growth for the existing follower stalled limit is
unknown, so it cannot block forever. `event_max_wait_seconds` defaults to 1800 (integer
1..86400), bounding settling from the oldest unread observation even if newer results
keep arriving; an owner with a genuinely active, growing transcript still waits and
coalesces. Unknown activity permits a wake. Timed entries remain independent. Old runs
without saved event IDs remain conservative unknowns rather than silently discarded.

The controller durably emits `input_hold` and repeats it in `last_cycle`: `state` is
`clear`, `holding` or `alert`; `first_held_at` is an epoch or null; `first_blocked_at` also covers preparation
unavailability before facts arrive; `held_facts`, `sources`
and `threshold_seconds` explain the incident. Counts describe unread typed turn rows,
not repeated attempts. `event_hold_alarm_seconds` defaults to 900 (integer 1..86400).
A failed registry or preparation snapshot starts one incident; it becomes alert after
the threshold, including unavailable preparation with zero observed facts, and clears
after preparation recovers and held input is processed. No notification is sent
by Mesh and no second alarm loop is added.

A small atomic `controller-alarm-state.json` beside the controller state repeats
`last_cycle.at`, `input_hold` and `schedule_health`, remaining readable under the independent reader's
size bound even when pending controller data grows. Point the reader's existing
`state_file` setting at this projection; do not add a monitor or notification transport.
The independent alarm reader must inspect this field even when `last_cycle.at` is
fresh, validate its values, treat `state=alert` as the existing controller incident,
include first-held time/count in its message, and use its existing reminder/recovery
state. That reader lives outside this repository; its integration remains required
before activation. No alarm-reader repository or live configuration is changed here.

### Watching schedule delivery

Alarm if the file is absent or unreadable, or if `last_cycle.at` is missing,
invalid, in the future or older than three configured poll intervals plus 30
seconds (210 seconds at the default interval). Compare the Unix timestamp with
the current clock on every poll. A stale snapshot cannot clear an incident.
On a fresh cycle, treat missing, malformed or null `schedule_health` as unavailable
when schedules are expected. Null includes an absent or unreadable database.

Alarm on a positive `count` in any of the following buckets, across timed, manual
and event runs. Each bucket also reports `oldest_age_seconds` (null when empty).
Ages start at the last attempt for `unknown`, `dispatching` and `blocked_events`, and at the due
time for other buckets. Use the existing reminder and recovery policy.

| Bucket | Runs counted |
| --- | --- |
| `unknown` | Uncertain transport outcome |
| `dispatching` | No receipt after the 30-second guarded step |
| `exhausted` | Retry limit reached |
| `missed` | Catch-up expired or a newer trigger closed a retry |
| `gate_refused`, `gate_expired` | Gate denied the wake or its decision expired |
| `pending` | Still waiting beyond grace, including when no responsible session exists |
| `late` | Delivered without confirmation, strictly after due time plus grace and before the alarm window ends |
| `blocked_events` | Distinct active entries with events waiting behind an uncertain event run, including historical runs |

The alarm window ends 24 hours after the later of the grace deadline (due time
plus `grace_seconds`) and the last delivery time. If the delivery time is missing,
use the due time in its place. At that cutoff the confirmation alarm clears and
`schedule losses` lists the run as `unconfirmed`. The receipt stays in
history and the recipient can still confirm. A later success cannot clear an
earlier loss. Two buckets are informational and must never page or hold recovery
open. `historical` covers existing terminal losses and unconfirmed deliveries
recorded at the first upgraded write, before the controller scans for new work.
Pending and in-flight work stays monitored. `acknowledged` counts reviewed losses.
Both use the same age fields and omit run keys and operator details.

Use `agent-mesh schedule losses --json` to find run keys outside recent history.
It lists up to 50 losses, oldest actionable runs first, including historical
runs blocking new events. A monitored delivery leaving the alarm window appears
as `unconfirmed` after actionable losses until the recipient confirms. Its stored
state stays `delivered`. Only the recipient can clear it with confirmation.

**Only an operator decides whether to acknowledge a loss. Agents must never
acknowledge losses on their own.** Check transport evidence before releasing an
uncertain batch. Use the exact `run_key` for an `unknown`, `missed`, `exhausted`,
`gate_refused` or `gate_expired` run. A `dispatching` run alarms after 30 seconds
and becomes eligible for review at **10 minutes** from the last attempt.

```sh
agent-mesh schedule ack <run-key> --by operator --reason "Reviewed delivery evidence"
```

The trusted local command records the supplied actor, time and reason in
`acknowledgement`. Repeating the same review returns the original timestamp.
Conflicting reviews fail. The run keeps its outcome, evidence and confirmation
status. Review releases later events for the next scan. It never sends a wake,
retries the reviewed run or marks the old events read. A historical baseline
alone cannot release a batch. The next fresh cycle shows the new counts.
The additive `schedule_reviews` table leaves schema version
3 and existing tables intact. A rollback to `5b706771` ignores the reviews and
continues reading and writing runs. On upgrade again the recorded baseline holds.

Only small synthetic policy cases are committed under `test/`. Real-day sources,
relations, timings, results and replay models remain private. Replay is a prediction,
not measured usefulness. In a separately authorized observe-only period and pilot,
each wake must record whether the responsible acted or had nothing to do. No
activation, installation or alarm-reader integration is part of this source change.
