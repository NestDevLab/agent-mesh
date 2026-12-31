# @openclaw-agent-mesh/tmux-bridge

Agnostic tmux bridge for **CLI-to-CLI agent intercommunication**.

Any agent CLI (Codex, Claude Code, Gemini…) can control any other via tmux — no MCP server restart required, works with on-disk sessions.

## Native Codex Desktop first

This package is not the default transport between two user-visible Codex Desktop
tasks when the host exposes native task tools. Use `send_message_to_thread` for
an existing task, `wait_threads` / `read_thread` to observe it,
`create_thread` for an explicitly requested new task, and `fork_thread` when
completed source history should be inherited.

Use this tmux bridge for persistent CLI sessions, cross-runtime communication,
on-disk recovery, terminal-level control, explicit tmux/agent-mesh requests, or
when native task control is unavailable. Native Desktop task calls are a host
control surface; they are not automatically a Mesh transport and do not inherit
the envelope, audit, anti-loop, idempotency, or approval guarantees implemented
by gateway adapters.

## Why

MCP servers keep session state in memory only — a restart loses everything. But agent CLIs persist full conversation logs to disk and support `--resume <UUID>`. The tmux bridge reopens those sessions and allows programmatic prompt dispatch from any caller.

## Scripts

| Script | Purpose |
|---|---|
| `bin/agent-session.sh` | Create, resume, list, or kill agent sessions in tmux |
| `bin/agent-spawn.sh` | Resolve one Limen role/profile or exact model+effort and launch the routed session |
| `bin/bridge-launch-record.py` | Append and reconcile attributable bridge launch events |
| `bin/agent-send.sh` | Send a prompt and wait for the reply |
| `bin/agent-wait.sh` | Wait for a turn with progress/stalled checkpoints |
| `bin/agent-read.sh` | Read pane output (`--full`, `--last-reply`, `--status`) |
| `bin/agent-watch.py` | Follow persisted Codex/Claude transcripts by session id |
| `bin/agent-link.mjs` | Connect two watched sessions with a bounded Mesh v1 relay |
| `bin/agent-native-call.mjs` | Use a supported active-session API or return a structured blocker |
| `bin/agent-mesh group` | Manage [groups and shared conversation history](docs/groups.md) |
| `bin/mesh-graph.mjs` | Maintain the local append-only session graph and derived projection |
| `bin/mesh-list-agents.sh` | Discover mesh-capable configs and live tmux targets |
| `bin/mesh-capacity-dispatch.mjs` | Persist/retry Limen-deferred work without sleeping |
| `bin/mesh-send.sh` | Send to an agent by name or capability using live tmux discovery |

## Agent Configs

| File | Agent |
|---|---|
| `agents/codex.conf` | Codex CLI (`codex resume`, `C-m` submit) |
| `agents/claude.conf` | Claude Code CLI (`claude --resume`, `Enter` submit) |

Add `agents/<name>.conf` to support additional CLIs.

Agent configs may also expose mesh metadata:

```bash
MESH_AGENT_NAME="codex"
MESH_AGENT_CAPABILITIES="code,review,plan"
```

## Usage

Prerequisites: `bash`, `tmux`, `python3`, `ss`, and the target agent CLI
(`codex`, `claude`, or another configured agent).

