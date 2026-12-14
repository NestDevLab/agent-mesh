#!/bin/bash
# agent-session.sh — Create or resume an AI agent CLI session inside tmux.
#
# Usage:
#   agent-session.sh --agent <NAME> [--profile <name> | --model <name> --effort <level>] [--limen-config <policy>] [--force] [--approval-policy <policy>] [--allow-desktop-thread] resume <SESSION_ID> [TMUX_NAME] [-- <extra agent args>]
#   agent-session.sh --agent <NAME> [--profile <name> | --model <name> --effort <level>] [--limen-config <policy>] [--force] [--approval-policy <policy>] new    [CWD]        [TMUX_NAME] [-- <extra agent args>]
#   agent-session.sh --agent codex --title <TITLE> new [CWD] [TMUX_NAME] [-- <extra agent args>]
#   agent-session.sh --agent <NAME> list [--json] [--limit <COUNT>]
#   agent-session.sh --agent <NAME> inspect <SESSION_ID> [--json] [--graph-target <TMUX_NAME>]
#   agent-session.sh --agent <NAME> transcript <SESSION_ID> [--json] [--cursor <OFFSET>] [--limit <COUNT>]
#   agent-session.sh --agent <NAME> search <QUERY> [--json] [--limit <COUNT>]
#   agent-session.sh --agent <NAME> writer-status <SESSION_ID> [--json]
#   agent-session.sh --agent <codex|claude> goal set|get|clear <SESSION_ID> [--objective TEXT] [--token-budget N] [--json]
#   agent-session.sh --agent <codex|claude> goal-watch [--idle-minutes N] [--max-age-hours N] [--include-paused] [--nudge] [--json]
#   agent-session.sh --agent codex steer <SESSION_ID> --message TEXT [--json]
#   agent-session.sh --agent claude target-status <TMUX_NAME> --writer-pid <PID> --json
#   agent-session.sh --agent codex target-session <TMUX_NAME>
#   agent-session.sh --agent codex socket-status <CWD>
#   agent-session.sh --agent <NAME> kill   <TMUX_NAME>
#   agent-session.sh --agent <NAME> release <TMUX_NAME> [SESSION_ID]
#
# --agent defaults to "codex". Config files: ../agents/<name>.conf
# Prints the tmux target name on stdout so callers can pipe into agent-send.sh.
#
# Everything after `--` is passed verbatim as extra flags to the agent CLI and
# takes precedence over the first-class model/effort flags. Example (xhigh +
# Codex Desktop visibility + correct cwd, all via the bridge):
#   agent-session.sh --agent codex new "$PWD" mesh-codex-b1 -- -c model_reasoning_effort=xhigh
#
# Codex launch titles:
#   agent-session.sh --agent codex --title "agent-mesh: review API" new "$PWD" mesh-codex-api
# The bridge prepends the title as the first line of the first prompt sent with
# agent-send.sh. Codex Desktop derives the thread title from that first message,
# so this avoids DB edits/restarts without creating a separate synthetic turn.
#
# Environment overrides:
#   AGENT_MESH_ROOT    repo root (auto-derived from script location if unset)
#   TMUX_SESSION_PREFIX  tmux name prefix (default: "mesh")

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
AGENT_MESH_ROOT="${AGENT_MESH_ROOT:-$(cd "$SCRIPT_DIR/../../.." && pwd)}"
AGENTS_DIR="${AGENT_MESH_AGENTS_DIR:-$SCRIPT_DIR/../agents}"
TMUX_SESSION_PREFIX="${TMUX_SESSION_PREFIX:-mesh}"

# Dedicated tmux socket + exit-empty off (see _mesh-tmux.sh).
# shellcheck source=/dev/null
source "$SCRIPT_DIR/_mesh-tmux.sh"
# shellcheck source=/dev/null
source "$SCRIPT_DIR/_mesh-graph.sh"
# shellcheck source=/dev/null
source "$SCRIPT_DIR/_mesh-launch-record.sh"

