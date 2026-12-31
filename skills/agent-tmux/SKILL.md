---
name: agent-tmux-bridge
description: "Use only when tmux/agent-mesh is the requested transport: start/resume persistent CLI sessions, inspect/message existing mesh sessions, bridge different runtimes, or recover lost MCP sessions. For Codex Desktop task-to-task work and same-runtime subagents, use native capabilities by default; use this bridge only if the user asks for tmux/agent-mesh/session resume or native control is unavailable."
allowed-tools: [Bash]
---

# Agent tmux Bridge

Control **Codex CLI** and **Claude Code CLI** sessions via tmux with one
agent-agnostic toolset. The same `bin/` scripts drive any agent through a
`--agent <type>` flag; per-agent quirks (submit key, prompt char, idle/working
patterns, launch flags) live in `agents/<type>.conf`. Reaches on-disk sessions
that an agent's own MCP server no longer tracks.

This is the **tmux transport** for the mesh: any agent that can run these scripts
can pilot supported CLI agents through persistent tmux sessions.

## Session catalog participation

Sessions using this integration belong to Agent Mesh. Publish a short current-work
self-description when the work changes by adding one machine-readable assistant line:
`[[mesh-summary: Reviewing the cache invalidation fix; tests pending.]]`
Use at most 240 characters, no secrets, transcript quotations, host paths or private
identifiers. The existing incremental watcher and sweep collect this explicit line
with its native timestamp; repeated unchanged observations do not refresh it. Never
maintain a session list or infer archive state from silence. For an immediate explicit
update use `mesh-graph.mjs catalog update --session <agent:uuid> --summary "..."`.

## Item schedules

Use `bin/agent-mesh schedule list|show|add|pause|resume|run|remove --help` for the
Mesh-owned item registry and `bin/mesh-graph.mjs query schedules` for its read-only
projection. See [the controller reference](docs/session-controller.md) for private
state configuration, trigger definitions, DST, catch-up and run evidence.
The existing controller reserves timed occurrences; no extra daemon is needed.
Managed runs reach active item responsible claims through the existing fenced
controller and group delivery; unresolved authority stays pending. Manual runs use a stable `--request-id` and never
bypass pause/the controller fence. Confirm with `schedule confirm` as the delivered
recipient; delivery is distinct from verified completion. External schedules require a reason
and remain observational. Removing an entry retires it and preserves history.

## Use Policy

- In Codex Desktop, use native task capabilities for Codex-to-Codex work when
  they are exposed: `send_message_to_thread` for an existing task,
  `wait_threads` or `read_thread` for observation, `create_thread` for a new
  user-visible task only after an explicit user request, and `fork_thread` when
  completed source history should carry over. Run `list_projects` before
  project-backed creation and use a worktree by default for Git projects.
- A task still being prepared may return only `clientThreadId`; wait for a real
  `threadId` before trying to read, wait on, or message it.
- Same-runtime subagent fan-out uses native delegation by default. Desktop tasks
  and subagents are different surfaces: do not create a user-owned Desktop task
  merely to obtain a hidden worker.
- Do not use this bridge just to create or message another Codex Desktop task.
- Use it for explicit tmux/agent-mesh, session start/resume, existing mesh
  session control, persistent CLI ownership, cross-runtime delegation, on-disk
  recovery, terminal-level control, or native-unavailable fallback.
- If using it as fallback, state why.
- Never emulate a missing native capability by editing Codex state or calling an
  undocumented app-server protocol method.

## Claude Remote Control lifecycle

Active Claude mesh launches use native Remote Control auto-connect through a
per-invocation settings override. Archived or ended remote sessions stay
disconnected on native resume; never add `--remote-control`/`--rc` or a reconnect
loop to revive them automatically. Claude owns archive-triggered disconnection.
An idle process is not archive evidence. Verify native archive state and exact
session/process identity before closing an archived session's residual link;
never stop a shared server that also serves active sessions.

## Setup

```bash
SKILL_DIR="${SKILL_DIR:-$PWD}"   # the installed skill directory
BIN="$SKILL_DIR/bin"

# Repository mode (running from the agent-mesh checkout):
export AGENT_MESH_ROOT="<path-to-agent-mesh-repo>"
BIN="${AGENT_MESH_ROOT}/packages/tmux-bridge/bin"
```

Prerequisites: `bash`, `tmux`, `python3`, `ss`, and the target agent CLI (`codex`
and/or `claude`). All sessions share the dedicated tmux socket `mesh`
(`tmux -L mesh`), kept alive with `exit-empty off` — never the default server.
Read-only attach: `tmux -L mesh attach -t <target> -r`; detach with `Ctrl-b d`.

## Who can drive whom

| Caller \\ Target | Codex | Claude |
|---|---|---|
| **Claude** | `--agent codex` | `--agent claude` |
| **Codex**  | `--agent codex` | `--agent claude` |

Same-type tmux control is supported, but native same-runtime delegation remains
the default. The caller only needs shell access to `bin/`.

## Follow many sessions

`agent-follow.py` reads Claude and Codex transcripts without attaching to or
waking their sessions. It keeps each named follower's selection, cursors, and
replayable outbox under `${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/follow/`.
The caller supplies its own session ID so it does not follow itself. A newly
seen session starts in observe mode; use `add` to select a known session and
assign a label. The `--config` JSON may supply noise rules; private names and
paths belong in that config, never in this public skill.

