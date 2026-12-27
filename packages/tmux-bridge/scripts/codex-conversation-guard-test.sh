#!/usr/bin/env bash
# Regression: a prompt must never reach a Codex conversation other than the one
# its launch opened. A fake TUI stands in for Codex; no real session is touched.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BIN="${MESH_TEST_BIN:-$BRIDGE_DIR/bin}"
WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/codex-conversation-guard.XXXXXX")"

export MESH_TMUX_SOCKET="codex-guard-test-$$"
export TMUX_TMPDIR="$WORKDIR" HOME="$WORKDIR"
export CODEX_HOME="$WORKDIR/codex" CODEX_NO_REMOTE=1
export XDG_STATE_HOME="$WORKDIR/state" XDG_RUNTIME_DIR="$WORKDIR/run" XDG_CONFIG_HOME="$WORKDIR/config"
export MESH_GRAPH_DISABLE=1 AGENT_POLL_INTERVAL=1 AGENT_IDLE_ROUNDS=1
unset CODEX_REMOTE_SOCK CODEX_STATE_DB MESH_GRAPH_STATE MESH_STRICT_READY
export AGENT_WRITER_PROC_ROOT="$WORKDIR/proc" MESH_LAUNCH_RECORD_FILE="$WORKDIR/state/launch/events.jsonl"
OTHER_LOG="$WORKDIR/other-conversation.log"
OWN_LOG="$WORKDIR/own-conversation.log"
export FAKE_OTHER_LOG="$OTHER_LOG" FAKE_OWN_LOG="$OWN_LOG"

cleanup() {
    local status=$?
    trap - EXIT INT TERM
    tmux -L "$MESH_TMUX_SOCKET" kill-server 2>/dev/null || true
    rm -rf "$WORKDIR"
    exit "$status"
}
trap cleanup EXIT INT TERM
fail() { echo "FAIL: $*" >&2; exit 1; }

mkdir -p "$CODEX_HOME/thread-writer-locks" "$WORKDIR/agents" "$WORKDIR/run" "$WORKDIR/project" "$WORKDIR/proc"
: > "$OTHER_LOG"
: > "$OWN_LOG"
AGENTS_SOURCE="${MESH_TEST_AGENTS:-$BRIDGE_DIR/agents}"
cp "$AGENTS_SOURCE/codex.conf" "$WORKDIR/agents/codex.conf"
cat >> "$WORKDIR/agents/codex.conf" <<CONF
AGENT_DEFAULT_PROFILE=""
AGENT_NEW_CMD="exec -a codex python3 '$WORKDIR/fake-codex.py' \${FAKE_CODEX_VIEW:-trust} \${FAKE_LOAD_SECONDS:-}"
CONF
export AGENT_MESH_AGENTS_DIR="$WORKDIR/agents"

cat > "$WORKDIR/fake-codex.py" <<'PY'
import datetime, json, os, re, select, sqlite3, sys, termios, textwrap, time, tty, uuid
from pathlib import Path

view, text, log = sys.argv[1], "", []
lock = None
proc = Path(os.environ["AGENT_WRITER_PROC_ROOT"]) / str(os.getpid())
proc.mkdir()
(proc / "fd").mkdir()
if "--remote" in sys.argv or view == "served":
    (proc / "cmdline").write_bytes(b"codex\0--remote\0unix://test\0")
(proc / "environ").write_bytes(b"CODEX_HOME=" + os.environb[b"CODEX_HOME"] + b"\0")
own = "01900000-0000-7000-8000-000000000001"
other = "01900000-0000-7000-8000-000000000002"


def title(thread):
    sys.stdout.write(f"\033]0;{thread}\007")
    sys.stdout.flush()


def hold(age_ms):
    global lock
    ms = time.time_ns() // 1_000_000 - age_ms
    tail = uuid.uuid4().hex[13:]
    digits = f"{ms:012x}7{tail}"
    name = "-".join([digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]])
    if lock:
        lock.close()
    os.makedirs(os.path.join(os.environ["CODEX_HOME"], "sessions"), exist_ok=True)
    lock = open(os.path.join(os.environ["CODEX_HOME"], "thread-writer-locks", name + ".lock"), "w")
    (proc / "fd/3").unlink(missing_ok=True)
    (proc / "fd/3").symlink_to(lock.name)