# ── parse --agent flag ────────────────────────────────────────────────────────
AGENT_NAME="codex"
SESSION_TITLE=""
SESSION_MODEL=""
SESSION_EFFORT=""
SESSION_APPROVAL_POLICY=""
SESSION_PROFILE=""
LIMEN_CONFIG=""
FORCE_CAPACITY="false"
GOVERNED_CHILD="false"
ALLOW_DESKTOP_THREAD="false"
ARGS=()
PASSTHRU=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --agent) AGENT_NAME="$2"; shift 2 ;;
        --title)
            [[ $# -ge 2 && -n "${2:-}" ]] \
                || { echo "ERROR: --title requires a non-empty value" >&2; exit 1; }
            SESSION_TITLE="$2"
            shift 2
            ;;
        --model)
            [[ $# -ge 2 && -n "${2:-}" ]] \
                || { echo "ERROR: --model requires a non-empty value" >&2; exit 1; }
            SESSION_MODEL="$2"
            shift 2
            ;;
        --effort)
            [[ $# -ge 2 && -n "${2:-}" ]] \
                || { echo "ERROR: --effort requires a non-empty value" >&2; exit 1; }
            SESSION_EFFORT="$2"
            shift 2
            ;;
        --profile)
            [[ $# -ge 2 && -n "${2:-}" ]] \
                || { echo "ERROR: --profile requires a non-empty value" >&2; exit 1; }
            SESSION_PROFILE="$2"
            shift 2
            ;;
        --limen-config)
            [[ $# -ge 2 && -n "${2:-}" ]] \
                || { echo "ERROR: --limen-config requires a non-empty value" >&2; exit 1; }
            LIMEN_CONFIG="$2"
            shift 2
            ;;
        --force)
            FORCE_CAPACITY="true"
            shift
            ;;
        --governed-child)
            GOVERNED_CHILD="true"
            shift
            ;;
        --allow-desktop-thread)
            ALLOW_DESKTOP_THREAD="true"
            shift
            ;;
        --approval-policy)
            [[ $# -ge 2 && -n "${2:-}" ]] \
                || { echo "ERROR: --approval-policy requires a non-empty value" >&2; exit 1; }
            SESSION_APPROVAL_POLICY="$2"
            shift 2
            ;;
        --)      shift; PASSTHRU=("$@"); break ;;
        *)       ARGS+=("$1"); shift ;;
    esac
done
set -- "${ARGS[@]:-}"

CONF="$AGENTS_DIR/${AGENT_NAME}.conf"
[[ -f "$CONF" ]] || { echo "ERROR: no config for agent '$AGENT_NAME' ($CONF)" >&2; exit 1; }
# shellcheck source=/dev/null
source "$CONF"

REQUESTED_CMD="${ARGS[0]:-}"
AUTO_LIMEN_UNAVAILABLE="false"
ROUTE_STATUS="not_requested"
ROUTE_REASON=""
if [[ "$GOVERNED_CHILD" != "true" && ( "$REQUESTED_CMD" == "new" || "$REQUESTED_CMD" == "resume" ) ]]; then
    if [[ -z "$SESSION_PROFILE" && -z "$SESSION_MODEL" && -z "$SESSION_EFFORT" && -n "${AGENT_DEFAULT_PROFILE:-}" ]]; then
        SESSION_PROFILE="$AGENT_DEFAULT_PROFILE"
    fi
    if [[ -n "$SESSION_PROFILE" && -z "$LIMEN_CONFIG" ]]; then
        LIMEN_POLICY_ROOT="${XDG_CONFIG_HOME:-$HOME/.config}/limen"
        for candidate in \
            "$LIMEN_POLICY_ROOT/${AGENT_NAME}-shadow-policy-v2.json" \
            "$LIMEN_POLICY_ROOT/${AGENT_NAME}-shadow-policy.json"; do
            if [[ -r "$candidate" ]]; then
                LIMEN_CONFIG="$candidate"
                break
            fi
        done
        if [[ -z "$LIMEN_CONFIG" ]]; then
            AUTO_LIMEN_UNAVAILABLE="true"
            ROUTE_STATUS="unavailable"
            ROUTE_REASON="policy_not_found"
            AGENT_LAUNCH_WARNING="${AGENT_LAUNCH_WARNING:+$AGENT_LAUNCH_WARNING; }no Limen policy found; no route was obtained"
        fi
    fi
    if [[ -n "$SESSION_MODEL" && -n "$SESSION_EFFORT" && -z "$LIMEN_CONFIG" ]]; then
        ROUTE_STATUS="explicit"
        ROUTE_REASON="caller_model_effort"
    fi
fi

if [[ "$GOVERNED_CHILD" == "true" ]]; then
    [[ -n "${MESH_LIMEN_ROUTE:-}" ]] \
        || { echo "ERROR: governed launch is missing its Limen route" >&2; exit 1; }
    ROUTE_LAUNCH_VALUES="$(node -e '
const route = JSON.parse(process.argv[1]);
if (!route || route.provider !== process.argv[2] || !/^[A-Za-z0-9_.:-]{1,96}$/.test(route.nativeModel || "") || !/^[A-Za-z0-9_.:-]{1,96}$/.test(route.effort || "")) process.exit(2);
process.stdout.write(`${route.nativeModel}\t${route.effort}`);
' "$MESH_LIMEN_ROUTE" "$AGENT_NAME")" \
        || { echo "ERROR: governed launch received an invalid Limen route" >&2; exit 1; }
    IFS=$'\t' read -r SESSION_MODEL ROUTE_EFFORT <<<"$ROUTE_LAUNCH_VALUES"
    ROUTE_STATUS="routed"
    ROUTE_REASON="limen"
    if [[ "${AGENT_SUPPORTS_EFFORT:-false}" == "true" ]]; then
        SESSION_EFFORT="$ROUTE_EFFORT"
    else
        SESSION_EFFORT=""
        AGENT_LAUNCH_WARNING="${AGENT_LAUNCH_WARNING:+$AGENT_LAUNCH_WARNING; }Limen effort '$ROUTE_EFFORT' retained as metadata; agent '$AGENT_NAME' has no controllable effort"
    fi
fi

if [[ -n "$SESSION_TITLE" ]]; then
    [[ "${AGENT_SUPPORTS_LAUNCH_TITLE:-false}" == "true" ]] \
        || { echo "ERROR: --title is not supported by agent '$AGENT_NAME'" >&2; exit 1; }
    [[ "$SESSION_TITLE" != *$'\n'* && "$SESSION_TITLE" != *$'\r'* ]] \
        || { echo "ERROR: --title must be a single line" >&2; exit 1; }
fi

# Extra agent flags (everything after `--`), shell-quoted so the inner shell that
# `tmux send-keys` feeds receives each argument intact (spaces, quotes, =).
# This must remain after the configured options: raw passthrough is the strongest
# launch setting by contract.
EXTRA_CMD=""
if [[ ${#PASSTHRU[@]} -gt 0 ]]; then
    for _a in "${PASSTHRU[@]}"; do
        EXTRA_CMD+=" $(printf '%q' "$_a")"
    done
fi

_passthru_overrides_knob() {
    local knob="$1" arg pattern patterns=()

    case "$knob" in
        model)
            if declare -p AGENT_MODEL_PASSTHRU_PATTERNS >/dev/null 2>&1; then
                patterns=("${AGENT_MODEL_PASSTHRU_PATTERNS[@]}")
            fi
            ;;
        effort)
            if declare -p AGENT_EFFORT_PASSTHRU_PATTERNS >/dev/null 2>&1; then
                patterns=("${AGENT_EFFORT_PASSTHRU_PATTERNS[@]}")
            fi
            ;;
        resume-cwd)
            if declare -p AGENT_RESUME_CWD_PASSTHRU_PATTERNS >/dev/null 2>&1; then
                patterns=("${AGENT_RESUME_CWD_PASSTHRU_PATTERNS[@]}")
            fi
            ;;
        *) return 1 ;;
    esac

    for arg in "${PASSTHRU[@]}"; do
        for pattern in "${patterns[@]}"; do
            [[ "$arg" == $pattern ]] && return 0
        done
    done
    return 1
}

# ── launch-option mapping ────────────────────────────────────────────────────
# Configs declare support and an argument template array for each first-class
# knob. Keeping the mapping in the config makes model/effort selection agent-
# agnostic while preserving each CLI's native flag shape.
LAUNCH_OPTION_CMD=""
_append_agent_option() {
    local knob="$1" value="$2" supported templates=() template has_value="false" allowed=""

    case "$knob" in
        model)
            supported="${AGENT_SUPPORTS_MODEL:-false}"
            templates=("${AGENT_MODEL_ARGS[@]}")
            ;;
        effort)
            supported="${AGENT_SUPPORTS_EFFORT:-false}"
            templates=("${AGENT_EFFORT_ARGS[@]}")
            ;;
        approval-policy)
            supported="${AGENT_SUPPORTS_APPROVAL_POLICY:-false}"
            templates=("${AGENT_APPROVAL_POLICY_ARGS[@]}")
            allowed="${AGENT_APPROVAL_POLICY_VALUES:-}"
            ;;
        *)
            echo "ERROR: unknown launch option '$knob'" >&2
            exit 1
            ;;
    esac

    if [[ "$supported" != "true" ]]; then
        echo "ERROR: --$knob is not supported by agent '$AGENT_NAME'" >&2
        exit 1
    fi
    if [[ ${#templates[@]} -eq 0 ]]; then
        echo "ERROR: agent '$AGENT_NAME' has no --$knob argument mapping" >&2
        exit 1
    fi
    # Configs may enumerate accepted values for knobs whose CLI rejects unknown
    # ones at launch — catching it here beats spawning a session that dies.
    if [[ -n "$allowed" && " $allowed " != *" $value "* ]]; then
        echo "ERROR: invalid --$knob '$value' for agent '$AGENT_NAME' (accepted: $allowed)" >&2
        exit 1
    fi

    for template in "${templates[@]}"; do
        [[ "$template" == *"{VALUE}"* ]] && has_value="true"
        LAUNCH_OPTION_CMD+=" $(printf '%q' "${template//\{VALUE\}/$value}")"
    done
    [[ "$has_value" == "true" ]] \
        || { echo "ERROR: invalid --$knob mapping for agent '$AGENT_NAME'" >&2; exit 1; }
}

_build_launch_options() {
    local pin_env pin_value model_env effort_env model_value effort_value

    # Pinned defaults and their environment replacements are a single policy.
    # CODEX_MESH_PIN=0 (declared by codex.conf) suppresses both so workers follow
    # the desktop config; explicit --model/--effort still apply afterwards.
    pin_env="${AGENT_PIN_ENABLE_ENV:-}"
    pin_value=""
    model_value=""
    effort_value=""
    [[ -n "$pin_env" ]] && pin_value="${!pin_env-}"
    if [[ -n "$pin_env" && "$pin_value" != "0" ]]; then
        model_value="${AGENT_PIN_DEFAULT_MODEL:-}"
        effort_value="${AGENT_PIN_DEFAULT_EFFORT:-}"

        model_env="${AGENT_PIN_MODEL_ENV:-}"
        effort_env="${AGENT_PIN_EFFORT_ENV:-}"
        [[ -n "$model_env" && -n "${!model_env-}" ]] && model_value="${!model_env}"
        [[ -n "$effort_env" && -n "${!effort_env-}" ]] && effort_value="${!effort_env}"
    fi

    [[ -n "$SESSION_MODEL" ]] && model_value="$SESSION_MODEL"
    [[ -n "$SESSION_EFFORT" ]] && effort_value="$SESSION_EFFORT"
    if [[ -n "$model_value" ]] && ! _passthru_overrides_knob model; then
        _append_agent_option model "$model_value"
    fi
    if [[ -n "$effort_value" ]] && ! _passthru_overrides_knob effort; then
        _append_agent_option effort "$effort_value"
    fi
    [[ -n "$SESSION_APPROVAL_POLICY" ]] \
        && _append_agent_option approval-policy "$SESSION_APPROVAL_POLICY"
    return 0
}

# ── helpers ───────────────────────────────────────────────────────────────────
_tmux_target() {
    local name="${1:-}"
    if [[ -z "$name" ]]; then
        echo "${TMUX_SESSION_PREFIX}-${AGENT_NAME}-$$"
    else
        echo "$name" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9' '-' | sed 's/-$//'
    fi
}

_codex_trust_dialog_default() {
    local output="$1" selected first_option_pattern='^[[:space:]]*(>|❯|›|▸)[[:space:]]*(1[.)]|[Yy]es|[Tt]rust|[Cc]ontinue)'
    if [[ "$output" == *"Trust this folder?"* ]] && mesh_pane_not_conversation "$output"; then
        first_option_pattern='^[[:space:]]*(>|❯|›|▸)[[:space:]]*1[.)][[:space:]]+Trust and continue[[:space:]]*$'
    elif [[ "$output" != *"Do you trust the contents of this directory?"* ]]; then
        return 1
    fi
    # Codex opens this dialog with option 1 selected. Require capture-pane to
    # expose that selection before confirming; never guess at a hidden choice.
    selected="$(printf '%s\n' "$output" | grep -E '^[[:space:]]*(>|❯|›|▸)[[:space:]]*(1[.)]|2[.)]|[Yy]es|[Nn]o|[Tt]rust|[Ee]xit)' | head -n 1 || true)"
    [[ -n "$selected" ]] || return 1
    [[ "$selected" =~ $first_option_pattern ]]
}

# Codex draws its composer before it has loaded the folder. Until then only the
# shortcuts hint is below it, and a trust dialog can still replace it.
_codex_still_loading() {
    local tail
    tail="$(printf '%s\n' "$1" | sed 's/[[:space:]]*$//' | grep -v '^$' | tail -n 2)"
    [[ "$tail" == *─$'\n''  ? for shortcuts' ]]
}

_claude_trust_dialog_visible() {
    local output="$1"
    [[ "$output" == *"Quick safety check: Is this a project you created or one you trust?"* \
        || "$output" == *"Is this a project you trust?"* ]]
}

_claude_trust_dialog_selection() {
    local output="$1" option_count selected
    _claude_trust_dialog_visible "$output" || return 1
    [[ "$output" == *"Enter to confirm"* && "$output" == *"Esc to cancel"* ]] || return 1
    option_count="$(printf '%s\n' "$output" \
        | grep -Ec '^[[:space:]]*(>|❯|›|▸)?[[:space:]]*(No, exit|No, continue without these permissions|Yes, I trust this folder)[[:space:]]*$' || true)"
    [[ "$option_count" == "2" ]] || return 1
    selected="$(printf '%s\n' "$output" \
        | grep -E '^[[:space:]]*(>|❯|›|▸)[[:space:]]*(No, exit|No, continue without these permissions|Yes, I trust this folder)[[:space:]]*$' \
        | head -n 1 || true)"
    [[ -n "$selected" ]] || return 1
    if [[ "$selected" == *"Yes, I trust this folder"* ]]; then
        printf 'trust\n'
    elif [[ "$selected" == *"No, exit"* \
        || "$selected" == *"No, continue without these permissions"* ]]; then
        printf 'exit\n'
    else
        return 1
    fi
}

# The target is a tmux session id: a name also matches any longer name once its
# own session is gone, and these checks type into the target or close it.
_wait_for_ready() {
    local target="$1" max_wait="${2:-30}" elapsed=0 out selection verified
    local claude_trust_confirmed="false"
    local claude_trust_unrecognized="false"
    local loading="false"
    while [[ $elapsed -lt $max_wait ]]; do
        sleep 1; elapsed=$(( elapsed + 1 ))
        out=$(mtmux capture-pane -t "$target" -p 2>/dev/null) || {
            echo "ERROR: new session '$TARGET' disappeared before it was ready" >&2
            return 2
        }
        # Auto-confirm cwd picker if the agent shows one
        if [[ "$AGENT_HAS_CWD_PICKER" == "true" ]] && echo "$out" | grep -q "$AGENT_PICKER_PATTERN"; then
            mtmux send-keys -t "$target" "" Enter
            continue
        fi
        if [[ "${AGENT_TRUST_DIALOG_KIND:-}" == "claude" ]] && _claude_trust_dialog_visible "$out"; then
            if [[ "$claude_trust_confirmed" == "true" ]]; then
                continue
            fi
            selection="$(_claude_trust_dialog_selection "$out" || true)"
            if [[ -z "$selection" ]]; then
                # capture-pane can observe Claude while it is still rendering
                # the dialog. Wait for the complete, exact layout; never infer
                # a selection or confirm a partial/unknown screen.
                claude_trust_unrecognized="true"
                continue
            fi
            claude_trust_unrecognized="false"
            if [[ "$selection" == "exit" ]]; then
                mtmux send-keys -t "$target" Down
                sleep 0.2
                verified="$(mtmux capture-pane -t "$target" -p 2>/dev/null)"
                [[ "$(_claude_trust_dialog_selection "$verified" || true)" == "trust" ]] || {
                    echo "ERROR: Claude trust option could not be positively selected; refusing confirmation" >&2
                    return 2
                }
            fi
            mtmux send-keys -t "$target" "" Enter
            claude_trust_confirmed="true"
            continue
        fi
        # Codex's current dialog is auto-confirmed only while its default first
        # option is visibly selected.
        if [[ "${AGENT_TRUST_DIALOG_KIND:-}" == "codex" ]] && _codex_trust_dialog_default "$out"; then
            if [[ "$loading" == "true" ]]; then
                echo "ERROR: Codex asked to trust the folder of '$TARGET' after showing its prompt; nothing was confirmed. Open Codex in that folder, answer the question, then launch again" >&2
                return 2
            fi
            mtmux send-keys -t "$target" "" Enter
            continue
        fi
        mesh_pane_not_conversation "$out" && continue
        # Idle prompt visible → ready
        if echo "$out" | grep -qE "$AGENT_IDLE_PATTERN|${AGENT_PROMPT_CHAR}"; then
            if [[ "${AGENT_TRUST_DIALOG_KIND:-}" == "codex" ]] && _codex_still_loading "$out"; then
                loading="true"
                continue
            fi
            return 0
        fi
    done
    if mesh_pane_not_conversation "${out:-}"; then
        echo "ERROR: '$TARGET' is not showing a conversation (trust dialog, command center, or a thread open elsewhere); refusing to use it" >&2
        return 2
    fi
    if [[ "${AGENT_TRUST_DIALOG_KIND:-}" == "codex" ]] && _codex_still_loading "${out:-}"; then
        echo "ERROR: Codex was still loading the folder of '$TARGET' after ${max_wait}s; the new session was closed" >&2
        return 2
    fi
    if [[ "$claude_trust_unrecognized" == "true" ]]; then
        echo "ERROR: unrecognized Claude trust dialog; refusing confirmation" >&2
        return 2
    fi
    return 1
}

_wait_for_ready_or_warn() {
    local target="$1" status
    if _wait_for_ready "$target" "${AGENT_READY_TIMEOUT:-30}"; then
        return 0
    else
        status=$?
    fi
    if [[ "$status" -eq 2 ]]; then
        mtmux kill-session -t "$target" 2>/dev/null || true
        return 2
    fi
    echo "WARN: session '$TARGET' may not be fully ready yet" >&2
    return 0
}

# MCP callers must not treat a launch warning or a leftover shell as readiness.
# Existing targets are never removed here; only a newly created, unsent target
# can be retired when its initial readiness check fails.
_require_resumed_ready() {
    local target="$1" created="${2:-false}" pane command reason
    [[ "${MESH_STRICT_READY:-0}" == "1" ]] || return 0
    pane="$(mtmux capture-pane -t "$target" -p 2>/dev/null || true)"
    command="$(mtmux display-message -p -t "$target" '#{pane_current_command}' 2>/dev/null || true)"
    if [[ -z "$command" ]]; then
        reason="pane_unavailable"
    elif grep -qE 'Automatic reconnect could not restore this session|Reconnect failed — check the endpoint, then relaunch' <<<"$pane"; then
        reason="terminal_reconnect_failure"
    elif [[ -n "${AGENT_ALIVE_PROCESS_PATTERN:-}" ]] &&
         ! grep -qE "$AGENT_ALIVE_PROCESS_PATTERN" <<<"$command"; then
        reason="agent_process_not_live"
    elif ! grep -qE "$AGENT_IDLE_PATTERN|${AGENT_PROMPT_CHAR}" <<<"$pane"; then
        reason="idle_prompt_missing"
    else
        return 0
    fi
    echo "ERROR: resumed session '$TARGET' is not ready (reason=$reason); no prompt was sent" >&2
    if [[ "$created" == "true" ]]; then
        mtmux kill-session -t "$target" 2>/dev/null || true
    fi
    return 124
}

# Codex only: archived threads, threads an app-server already serves, and idle
# Desktop-visible threads must not get a tmux CLI attached to them.
_codex_resume_guard() {
    local session_id="$1" target="$2"
    [[ "$AGENT_NAME" == "codex" ]] || return 0
    local guard=(python3 "$SCRIPT_DIR/codex-thread-guard.py" resume-check --session "$session_id" --target "$target")
    [[ "$ALLOW_DESKTOP_THREAD" == "true" ]] && guard+=(--allow-desktop-thread)
    AGENT_DESKTOP_THREAD_SOURCES="${AGENT_DESKTOP_THREAD_SOURCES:-vscode}" "${guard[@]}"
}

_print_attach_hint() {
    echo "ATTACH: tmux -L mesh attach -t $TARGET" >&2
}

_print_launch_warning() {
    [[ -z "${AGENT_LAUNCH_WARNING:-}" ]] || echo "WARN: $AGENT_LAUNCH_WARNING" >&2
}

_session_file() {
    local session_id="$1"
    [[ -n "${AGENT_SESSION_DIR:-}" && -d "$AGENT_SESSION_DIR" ]] || return 0
    find "$AGENT_SESSION_DIR" -type f -name "*${session_id}*.jsonl" -print -quit 2>/dev/null || true
}

_session_row() {
    local file="$1" id cwd updated_epoch
    id=$(basename "$file" \
        | grep -oE '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' \
        | sed -n '1p' || true)
    [[ -n "$id" ]] || return 0
    cwd=$(eval "$AGENT_SESSION_CWD_EXTRACTOR \"$file\"" 2>/dev/null || echo "?")
    updated_epoch=$(stat -c '%Y' "$file" 2>/dev/null || echo 0)
    printf '%s\t%s\t%s\n' "$id" "$updated_epoch" "$cwd"
}

_session_rows() {
    local limit="$1"
    [[ -n "${AGENT_SESSION_DIR:-}" && -d "$AGENT_SESSION_DIR" ]] || return 0
    find "$AGENT_SESSION_DIR" -type f -name '*.jsonl' -printf '%T@\t%p\n' 2>/dev/null \
        | sort -t $'\t' -k1,1nr \
        | sed -n "1,${limit}p" \
        | cut -f2- \
        | while IFS= read -r file; do
            [[ -n "$file" ]] && _session_row "$file"
        done
}

_session_rows_json() {
    python3 -c '
import datetime
import json
import sys

agent_type = sys.argv[1]
sessions = []
for line in sys.stdin:
    session_id, updated_epoch, cwd = line.rstrip("\n").split("\t", 2)
    timestamp = datetime.datetime.fromtimestamp(int(updated_epoch), datetime.timezone.utc)
    sessions.append({
        "session_id": session_id,
        "agent_type": agent_type,
        "cwd": cwd,
        "updated_at": timestamp.isoformat().replace("+00:00", "Z"),
    })
print(json.dumps({"agent_type": agent_type, "sessions": sessions}))
' "$AGENT_NAME" | node "$SCRIPT_DIR/session-metadata.mjs" "${CATALOG_INSPECT:-}" "${LIST_LIMIT:-0}"
}

# ── commands ──────────────────────────────────────────────────────────────────
cmd="${1:-}"; shift || true

if [[ -n "$SESSION_TITLE" && "$cmd" != "new" ]]; then
    echo "ERROR: --title is only supported with 'new'" >&2
    exit 1
fi
if [[ ( -n "$SESSION_PROFILE" || -n "$LIMEN_CONFIG" ) && "$cmd" != "new" && "$cmd" != "resume" ]]; then
    echo "ERROR: --profile and --limen-config are only supported with 'new' or 'resume'" >&2
    exit 1
fi
if [[ ( -n "$SESSION_MODEL" || -n "$SESSION_EFFORT" || -n "$SESSION_APPROVAL_POLICY" ) \
    && "$cmd" != "new" && "$cmd" != "resume" ]]; then
    echo "ERROR: --model, --effort, and --approval-policy are only supported with 'new' or 'resume'" >&2
    exit 1
fi
if [[ "$GOVERNED_CHILD" != "true" && -n "$SESSION_PROFILE" && ( -n "$SESSION_MODEL" || -n "$SESSION_EFFORT" ) ]]; then
    echo "ERROR: --profile cannot be combined with --model or --effort" >&2
    exit 1
fi
if [[ "$GOVERNED_CHILD" != "true" && ( -n "$SESSION_MODEL" && -z "$SESSION_EFFORT" || -z "$SESSION_MODEL" && -n "$SESSION_EFFORT" ) ]]; then
    if [[ -z "$SESSION_MODEL" && "${AGENT_SUPPORTS_EFFORT:-false}" != "true" ]]; then
        echo "ERROR: --effort is not supported by agent '$AGENT_NAME'; exact persistent routing also requires --model" >&2
        exit 1
    fi
    echo "ERROR: exact persistent routing requires both --model and --effort" >&2
    exit 1
fi
if [[ "$GOVERNED_CHILD" != "true" && -n "$LIMEN_CONFIG" && -z "$SESSION_PROFILE" && ( -z "$SESSION_MODEL" || -z "$SESSION_EFFORT" ) ]]; then
    echo "ERROR: --limen-config requires --profile or the exact --model and --effort pair" >&2
    exit 1
fi
if [[ "$GOVERNED_CHILD" != "true" && "$FORCE_CAPACITY" == "true" && ( -z "$SESSION_MODEL" || -z "$SESSION_EFFORT" ) ]]; then
    echo "ERROR: --force requires the exact --model and --effort pair" >&2
    exit 1
fi
if [[ "$GOVERNED_CHILD" != "true" && "$FORCE_CAPACITY" == "true" && -z "$LIMEN_CONFIG" ]]; then
    echo "ERROR: --force requires --limen-config; a force override must be Limen-gated" >&2
    exit 1
fi
if [[ "$GOVERNED_CHILD" != "true" && "$AUTO_LIMEN_UNAVAILABLE" != "true" && ( -n "$SESSION_PROFILE" || ( -n "$SESSION_MODEL" && -n "$SESSION_EFFORT" && -n "$LIMEN_CONFIG" ) ) ]]; then
    [[ -n "$LIMEN_CONFIG" ]] \
        || { echo "ERROR: governed persistent routing requires --limen-config; Limen policy selection must be explicit" >&2; exit 1; }
    case "$cmd" in
        resume)
            SESSION_ID="${1:-}"
            [[ -n "$SESSION_ID" ]] || { echo "ERROR: SESSION_ID required" >&2; exit 1; }
            TARGET=$(_tmux_target "${2:-${TMUX_SESSION_PREFIX}-${AGENT_NAME}-${SESSION_ID:0:8}}")
            CHILD_SESSION_ARGS=(resume "$SESSION_ID" "$TARGET")
            ;;
        new)
            CWD="${1:-$PWD}"
            TARGET=$(_tmux_target "${2:-}")
            CHILD_SESSION_ARGS=(new "$CWD" "$TARGET")
            ;;
        *)
            echo "ERROR: governed routing is only supported with 'new' or 'resume'" >&2
            exit 1
            ;;
    esac
    if mesh_has_target "$TARGET"; then
        _print_attach_hint
        echo "$TARGET"
        exit 0
    fi
    # Checked here too: a refusal inside the governed child is lost behind the dispatcher.
    if [[ "$cmd" == "resume" ]]; then
        _codex_resume_guard "$SESSION_ID" "$TARGET" || exit $?
        export MESH_RESUME_GUARDED="$SESSION_ID"
    fi
    LIMEN_TIMEOUT_SECONDS="${LIMEN_ROUTE_TIMEOUT_SECONDS:-5}"
    [[ "$LIMEN_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] \
        || { echo "ERROR: LIMEN_ROUTE_TIMEOUT_SECONDS must be a positive integer" >&2; exit 1; }
    CAPACITY_STATE="${MESH_CAPACITY_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-mesh/capacity-queue.json}"
    LEASE_RENEW_MS="${MESH_LEASE_RENEW_MS:-60000}"
    [[ "$LEASE_RENEW_MS" =~ ^[1-9][0-9]*$ ]] \
        || { echo "ERROR: MESH_LEASE_RENEW_MS must be a positive integer" >&2; exit 1; }
    RUN_ID="mesh-${TARGET}-$(date +%s%N)"
    export MESH_GRAPH_ROLE_PROFILE="$SESSION_PROFILE"
    CHILD=("$0" --governed-child --agent "$AGENT_NAME")
    [[ -n "$SESSION_TITLE" ]] && CHILD+=(--title "$SESSION_TITLE")
    [[ -n "$SESSION_APPROVAL_POLICY" ]] && CHILD+=(--approval-policy "$SESSION_APPROVAL_POLICY")
    [[ "$ALLOW_DESKTOP_THREAD" == "true" ]] && CHILD+=(--allow-desktop-thread)
    CHILD+=("${CHILD_SESSION_ARGS[@]}")
    [[ ${#PASSTHRU[@]} -gt 0 ]] && CHILD+=(-- "${PASSTHRU[@]}")
    AGENT_ALIVE_PATTERN="${AGENT_ALIVE_PROCESS_PATTERN:-^$AGENT_NAME$}"
    DISPATCH=(node "$SCRIPT_DIR/mesh-capacity-dispatch.mjs" submit --state "$CAPACITY_STATE" --limen "${LIMEN_BIN:-limen}" --policy "$LIMEN_CONFIG" --provider "$AGENT_NAME" --harness "$AGENT_NAME" --run-id "$RUN_ID" --class "${LIMEN_WORK_CLASS:-L2}" --lifecycle session --session "$TARGET" --target "$TARGET" --renew-ms "$LEASE_RENEW_MS" --alive-pattern "$AGENT_ALIVE_PATTERN")
    if [[ -n "$SESSION_PROFILE" ]]; then
        DISPATCH+=(--profile "$SESSION_PROFILE")
    else
        DISPATCH+=(--model "$SESSION_MODEL" --effort "$SESSION_EFFORT")
    fi
    [[ "$FORCE_CAPACITY" == "true" ]] && DISPATCH+=(--force)
    DISPATCH+=(-- "${CHILD[@]}")
    set +e
    timeout "$LIMEN_TIMEOUT_SECONDS" "${DISPATCH[@]}"
    GOVERNED_CODE=$?
    set -e
    if [[ "$GOVERNED_CODE" -eq 0 ]]; then
        # The dispatcher also exits 0 after closing the lease of a child that
        # exited 4/124 or lost its target, so success must be proven here.
        mesh_has_target "$TARGET" && exit 0
        echo "ERROR: governed launch reported success but target '$TARGET' does not exist; no session is available" >&2
        exit 1
    fi
    if [[ "$GOVERNED_CODE" -eq 75 ]]; then exit 75; fi
    # Any dispatcher failure may happen after the governed child created the
    # target. Retain that one session before classifying the error so callers
    # never retry a launch that already occurred.
    if mesh_has_target "$TARGET"; then
        echo "WARN: Limen governed launch ended after target creation; retaining existing session" >&2
        # The child may have been stopped before its own readiness check ended.
        TMUX_ID="$(mtmux display-message -p -t "=$TARGET:" '#{session_id}')" || exit 2
        _wait_for_ready_or_warn "$TMUX_ID" || exit $?
        _print_attach_hint
        echo "$TARGET"
        exit 0
    fi
    if [[ "$FORCE_CAPACITY" == "true" ]]; then
        echo "ERROR: --force requires an explicit soft Limen capacity defer; no override was launched" >&2
        exit 2
    fi
    if [[ "$GOVERNED_CODE" -ne 69 && "$GOVERNED_CODE" -ne 124 ]]; then
        echo "ERROR: Limen governed launch rejected (exit=$GOVERNED_CODE); no session was launched" >&2
        exit 2
    fi
    echo "WARN: Limen governed launch unavailable (exit=$GOVERNED_CODE); starting with existing fail-open behavior" >&2
    ROUTE_STATUS="unavailable"
    ROUTE_REASON="limen_exit_$GOVERNED_CODE"
fi
if [[ "$cmd" == "resume" && "$AGENT_NAME" == "codex" && "${MESH_PRESERVE_SESSION_POLICY:-0}" == "1" ]]; then
    CODEX_MESH_PIN=0
fi
if [[ "$cmd" == "new" || "$cmd" == "resume" ]]; then
    _build_launch_options
fi

_mesh_ensure_group() {
    local target="$1" session
    mesh_graph_enabled || return 0
    session="$(mesh_graph_cmd show --json | node -e '
let body = ""; process.stdin.on("data", chunk => body += chunk);
process.stdin.on("end", () => {
  const node = JSON.parse(body).nodes.find(row => row.tmuxTarget === process.argv[1] && row.runtimeUuid);
  if (node) process.stdout.write(node.agent + ":" + node.runtimeUuid.toLowerCase());
});' "$target")" || return 0
    [[ -n "$session" ]] || return 0
    timeout 10s python3 "$SCRIPT_DIR/mesh-groups.py" ensure --session "$session" --apply >/dev/null \
        || echo "WARN: group assignment deferred to reconciliation" >&2
}

case "$cmd" in
    goal)
        exec node "$SCRIPT_DIR/agent-goal.mjs" --agent "$AGENT_NAME" "$@"
        ;;

    goal-watch)
        exec node "$SCRIPT_DIR/agent-goal-watch.mjs" --agent "$AGENT_NAME" "$@"
        ;;

    steer)
        exec node "$SCRIPT_DIR/agent-steer.mjs" --agent "$AGENT_NAME" "$@"
        ;;

    resume)
        SESSION_ID="${1:-}"
        TMUX_NAME="${2:-}"
        [[ -z "$SESSION_ID" ]] && { echo "ERROR: SESSION_ID required" >&2; exit 1; }
        TARGET=$(_tmux_target "${TMUX_NAME:-${TMUX_SESSION_PREFIX}-${AGENT_NAME}-${SESSION_ID:0:8}}")

        if mesh_has_target "$TARGET"; then
            if _require_resumed_ready "$TARGET" false; then
                _mesh_ensure_group "$TARGET"
                _print_attach_hint
                echo "$TARGET"; exit 0
            fi
            if [[ "${MESH_REPLACE_UNREADY_SESSION:-0}" != "1" ]]; then
                exit 124
            fi
            if [[ "${AGENT_REQUIRE_FREE_SESSION_WRITER:-false}" == "true" ]]; then
                node "$SCRIPT_DIR/session-writer-status.mjs" \
                    --agent "$AGENT_NAME" --session "$SESSION_ID" --require-free
            fi
            mtmux kill-session -t "$TARGET"
        fi

        if [[ "$GOVERNED_CHILD" != "true" || "${MESH_RESUME_GUARDED:-}" != "$SESSION_ID" ]]; then
            _codex_resume_guard "$SESSION_ID" "$TARGET" || exit $?
        fi
        if [[ "${AGENT_REQUIRE_FREE_SESSION_WRITER:-false}" == "true" ]]; then
            node "$SCRIPT_DIR/session-writer-status.mjs" \
                --agent "$AGENT_NAME" --session "$SESSION_ID" --require-free
        fi

        RESUME_CWD=""
        if [[ "${AGENT_RESUME_IN_SESSION_CWD:-false}" == "true" ]]; then
            SESSION_FILE="$(_session_file "$SESSION_ID")"
            [[ -n "$SESSION_FILE" ]] || { echo "ERROR: session file not found for '$SESSION_ID'; no target created" >&2; exit 3; }
            RESUME_CWD="$(eval "$AGENT_SESSION_CWD_EXTRACTOR \"$SESSION_FILE\"" 2>/dev/null || true)"
            [[ "$RESUME_CWD" == /* && -d "$RESUME_CWD" ]] \
                || { echo "ERROR: session cwd unavailable for '$SESSION_ID'; no target created" >&2; exit 3; }
            RESUME_CWD="$(cd -P -- "$RESUME_CWD" && pwd)"
        fi

        _print_launch_warning
        LAUNCHED_AT_MS="$(date +%s%3N)"
        PRESERVED_OPTIONS=""
        if [[ "$AGENT_NAME" == "codex" && "${MESH_PRESERVE_SESSION_POLICY:-0}" == "1" ]]; then
            PRESERVED_OPTIONS="$(python3 "$SCRIPT_DIR/codex-resume-options.py" --session "$SESSION_ID" --root "$AGENT_SESSION_DIR")"
        fi
        # Preserved Codex options already carry the thread's own --cd.
        RESUME_CWD_CMD=""
        if [[ -n "$RESUME_CWD" && -z "$PRESERVED_OPTIONS" ]] \
            && declare -p AGENT_RESUME_CWD_ARGS >/dev/null 2>&1 \
            && ! _passthru_overrides_knob resume-cwd; then
            for template in "${AGENT_RESUME_CWD_ARGS[@]}"; do
                RESUME_CWD_CMD+=" $(printf '%q' "${template//\{VALUE\}/$RESUME_CWD}")"
            done
        fi
        RESUME_CMD="${AGENT_RESUME_CMD//\{SESSION_ID\}/$SESSION_ID}$RESUME_CWD_CMD$LAUNCH_OPTION_CMD$EXTRA_CMD${PRESERVED_OPTIONS:+ $PRESERVED_OPTIONS}"
        if [[ "${AGENT_RESUME_IN_SESSION_CWD:-false}" == "true" ]]; then
            TMUX_ID="$(mtmux new-session -d -P -F '#{session_id}' -s "$TARGET" -c "$RESUME_CWD")"
        else
            TMUX_ID="$(mtmux new-session -d -P -F '#{session_id}' -s "$TARGET")"
        fi
        mesh_tmux_harden
        mtmux send-keys -t "$TMUX_ID" "$RESUME_CMD" Enter
        _wait_for_ready_or_warn "$TMUX_ID"
        _require_resumed_ready "$TMUX_ID" true
        SESSION_FILE="$(_session_file "$SESSION_ID")"
        RESUME_CWD=""
        if [[ -n "$SESSION_FILE" ]]; then
            RESUME_CWD="$(eval "$AGENT_SESSION_CWD_EXTRACTOR \"$SESSION_FILE\"" 2>/dev/null || true)"
        fi
        mesh_launch_record_start "$AGENT_NAME" "$TARGET" "$RESUME_CWD" "${MESH_GRAPH_ROLE_PROFILE:-$SESSION_PROFILE}" "$SESSION_ID" "$ROUTE_STATUS" "$ROUTE_REASON" "$LAUNCHED_AT_MS" \
            || { mtmux kill-session -t "$TMUX_ID" 2>/dev/null || true; echo "ERROR: launch record failed for '$TARGET'; new target removed" >&2; exit 1; }
        mesh_graph_register_session "$AGENT_NAME" "$TARGET" "$RESUME_CWD" "${MESH_GRAPH_ROLE_PROFILE:-$SESSION_PROFILE}" "$SESSION_TITLE" "resumed session" "$SESSION_ID" \
            >/dev/null || echo "WARN: graph registration failed for '$TARGET'" >&2
        _mesh_ensure_group "$TARGET"
        _print_attach_hint
        echo "$TARGET"
        ;;

    new)
        CWD="${1:-$PWD}"
        # Resolve to an absolute path so both `tmux -c` and any agent --cd flag agree.
        CWD="$(cd "$CWD" 2>/dev/null && pwd || echo "$CWD")"
        TMUX_NAME="${2:-}"
        TARGET=$(_tmux_target "$TMUX_NAME")

        if mesh_has_target "$TARGET"; then
            if [[ -n "$SESSION_TITLE" ]]; then
                echo "WARN: session '$TARGET' already exists; --title was not updated" >&2
            fi
            _require_resumed_ready "$TARGET" false || exit 124
            mesh_graph_register_session "$AGENT_NAME" "$TARGET" "$CWD" "${MESH_GRAPH_ROLE_PROFILE:-$SESSION_PROFILE}" "$SESSION_TITLE" "new session" \
                >/dev/null || echo "WARN: graph registration failed for '$TARGET'" >&2
        _mesh_ensure_group "$TARGET"
            echo "$TARGET"; exit 0
        fi

        _print_launch_warning
        LAUNCHED_AT_MS="$(date +%s%3N)"
        TMUX_ID="$(mtmux new-session -d -P -F '#{session_id}' -s "$TARGET" -c "$CWD")"
        mesh_tmux_harden
        # {CWD} placeholder lets an agent conf pin the working root (e.g. codex --cd).
        # Required in remote mode, where the agent's app-server ignores `tmux -c` and
        # would otherwise land in the server's own cwd. No-op for confs without {CWD}.
        NEW_CMD="${AGENT_NEW_CMD//\{CWD\}/$CWD}$LAUNCH_OPTION_CMD$EXTRA_CMD"
        mtmux send-keys -t "$TMUX_ID" "$NEW_CMD" Enter
        _wait_for_ready_or_warn "$TMUX_ID"
        _require_resumed_ready "$TMUX_ID" true
        if [[ -n "$SESSION_TITLE" ]]; then
            title_file="$(mesh_pending_title_file "$TARGET")"
            ( umask 077; printf '%s' "$SESSION_TITLE" > "$title_file" )
        fi
        mesh_launch_record_start "$AGENT_NAME" "$TARGET" "$CWD" "${MESH_GRAPH_ROLE_PROFILE:-$SESSION_PROFILE}" "" "$ROUTE_STATUS" "$ROUTE_REASON" "$LAUNCHED_AT_MS" \
            || { mtmux kill-session -t "$TMUX_ID" 2>/dev/null || true; echo "ERROR: launch record failed for '$TARGET'; new target removed" >&2; exit 1; }
        mesh_graph_register_session "$AGENT_NAME" "$TARGET" "$CWD" "${MESH_GRAPH_ROLE_PROFILE:-$SESSION_PROFILE}" "$SESSION_TITLE" "new session" \
            >/dev/null || echo "WARN: graph registration failed for '$TARGET'" >&2
        _mesh_ensure_group "$TARGET"
        _print_attach_hint
        echo "$TARGET"
        ;;

    list)
        LIST_JSON="false"
        LIST_LIMIT=10
        while [[ $# -gt 0 ]]; do
            case "$1" in
                --json) LIST_JSON="true"; shift ;;
                --limit)
                    [[ $# -ge 2 && "$2" =~ ^[0-9]+$ && "$2" -ge 1 && "$2" -le 1000 ]] \
                        || { echo "ERROR: --limit must be an integer from 1 to 1000" >&2; exit 1; }
                    LIST_LIMIT="$2"
                    shift 2
                    ;;
                *) echo "ERROR: unknown list argument '$1'" >&2; exit 1 ;;
            esac
        done
        if [[ "$LIST_JSON" == "true" ]]; then
            _session_rows "$LIST_LIMIT" | _session_rows_json
            exit 0
        fi
        echo "=== Running tmux sessions (${AGENT_NAME}) ==="
        mtmux list-sessions 2>/dev/null \
            | grep "^${TMUX_SESSION_PREFIX}-${AGENT_NAME}" || echo "(none)"
        echo ""
        echo "=== On-disk sessions — last ${LIST_LIMIT} (${AGENT_NAME}) ==="
        _session_rows "$LIST_LIMIT" | while IFS=$'\t' read -r id updated_epoch cwd; do
            ts=$(date --utc --date="@$updated_epoch" +%F 2>/dev/null || echo "?")
            printf "  %s  %s  %s\n" "$id" "$ts" "$cwd"
        done
        ;;

    inspect)
        SESSION_ID="${1:-}"
        shift || true
        INSPECT_JSON="false"
        GRAPH_TARGET=""
        [[ "$SESSION_ID" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] \
            || { echo "ERROR: a complete session UUID is required" >&2; exit 1; }
        while [[ $# -gt 0 ]]; do
            case "$1" in
                --json) INSPECT_JSON="true"; shift ;;
                --graph-target)
                    [[ $# -ge 2 && -n "${2:-}" ]] || { echo "ERROR: --graph-target requires a non-empty value" >&2; exit 1; }
                    GRAPH_TARGET="$2"
                    shift 2
                    ;;
                *) echo "ERROR: unknown inspect argument '$1'" >&2; exit 1 ;;
            esac
        done
        SESSION_FILE=$(_session_file "$SESSION_ID")
        if [[ -z "$SESSION_FILE" && "$INSPECT_JSON" == "true" ]]; then
            CATALOG_INSPECT="$SESSION_ID"
            SESSION_JSON="$(printf '' | _session_rows_json)"
            if node -e 'process.exit(JSON.parse(process.argv[1]).sessions.length ? 0 : 1)' "$SESSION_JSON"; then
                printf '%s\n' "$SESSION_JSON"
                exit 0
            fi
        fi
        [[ -n "$SESSION_FILE" ]] || { echo "ERROR: session not found: $SESSION_ID" >&2; exit 3; }
        CATALOG_INSPECT="$SESSION_ID"
        SESSION_JSON="$(_session_row "$SESSION_FILE" | _session_rows_json)"
        if [[ -n "$GRAPH_TARGET" ]]; then
            GRAPH_CWD="$(node -e 'const value = JSON.parse(process.argv[1]); process.stdout.write(value.sessions[0]?.cwd || "");' "$SESSION_JSON")"
            mesh_graph_reconcile_runtime "$AGENT_NAME" "$GRAPH_TARGET" "$SESSION_ID" "$GRAPH_CWD" \
                || { echo "ERROR: graph reconciliation failed for '$GRAPH_TARGET'" >&2; exit 1; }
        fi
        if [[ "$INSPECT_JSON" == "true" ]]; then
            printf '%s\n' "$SESSION_JSON"
        else
            _session_row "$SESSION_FILE"
        fi
        ;;

    transcript)
        SESSION_ID="${1:-}"
        shift || true
        TRANSCRIPT_JSON="false"
        TRANSCRIPT_CURSOR=0
        TRANSCRIPT_LIMIT=100
        [[ "$SESSION_ID" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] \
            || { echo "ERROR: a complete session UUID is required" >&2; exit 1; }
        while [[ $# -gt 0 ]]; do
            case "$1" in
                --json) TRANSCRIPT_JSON="true"; shift ;;
                --cursor)
                    [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] \
                        || { echo "ERROR: --cursor must be zero or greater" >&2; exit 1; }
                    TRANSCRIPT_CURSOR="$2"; shift 2 ;;
                --limit)
                    [[ $# -ge 2 && "$2" =~ ^[0-9]+$ && "$2" -ge 1 && "$2" -le 1000 ]] \
                        || { echo "ERROR: --limit must be an integer from 1 to 1000" >&2; exit 1; }
                    TRANSCRIPT_LIMIT="$2"; shift 2 ;;
                *) echo "ERROR: unknown transcript argument '$1'" >&2; exit 1 ;;
            esac
        done
        WATCH_ARGS=(--agent "$AGENT_NAME" "$SESSION_ID" --transcript --cursor "$TRANSCRIPT_CURSOR" --limit "$TRANSCRIPT_LIMIT")
        [[ "$TRANSCRIPT_JSON" == "true" ]] && WATCH_ARGS+=(--format jsonl)
        # host timeout only signals this shell, forward it or the reader keeps running
        python3 "$SCRIPT_DIR/agent-watch.py" "${WATCH_ARGS[@]}" &
        WATCH_PID=$!
        trap 'kill -TERM "$WATCH_PID" 2>/dev/null' TERM INT
        code=0
        wait "$WATCH_PID" || code=$?
        while kill -0 "$WATCH_PID" 2>/dev/null; do wait "$WATCH_PID" || code=$?; done
        trap - TERM INT
        [[ "$code" -eq 1 ]] && exit 3
        exit "$code"
        ;;

    search)
        SEARCH_QUERY="${1:-}"
        shift || true
        SEARCH_JSON="false"
        SEARCH_LIMIT=100
        SEARCH_CURSOR=0
        SEARCH_SCAN_LIMIT=500
        [[ -n "$SEARCH_QUERY" && ${#SEARCH_QUERY} -le 512 ]] \
            || { echo "ERROR: QUERY must contain from 1 to 512 characters" >&2; exit 1; }
        while [[ $# -gt 0 ]]; do
            case "$1" in
                --json) SEARCH_JSON="true"; shift ;;
                --limit)
                    [[ $# -ge 2 && "$2" =~ ^[0-9]+$ && "$2" -ge 1 && "$2" -le 1000 ]] \
                        || { echo "ERROR: --limit must be an integer from 1 to 1000" >&2; exit 1; }
                    SEARCH_LIMIT="$2"; shift 2 ;;
                --cursor)
                    [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] \
                        || { echo "ERROR: --cursor must be zero or greater" >&2; exit 1; }
                    SEARCH_CURSOR="$2"; shift 2 ;;
                --scan-limit)
                    [[ $# -ge 2 && "$2" =~ ^[0-9]+$ && "$2" -ge 1 && "$2" -le 1000 ]] \
                        || { echo "ERROR: --scan-limit must be an integer from 1 to 1000" >&2; exit 1; }
                    SEARCH_SCAN_LIMIT="$2"; shift 2 ;;
                *) echo "ERROR: unknown search argument '$1'" >&2; exit 1 ;;
            esac
        done
        WATCH_ARGS=(--agent "$AGENT_NAME" --search "$SEARCH_QUERY" --cursor "$SEARCH_CURSOR" --limit "$SEARCH_LIMIT" --scan-limit "$SEARCH_SCAN_LIMIT")
        [[ "$SEARCH_JSON" == "true" ]] && WATCH_ARGS+=(--format jsonl)
        exec python3 "$SCRIPT_DIR/agent-watch.py" "${WATCH_ARGS[@]}"
        ;;

    writer-status)
        SESSION_ID="${1:-}"
        shift || true
        WRITER_ARGS=(--agent "$AGENT_NAME" --session "$SESSION_ID")
        if [[ "${1:-}" == "--json" ]]; then
            WRITER_ARGS+=(--json)
            shift
        fi
        [[ $# -eq 0 ]] || { echo "ERROR: unknown writer-status argument '$1'" >&2; exit 1; }
        node "$SCRIPT_DIR/session-writer-status.mjs" "${WRITER_ARGS[@]}"
        ;;

    socket-status)
        CWD="${1:-}"
        [[ "$AGENT_NAME" == "codex" && $# -eq 1 && "$CWD" =~ ^/[A-Za-z0-9_./-]+$ ]] \
            || { echo "ERROR: socket-status requires a safe Codex cwd" >&2; exit 2; }
        mtmux list-sessions >/dev/null 2>&1 \
            || { echo "ERROR: trusted Codex tmux server is not running" >&2; exit 3; }
        SERVER_PID="$(mtmux display-message -p '#{pid}')"
        [[ "$SERVER_PID" =~ ^[1-9][0-9]*$ && -e "/proc/$SERVER_PID/ns/mnt" ]] \
            || { echo "ERROR: Codex tmux server identity is unavailable" >&2; exit 4; }
        [[ "$(readlink "/proc/$SERVER_PID/ns/mnt")" != "$(readlink /proc/self/ns/mnt)" ]] \
            || { echo "ERROR: Codex tmux server shares the gateway read-only mount namespace" >&2; exit 4; }
        MOUNT_OPTIONS="$(findmnt -N "$SERVER_PID" -T "$CWD" -o OPTIONS -n 2>/dev/null)"
        [[ "$MOUNT_OPTIONS" == rw || "$MOUNT_OPTIONS" == rw,* ]] \
            || { echo "ERROR: Codex tmux server cannot write the requested workspace mount" >&2; exit 4; }
        printf 'ready\n'
        ;;

    target-session)
        TARGET="${1:-}"
        [[ "$AGENT_NAME" == "codex" && "$TARGET" =~ ^[a-z0-9-]+$ ]] \
            || { echo "ERROR: target-session requires a safe Codex target" >&2; exit 2; }
        if [[ $# -eq 3 && "$2" == "--owned-cwd" && "$3" =~ ^/[A-Za-z0-9_./-]+$ ]]; then
            OWNED_CWD="$3"
            PANES="$(mtmux list-panes -s -t "$TARGET" -F '#{session_name}|#{pane_pid}|#{pane_current_command}|#{pane_dead}|#{session_attached}')" \
                || { echo "ERROR: owned Codex target is unavailable" >&2; exit 4; }
            [[ "$PANES" != *$'\n'* ]] || { echo "ERROR: owned Codex target has multiple panes" >&2; exit 4; }
            IFS='|' read -r ACTUAL_TARGET PANE_PID PANE_COMMAND PANE_DEAD ATTACHED <<< "$PANES"
            [[ "$ACTUAL_TARGET" == "$TARGET" && "$PANE_PID" =~ ^[1-9][0-9]*$ && "$PANE_COMMAND" == codex && "$PANE_DEAD" == 0 && "$ATTACHED" == 0 ]] \
                || { echo "ERROR: owned Codex target is not unattended and live" >&2; exit 4; }
            OWNED_PROOF="$(node "$SCRIPT_DIR/session-writer-status.mjs" --agent codex --owned-pane-pid "$PANE_PID" --cwd "$OWNED_CWD" --json)" || exit 4
            node -e 'const p=JSON.parse(process.argv[1]); if(!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(p.sessionId)) process.exit(4); console.log(p.sessionId)' "$OWNED_PROOF"
            exit
        fi
        [[ $# -eq 1 ]] || { echo "ERROR: invalid target-session arguments" >&2; exit 2; }
        mesh_has_target "$TARGET" \
            || { echo "ERROR: target not found" >&2; exit 3; }
        THREAD_ID="$(mesh_launch_record_reconcile codex "$TARGET")"
        [[ "$THREAD_ID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] \
            || { echo "ERROR: Codex target has no uniquely resolved session" >&2; exit 4; }
        printf '%s\n' "$THREAD_ID"
        ;;

    target-status)
        TARGET="${1:-}"
        shift || true
        [[ ( "$AGENT_NAME" == "claude" || "$AGENT_NAME" == "codex" ) && "$TARGET" =~ ^[a-z0-9-]+$ ]] \
            || { echo "ERROR: target-status requires a safe target" >&2; exit 2; }
        [[ "${1:-}" == "--writer-pid" && "${2:-}" =~ ^[1-9][0-9]*$ && "${3:-}" == "--json" && $# -ge 3 ]] \
            || { echo "ERROR: target-status requires --writer-pid <PID> --json" >&2; exit 2; }
        WRITER_PID="$2"
        shift 3
        ALLOW_ATTACHED=false
        OWNED_CWD=""
        EXPECTED_PANE_PID=""
        while [[ $# -gt 0 ]]; do
            case "$1" in
                --allow-attached)
                    [[ "$AGENT_NAME" == codex && "$ALLOW_ATTACHED" == false ]] || exit 2
                    ALLOW_ATTACHED=true; shift ;;
                --pane-pid)
                    [[ "$AGENT_NAME" == codex && -z "$EXPECTED_PANE_PID" && "${2:-}" =~ ^[1-9][0-9]*$ ]] || exit 2
                    EXPECTED_PANE_PID="$2"; shift 2 ;;
                --owned-cwd)
                    [[ "$AGENT_NAME" == codex && -z "$OWNED_CWD" && "${2:-}" =~ ^/[A-Za-z0-9_./-]+$ ]] || exit 2
                    OWNED_CWD="$2"; shift 2 ;;
                *) echo "ERROR: invalid target-status arguments" >&2; exit 2 ;;
            esac
        done
        PANES="$(mtmux list-panes -s -t "$TARGET" -F '#{session_name}|#{pane_pid}|#{pane_current_command}|#{pane_dead}|#{session_attached}' 2>/dev/null)" \
            || { echo "ERROR: target not found" >&2; exit 3; }
        [[ "$PANES" != *$'\n'* ]] \
            || { echo "ERROR: target has multiple panes" >&2; exit 4; }
        IFS='|' read -r ACTUAL_TARGET PANE_PID PANE_COMMAND PANE_DEAD ATTACHED <<< "$PANES"
        # A complete observed pane identity can prove replacement even when
        # the old writer no longer descends from that replacement pane.
        if [[ -n "$EXPECTED_PANE_PID" && "$PANE_PID" =~ ^[1-9][0-9]*$ && "$ACTUAL_TARGET" =~ ^[a-z0-9-]+$ ]]; then
            [[ "$PANE_PID" == "$EXPECTED_PANE_PID" && "$ACTUAL_TARGET" == "$TARGET" ]] \
                || { echo "ERROR: bound pane identity changed" >&2; exit 5; }
        fi
        [[ "$ACTUAL_TARGET" == "$TARGET" && "$PANE_PID" =~ ^[1-9][0-9]*$ \
            && "$PANE_COMMAND" == "$AGENT_NAME" && "$PANE_DEAD" == "0" && ( "$ATTACHED" == "0" || ( "$ALLOW_ATTACHED" == true && "$ATTACHED" =~ ^[0-9]+$ ) ) ]] \
            || { echo "ERROR: target is not an unattended live $AGENT_NAME pane" >&2; exit 4; }
        PROC_ROOT="${AGENT_WRITER_PROC_ROOT:-/proc}"
        CURRENT_PID="$WRITER_PID"
        OWNER_FOUND=false
        ANCESTRY_COMPLETE=false
        for ((DEPTH=0; DEPTH<32; DEPTH++)); do
            if [[ "$CURRENT_PID" == "$PANE_PID" ]]; then OWNER_FOUND=true; break; fi
            if [[ "$CURRENT_PID" == 1 ]]; then ANCESTRY_COMPLETE=true; break; fi
            [[ -r "$PROC_ROOT/$CURRENT_PID/status" ]] || break
            NEXT_PID=""
            PPID_FIELDS=0
            while IFS=$' \t' read -r FIELD VALUE EXTRA; do
                [[ "$FIELD" == "PPid:" ]] || continue
                PPID_FIELDS=$((PPID_FIELDS + 1))
                [[ "$VALUE" =~ ^[0-9]+$ && -z "$EXTRA" ]] || { NEXT_PID=""; break; }
                NEXT_PID="$VALUE"
            done < "$PROC_ROOT/$CURRENT_PID/status"
            [[ "$PPID_FIELDS" == 1 ]] || NEXT_PID=""
            if [[ "$NEXT_PID" == 0 ]]; then ANCESTRY_COMPLETE=true; break; fi
            CURRENT_PID="$NEXT_PID"
            [[ "$CURRENT_PID" =~ ^[1-9][0-9]*$ ]] || break
        done
        if [[ "$OWNER_FOUND" != true && "$ANCESTRY_COMPLETE" == true && -n "$EXPECTED_PANE_PID" ]]; then
            echo "ERROR: bound writer ancestry changed" >&2; exit 5
        fi
        [[ "$OWNER_FOUND" == true ]] \
            || { echo "ERROR: $AGENT_NAME writer is not owned by target pane" >&2; exit 4; }
        if [[ -n "$OWNED_CWD" ]]; then
            WRITER_CWD="$(readlink "$PROC_ROOT/$WRITER_PID/cwd")" \
                || { echo "ERROR: writer cwd proof is inconclusive" >&2; exit 4; }
            [[ "$WRITER_CWD" == "$OWNED_CWD" ]] \
                || { echo "ERROR: bound writer cwd changed" >&2; exit 5; }
        fi
        printf '{"target":"%s","pane_pid":%s,"writer_pid":%s}\n' "$TARGET" "$PANE_PID" "$WRITER_PID"
        ;;

    kill)
        TARGET="${1:-}"
        [[ -z "$TARGET" ]] && { echo "ERROR: TMUX_NAME required" >&2; exit 1; }
        rm -f "$(mesh_pending_title_file "$TARGET")"
        mtmux kill-session -t "$TARGET" && echo "Killed $TARGET"
        ;;

    release)
        TARGET="${1:-}"
        RELEASE_SESSION="${2:-}"
        [[ "$TARGET" =~ ^[A-Za-z0-9_.-]+$ && $# -le 2 ]] \
            || { echo "ERROR: release requires <TMUX_NAME> [SESSION_ID]" >&2; exit 1; }
        [[ -z "$RELEASE_SESSION" || "$RELEASE_SESSION" =~ ^[A-Za-z0-9_-]+$ ]] \
            || { echo "ERROR: SESSION_ID contains unsafe characters" >&2; exit 1; }
        mesh_has_target "$TARGET" \
            || { echo "ERROR: target '$TARGET' not found" >&2; exit 3; }
        SCAN_ARGS=()
        PANE_IDS=()
        while read -r PANE_ID PANE_PID; do
            PANE_IDS+=("$PANE_ID")
            if [[ "$PANE_PID" =~ ^[1-9][0-9]*$ ]]; then
                SCAN_ARGS+=(--pane-pid "$PANE_PID")
            fi
        done < <(mtmux list-panes -s -t "$TARGET" -F '#{pane_id} #{pane_pid}')
        VERIFY_ARGS=(--timeout "${MESH_RELEASE_TIMEOUT_SECONDS:-10}")
        QUIESCE_ARGS=(--settle "${MESH_RELEASE_SETTLE_SECONDS:-2}" "${SCAN_ARGS[@]}")
        if [[ ${#SCAN_ARGS[@]} -gt 0 ]]; then
            SCAN_JSON="$(python3 "$SCRIPT_DIR/codex-thread-guard.py" pane-scan "${SCAN_ARGS[@]}")"
            while read -r FIELD VALUE; do
                if [[ "$FIELD" == pid ]]; then
                    VERIFY_ARGS+=(--pid "$VALUE")
                elif [[ "$FIELD" == thread && "$AGENT_NAME" == codex && "$VALUE" != "$RELEASE_SESSION" ]]; then
                    VERIFY_ARGS+=(--session "$VALUE")
                    QUIESCE_ARGS+=(--session "$VALUE")
                fi
            done < <(python3 -c 'import json,sys; d=json.load(sys.stdin); [print("pid",p) for p in d["pids"]]; [print("thread",t) for t in d["threads"]]' <<<"$SCAN_JSON")
        fi
        if [[ -n "$RELEASE_SESSION" && "$AGENT_NAME" == codex ]]; then
            VERIFY_ARGS+=(--session "$RELEASE_SESSION")
            QUIESCE_ARGS+=(--session "$RELEASE_SESSION")
        fi
        if [[ "$AGENT_NAME" == codex && " ${QUIESCE_ARGS[*]} " != *" --session "* ]]; then
            echo "ERROR: cannot tell which Codex thread '$TARGET' runs; pass its SESSION_ID" >&2
            exit 4
        fi
        # Fail closed and never cut a turn short: block pane input, then either
        # prove the thread stays idle with no writer outside the target, or, when
        # only a Codex app-server writes it (the turn runs there, not in this
        # client), require no approval prompt or queued input in the pane.
        _release_refuse() {
            local pane
            for pane in "${PANE_IDS[@]}"; do mtmux select-pane -e -t "$pane" 2>/dev/null || true; done
            echo "ERROR: $1; '$TARGET' not released" >&2
            exit 4
        }
        _release_busy() {
            local pane out
            for pane in "${PANE_IDS[@]}"; do
                out="$(mtmux capture-pane -p -t "$pane" 2>/dev/null)" || return 0
                if [[ -n "${AGENT_WORKING_PATTERN:-}" ]] && grep -qE "$AGENT_WORKING_PATTERN" <<<"$out" \
                    || mesh_pane_approval_pending "$out"; then
                    return 0
                fi
            done
            return 1
        }
        _release_pending_input() {
            local pane out
            for pane in "${PANE_IDS[@]}"; do
                out="$(mtmux capture-pane -p -t "$pane" 2>/dev/null)" || return 0
                if mesh_pane_approval_pending "$out" \
                    || { [[ -n "${AGENT_PENDING_INPUT_PATTERN:-}" ]] && grep -qE "$AGENT_PENDING_INPUT_PATTERN" <<<"$out"; }; then
                    return 0
                fi
            done
            return 1
        }
        if _release_pending_input; then _release_refuse "the pane has an approval prompt or queued input"; fi
        for PANE_ID in "${PANE_IDS[@]}"; do
            mtmux select-pane -d -t "$PANE_ID" 2>/dev/null || _release_refuse "cannot block input to pane $PANE_ID"
            [[ "$(mtmux display-message -p -t "$PANE_ID" '#{pane_input_off}')" == 1 ]] \
                || _release_refuse "input to pane $PANE_ID is still open"
        done
        SERVED=false
        if [[ "$AGENT_NAME" == codex ]]; then
            SERVED_ARGS=()
            for ((i = 0; i < ${#QUIESCE_ARGS[@]}; i++)); do
                if [[ "${QUIESCE_ARGS[$i]}" == --session || "${QUIESCE_ARGS[$i]}" == --pane-pid ]]; then
                    SERVED_ARGS+=("${QUIESCE_ARGS[$i]}" "${QUIESCE_ARGS[$((i + 1))]}")
                fi
            done
            if python3 "$SCRIPT_DIR/codex-thread-guard.py" served "${SERVED_ARGS[@]}"; then
                SERVED=true
            else
                python3 "$SCRIPT_DIR/codex-thread-guard.py" quiesce "${QUIESCE_ARGS[@]}" \
                    || _release_refuse "the thread could not be proven idle"
            fi
        else
            sleep "${MESH_RELEASE_SETTLE_SECONDS:-2}"
        fi
        if [[ "$SERVED" == true ]]; then
            if _release_pending_input; then _release_refuse "the pane has an approval prompt or queued input"; fi
        elif _release_busy; then
            _release_refuse "target became busy while input was blocked"
        fi
        # processes started since the first scan must also be waited for
        if [[ ${#SCAN_ARGS[@]} -gt 0 ]]; then
            while read -r VALUE; do
                VERIFY_ARGS+=(--pid "$VALUE")
            done < <(python3 "$SCRIPT_DIR/codex-thread-guard.py" pane-scan "${SCAN_ARGS[@]}" \
                | python3 -c 'import json,sys; [print(p) for p in json.load(sys.stdin)["pids"]]')
        fi
        mtmux kill-session -t "$TARGET"
        rm -f "$(mesh_pending_title_file "$TARGET")"
        python3 "$SCRIPT_DIR/codex-thread-guard.py" release-verify "${VERIFY_ARGS[@]}" || exit $?
        echo "Released $TARGET"
        ;;

    *)
        sed -n '/^#/p' "$0" | sed 's/^# \{0,1\}//'
        exit 1
        ;;
esac