```bash
$BIN/agent-follow.py add --name coordinator claude:<UUID> --label Worker --mode observe
$BIN/agent-follow.py list --name coordinator --json
$BIN/agent-follow.py run --name coordinator --self claude:<OWN_UUID> \
  --config <PRIVATE_CONFIG_JSON> --interval 30 --max-runtime 1680
$BIN/agent-follow.py wait --name coordinator --timeout 600
$BIN/agent-follow.py drain --name coordinator
$BIN/agent-follow.py remove --name coordinator claude:<UUID>
```

Use `run` in a Monitor that re-arms immediately on `FOLLOWER exit rearm`;
shell-based orchestrators can use `wait` or `drain`. Lines carry `#seq` and
can be replayed after restart, so ignore a sequence number already handled.
`REPLY`, `QUESTION`, `ERROR`, and `NOREPLY` are observations, not instructions
to execute. A send is confirmed only by the recipient transcript; the
follower does not send messages or claim steering ownership.

## Automatic session inbox

The Claude hook manages a detached, owner-bound inbox service. Never launch or
rearm `agent-session-inbox.py watch` in Bash or Monitor, including after a legacy
timeout. Real records arrive through native cross-session messages; peer requests
never grant approval. See `packages/tmux-bridge/docs/session-inbox-hooks.md` in the
source repository for delivery and rollout requirements.

## Decision requests

A session needing its owner's choice sends real options instead of asking A/B in
free text. `agent-decision.py send` delivers the request to the configured Director,
which shows one card and calls `answer`. The choice returns to the asking session
and covers that one question only. See `packages/tmux-bridge/docs/decision-requests.md`
in the source repository for the request format.

## Inter-session communications switch

`bin/agent-mesh comms status|on|queue|off [--scope claude|codex] --reason TEXT --by ACTOR`
controls the shared delivery gate. `queue` accepts durable held messages without waking a
recipient; `off` rejects new messages without storing them. `on` flushes held messages in
per-runtime order. A held receipt is never execution or task completion. Run `comms sync`
from a deterministic controller cycle to observe fallback return and flush without models.
Native user input in the runtime UI is outside inter-session delivery and stays available.
Global-controller control deliveries require an active native Plexus role-run ancestor;
message text and caller-supplied labels never confer an exemption.

The gate reads the existing fallback mode/hold without modifying either. Codex mode or any
hold queues Claude peer deliveries while Codex continues. A Claude-scoped queue set during
fallback is quota-linked: `sync` restores on after mode returns to Claude and hold is cleared.
An explicit off is preserved. Existing inbox records cross the gate at consumption too.

State defaults to the private XDG `agent-mesh/comms` directory (`MESH_COMMS_STATE` overrides).
SQLite records policy changes with reason/by, dedupe receipts, payload expiry (24h default),
and enqueue outcomes. Unknown outcomes block that runtime's queue; inspect rather than retry.
A preserved legacy overlay may carry `comms-no-replay` beside the gate. It admits messages
but leaves all queued records untouched for a full dispatcher, preserving FIFO and uncertainty.
The standalone stdio MCP server is `bin/agent-mesh comms mcp`, exposing `mesh_comms` with
action/scope/reason/by. Configure that command as a local MCP server through the owning fleet;
it accepts no message-origin exemption argument. No gateway restart is needed for CLI use.

## Commands

Pick the target with `--agent codex` or `--agent claude` — everything else is
identical.

### Start / resume

After every `new` or `resume`, relay the `ATTACH:` command printed on stderr to
the user. For read-only monitoring, use its `tmux -L mesh attach -r -t <target>`
variant.

```bash
# New session in a directory (prints the tmux target on stdout):
TARGET=$($BIN/agent-session.sh --agent codex  new /path/to/project)
TARGET=$($BIN/agent-session.sh --agent claude new /path/to/project)

# New Codex session with a readable Codex Desktop title:
TARGET=$($BIN/agent-session.sh --agent codex \
  --title "agent-mesh: review tmux adapter" \
  new /path/to/project mesh-codex-review)

# Governed launches use exactly one routing form. A profile resolves through
# Limen, launches, and owns the lease lifecycle:
POLICY="${XDG_CONFIG_HOME:-$HOME/.config}/limen/codex-shadow-policy-v2.json"
TARGET=$($BIN/agent-spawn.sh --agent codex \
  --profile developer --limen-config "$POLICY" \
  new "$PWD" mesh-codex-developer)

# An exact persistent candidate uses the complete model+effort pair instead:
TARGET=$($BIN/agent-spawn.sh --agent codex \
  --model gpt-6.1-terra --effort high --limen-config "$POLICY" \
  new "$PWD" mesh-codex-exact)

# Resume an on-disk session by ID:
TARGET=$($BIN/agent-session.sh --agent codex resume <SESSION_ID>)

# Release a resumed target right after use. It blocks pane input first. When
# only a Codex app-server writes the thread, the turn runs there, so the TUI
# client closes even mid-turn ("turn continues in app-server"), unless the pane
# shows an approval prompt or queued input. A standalone CLI writer must stay
# provably idle (whole rollout, no outside writer) through a short hold.
# Anything unproven refuses: exit 4, nothing killed, input restored.
$BIN/agent-session.sh --agent codex release "$TARGET" <SESSION_ID>

# List configured agents + live sessions:
$BIN/agent-session.sh --agent codex list
$BIN/agent-session.sh --agent codex list --json --limit 25
$BIN/agent-session.sh --agent claude inspect <SESSION_ID> --json
$BIN/agent-session.sh --agent codex writer-status <SESSION_ID> --json
$BIN/mesh-list-agents.sh            # all agents, live targets, capabilities

# Read the local graph, or reconcile a known runtime UUID after its first prompt.
$BIN/mesh-graph.mjs show --tree
$BIN/agent-session.sh --agent codex inspect <SESSION_ID> --json --graph-target mesh-codex-main
```