def record(prompt, reply):
    if lock is None:
        return
    thread = os.path.basename(lock.name)[:-5]
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    tail = uuid.uuid4().hex[13:]
    turn = str(uuid.UUID(f"{time.time_ns() // 1_000_000:012x}7{tail}"))
    events = [{"type": "item_completed", "turn_id": turn,
               "item": {"type": "UserMessage", "content": [{"type": "text", "text": prompt}]}},
              {"type": "task_complete", "turn_id": turn, "last_agent_message": reply}]
    with open(os.path.join(os.environ["CODEX_HOME"], "sessions", f"rollout-{thread}.jsonl"), "a") as out:
        for payload in events:
            out.write(json.dumps({"timestamp": stamp.replace("+00:00", "Z"), "type": "event_msg", "payload": payload}) + "\n")


def draw(working=False):
    if view in ("late", "loading", "gone"):
        rows = ["─" * 70, "› Ask Codex to do anything", "─" * 70, "  ? for shortcuts"]
    elif view == "trust":
        rows = ["  Folder access", "", "  Trust this folder? Codex can read, edit, and run files here.", "",
                "› 1. Trust and continue", "  2. Back to Agent Command Center", "",
                "  enter continue · esc back · ^c quit"]
    elif view == "center":
        rows = ["  Agent command center  Group: Project  g", "  › ○ Unrelated conversation   Inactive", "",
                "  ? help · ↑/↓ move · enter open · n new"]
    elif view == "locked":
        rows = ["› Unrelated request", "  This conversation is open in another app",
                "   r retry   f fork   ←/esc command center   ^c/q exit"]
    else:
        rows = log + (["• Working (1s • esc to interrupt)"] if working else [])
        rows += ["─" * 70, "› " + (text or "Ask Codex to do anything"), "─" * 70, "  gpt-test · ~/project"]
    if len(rows) > 24:
        # The real TUI pins the last prompt above the visible end of its reply.
        rows = [next(row for row in reversed(log) if row.startswith("› "))] + rows[-23:]
    sys.stdout.write("\033[2J\033[H" + "\r\n".join(rows))
    sys.stdout.flush()


def submit():
    global text
    with open(os.environ["FAKE_OTHER_LOG" if view == "other" else "FAKE_OWN_LOG"], "a") as out:
        out.write(repr(text) + "\n")
    for number, line in enumerate(text.split("\n")):
        line = "• " + line[2:] if line.startswith("- ") else line
        log.extend(textwrap.wrap(line, 76, initial_indent="  " if number else "› ", subsequent_indent="  "))
    prompt, text = text, ""
    if view in ("served", "stale"):
        shown = os.path.basename(lock.name)[:29] if view == "served" else "01900000-0000-7000-8000-00000"
        sys.stdout.write(f"\033]0;{shown}...\007")
    draw(working=True)
    time.sleep(2.5)
    token = re.search(r"\[MESH:([0-9a-f]{16})\]", prompt)
    if "unrecorded" in prompt:
        if token:
            log.extend(["", f"• [[R:{token[1]}]]pane only[[/R:{token[1]}]]", ""])
            return
    elif "long answer" in prompt:
        rows = [f"answer row {n}" for n in range(40)]
        if token:
            rows = [f"[[R:{token[1]}]]" + rows[0], *rows[1:], f"[[/R:{token[1]}]]"]
        log.extend(["• " + rows[0], *("  " + row for row in rows[1:])])
        record(prompt, "\n".join(rows))
    else:
        record(prompt, "RECORDED REPLY\n\n    indented line")
        record("A later turn", "LATER REPLY")
    log.extend(["", "• GUARD REPLY", ""])


if view in ("own", "other", "served", "stale"):
    hold(86_400_000 if view == "other" else 0)