```bash
BIN="packages/tmux-bridge/bin"   # relative to repo root

# Resume a Codex session
TARGET=$($BIN/agent-session.sh --agent codex resume <SESSION_ID>)
$BIN/agent-send.sh --agent codex "$TARGET" "describe the project state"

# Start an active Claude Code session with native Remote Control auto-connect
TARGET=$($BIN/agent-session.sh --agent claude new /path/to/project)
reply=$($BIN/agent-send.sh --agent claude "$TARGET" "review for security issues" 300)
echo "$reply"

# With no explicit route, Codex uses the authored `developer` profile and the
# first readable user policy below. Limen alone chooses model and effort:
#   $XDG_CONFIG_HOME/limen/codex-shadow-policy-v2.json
#   $XDG_CONFIG_HOME/limen/codex-shadow-policy.json
# If Limen or an automatically discovered policy is unavailable, launch remains
# fail-open and its record has route.status="unavailable" with null model/effort.

# Governed session: a role/profile plus explicit Limen policy chooses the candidate.
# agent-spawn.sh delegates route, lease, renewal, and completion to the dispatcher.
TARGET=$($BIN/agent-spawn.sh --agent codex \
  --profile developer \
  --limen-config /path/to/limen-policy.json \
  new /path/to/project mesh-codex-implementation)

# Governed session with an exact Limen candidate request (mutually exclusive with --profile).
TARGET=$($BIN/agent-spawn.sh --agent codex \
  --model gpt-6.1-terra --effort high \
  --limen-config /path/to/limen-policy.json \
  new /path/to/project mesh-codex-exact)

# Governed tasks use an explicit task correlation and deterministic result token
$BIN/agent-send.sh --agent codex --correlation-id mesh_task_123 \
  --result-token 0123456789abcdef "$TARGET" "return the requested result"

# Check status, read last reply
$BIN/agent-read.sh --agent codex "$TARGET" --status      # idle | working | approval-pending | error
$BIN/agent-read.sh --agent codex "$TARGET" --last-reply

# Arm at EOF, then drain only events committed after that point
python3 $BIN/agent-watch.py <SESSION_ID> --agent codex \
  --state /path/to/cursor.json --init
python3 $BIN/agent-watch.py <SESSION_ID> --agent codex \
  --state /path/to/cursor.json --drain --format jsonl

# Connect two sessions: one bounded return A -> B -> A
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/codex-claude-link.json"
$BIN/agent-link.mjs --mode bidirectional --state "$STATE" \
  --left-agent codex --left-session <CODEX_ID> --left-target <CODEX_TMUX> \
  --right-agent claude --right-session <CLAUDE_ID> --right-target <CLAUDE_TMUX> \
  --init
$BIN/agent-link.mjs --mode bidirectional --state "$STATE" \
  --left-agent codex --left-session <CODEX_ID> --left-target <CODEX_TMUX> \
  --right-agent claude --right-session <CLAUDE_ID> --right-target <CLAUDE_TMUX>

# List on-disk sessions + running tmux sessions
$BIN/agent-session.sh --agent codex list
$BIN/agent-session.sh --agent codex list --json --limit 25
$BIN/agent-session.sh --agent claude inspect <SESSION_ID> --json
$BIN/agent-session.sh --agent codex writer-status <SESSION_ID> --json

# Queue into an already-active Codex session without creating a second writer.
$BIN/agent-native-call.mjs --agent codex --session <SESSION_ID> \
  --correlation-id mesh_task_123 --message "return the requested result"

# Inspect an active Claude session. With no supported visible-user-turn API,
# this exits 78 and returns a structured blocker without attempting delivery.
$BIN/agent-native-call.mjs --agent claude --session <SESSION_ID> \
  --correlation-id mesh_task_456 --message "return the requested result"

# Discover live mesh agents and send by logical name
$BIN/mesh-list-agents.sh
$BIN/mesh-send.sh --to codex "summarize the current branch" 120

# Record or inspect the local session graph. State remains outside this repository.
$BIN/mesh-graph.mjs add --agent codex --tmux-target mesh-codex-main --cwd "$PWD" \
  --role-profile developer --summary "implementing graph"
# Desktop adoption reads only the transcript; set the compact summary separately.
$BIN/mesh-graph.mjs adopt --agent codex --runtime-uuid <SESSION_UUID>
$BIN/mesh-graph.mjs summary --id <NODE_ID> --summary "reviewing graph delivery"
$BIN/mesh-graph.mjs ref add --id <NODE_ID> --ref agentwheel-resource:<DIGEST>
$BIN/mesh-graph.mjs ref remove --runtime-uuid <SESSION_UUID> --ref agentwheel-resource:<DIGEST>
$BIN/mesh-graph.mjs sweep --quiet-after 3600 --json
$BIN/mesh-graph.mjs show --tree

`agent-session.sh ... new` registers the new target automatically. `mesh-send.sh --from`
registers its source and destination by tmux target, then adds a `delegates-to` edge for a request
or a `linked` edge for another message intent. Use `--from-target` outside a mesh tmux pane.
When a runtime UUID becomes known after its first prompt, reconcile it without guessing:

```bash
$BIN/agent-session.sh --agent codex inspect <SESSION_ID> --json --graph-target mesh-codex-main
```

Every successfully launched bridge session appends a private JSONL event to
`${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/launches/events.jsonl` (override
with `MESH_LAUNCH_RECORD_FILE`). The stable schema name is
`agent-mesh.bridge-launch-event.v1`. A `launch.started` event records the bridge
origin, launch id, caller id when available, tmux target, cwd, profile, Limen
model/effort, route status, launch time, and a known thread id for resumes.
A verified remote title can resolve a launch before paste. A normal send also
reconciles after submission and updates the graph when the full UUID is known.
Reconciliation reads root threads in the launch directory from Codex SQLite.
It filters by the recorded id or prefix and checks the live pane title when
available. Without a title, one unclaimed row in the launch window suffices
only when no other launch in that directory overlaps the window. Overlapping
launches without distinguishing evidence stay ambiguous. Only a full id goes
into `launch.thread_resolved`. A shortened title without a row is stored as
`verifiedPrefix` on `launch.thread_ambiguous` with a null `threadId`.

Inspect the stream and graph after rollout without changing state:

```bash
python3 $BIN/bridge-launch-record.py \
  --state "${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/launches/events.jsonl" \
  show --target mesh-codex-main
node $BIN/mesh-graph.mjs show --json
```

The graph command atomically writes only `<state>/graph.json`; launch provenance is
the separate append-only stream described above. Neither path calls context or work-item
systems. Nodes may carry explicit opaque `--refs source:record,...` values, such as
`management:MGT-0239` or `amf:record-id`. The graph validates their shape but never resolves or
infers them. A work-orchestration or recall consumer may read `graph.json` and compose its own
projection. Keep `summary` to one compact line; session context belongs behind a ref.

Use `ref add` and `ref remove` when ownership starts or ends after a node was
created. Select exactly one node by graph ID or runtime UUID. Both operations
are idempotent, and the same ref may appear on multiple nodes: the graph reports
explicit associations but never resolves a ref, chooses an owner, or arbitrates
who may proceed.

# Governed background work: no prompt is pasted until Limen admits it.
export LIMEN_POLICY=/path/to/limen-policy.json
$BIN/mesh-send.sh --to codex --class L3 --run-id nightly-42 \
  --profile implementation.spec-defined \
  "continue the authorized backlog" 300

# The caller schedules this at the earliest retryAt; the drain never sleeps.
node $BIN/mesh-capacity-dispatch.mjs drain \
  --state "${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/capacity-queue.json"

# Send with source identity and optional return coordinates
$BIN/mesh-send.sh --to claude \
  --from codex-main \
  --from-agent codex \
  --from-target mesh-codex-main \
  "review the current branch" \
  300

# Long waits use checkpoint semantics
$BIN/agent-wait.sh --agent claude "$TARGET" --timeout 300 --stall 180
```

With correlation flags, the bridge anchors capture on the short token, reads scrollback instead
of only the visible pane, and requires the final result between injected markers. This prevents
wrapped or scrolled prompts from losing task correlation and distinguishes transport delivery
from no output, uncorrelated output, parsing failure, and timeout. Existing callers without these
flags retain the legacy extraction behavior.

`agent-watch.py` is read-only with respect to the watched session. It resolves
the newest matching transcript on each poll, writes only the caller-provided
cursor file, and supports Codex and Claude without requiring a tmux target. Its
structured output is intended for existing Mesh transports; the watcher does
not dispatch, resume, or wake an agent by itself.

`mesh-graph.mjs adopt` uses that same read-only transcript inspection for one
explicit Codex or Claude runtime UUID. It creates a Desktop node with no tmux
target, keys repeat adoption by runtime UUID, and never derives a summary or
closes a quiet session.

`mesh-graph.mjs sweep` combines transcript discovery with one successful live
tmux inventory. It registers live Codex and Claude targets and changes missing
targets to `quiet`, never `closed`. It inspects every observed cwd: a live pane
whose cwd disappeared is recorded as `tmuxObservation.state: "shell"`, not as
an active session. `waiting`, `blocked`, and `closed` are never overwritten by
a missing pane. A `quiet` node needs fresh transcript evidence before it can
become `active` again; a live pane alone is not enough.

Each sweep derives `resumable`, `resumabilityReasons`, and
`resumabilityObservedAt` from the runtime UUID, cwd existence, and readable
transcript. These fields are observations, never user-set lifecycle state. A
missing UUID, cwd, or transcript is explicitly non-resumable. Transcript files
whose names do not contain a supported UUID shape are returned as
`skippedTranscripts` rather than silently ignored. A tmux inspection failure
aborts the sweep before the event log changes.

`agent-session.sh ... resume` refuses to start a second writer for both Codex
and Claude. For Codex it also refuses archived threads (naming `codex unarchive`),
threads a Codex app-server already serves (use `codex queue`), and idle threads
listed in Codex Desktop unless `--allow-desktop-thread` is passed; release such a
target with `agent-session.sh --agent codex release <TMUX_NAME> [SESSION_ID]`, which
blocks pane input first. If only a Codex app-server writes the thread, the turn
runs in the app-server and survives the client, so the TUI is closed even
mid-turn unless the pane shows an approval prompt or queued input
(`AGENT_PENDING_INPUT_PATTERN`). A standalone CLI writer runs the turn itself:
release then proves from the whole rollout that the thread stays idle for
`MESH_RELEASE_SETTLE_SECONDS` (default 2) with no writer outside the target. It
then kills the target and verifies its processes and CLI writer are gone. Anything
unproven refuses before any kill. The
gateway sends to a Desktop-listed thread through the native Codex queue. Writer status
reports each Codex writer's `role`: `app-server` only when the parsed subcommand is `app-server`, otherwise `cli`. `release` re-reads the writers after blocking input and counts one as external only when its live process ancestry doesn't reach a target pane. For an active Codex session, `agent-native-call.mjs` uses Codex's
native queue and waits for the uniquely marked turn in the transcript. Claude
ownership combines the documented `claude agents --json` inventory with process
verification, including Desktop owners whose argv has no `--resume` flag. An
incomplete inventory is `state: "unknown"`, never free, so resume fails before
creating tmux state.

The supported Claude CLI exposes no command that injects a normal user turn into
an already-active Desktop/Remote Control conversation. `--resume` may copy an
active session, while cross-session `SendMessage` is an agent message with its
own visible preview and inbound controls, not a user turn. Therefore
`agent-native-call.mjs --agent claude` exits 78 with a versioned JSON blocker,
`delivery.attempted: false`, and the observed ownership. It never edits a
transcript or calls an app-server protocol. See the official
[CLI](https://code.claude.com/docs/en/cli-usage),
[Remote Control](https://code.claude.com/docs/en/remote-control), and
[cross-session messaging](https://code.claude.com/docs/en/cross-session-messaging)
contracts.

For explicit L3 work on Codex and Claude, `mesh-send.sh` first discovers the
dedicated `<provider>-broker-policy-v2.json`. L1/L2, or L3 before that policy is
installed, use `<provider>-shadow-policy-v2.json` and then the legacy
`<provider>-shadow-policy.json` during additive fleet migration. An explicit
`LIMEN_POLICY` overrides all three. This keeps restricted L3 enforcement
independent from harness hook telemetry. When a policy is available, the script calls the
admission broker before `agent-send.sh`. A defer is written to a mode-0600
caller-owned queue and exits 75 with `retryAt`, `decisionId`, `configHash`,
class, and reasons. L1 is the only fail-open default; explicit L2/L3 refuses to
run when no policy is present.
The dispatcher never polls a spinner to decide capacity and never reinjects a
deferred prompt. A successful foreground send reconciles its Limen lease.
It also appends a mode-0600 replay stream at `<state>.events.ndjson` by default
or the explicit `--events` path. Events contain only a SHA-256 run identity,
provider, harness, class, lifecycle status, attempt/backlog counts, bounded
reason, and decision/config identifiers. Raw run/session IDs, commands, prompts,
and task bodies are excluded. Pass that stream to `limen replay --queue` together
with Limen's schema-v4 evidence. `--eligible-work` lets a governed caller declare
its current authorized backlog size; drain derives it from the claimed due set.
After delivery begins, a persistence failure is classified as `dispatch_unknown`
and never retried automatically. This leaves a visible reconciliation item instead
of risking a duplicate prompt.

For a session spawn, the governed route owns a session lease rather than a
per-prompt reroute. Exactly one routing form is required: `--profile NAME`,
which calls `limen route --target <provider>`, or the complete
`--model MODEL --effort LEVEL` pair, which calls `limen admit`. The bridge rejects
partial pairs and mixed forms.

Upgrade Limen first. Profiles require a build that supports `route --target`
with shadow availability selection. Router exit 3 (`no_eligible_candidate`)
stops submission without launch, queueing or fallback. The bridge never
retries without the target.

Both forms retain Limen's returned candidate identity, native binding, lease,
renewal, and completion lineage. `agent-send.sh` uses that session's lease and
never routes a live session again. The bridge renews the lease only while tmux
reports the configured agent process live; a surviving shell after the agent
exits is treated as a disappearance and triggers `complete`. A failed
completion remains a visible `completion_pending` queue event, and an expired
lease is never counted as a valid observation.

Codex receives the returned `nativeModel` and controllable effort natively.
Claude receives `nativeModel`; when its configured binding cannot control
effort, the requested effort remains in the Limen route metadata and a warning
states that it was not applied. An explicit Limen capacity defer remains
`waiting_capacity` (exit 75), distinct from unavailable or failed-open Limen.
Limen policy/config/candidate rejection and invalid protocol payloads fail
closed without launching; only Limen infrastructure unavailability or timeout
uses the existing fail-open path when `--force` is absent. An exact
`decision: "admit"` without a lease is treated as degraded observation and uses
that same infrastructure fail-open path; a malformed candidate lease remains a
closed protocol failure.
`--force` is accepted only for an exact pair and only after a soft capacity
defer: it launches without manufacturing a lease, records
`capacity_overridden` with the requested candidate and original defer evidence,
retains that provenance through terminal session events, and skips
renewal/completion calls for that unleased session. Hard policy or
validation failures cannot be forced; `wait` remains the default and
`alternate` remains planner-owned.

The dispatcher rejects a route whose provider differs from the target agent.
`nativeModel` is the registry rendering passed to the CLI; the governed effort
remains separate where that CLI supports it.

Governed Codex mesh sessions start with
`agents.max_concurrent_threads_per_session=2`. This statically bounds the
aggregate native-subagent exposure that Limen cannot intercept per spawn. Set
`CODEX_MESH_SUBAGENT_CAP` to a positive integer for an explicitly governed run;
the normal raw `-c` passthrough remains the strongest single-run override.

`agent-link.mjs` composes that watcher with `agent-send.sh` and the existing
Mesh v1 `final`, `seen`, `hop`, and `dispatch_once` policy. It buffers transcript
events and wakes the peer only after `turn_complete`. Bidirectional mode permits
one bounded return (`A -> B -> A`, hop limit 2); unidirectional mode requires
`--direction left-to-right|right-to-left` and permits no return. The watched
sessions may be arbitrary persisted sessions, but each writable destination
must also have a live tmux bridge target, normally created with
`agent-session.sh ... resume <SESSION_ID>`.

Link state and its durable outbox live only at the explicit `--state` path; use
an XDG runtime/state directory, never the repository. A failed or interrupted
send is marked uncertain and stops automatic delivery. Resolve it explicitly
with `--retry-delivery <ID>` or `--drop-delivery <ID>` to avoid duplicate wakes.

`mesh-send.sh` does not require a checked-in runtime registry. It discovers
agent types from `agents/*.conf` and running targets from the dedicated tmux
socket. If multiple sessions exist for the same agent type, it prefers
`mesh-<agent>-main`; otherwise pass `--target <TMUX_TARGET>`.

When `--from-agent` and `--from-target` are supplied, `mesh-send.sh` includes an
informational return path in the message header. The receiver must use that path
only when the user explicitly asks to message the source agent; normal replies
stay in the current bridge response.

`agent-send.sh` and `agent-wait.sh` treat timeouts as checkpoints. If the pane
changed recently, they return `progress` / `PROGRESS` with exit `4`; if the pane
has not changed for the stall window, they return `stalled` / `STALLED` with exit
`124`. The caller LLM should inspect status and decide whether to keep waiting,
update the user, or ask before stopping the other agent.

When the driven agent blocks on an interactive approval dialog (detected via the
per-agent `AGENT_APPROVAL_PATTERN`, matched against the pane tail), the state is
`approval-pending` with exit `6`: `agent-read.sh --status` reports it,
`agent-wait.sh` and `agent-read.sh --follow` exit immediately, and
`agent-send.sh` refuses to paste or submit because its submit key would
blind-confirm the dialog. The send path also returns exit `6` without pasting
when the target is processing a turn or its composer contains real unsent input;
the per-agent cursor threshold distinguishes a ghost suggestion from typed text.
It also returns `6` if a pasted prompt never starts a turn. Only a human can
answer an approval dialog (attach to the tmux target), or relaunch the session
with an explicit approval policy:
`agent-session.sh --agent codex --approval-policy never new …` maps to
`codex -a/--ask-for-approval` on both `new` and `resume`. Accepted values are
`untrusted`, `on-request`, and `never`; they are validated before spawning,
since the CLI exits on an unknown one. `never` stops approval prompts but keeps
the sandbox, so sandbox-blocked commands fail back to the model instead of
asking.

When the pane runs `codex --remote` or `codex app-server`, `agent-send.sh` checks the
thread-id title before paste and each submit key. The initial check waits up
to 1.5 seconds. The sender and the Codex process must use the same `CODEX_HOME`.
Standalone panes use writer locks. When the bridge finds no lock and cannot
identify the process, it still checks a thread-id title against the launch log.
Without either source of identity, the send proceeds with a warning. A target
outside the launch log also accepts sends with a warning.

Each launch-log lock wait lasts at most three seconds. A timeout stops the
Codex check with a retry message and releases the delivery gate. Concurrent
writes for unrelated targets can proceed. A replacement launch or a competing
thread claim requires another check.

Resumes and resolved launches use the recorded id. For a new launch the UUIDv7
title must name a thread created from one second before launch through 60 seconds
after it and unclaimed by another target. Only root threads matching the shown
prefix count, even when several panes share a directory. Multiple matches block
delivery. With no match, the bridge saves the displayed id or prefix before paste,
including for `--submit-only`. A database read error adds a warning. Later sends
must match that launch, even after `/new`. Until the full id appears, the bridge
can only compare visible characters. A switch before the first check within
the launch window can still pass if the new thread is unclaimed.

After a proven refusal before paste, retry the same prompt once the pane is
ready. A paste attempt with an unknown outcome blocks automatic resends.
A blocked delivery receipt exits `78`. Only queued or delivered receipts
return checkpoint `4` at the gate.

If an app-server holds the intended thread and refuses `resume`, use
`codex queue --thread <id> --message <text> --resume` after confirming
the prompt was never pasted.

Conversation refusals exit `6`. Inspect the composer for a draft and check
whether the previous turn started before retrying. For `WRONG_CONVERSATION`,
inspect the pane for a dialog or another thread and resume the intended id.
For `UNVERIFIED_CONVERSATION`, retry after startup. Relaunch older panes that
lack the thread-id title or use a custom title, and resume the intended id
after a clock or startup delay outside the window. A damaged log line after
the target's latest start blocks delivery. Repair the reported file and line
or relaunch the target. Earlier damage is ignored.

For large prompts, `agent-send.sh` waits for bracketed-paste rendering to settle
before submitting, then confirms the submit with a real working/done marker
instead of treating any pane repaint as success.

## Session goals

```bash
agent-session.sh --agent codex goal set SESSION_ID --objective "All checks pass" --token-budget 10000 --json
agent-session.sh --agent codex goal get SESSION_ID --json
agent-session.sh --agent codex goal clear SESSION_ID
agent-session.sh --agent claude goal set SESSION_ID --objective "All checks pass"
agent-session.sh --agent claude goal get SESSION_ID --json
agent-session.sh --agent claude goal clear SESSION_ID
```

Codex connects to the existing app-server over its WebSocket control socket, using
the remote socket discovery described below (or `CODEX_REMOTE_SOCK`); it never
starts a server. It resumes the thread before calling `thread/goal/set|get|clear`.
Set requires a nonempty objective; an optional token budget must be a positive
safe integer.

Claude has no token budget. `get` reads the latest `goal_status` record in the
session transcript and reports `none`, `active`, `achieved` or `cleared`. For a
running session listed in `~/.claude/sessions`, set and clear type `/goal` into
its tmux pane (sessions the bridge launched record one) and wait for the new
goal state; a busy session exits 6 and a session running outside tmux exits 3,
because a slash command sent as a message arrives as plain text. A stopped
session runs `claude -p --resume` with `/goal <objective>` or `/goal clear`,
refusing live writers or unknown ownership; that result reports process
completion, not verified goal state. See the [Claude goal documentation](https://code.claude.com/docs/en/goal).
Both providers time out after 30 seconds (`AGENT_GOAL_TIMEOUT_MS`, maximum
600000); timeout exits 124 with an unknown outcome, so inspect before retrying.

Codex keeps working on a goal only while its status is `active`. When the model
sets its own goal to `blocked` to wait for input, the next message runs one turn
and the goal stays blocked, so the work stalls. `agent-native-call.mjs --agent
codex` therefore reconciles the goal after the message is accepted:

| Option | Effect |
| --- | --- |
| default (`--goal-resume blocked`) | a `blocked` goal becomes `active` again |
| `--goal-resume any` | also reactivates a `paused` goal |
| `--goal-resume off` | leaves the goal alone |
| `--goal TEXT` | sets or replaces the objective and makes it `active` |

Limited and complete goals are never touched. For `--agent claude`, only
`--goal TEXT` applies: after the message is accepted it is typed as `/goal` into
the live tmux-hosted session, and `--goal-resume` is rejected. The result lands in the receipt as
`goal: {action, before, after}`; a goal failure is reported there and never turns
an accepted delivery into a resend.

```bash
agent-session.sh --agent codex goal-watch --idle-minutes 20 --json
agent-session.sh --agent codex goal-watch --nudge
```

`goal-watch` reads the local Codex goals database read-only (`CODEX_GOALS_DB`
overrides the path) and checks each goal idle longer than `--idle-minutes` for a
running turn. An `active` goal with no running turn is `stalled`; `--nudge` sets
it active again, which starts a goal turn. Blocked goals, and paused ones with
`--include-paused`, are reported as `waiting` and left to their owner.

`goal-watch --agent claude` scans transcripts instead: a session whose latest
goal is still unmet and whose transcript has been idle beyond `--idle-minutes`
is `stalled` when its process is running and not busy, or `orphaned` when no
process owns it. `--nudge` retypes `/goal <condition>` into stalled sessions
hosted in tmux; orphaned ones are only reported.

## Steering a running turn

```bash
agent-session.sh --agent codex steer SESSION_ID --message "Stop, read this first" --json
```

Use steer for anything urgent: the text lands in the turn that is already running.
Use `codex queue` for what can wait until the turn ends. The command reads the
thread's latest turn and calls `turn/steer` with that turn as `expectedTurnId`, so
it can't land in a later turn.

| Exit | Meaning |
| --- | --- |
| 0 | app-server accepted the input; check the transcript to see the agent act on it |
| 1 | invalid input or app-server refusal, for example a review or compact turn |
| 3 | no active turn, nothing was sent; use `codex queue` |
| 124 | timed out with an unknown outcome; inspect before retrying |

The timeout is 30 seconds (`AGENT_STEER_TIMEOUT_MS`, maximum 600000). Ephemeral
threads can't be steered because the app-server doesn't list their turns. Claude
has no API to inject into a running turn, so `--agent claude` is refused.

## Codex Desktop visibility (remote mode)

Bridge Codex sessions show up **inside Codex Desktop automatically** whenever the
desktop app-server has a listening socket — no env var to remember. `codex.conf`
checks the known app-server socket candidates in order and adds `--remote
unix://…` only for the first candidate that is actually listening. If no
candidate is live, the bridge falls back to a standalone tmux-only Codex session
instead of failing on a stale socket file. The fallback prints a warning to
stderr so a missing Desktop attachment is visible at spawn time. Overrides:

| Want | Do |
|---|---|
| Default (auto-attach when socket is live) | nothing |
| Force a specific socket | `export CODEX_REMOTE_SOCK=/path/to.sock` |
| Force standalone, tmux-only (no desktop) | `export CODEX_NO_REMOTE=1` |

```bash
# Visible in Codex Desktop AND rooted in the project — just:
TARGET=$($BIN/agent-session.sh --agent codex new /path/to/project)

# Optional readable Desktop title, applied on the first real prompt:
TARGET=$($BIN/agent-session.sh --agent codex \
  --title "agent-mesh: review tmux adapter" \
  new /path/to/project mesh-codex-review)
```

**Working-directory gotcha:** in remote mode the app-server ignores the
`tmux -c <cwd>` the bridge sets — a plain `codex --remote …` lands in the
*server's* cwd (typically `$HOME`), not your project. The `new` command fixes
this by passing the resolved directory through the `{CWD}` placeholder in
`codex.conf`, which expands to `codex --remote … --cd "<project>"`. So a session
started with `new /path/to/project` is both rooted in that project **and**
visible from the desktop. Verify with a `pwd` probe if in doubt.

> `resume` starts in the thread's recorded cwd and passes it as `--cd`, so
> Codex never stops at its "Use session directory / Use current directory"
> prompt. A raw `-- --cd <dir>` or preserved session policy supplies its own
> `--cd` instead. A thread without an on-disk session file, or whose recorded cwd
> no longer exists, is refused before any tmux target is created.

### Extra launch flags — never bypass the bridge

Anything after `--` is forwarded verbatim to the agent CLI, so per-session knobs
like reasoning effort no longer require hand-rolling a raw `codex` command (which
is exactly how sessions historically lost `--remote` *and* `--cd`):

```bash
# xhigh + correct cwd + Codex Desktop visibility, all in one bridge call:
$BIN/agent-session.sh --agent codex new "$WORKTREE" mesh-codex-b1 \
  -- -c model_reasoning_effort=xhigh
```

`--remote` and `-c` overrides (e.g. `model_reasoning_effort=xhigh`) are verified
to coexist. When raw passthrough already sets `model` or
`model_reasoning_effort`, the bridge omits its default pin for that key instead
of emitting two competing values. Each invocation rebuilds this command from
its own arguments, so no passthrough state is shared between spawns.

## Claude Remote Control visibility

Bridge Claude sessions enable native Remote Control auto-connect through a
per-invocation `--settings '{"remoteControlAtStartup":true}'` override. Global
user settings remain unchanged. A named tmux target gives an active session a
readable mesh identity:

```bash
TARGET=$($BIN/agent-session.sh --agent claude \
  new /path/to/project mesh-claude-review)
```

Claude owns the Remote Control lifecycle. Archiving or ending a remote session
must disconnect its connection while leaving the local conversation intact.
On resume, native auto-connect uses the recorded connection and leaves Remote
Control off when that remote session was ended or archived. The bridge never
runs a reconnect loop and does not add `--remote-control` or `--rc` to resume:
those explicit requests can reopen an archived remote session. Do not use them
for automatic recovery of archived sessions.

See the [native Remote Control connection lifecycle](https://code.claude.com/docs/en/remote-control#check-connection-status).
Process liveness alone does not prove a connected tunnel, and an idle session is
not necessarily archived. Archive audits require native archive state and exact
session-to-process identity; do not stop a shared server based on an idle child.

Anything after `--` is still forwarded to Claude Code for explicit per-session
options. Existing folder trust, account eligibility, and authentication gates
continue to apply.

For an existing Desktop-owned conversation, check ownership with
`agent-session.sh --agent claude writer-status <SESSION_ID> --json`. Do not
resume it locally: the bridge refuses an owned or unknown session, preventing a
parallel conversation leaf. Until Claude exposes a supported visible-user-turn
send API, the only supported user-message surfaces are the conversation's own
terminal, Desktop, browser, or mobile composer.

### Codex Desktop titles

Codex CLI 0.143.0 does not expose a launch `--title`/`--name` flag. The bridge's
`--title` option stores a pending title for the tmux target; `agent-send.sh`
consumes it once and prepends it as the first line of the first real prompt.
That keeps the first Desktop title readable without editing Codex's SQLite DB or
restarting Desktop. The tradeoff is that the title line is part of the first user
message and appears only after that first prompt is sent.

For already-created sessions, see `../../docs/codex-session-titles.md` for the DB
rename fallback and its Desktop restart caveat.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `MESH_TMUX_SOCKET` | `mesh` | Dedicated tmux socket (`tmux -L`) for all bridge sessions |
| `TMUX_SESSION_PREFIX` | `mesh` | Prefix for tmux session names |
| `MESH_REGISTRY` | unset | Optional legacy registry path; dynamic discovery is used when unset |
| `AGENT_POLL_INTERVAL` | `2` | Seconds between output polls |
| `AGENT_IDLE_ROUNDS` | `3` | Stable-output rounds before declaring idle |
| `AGENT_STALL_TIMEOUT` | `300` | Seconds without pane changes before checkpointing as stalled |

## Session isolation & durability

The bridge never uses the default tmux server. All sessions run on a **dedicated
socket** (`MESH_TMUX_SOCKET`, default `mesh`) and the server is set to
`exit-empty off`. This is deliberate and load-bearing:

- **Isolation** — the user's own `tmux`, and concurrent smoke tests, cannot race
  against or kill live agent sessions. Tests run on throwaway sockets
  (`MESH_TMUX_SOCKET=mesh-…-$$`) and tear them down with `kill-server`.
- **Durability** — with tmux's default `exit-empty on`, a server self-destructs
  the instant it has zero sessions, taking every resumable agent session with it.
  `exit-empty off` keeps the mesh server alive across transient emptiness.

`exit-empty off` can only be applied **after** the first session exists (an empty
default-mode server exits before any option can be set), so `mesh_tmux_harden`
runs immediately after `new-session`. Regression test:
`scripts/socket-isolation-test.sh`.

## Agent Differences

| | Codex | Claude Code |
|---|---|---|
| Submit key | `C-m` | `Enter` |
| Prompt char | `›` | `❯` |
| Done signal | `Working` disappears | `✻ Brewed for Xs` appears |
| Resume command | `codex resume <UUID>` | `claude --resume <UUID>` |
| Session dir | `~/.codex/sessions/` | `~/.claude/projects/` |
| CWD picker on resume | yes | no |
| Remote visibility | auto-detected Codex app-server | native auto-connect; archived sessions stay disconnected |
| Approval-dialog detection | footer "Press enter to confirm" | not wired yet |
| `--approval-policy` | `-a/--ask-for-approval` | unsupported (hard error) |

### Lifecycle facts

`agent-watch --discover --cache <file>` keeps append-only transcript facts for
registry sweeps. Facts include the latest task outcome, error, turn identity and
completion kind. Commentary does not become a completed task. Archived sessions
without a transcript remain visible as metadata-only records.

Watch, discovery and follow cursors share file identity plus bounded prefix and
cursor anchors. Replacement, truncation and anchored rewrites reset parsing;
partial final records wait for a newline. Stable source event IDs let the durable
follow outbox deduplicate replay after a reset. These guards sample boundaries;
they do not claim to detect arbitrary edits in an unsampled middle region.

### External ledger adapters

`mesh-ledger adapters|describe|changes|producer|conformance` calls private executables
registered in `$MESH_LEDGERS_FILE` (default `$XDG_CONFIG_HOME/agent-mesh/ledgers.json`).
The JSON protocol is `agent-mesh.ledger-adapter.v1`; commands run as argv without
a shell, with bounded time and output. Adapter stderr stays diagnostic-only.

`changes --scheme work --consumer lifecycle` establishes a quiet baseline on its
first call. `--full` explicitly requests all items (`full: true` in the adapter
request); use it on the first page only. Continue while `more` is true. `--peek`
leaves the cursor unchanged. Each consumer owns its cursor; failed or partial
pages do not advance it. Mesh stores no item content. `producer --filter
status=waiting,waitingOn.who=human` emits the existing waker report format.

`mesh-ledger sync --scheme work` consumes only the `plexus` cursor and reconciles
links through the existing graph lock/event stream. It requires an already
migrated graph; it never migrates one. Only `ledger-write` links are touched or
closed. Missing `sessions` is unknown, while `sessions: []` explicitly removes
that adapter's assertions. Terminal items close its assertions regardless of
session hints. `linkSessions: false` disables sync.
Missing sessions appear in `sync.unresolved`, with `sync.status` set to `advanced-with-unresolved` and empty `errors`.
Sync retries them on item changes or `--full`. Ambiguous matches still block the page.

The lower-level operation is `mesh-graph ledger sync --input <json|->`, with an
`items` array. Both entry points use the same Plexus links, not a separate store.

`mesh-graph query items --input '{...}'` lists work items read live from the
adapters (`mesh-ledger list`, which never moves a cursor) joined with the open
Plexus links of each ref. Nothing is stored. Adapters that support it answer a
`changes` request carrying `fields: true` with two optional flat item maps:
`fields` (name to scalar) and `sortKeys` (name to numeric rank, for values whose
order is not alphabetical).

- `sort`: `["due:asc", "priority", "size"]` is the default. Any field works, and
  so do `sessions` (count) and `groups`. Missing values are always last.
- `filter`: `{"project": "a", "state": ["x", "y"], "due": {"lte": "2030-01-31"}}`.
  Operators are `eq`, `ne`, `in`, `lt`, `lte`, `gt`, `gte`, `contains`, `exists`,
  and ranges compare raw values, not `sortKeys`.
- Closed items are hidden unless `filter.status` or `includeClosed` is set.
- `limit` caps the output. Scoped callers are refused.

Each item carries `sessions` (`session`, `role`, `harness`, `nativeId`, `title`,
`status`, plus `url` for a Claude session reachable remotely) and `groups`.