An unqualified Codex `new` or `resume` uses the `developer` role profile and
auto-discovers the v2, then legacy, user Limen policy. The profile is the
generic implementation-oriented default; callers should name another authored
profile when the task has a different role. Limen alone supplies model and
effort. If Limen or the auto-discovered policy is unavailable, launch fails
open with a visible warning and records `route.status="unavailable"` plus null
model/effort; never invent a replacement model.

Every launch appends `agent-mesh.bridge-launch-event.v1` JSONL to
`${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/launches/events.jsonl`. Resumes
record their known runtime UUID immediately. A verified remote title can resolve
a launch before paste. After a regular send, reconciliation filters root threads
in the launch directory by the recorded prefix and the live pane title when
available. Without either, a single unclaimed row can resolve a launch only
when no other launch in that directory overlaps its time window. Inspect one target with:

```bash
python3 "$BIN/bridge-launch-record.py" \
  --state "${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/launches/events.jsonl" \
  show --target <TMUX_TARGET>
```

Do not resume a persisted session that already has a writer. For a governed
call to an active Codex session, use the native queue collector so the existing
writer owns the turn and the result remains correlated:

```bash
$BIN/agent-native-call.mjs --agent codex --session <SESSION_ID> \
  --correlation-id <TASK_ID> --message "your prompt here"
```

Codex queues wake by default; use `--no-resume` to hold the native queued turn.
For the direct CLI, use `codex queue --thread <id> --message <text> --resume`.

Claude ownership uses the documented `claude agents --json` inventory plus
process verification, so Desktop owners are found even when their argv omits
`--resume`. An incomplete inventory is unknown, not free, and resume fails
before creating tmux state.

The supported Claude CLI has no API that injects a normal user turn into an
already-active Desktop/Remote Control conversation. `--resume` may create a
copy, and cross-session `SendMessage` is an agent message rather than a user
turn. Use the same adapter for a deterministic verdict:

```bash
$BIN/agent-native-call.mjs --agent claude --session <SESSION_ID> \
  --correlation-id <TASK_ID> --message "your prompt here"
```

It exits 78 with a versioned JSON blocker and `delivery.attempted: false`. Never
substitute transcript edits, direct socket writes, or undocumented app-server
protocols. A user-visible prompt must come from that conversation's terminal,
Desktop, browser, or mobile composer until Claude exposes a supported API.

### Send a prompt, read the reply

```bash
# Prompts go via tmux paste-buffer — multiline and special chars are safe.
$BIN/agent-send.sh --agent codex "$TARGET" "your prompt here" [timeout]

$BIN/agent-read.sh --agent codex "$TARGET" --status      # idle | working | approval-pending | error
$BIN/agent-read.sh --agent codex "$TARGET" --last-reply
$BIN/agent-read.sh --agent codex "$TARGET" --full
$BIN/agent-read.sh --agent codex "$TARGET" --follow
```

For governed mesh work, use `mesh-send.sh` with an explicit class and stable run
ID. For explicit L3 work on Codex and Claude it prefers the fleet-owned broker
policy at `${XDG_CONFIG_HOME:-$HOME/.config}/limen/<provider>-broker-policy-v2.json`.
L1/L2, or L3 before that policy is installed, use
`<provider>-shadow-policy-v2.json` and then the legacy
`<provider>-shadow-policy.json` during migration. Set `LIMEN_POLICY` only to
override all discovered locations explicitly. L2/L3 fail closed if
no policy is available. Schedule a drain at the returned `retryAt`. Exit 75
means queued, not failed. Neither submit nor drain sleeps or pastes a deferred
prompt.

```bash
export LIMEN_POLICY=/path/to/limen-policy.json
$BIN/mesh-send.sh --to codex --class L3 --run-id backlog-item-42 \
  "continue the externally authorized item" 300

node "$BIN/mesh-capacity-dispatch.mjs" drain \
  --state "${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/capacity-queue.json"
```

### Watch any persisted Codex or Claude session

Transcript watching does not require the session to have been started by this
bridge. Arm a caller-owned cursor at EOF, then drain or follow normalized events:

```bash
python3 "$BIN/agent-watch.py" <SESSION_ID> --agent codex \
  --state /path/to/cursor.json --init
python3 "$BIN/agent-watch.py" <SESSION_ID> --agent codex \
  --state /path/to/cursor.json --drain --format jsonl
```

The watcher never resumes, writes to, or attaches to the session. It writes only
the explicit cursor file. Watching is not authorization to relay: use the
existing send path only when the user has approved the target and direction.

### Adopt an existing Desktop session into the graph

Adoption is an explicit, transcript-only graph action. It neither resumes nor
attaches to the session. The runtime UUID is its idempotency key; the raw title
is evidence only, so supply the one-line graph summary separately. Transcript
silence can make a node `quiet`; only an explicit human action closes it.