if view == "served":
    # An app-server owns the thread, so this process holds no lock.
    lock.close()
    (proc / "fd/3").unlink()
    thread = os.path.basename(lock.name)[:-5]
    with sqlite3.connect(Path(os.environ["CODEX_HOME"]) / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT, cwd TEXT, created_at INTEGER, created_at_ms INTEGER)")
        db.execute("CREATE TABLE thread_spawn_edges (child_thread_id TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?, 0, ?)", (thread, os.getcwd(), time.time_ns() // 1_000_000))
    title(thread[:29] + "...")
if view in ("wrong", "switch", "missing", "fresh", "fresh-switch"):
    title({"wrong": other, "switch": own, "missing": "Loading",
           "fresh": own[:29] + "...", "fresh-switch": own[:29] + "..."}[view])
tty.setraw(0)
sys.stdout.write("\033[?1049h\033[?2004h")
draw()
if view in ("late", "loading", "gone"):
    time.sleep(float(sys.argv[2]) if len(sys.argv) > 2 else 2.5)
    if view == "gone":
        sys.exit()
    view = "trust" if view == "late" else "own"
    if view == "own":
        hold(0)
    draw()
while True:
    select.select([0], [], [])
    data = os.read(0, 65536).decode()
    if data == "\r":
        if view == "trust":
            view = "own"
            hold(0)
        elif view == "center":
            view = "other"
            hold(86_400_000)
        elif view != "locked" and text:
            submit()
    elif view == "trust":
        view = "center"
    elif view in ("own", "other", "served", "stale", "wrong", "switch", "missing", "fresh", "fresh-switch"):
        if view in ("switch", "fresh-switch"):
            title(other if view == "switch" else "01900000-0001-7000-8000-00000...")
            view = "other"
        # Worst case of the real TUI: a newline outside a bracketed paste submits.
        if data.startswith("\033[200~"):
            text += data[6:].split("\033[201~")[0].replace("\r", "\n")
        else:
            *lines, rest = data.split("\r")
            for line in lines:
                text += line
                if text:
                    submit()
            text += rest
    draw()
PY

PROMPT="This single line prompt is deliberately longer than one terminal row, so its echo wraps"
send() { "$BIN/agent-send.sh" --quiet --agent codex "$1" "${2:-$PROMPT}" 30; }
pane() { tmux -L "$MESH_TMUX_SOCKET" capture-pane -p -t "$1"; }

remote() {
    local identity=(--thread-id 01900000-0000-7000-8000-000000000001)
    if [[ -n "${3:-}" ]]; then identity=(--launched-at-ms "$3"); fi
    tmux -L "$MESH_TMUX_SOCKET" new-session -d -s "$1" "exec -a codex python3 '$WORKDIR/fake-codex.py' $2 --remote"
    python3 "$BIN/bridge-launch-record.py" --state "$MESH_LAUNCH_RECORD_FILE" start --agent codex \
        --target "$1" --cwd "$WORKDIR/project" "${identity[@]}" \
        --route-status test >/dev/null
    for _ in {1..50}; do
        [[ "$(pane "$1")" == *"gpt-test"* ]] && return 0
        sleep 0.1
    done
    fail "$1 never displayed the composer"
}
blocked() {
    local target="$1" reason="$2" before status=0 output
    before="$(pane "$target")"
    output="$(send "$target" "private draft $reason" 2>&1)" || status=$?
    [[ "$status" == 6 && "$output" == *"$reason"* && "$output" != *Traceback* ]] \
        || fail "$target was not refused: exit $status ($output)"
    [[ "$(pane "$target")" == "$before" && ! -s "$OTHER_LOG" && ! -s "$OWN_LOG" ]] \
        || fail "$target received input before verification"
}

# A fresh remote TUI publishes a shortened UUIDv7 before the first turn creates a row.
started=$((0x019000000000))
export CODEX_STATE_DB="$WORKDIR/fresh.sqlite"
python3 - <<'PY'
import os, sqlite3
with sqlite3.connect(os.environ["CODEX_STATE_DB"]) as db:
    db.execute("CREATE TABLE threads (id TEXT, cwd TEXT, created_at INTEGER, created_at_ms INTEGER)")
    db.execute("CREATE TABLE thread_spawn_edges (child_thread_id TEXT)")
PY
remote guard-fresh fresh "$started"
submit() { "$BIN/agent-send.sh" --quiet --agent codex --submit-only guard-fresh "$1" 30; }
submit "first prompt" || fail "fresh thread without a row refused"
grep -q '"verifiedPrefix"' "$MESH_LAUNCH_RECORD_FILE" || fail "submit-only lost the title"
grep -q 'first prompt' "$OWN_LOG" || fail "first prompt lost"
: > "$OWN_LOG"
remote guard-old fresh "$((started + 1001))"
blocked guard-old UNVERIFIED_CONVERSATION
remote guard-future fresh "$((started - 120000))"
blocked guard-future UNVERIFIED_CONVERSATION
# Use a separate launch log so this simulated pane can reuse the fixture id.
original_log="$MESH_LAUNCH_RECORD_FILE"
export MESH_LAUNCH_RECORD_FILE="$WORKDIR/switch.jsonl"
remote guard-fresh-switch fresh-switch "$started"
status=0
output="$(send guard-fresh-switch "pinned draft" 2>&1)" || status=$?
[[ "$status" == 6 && "$output" == *WRONG_CONVERSATION*"submit halted"* &&
   "$(pane guard-fresh-switch)" == *"pinned draft"* && ! -s "$OTHER_LOG" && ! -s "$OWN_LOG" ]] \
    || fail "fresh title switch after paste: exit $status ($output)"
export MESH_LAUNCH_RECORD_FILE="$original_log"
python3 - "$WORKDIR/project" "$started" <<'PY'
import os, sqlite3, sys
with sqlite3.connect(os.environ["CODEX_STATE_DB"]) as db:
    db.execute("INSERT INTO threads VALUES (?, ?, 0, ?)",
               ("01900000-0000-7000-8000-000000000001", sys.argv[1], int(sys.argv[2])))
PY
remote guard-conflict fresh "$started"
python3 "$BIN/bridge-launch-record.py" --state "$MESH_LAUNCH_RECORD_FILE" start --agent codex \
    --target guard-owner --cwd "$WORKDIR/project" --thread-id 01900000-0001-7000-8000-000000000001 --route-status test >/dev/null
tmux -L "$MESH_TMUX_SOCKET" select-pane -t guard-conflict -T 01900000-0001-7000-8000-00000...
blocked guard-conflict WRONG_CONVERSATION
python3 "$BIN/bridge-launch-record.py" --state "$MESH_LAUNCH_RECORD_FILE" reconcile --agent codex \
    --target guard-fresh --codex-db "$CODEX_STATE_DB" >/dev/null
unset CODEX_STATE_DB
submit "resolved prompt" || fail "second send after resolution refused"
grep -q 'resolved prompt' "$OWN_LOG" || fail "resolved prompt lost"
: > "$OWN_LOG"
remote guard-claimed fresh "$started"
blocked guard-claimed WRONG_CONVERSATION

# Resumes have an exact thread id even when the pane holds no lock. These two
# threads share the shortened prefix, so a full title must match to the end.
remote guard-wrong wrong
blocked guard-wrong WRONG_CONVERSATION
remote guard-missing missing
blocked guard-missing UNVERIFIED_CONVERSATION
remote guard-switch switch
CODEX_HOME="$WORKDIR/elsewhere" blocked guard-switch CODEX_HOME
MESH_LAUNCH_RECORD_FILE="$WORKDIR/project" blocked guard-switch UNVERIFIED_CONVERSATION
cp "$MESH_LAUNCH_RECORD_FILE" "$WORKDIR/bad"
echo '{' >> "$WORKDIR/bad"
MESH_LAUNCH_RECORD_FILE="$WORKDIR/bad" blocked guard-switch "corrupt launch record"
sed -E 's/"launchedAtMs":[0-9]+,//g' "$MESH_LAUNCH_RECORD_FILE" > "$WORKDIR/incomplete"
MESH_LAUNCH_RECORD_FILE="$WORKDIR/incomplete" blocked guard-switch "launch time"
status=0
output="$(send guard-switch "do not submit" 2>&1)" || status=$?
[[ "$status" == 6 && "$output" == *WRONG_CONVERSATION*"submit halted"* &&
   "$(pane guard-switch)" == *"do not submit"* && ! -s "$OTHER_LOG" && ! -s "$OWN_LOG" ]] \
    || fail "submit after a title switch: exit $status ($output)"

# The title can arrive after the composer. Only the initial check may wait.
remote guard-late-title missing
(sleep 0.7; tmux -L "$MESH_TMUX_SOCKET" select-pane -t guard-late-title -T 01900000-0000-7000-8000-00000...) &
publisher=$!
"$BIN/agent-send.sh" --quiet --agent codex --submit-only guard-late-title "late title" 30 \
    || fail "delayed title never accepted"
wait "$publisher"
grep -q 'late title' "$OWN_LOG" || fail "delayed title lost the prompt"

# A target outside the bridge still works, with an explicit warning.
remote guard-manual missing
MESH_LAUNCH_RECORD_FILE="$WORKDIR/absent" "$BIN/agent-send.sh" --quiet --agent codex --submit-only \
    guard-manual "manual send" 30 >/dev/null 2>"$WORKDIR/err" || fail "manual target refused"
grep -q 'no launch record.*guard-manual.*thread identity' "$WORKDIR/err" || fail "missing provenance warning"
grep -q 'manual send' "$OWN_LOG" || fail "manual send lost the prompt"
: > "$OWN_LOG"

# An untrusted folder: the launch settles the dialog, the prompt stays in its own
# conversation, and the reply is collected although the echoed prompt wraps.
target="$("$BIN/agent-session.sh" --agent codex new "$WORKDIR/project" guard-untrusted 2>"$WORKDIR/launch.err")"
[[ "$target" == "guard-untrusted" ]] || fail "launch stdout was not target-only"
[[ "$(grep -c '^WARN:' "$WORKDIR/launch.err")" -eq 1 ]] || fail "standalone trust launch did not warn exactly once"
grep -q 'CODEX_NO_REMOTE.*no steer, not visible in Desktop' "$WORKDIR/launch.err" \
    || fail "standalone trust launch lost its reason or consequences"
set +e; output="$(send "$target" 2>"$WORKDIR/err")"; status=$?; set -e
[[ ! -s "$OTHER_LOG" ]] || fail "prompt was written into another conversation"
[[ "$status" -eq 0 ]] || fail "send after a trust dialog exited $status: $(cat "$WORKDIR/err")"
[[ "$output" == *"RECORDED REPLY"* ]] || fail "wrapped prompt lost the reply: '$output'"
[[ "$output" != *"echo wraps"* ]] || fail "prompt echo leaked into the reply"
set +e; output="$(send "$target" "Second prompt" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$status" -eq 0 && "$output" == *"RECORDED REPLY"* ]] || fail "second send to the same conversation exited $status: $(cat "$WORKDIR/err")"

