#!/usr/bin/env bash
# Pure collector regression: no live agent or tmux session is touched.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../bin/_mesh-result.sh
source "$SCRIPT_DIR/../bin/_mesh-result.sh"

marker_id="0123456789abcdef"
begin="[[R:$marker_id]]"
end="[[/R:$marker_id]]"
printf -v trailing '%*s' 200000 ''
scrollback="header
❯ [MESH:$marker_id] Use the result protocol shown on the next line.
Final result markers: $begin ... $end
assistant: $begin expected reply $end
❯ next prompt
$trailing"
segment="$(mesh_result_segment "[MESH:$marker_id]" '❯' "$marker_id" <<<"$scrollback")"
[[ "$segment" == *"expected reply"* && "$segment" != *"next prompt"* ]] \
    || { echo "FAIL: correlated segment was not bounded" >&2; exit 1; }
[[ "$(mesh_result_marker_count "$begin" <<<"$segment")" == "2" ]] \
    || { echo "FAIL: result begin markers were not counted" >&2; exit 1; }
[[ "$(mesh_result_marker_count "$end" <<<"$segment")" == "2" ]] \
    || { echo "FAIL: result end markers were not counted" >&2; exit 1; }
[[ "$(mesh_result_marker_count "$begin" <<<"no result markers")" == "0" ]] \
    || { echo "FAIL: a missing marker did not count as zero" >&2; exit 1; }
[[ "$(mesh_result_marker_count "$begin" <<<"$begin$begin")" == "2" ]] \
    || { echo "FAIL: repeated markers on one line were not counted" >&2; exit 1; }

wrapped_prompt="A prompt whose echo is longer than one row and has \"quotes\" and a \\n escape"
wrapped="› $wrapped_prompt
• stale reply
› A prompt whose echo is longer than one row
  and has \"quotes\" and a \\n escape
• current reply
› Ask anything"
[[ "$(mesh_result_reply "$wrapped_prompt" '›' <<<"$wrapped")" == "• current reply" ]] \
    || { echo "FAIL: reply after a wrapped prompt echo was not extracted" >&2; exit 1; }
[[ "$(mesh_result_reply $'Do this.\n\nRules:\n- use `one` tool\n- stop' '›' \
    <<<$'› Do this.\n\n  Rules:\n  • use one tool\n  • stop\n\n• listed reply\n› Ask anything')" == $'\n• listed reply' ]] \
    || { echo "FAIL: rendered list items leaked into the reply" >&2; exit 1; }
! mesh_result_reply "$wrapped_prompt" '›' <<<$'› A prompt\n• unrelated reply' >/dev/null \
    || { echo "FAIL: a partial prompt echo was accepted" >&2; exit 1; }

echo "PASS: correlated result extraction and absent-marker handling"