```bash
$BIN/mesh-graph.mjs adopt --agent codex --runtime-uuid <SESSION_UUID>
$BIN/mesh-graph.mjs summary --id <NODE_ID> --summary "one compact label"
$BIN/mesh-graph.mjs ref add --id <NODE_ID> --ref source:opaque-id
$BIN/mesh-graph.mjs ref remove --runtime-uuid <SESSION_UUID> --ref source:opaque-id
```

Ref updates are idempotent and select exactly one node by graph ID or runtime
UUID. Multiple nodes may carry the same opaque ref. The graph reports those
explicit associations; it never resolves refs, selects an owner, or grants work.

### Discover persisted sessions

`discover` reads one harness's persisted transcripts, registers what is
missing, and never attaches, resumes, or writes to a session.

```bash
MESH_DOMAIN_ROOTS_FILE=/path/to/domain-roots.json \
  $BIN/mesh-graph.mjs discover --agent codex --quiet-after 3600 --json
```

Discovered sessions are `unclassified`: the sweep never guesses a class, and
never overwrites a class, summary, or `closed` status a human already set.
Domains come only from `MESH_DOMAIN_ROOTS_FILE`; without it they stay empty.
Silence past `--quiet-after` reads as `quiet`, which is observation, not
closure. Rerunning is a no-op when nothing on disk moved.

### Reconcile the graph with tmux

Use `sweep` for the periodic graph projection. It discovers both supported
harnesses, registers every live agent target on the configured tmux socket, and
checks every recorded target against that live inventory.

```bash
MESH_TMUX_SOCKET=mesh MESH_DOMAIN_ROOTS_FILE=/path/to/domain-roots.json \
  $BIN/mesh-graph.mjs sweep --quiet-after 3600 --json
```

A missing tmux target becomes `quiet`, never `closed`. A live pane whose cwd
has disappeared is recorded as `tmuxObservation.state: "shell"`, never as
`active`; a live pane alone also cannot promote `quiet` back to `active` without
fresh transcript evidence. `waiting`, `blocked`, and `closed` keep their state.
Each sweep derives `resumable`, reasons, and an observation timestamp from the
runtime UUID, cwd existence, and readable transcript. Unsupported transcript
identifier shapes are reported as `skippedTranscripts`, rather than silently
ignored. A failed tmux inventory aborts without changing the graph; absence is
recorded only after a successful inventory.

### Connect two sessions

Only after the user approves the endpoints and direction, attach each writable
session to a live bridge target and initialize a caller-owned link state:

```bash
LEFT_TARGET=$($BIN/agent-session.sh --agent codex resume <CODEX_ID>)
RIGHT_TARGET=$($BIN/agent-session.sh --agent claude resume <CLAUDE_ID>)
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/codex-claude-link.json"

$BIN/agent-link.mjs --mode bidirectional --state "$STATE" \
  --left-agent codex --left-session <CODEX_ID> --left-target "$LEFT_TARGET" \
  --right-agent claude --right-session <CLAUDE_ID> --right-target "$RIGHT_TARGET" \
  --init
$BIN/agent-link.mjs --mode bidirectional --state "$STATE" \
  --left-agent codex --left-session <CODEX_ID> --left-target "$LEFT_TARGET" \
  --right-agent claude --right-session <CLAUDE_ID> --right-target "$RIGHT_TARGET"
```

Bidirectional mode performs one bounded return (`A -> B -> A`) using Mesh v1
hop limit 2. Unidirectional mode requires `--direction left-to-right` or
`right-to-left` and performs one wake only. Reasoning, tool, and message events
are buffered; only `turn_complete` can produce `dispatch_once`. Keep state out of
the repository. If delivery becomes uncertain, the link fails closed and
requires explicit `--retry-delivery <ID>` or `--drop-delivery <ID>`.

For delegation, run one foreground `agent-send.sh`; it streams readable worker
progress to stderr by default while keeping the extracted reply on stdout. Use
`agent-read.sh --follow` to watch a session you did not start, and `--quiet` on
`agent-send.sh` for programmatic callers that need clean stderr.

`agent-send.sh`/`agent-wait.sh` treat the timeout as a **checkpoint**, not a
hard stop: exit `4`/`PROGRESS` if the pane changed recently, exit `124`/`STALLED`
if it has not. Inspect status and decide whether to keep waiting, report
progress, or ask before stopping the other agent.

Exit `5` means the tmux target exists but no longer shows a live agent TUI (for
example, the CLI died and left bash in the pane). The prompt is not pasted and
the submit retry loop stops; use `agent-session.sh … resume` or `new` first.