# Codex draws its prompt before it has loaded the folder. The launch waits for the
# folder, and one that fails closes its own session and no other.
launch() { "$BIN/agent-session.sh" --agent codex new "$WORKDIR/project" "$1" >"$WORKDIR/out" 2>"$WORKDIR/err"; }
alive() { tmux -L "$MESH_TMUX_SOCKET" has-session -t "=$1" 2>/dev/null; }
refused() {
    local name="$1" reason="$2" status=0
    launch "$name" || status=$?
    [[ "$status" -eq 2 && ! -s "$WORKDIR/out" && "$(cat "$WORKDIR/err")" == *"$reason"* ]] \
        || fail "$name exited $status with '$(cat "$WORKDIR/out")': $(cat "$WORKDIR/err")"
    ! alive "$name" || fail "failed launch $name left its session"
    alive "$name-sibling" || fail "failed launch $name closed another session"
    [[ "$(pane "$name-sibling")" == *"Trust and continue"* ]] || fail "failed launch $name typed into another session"
}
for name in guard-late guard-gone guard-slow; do
    tmux -L "$MESH_TMUX_SOCKET" new-session -d -s "$name-sibling" "exec -a codex python3 '$WORKDIR/fake-codex.py' trust"
done
FAKE_CODEX_VIEW=late refused guard-late "nothing was confirmed"
FAKE_CODEX_VIEW=late FAKE_LOAD_SECONDS=8 refused guard-late "nothing was confirmed"
FAKE_CODEX_VIEW=gone refused guard-gone "disappeared before it was ready"
FAKE_CODEX_VIEW=late FAKE_LOAD_SECONDS=60 AGENT_READY_TIMEOUT=4 refused guard-slow "still loading the folder"
for seconds in 2.5 8; do
    FAKE_CODEX_VIEW=loading FAKE_LOAD_SECONDS=$seconds launch "guard-loading-${seconds%.*}" || fail "slow launch failed: $(cat "$WORKDIR/err")"
    [[ "$(pane "$(cat "$WORKDIR/out")")" == *"gpt-test"* ]] || fail "launch was ready before Codex had loaded the folder"
