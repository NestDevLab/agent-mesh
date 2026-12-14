#!/usr/bin/env bash
# Regression: a prompt must never reach a Codex conversation other than the one
# its launch opened. A fake TUI stands in for Codex; no real session is touched.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BIN="${MESH_TEST_BIN:-$BRIDGE_DIR/bin}"
WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/codex-conversation-guard.XXXXXX")"

export MESH_TMUX_SOCKET="codex-guard-test-$$"
export CODEX_HOME="$WORKDIR/codex" CODEX_NO_REMOTE=1
export XDG_STATE_HOME="$WORKDIR/state" XDG_RUNTIME_DIR="$WORKDIR/run" XDG_CONFIG_HOME="$WORKDIR/config"
export MESH_GRAPH_DISABLE=1 AGENT_POLL_INTERVAL=1 AGENT_IDLE_ROUNDS=1
unset CODEX_REMOTE_SOCK CODEX_STATE_DB MESH_LAUNCH_RECORD_FILE MESH_GRAPH_STATE AGENT_WRITER_PROC_ROOT MESH_STRICT_READY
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

mkdir -p "$CODEX_HOME/thread-writer-locks" "$WORKDIR/agents" "$WORKDIR/run" "$WORKDIR/project"
: > "$OTHER_LOG"
: > "$OWN_LOG"
AGENTS_SOURCE="${MESH_TEST_AGENTS:-$BRIDGE_DIR/agents}"
cp "$AGENTS_SOURCE/codex.conf" "$WORKDIR/agents/codex.conf"
cat >> "$WORKDIR/agents/codex.conf" <<CONF
AGENT_DEFAULT_PROFILE=""
AGENT_NEW_CMD="exec -a codex python3 '$WORKDIR/fake-codex.py' \${FAKE_CODEX_VIEW:-trust}"
CONF
export AGENT_MESH_AGENTS_DIR="$WORKDIR/agents"

cat > "$WORKDIR/fake-codex.py" <<'PY'
import os, select, sys, termios, textwrap, time, tty, uuid

view, text, log = sys.argv[1], "", []
lock = None


def hold(age_ms):
    global lock
    ms = time.time_ns() // 1_000_000 - age_ms
    tail = uuid.uuid4().hex[13:]
    digits = f"{ms:012x}7{tail}"
    name = "-".join([digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]])
    if lock:
        lock.close()
    lock = open(os.path.join(os.environ["CODEX_HOME"], "thread-writer-locks", name + ".lock"), "w")


def draw(working=False):
    if view == "trust":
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
    sys.stdout.write("\033[2J\033[H" + "\r\n".join(rows))
    sys.stdout.flush()


def submit():
    global text
    with open(os.environ["FAKE_OTHER_LOG" if view == "other" else "FAKE_OWN_LOG"], "a") as out:
        out.write(repr(text) + "\n")
    for number, line in enumerate(text.split("\n")):
        line = "• " + line[2:] if line.startswith("- ") else line
        log.extend(textwrap.wrap(line, 76, initial_indent="  " if number else "› ", subsequent_indent="  "))
    text = ""
    draw(working=True)
    time.sleep(2.5)
    log.extend(["", "• GUARD REPLY", ""])


if view in ("own", "other"):
    hold(0 if view == "own" else 86_400_000)
tty.setraw(0)
sys.stdout.write("\033[?1049h\033[?2004h")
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
    elif view in ("own", "other"):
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
[[ "$output" == *"GUARD REPLY"* ]] || fail "wrapped prompt lost the reply: '$output'"
[[ "$output" != *"echo wraps"* ]] || fail "prompt echo leaked into the reply"
set +e; output="$(send "$target" "Second prompt" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$status" -eq 0 && "$output" == *"GUARD REPLY"* ]] || fail "second send to the same conversation exited $status: $(cat "$WORKDIR/err")"

# A multi-line brief is one message, and its rendered list stays out of the reply.
: > "$OWN_LOG"
brief=$'Change one value.\n\nRules:\n- use only this folder\n- answer with one line'
set +e; output="$(send "$target" "$brief" 2>"$WORKDIR/err")"; status=$?; set -e
[[ "$(wc -l < "$OWN_LOG")" -eq 1 ]] || fail "multi-line brief was split into several messages: $(cat "$OWN_LOG")"
[[ "$status" -eq 0 && "$output" == *"GUARD REPLY"* && "$output" != *"this folder"* ]] \
    || fail "multi-line brief exited $status with reply '$output'"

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

echo "PASS: Codex prompts reach only the conversation their launch opened"