Exit `6` / `approval-pending` means the agent is blocked on an interactive
approval dialog (e.g. a destructive-command confirmation ending in "Press enter
to confirm or esc to cancel"). `agent-read.sh --status` reports
`approval-pending`, `agent-wait.sh` and `agent-read.sh --follow` exit `6`
immediately instead of riding to a checkpoint, and `agent-send.sh` refuses to
paste or submit — its submit key would blind-confirm the dialog. Do not poll or
resend: only a human can answer it. Have the user attach (writable, no `-r`),
or relaunch the worker with an explicit `--approval-policy` (below).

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

For Codex, `agent-send.sh` prints the final message recorded in the thread's
rollout, because the pane shows only the last screen of a long reply.
`REPLY-FROM-PANE` on stderr means no recorded reply was proven to answer this
send, so the pane text may be incomplete. The proof is the one thread lock held
by the pane. It is missing behind an app-server (`--remote`) and after `/new`, when the pane
holds two locks: those sends always take this path, and with `--result-token`
they exit `67` when a marker has scrolled away. Launches also put the thread id
in the pane title. A title that names another thread rejects the reply, but a
title never proves one. `REPLY-NOT-EXTRACTED` with exit `0` means the turn
finished but no text was found. Do not resend. `agent-read.sh` shows only the
visible screen and cannot recover the rest: take the `threadId`
from `bridge-launch-record.py show` (above) and read the last finished turn,
after checking that it is yours:

```bash
grep -h '"task_complete"' "${CODEX_HOME:-$HOME/.codex}"/sessions/*/*/*/rollout-*"$THREAD_ID".jsonl \
  | tail -n 1 | jq -r .payload.last_agent_message
```

```bash
state=$($BIN/agent-wait.sh --agent claude "$TARGET" --timeout 300 --poll 8 --stall 180)
```

### Profile and exact persistent routing

Choose a named profile for planned work, then inspect it without reserving a
run:

```bash
limen route --dry-run --config /path/to/limen-policy.json \
  --profile implementation.spec-defined --harness codex --target codex
```

`--config` is mandatory. Do not infer a policy from a shell default: different
policies can choose different candidate sets. Use `agent-spawn.sh`, not
`agent-session.sh`, for a new governed launch: it delegates route, admission,
lease, renewal, and completion to the existing dispatcher. A persistent session
must select exactly one form: `--profile NAME`, or both `--model MODEL
--effort LEVEL`. Partial exact input and mixing `--profile` with either exact
flag fail before launch.

The profile form calls `limen route --target <provider>`. Router exit 3
(`no_eligible_candidate`) stops the launch without queueing or fallback.
The exact form calls `limen admit` with the requested model and effort.
The returned candidate identity and native
binding are authoritative and remain attached to the session lifecycle. If
Limen is unavailable, slow, or fails before dispatch, the launch keeps the
existing fail-open behavior and reports **"no route obtained"**. An explicit
exact admit without a lease is the same degraded/unavailable outcome; malformed
candidate leases still fail closed. An explicit capacity defer is different: it
is queued as `waiting_capacity` and exits 75; no prompt is launched.

The routed answer is binding. Never replace the returned native model or effort
in the same call; correct the authored profile instead. When either provider is
acceptable, run the dry run without `--target` first and launch the `--agent`
that matches the returned provider. The dispatcher rejects a routed provider
that differs from the launch target.

### Native same-runtime routing

For a native child, resolve before creating the task. The command output is
mandatory task context; preserve it verbatim so the chosen profile and route are
auditable. If Limen is unavailable or slow, follow the workspace's documented
fallback, or the existing native behavior when it has none, and report
**"no route obtained"** — never pick a replacement model by hand.

```bash
# Codex -> Codex native task: retain this complete JSON output in the task.
limen route --dry-run \
  --config "${XDG_CONFIG_HOME:-$HOME/.config}/limen/codex-shadow-policy-v2.json" \
  --profile developer --harness codex --target codex

# Claude -> Claude Agent: pass the returned nativeModel to Agent.model.
# Claude receives nativeModel. Pass effort only when the configured binding
# exposes a controllable effort; otherwise keep it as route metadata.
limen route --dry-run \
  --config "${XDG_CONFIG_HOME:-$HOME/.config}/limen/claude-shadow-policy-v2.json" \
  --profile architect --harness claude --target claude
```

For a governed persistent session, `--model <name>` and `--effort <level>` are
one exact routing form, not independent overrides. Their per-agent mapping
lives in `agents/<type>.conf`: Codex renders the returned `nativeModel` and
effort natively; Claude renders `nativeModel` and only renders effort when its
binding declares that control. If effort is not controllable, it remains in
`MESH_LIMEN_ROUTE` and the child warns that it was not applied.

Capacity handling is explicit. Without `--force`, a Limen defer waits and is
planner-drained at `retryAt`. With `--force`, only an exact pair may override a
soft capacity defer; the dispatcher launches unleased, emits
`capacity_overridden` with the requested candidate and original defer evidence,
retains that provenance through terminal session events, and makes no renew or
complete calls for that session. Hard policy/validation failures cannot be
forced. `alternate` is planner-owned.

`--approval-policy <policy>` (Codex only) is an opt-in knob for `new` and
`resume` that maps to `codex -a/--ask-for-approval`. Accepted values are
`untrusted`, `on-request`, and `never`; anything else is rejected before the
session spawns. Use it when a driven run must not block on approval dialogs.
`never` stops the prompts but keeps the sandbox, so sandbox-blocked commands
fail back to the model instead of hanging the session. Claude has no safe
mapping (only `--dangerously-skip-permissions`) and hard-errors.

```bash
TARGET=$($BIN/agent-session.sh --agent codex --approval-policy never \
  new /path/to/project mesh-codex-unattended)
```

Codex has a configured bridge pin for fail-open launches and explicit overrides.
Set `CODEX_MESH_MODEL` and/or `CODEX_MESH_EFFORT` to replace it, or
`CODEX_MESH_PIN=0` to follow the Desktop config. Precedence (weakest to
strongest): configured pin, environment override, `--model`/`--effort`, raw
passthrough after `--`. The bridge renders only the strongest mapped value for
each knob. If raw passthrough already sets that knob, it omits the mapped value
entirely, so the process command line does not contain stale-looking duplicates.

Anything after `--` is forwarded verbatim to the agent CLI, so per-session knobs
no longer require a hand-rolled command (which is how sessions historically lost
`--remote` and `--cd`):

```bash
# Raw flags replace the mapped value for the same knob:
$BIN/agent-session.sh --agent codex new "$WORKTREE" mesh-codex-b1 \
  --effort high -- -c model_reasoning_effort=low
```

### Verifying the effort a Codex session actually got

Codex accepts `minimal|low|medium|high|xhigh|max|ultra`, but each model declares
its own subset — `codex debug models` is the authority (`gpt-6.2-sol` and
`gpt-6.1-terra` support everything up to `ultra`). The bridge passes the value
through untouched; `max` and `ultra` reach the session on both the standalone
and the `--remote` path.

Read the effort back from the rollout's `turn_context`, but note the trap: a
freshly spawned session writes **no rollout file until its first prompt is
submitted**. Picking the newest file with `ls -t | head -1` therefore reads some
*other* live session's rollout — which is how a session that really ran at `max`
gets misread as clamped to `high`. Snapshot the directory first, send a prompt,
then diff:

```bash
before=$(mktemp); ls ~/.codex/sessions/*/*/*/*.jsonl | sort > "$before"
TARGET=$($BIN/agent-session.sh --agent codex new "$PWD" mesh-codex-probe \
  -- -c model="gpt-6.2-sol" -c model_reasoning_effort=max)
$BIN/agent-send.sh --agent codex "$TARGET" "Reply with exactly: ok"
comm -13 "$before" <(ls ~/.codex/sessions/*/*/*/*.jsonl | sort) \
  | xargs -r jq -c 'select(.type=="turn_context") | .payload | {model, effort}' \
  | tail -1
```

### Model discovery and pin freshness

`$BIN/mesh-models.sh [--agent codex|claude|--all] [--json] [--refresh]` reports
app-nudged new models, unseen nudges, the desktop-selected model, and the
effective bridge pin. It reports `STALE-PIN` only when a config migration marks
that pin deprecated; otherwise it reports `PIN-STATUS`. It **never auto-bumps a
pin** or writes a harness config: model promotion is a human decision. Discovery
uses each config's read-only `AGENT_MODELS_PROBE_CMD`; Codex reads config signals
best-effort, while Claude reports `no probe available`. Text runs update the
local seen cache; `--refresh` replaces it, and plain `--json` remains read-only.

## Desktop / mobile visibility

Claude bridge sessions start and resume locally by default. Enable Claude Code
Remote Control from the first command when Desktop, browser, or mobile
visibility is needed. A named tmux target is still useful for a readable mesh
identity:

```bash
TARGET=$($BIN/agent-session.sh --agent claude \
  new /path/to/project mesh-claude-review -- --remote-control)
```

Claude also accepts `--rc` as the shorter equivalent. The bridge forwards either
flag verbatim after `--`, so Remote Control is active when the session starts.

For an existing Desktop-owned conversation, inspect `writer-status --json` and
do not resume it locally. Owned and unknown sessions fail before tmux creation,
preventing a parallel conversation leaf.

Codex bridge sessions use the Codex Desktop app-server path described below.

## Codex Desktop visibility

Codex bridge sessions attach to the desktop **app-server automatically** whenever
its socket is live — they show up inside Codex Desktop and are co-pilotable from
mobile over the remote-control tunnel. No env var to remember.

- `codex.conf` checks the known app-server socket candidates in order and adds
  `--remote unix://…` only for the first candidate that is actually listening; if
  none is live, it prints a warning and falls back to a standalone tmux-only
  session. It also passes `--cd "<dir>"` in remote mode (the app-server ignores
  `tmux -c`, so this keeps the session in the right project).
- Use `agent-session.sh --agent codex --title "<short title>" new ...` for a
  readable Desktop title. The bridge stores the title for that tmux target and
  `agent-send.sh` prepends it as the first line of the first real prompt, so no
  DB edit or Desktop restart is needed. Limit: the title is visible after the
  first prompt is sent, and that title line is part of the first user message.
- Override: `CODEX_REMOTE_SOCK=/path.sock` forces a socket; `CODEX_NO_REMOTE=1`
  forces a standalone, tmux-only session (use for long unattended runs you want
  isolated from daemon restarts).
- `--remote` coexists with `-c` overrides (verified: `model_reasoning_effort=xhigh`).

For already-created sessions only, DB rename is a fallback with a Desktop restart
caveat; see `docs/codex-session-titles.md`.

### Steering a running Codex turn

Urgent messages use `agent-session.sh --agent codex steer <SESSION_ID> --message <text>`,
which adds the text to an app-server's running turn. Exit 0 proves acceptance only;
confirm in the transcript. Claude sessions have no steer.

| Exit | Meaning | Next action |
| --- | --- | --- |
| 3 | No active server turn; no listed holder (file absent or present), or proven app-server holder; nothing sent | Use `codex queue --thread <id> --message <text> --resume` |
| 80 | A live non-app-server holder owns the thread lock; nothing sent | Send when idle, or interrupt as below |
| 81 | Local ownership is unknown; nothing sent | Inspect lock/process evidence; retry after ownership is verifiable |
| 124 | Outcome unknown | Inspect before retrying |

A standalone launch emits one stderr warning with its reason and consequences:
no steer and not visible in Desktop. Reasons include an empty explicit socket,
`CODEX_NO_REMOTE`, missing sockets, dangling links, sockets without a listener,
and unavailable or failed `ss`. Socket discovery resolves symlinks before checking
listeners. Explicit `CODEX_REMOTE_SOCK` overrides retain precedence, including
an empty value that disables attachment.

For an existing session, use `agent-session.sh --agent codex writer-status
<SESSION_ID> --json` to inspect the local owner. For a completeness check, use
`node "$BIN/session-writer-status.mjs" --agent codex --session <SESSION_ID>
--json --require-complete`; incomplete discovery exits 5. Ownership comes from
`/proc/locks`, matched to the selected lock file's device and inode after following
symlinks. Blocked waiters (`->`) are ignored. Current file permissions, credentials,
wrapper arguments and descriptor enumeration are not absence evidence. Any holder
other than a recognized Codex app-server is a live owner (exit 80); an unreadable
holder command, including an exited PID whose inherited flock persists, is unknown
(exit 81). No listed holder means no owner and a complete inventory, whether the lock file is
absent or remains after normal release or a crash. A missing/unreadable/unparseable
lock table or unexpected stat error is unknown. A recognized app-server must also
currently have a descriptor on the same device and inode; otherwise ownership is
unknown. Process start time and lock identity are rechecked after reading.
For exit 81, inspect the local lock and process evidence, then retry after ownership
can be verified. Do not delete a lock file to bypass ownership checks. The bridge
performs no flock probe.

The kernel table lists holders visible in this host's PID namespace only; a holder
in another PID namespace is not listed. This check covers sessions in the host's
namespace, not cross-namespace ownership. An inherited flock may remain listed with its original, now-dead PID, or disappear
from this table after that process exits while a child still holds it. Both kernel
views occur: a listed dead PID gives unknown (exit 81); an unlisted holder gives a
complete no-owner inventory (exit 3). That unlisted case permits queue fallback; Codex's own lock is the final guard
against a second writer at resume time. Codex may open the conversation read-only
rather than accept an operation. Bridge queue acceptance alone does not prove a
resumed writer or execution. Positive live owner proof takes precedence over
another unreadable holder. A live holder plus steer exit 80
identifies the standalone case; persisted `interrupted` history alone does not
prove it is idle. `--steer-or-queue` propagates exits 80 and 81 without a queue,
resume, second writer, or delivery receipt. Wait for the existing pane to become
idle and send through `agent-send.sh`. To interrupt an authorized running turn:

```bash
# Escape stops the running turn; inspect the pane first to confirm the target.
tmux -L "${MESH_TMUX_SOCKET:-mesh}" send-keys -t "$TARGET" Escape
$BIN/agent-read.sh --agent codex "$TARGET" --status
# Continue only once status is idle.
$BIN/agent-send.sh --agent codex "$TARGET" "<message>"
```

This raw key is allowed only to stop the running turn, never to enter prompt
text. Always send prompt text with `agent-send.sh`; never resume another writer
on a live standalone thread.

### Goals

Codex continues a goal only while it is `active`; a goal the model set to `blocked`
stays blocked after the next message. `agent-native-call.mjs --agent codex`
reactivates a blocked goal once the message is accepted (`--goal-resume any` also
resumes paused, `off` skips) and reports it as `goal` in the receipt. Pass
`--goal <objective>` when the work spans several turns, so the session keeps
going instead of stopping after one reply. `agent-session.sh --agent codex
goal-watch [--nudge]` lists goals idle beyond `--idle-minutes`; `--nudge`
restarts only active goals with no running turn.

Claude goals live in the transcript (`goal get` reads them). Set, clear and
`agent-native-call.mjs --agent claude --goal` type `/goal` into a live session's
tmux pane; a session outside tmux exits 3, so type `/goal` there yourself.
`goal-watch --agent claude --nudge` retypes stalled unmet goals and reports
orphaned ones whose process is gone.

### Codex threads that belong to Desktop

A tmux CLI attached to a thread keeps Codex Desktop from driving it until the
tmux session ends. `resume` checks before creating any tmux state:

| Thread state | `resume` result | Do instead |
| --- | --- | --- |
| Archived | exit 3, names `codex unarchive <id>` | unarchive, then re-check writers |
| Loaded by a Codex app-server (`writer-status` role `app-server`) | exit 4 | `codex queue --thread <id> --message <text> --resume` |
| Idle, but listed in Desktop (Desktop source, pinned, or filed) | exit 6 | `codex queue --thread <id> --message <text> --resume`; or `--allow-desktop-thread`, then `release` right after use |

`AGENT_DESKTOP_THREAD_SOURCES` in `codex.conf` sets which thread sources count as
Desktop-listed. If the Codex state database can't be read, `resume` warns and
continues; the writer check still applies.

## Cross-agent delegation

When one agent delegates to another, give the source a human name and include
its coordinates in the first message:

```bash
$BIN/mesh-send.sh \
  --to codex --from claude-reviewer --from-agent claude \
  --from-target mesh-claude-reviewer --intent request \
  "your prompt here" 300
```

Return-path coordinates are **informational**. The receiver uses them only when
the user explicitly asks to message the source back; a normal reply stays in the
current bridge response and must not start a bridge call back.

## Anti-recursion & fan-out safety

The mesh has no built-in depth limit — agents driving agents can fan out or loop.
Hold these rules:

- **Default depth is 1.** You drive workers; workers do **not** spawn further
  agents unless the user explicitly asked for multi-level orchestration. If you
  delegate, tell the worker to do the task and report back — not to bridge again.
- **No ad hoc cycles.** If A drove B, B must not drive A. The only exception is
  an explicitly user-approved `agent-link.mjs` connection, which is bounded by
  Mesh v1 `seen` and `hop` guards.
- **Reuse before spawning.** Run `mesh-list-agents.sh` (or `agent-session.sh
  --agent <t> list`) first and reuse a live session instead of piling up
  duplicates. Sessions persist on the `mesh` socket across turns.
- **Make nesting visible.** Name child sessions so the chain is legible
  (`mesh-codex-b1`, `mesh-codex-b1-helper`) and pass `--from` so provenance
  headers show who spawned whom.
- **Bound the fan-out.** Cap concurrent children to what the task needs; don't
  launch a worker per item without a ceiling.
- **Approvals are transitive.** A spawned agent that commits, pushes, deploys, or
  sends anything external is still bound by the user's git/safety rules. Pass
  those constraints down explicitly; do not let delegation launder an action the
  user has not approved.

## Repository/source-of-truth sync

When changing this skill or the local runtime-b installation, keep `agent-mesh` as
the source of truth: patch the repo, run its verification, commit and push, then
sync a trusted local copy into runtime-b and archive conflicting local helper skills.
See `references/agent-mesh-repo-sync.md` for the full sequence and pitfalls.

## Known gotchas

- **Submit key differs per agent.** Codex submits with `C-m`, Claude with
  `Enter`. `agent-send.sh` handles this via the conf — never call
  `tmux send-keys … Enter` directly for prompt text.
- **Visibility.** Keep the `ATTACH:` hint from `agent-session.sh`; use
  `attach -r` for pure monitoring. A foreground `agent-send.sh` is the primary
  live-delegation path; use `agent-read.sh --follow` for an existing session and
  `agent-send.sh --quiet` when stderr must stay machine-clean.
- **Multiline / special chars.** `agent-send.sh` injects prompts via
  `tmux paste-buffer`; always use it, never raw `send-keys`.
- **Large prompts.** `agent-send.sh` waits for bracketed-paste rendering to
  settle before submitting, then confirms submit via working/done markers. This
  is not reliable while the pane is actively repainting (e.g. a fresh Codex
  session still printing MCP-startup warnings): the submit can be swallowed and
  a large multiline paste can arrive interleaved/corrupted. Mitigate — on a new
  session, poll `--status` until `idle` before the first `agent-send`; keep
  prompts small or pass them via a file instead of a huge inline heredoc; if a
  send lands mid-startup (prompt sits un-submitted, or `--status` shows
  `error`), `kill` the session, start a fresh one, and resend once `idle`.
- **Codex trust dialog.** Folders with project settings prompt a trust dialog,
  with or without `--remote`; `agent-session.sh` confirms it only while its first
  option is visibly selected. On any other layout the launch fails instead of
  returning a target, because text typed there can open another conversation.
  Codex can also ask after its prompt is already on screen. The launch waits for
  the folder to load; if the question appears then, it fails without confirming:
  answer it once in Codex, then launch again. A folder still loading after 30 s
  (`AGENT_READY_TIMEOUT`) also fails the launch. A failed launch closes only the
  session it created.
- **Claude trust dialog.** Claude 2.1.252+ can start with `No, exit` selected.
  The bridge recognizes only the exact safety prompt, labels, footer, and
  selection marker; it sends `Down`, re-captures the pane, and presses Enter
  only after `Yes, I trust this folder` is visibly selected. Unknown layouts
  terminate the new tmux target and fail closed.
- **Codex app-server socket mismatch.** Without a live `CODEX_REMOTE_SOCK`,
  `codex resume` may try a dead control socket and fail with
  `WebSocket protocol error: Connection reset…`. The auto-detect above resolves
  this when the desktop app-server is up; otherwise `ss -x | grep codex` to find
  a live socket.
- **Queued input survives a kill.** A session killed while it still has queued
  input can execute that input late (observed: a `git commit` fired after the
  session was killed). After killing a session mid-task, verify the real
  side-effect state (`git status` / `git log`) instead of assuming nothing ran.
- **Status flaps between batches.** A multi-phase worker briefly reads `idle`
  between batches; re-check after ~20s before treating `idle` as final, or use
  `agent-wait.sh` (`--poll`/`--stall`) instead of a hand-rolled status loop.
- **Destructive confirmations need the human's key.** A driven agent's
  confirmation prompt for a destructive command (e.g. `rm -rf`) cannot be
  confirmed by orchestrator key relays — safety layers block them by design.
  Have the user attach (writable, no `-r`) and press the key. The bridge
  detects a pending Codex dialog by its tail footer and reports
  `approval-pending` / exit `6` instead of `idle`, so drivers no longer poll
  forever. Two limits: Claude dialogs are not detected yet (no
  `AGENT_APPROVAL_PATTERN` in `claude.conf`), and a prompt whose own text ends
  with the literal footer can trip the pre-send guard — rephrase and resend.