done

# A multi-line brief is one message, and its rendered list stays out of the reply.
: > "$OWN_LOG"
brief=$'Change one value.\n\nRules:\n- use only this folder\n- answer with one line'
set +e; output="$(send "$target" "$brief" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$(wc -l < "$OWN_LOG")" -eq 1 ]] || fail "multi-line brief was split into several messages: $(cat "$OWN_LOG")"
[[ "$status" -eq 0 && "$output" == *"RECORDED REPLY"* && "$output" != *"this folder"* ]] \
    || fail "multi-line brief exited $status with reply '$output'"

# A brief taller than the pane scrolls its own echo away. The reply comes from
# the thread's rollout.
printf -v lines 'line %s of the brief\n' $(seq 40)
set +e; output="$(send "$target" "Tall brief"$'\n'"$lines" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$status" -eq 0 && "$output" == $'RECORDED REPLY\n\n    indented line' ]] \
    || fail "tall brief exited $status with reply '$output': $(cat "$WORKDIR/err")"
[[ "$(cat "$WORKDIR/err")" != *REPLY-* ]] || fail "a collected reply was reported as missing"

# Text read from the pane is flagged, with and without result markers.
set +e; output="$(send "$target" "Tall unrecorded brief"$'\n'"$lines" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$status" -eq 0 && "$output" != *"RECORDED REPLY"* && "$(cat "$WORKDIR/err")" == *REPLY-FROM-PANE* ]] \
    || fail "pane fallback exited $status without a warning: $(cat "$WORKDIR/err")"
set +e
output="$("$BIN/agent-send.sh" --quiet --agent codex --correlation-id pane --result-token fedcba9876543210 \
    "$target" "A correlated unrecorded turn" 30 2>"$WORKDIR/err")"; status=$?
set -e
[[ "$status" -eq 0 && "$output" == "pane only" && "$(cat "$WORKDIR/err")" == *REPLY-FROM-PANE* ]] \
    || fail "correlated pane fallback exited $status with '$output': $(cat "$WORKDIR/err")"

# A reply taller than the pane is returned whole, with and without result markers.
answer="$(seq -f 'answer row %g' 0 39)"
set +e; output="$(send "$target" "Give a long answer" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$status" -eq 0 && "$output" == "$answer" ]] || fail "long reply was truncated: exit $status, '$output'"
set +e
output="$("$BIN/agent-send.sh" --quiet --agent codex --correlation-id long --result-token 0123456789abcdef \
    "$target" "Give a correlated long answer" 30 2>"$WORKDIR/err")"; status=$?
set -e
[[ "$status" -eq 0 && "$output" == "$answer" ]] || fail "correlated long reply exited $status: $(cat "$WORKDIR/err")"

# A title alone (app-server), or one that contradicts the lock, leaves only the pane text.
for view in served stale; do
    target="$(FAKE_CODEX_VIEW=$view "$BIN/agent-session.sh" --agent codex new "$WORKDIR/project" "guard-$view" 2>/dev/null)"
    set +e; output="$(send "$target" "Give an unproven long answer" 2>"$WORKDIR/err")"; status=$?; set -e
    [[ "$status" -eq 0 && "$output" != "$answer" && "$(cat "$WORKDIR/err")" == *REPLY-FROM-PANE* ]] \
        || fail "$view reply exited $status without a warning: $(cat "$WORKDIR/err")"
done

# Views that are not a conversation receive neither the paste nor a submit key.
for view in trust center locked; do
    tmux -L "$MESH_TMUX_SOCKET" new-session -d -s "guard-$view" "exec -a codex python3 '$WORKDIR/fake-codex.py' $view"
    sleep 1
    before="$(pane "guard-$view")"
    set +e; output="$(send "guard-$view" 2>&1)"; status=$?; set -e
    [[ "$status" -eq 6 && "$output" == *"WRONG_CONVERSATION"*"prompt was not pasted"* ]] \
        || fail "$view view was not refused: exit $status ($output)"
    [[ "$(pane "guard-$view")" == "$before" ]] || fail "$view view changed after a refused send"
done

# A normal-looking composer attached to a thread older than the launch.
target="$(FAKE_CODEX_VIEW=other "$BIN/agent-session.sh" --agent codex new "$WORKDIR/project" guard-switched 2>/dev/null)"
set +e; output="$(send "$target" 2>&1)"; status=$?; set -e
[[ "$status" -eq 6 && "$output" == *"older than this launch"* ]] \
    || fail "switched conversation was not refused: exit $status ($output)"
[[ ! -s "$OTHER_LOG" ]] || fail "prompt was written into another conversation"

# A name that is only a prefix of a live target must not resolve to it.
set +e; output="$(send guard-untr 2>&1)"; status=$?; set -e
[[ "$status" -eq 1 && "$output" == *"not found"* ]] || fail "prefix resolved to a live target: exit $status ($output)"

echo "PASS: Codex prompts reach only the conversation their launch opened, and their replies are collected"
