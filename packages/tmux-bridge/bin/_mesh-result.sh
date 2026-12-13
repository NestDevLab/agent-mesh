#!/usr/bin/env bash
# Pure helpers for extracting a correlated result from tmux scrollback.

# Some minimal namespaces expose a dangling distro alternatives link for awk.
# Use only known POSIX implementations that pass a functional probe; no env override.
mesh_result_awk() {
    local candidate
    for candidate in awk mawk nawk; do
        if command -v "$candidate" >/dev/null 2>&1 \
            && command "$candidate" 'BEGIN { exit 0 }' </dev/null >/dev/null 2>&1; then
            command "$candidate" "$@"
            return
        fi
    done
    echo "ERROR: no working POSIX awk implementation is available" >&2
    return 127
}

mesh_result_segment() {
    local prompt="$1" prompt_char="$2" correlated="$3"
    mesh_result_awk -v prompt="$prompt" -v pc="$prompt_char" -v correlated="$correlated" '
        ((correlated != "" && index($0, prompt)) || (correlated == "" && $0 ~ pc && index($0, prompt))) { found=1; next }
        found && $0 ~ pc { exit }
        found { print }
    '
}

# Reply to the last echo of $1 in the pane. The TUI wraps long prompts, so the
# echo is matched against the whole prompt, ignoring whitespace and the Markdown
# marks it renders.
mesh_result_reply() {
    MESH_RESULT_PROMPT="$1" MESH_RESULT_PROMPT_CHAR="$2" mesh_result_awk '
        function squash(s) { gsub(/[ \t\r\n*`_#-]|\302\240|\342\200\242/, "", s); return s }
        BEGIN { want=squash(ENVIRON["MESH_RESULT_PROMPT"]); pc=ENVIRON["MESH_RESULT_PROMPT_CHAR"] }
        {
            lines[NR]=$0
            at=index($0, pc)
            if (at && squash(substr($0, 1, at - 1)) == "") marks[NR]=at + length(pc)
        }
        END {
            for (i=NR; i>=1 && !found; i--) {
                if (!(i in marks)) continue
                got=squash(substr(lines[i], marks[i]))
                if (got == "" || index(want, got) != 1) continue
                for (j=i + 1; j<=NR && got != want && !(j in marks); j++) {
                    next_got=got squash(lines[j])
                    if (index(want, next_got) != 1) break
                    got=next_got
                }
                if (got == want) found=j
            }
            if (!found) exit 1
            for (j=found; j<=NR && !(j in marks); j++) print lines[j]
        }
    '
}

mesh_result_marker_count() {
    local marker="$1"
    mesh_result_awk -v marker="$marker" '
        {
            line=$0
            while ((at=index(line, marker)) > 0) {
                count++
                line=substr(line, at + length(marker))
            }
        }
        END { print count + 0 }
    '
}

# Codex may retain the anchor while folding the echoed protocol template.
# Require one assistant-framed current-token pair, with at most one exact template
# before it; never infer a result from plain text or repeated candidate pairs.
mesh_result_codex_anchorless() {
    local begin="$1" end="$2"
    mesh_result_awk -v begin="$begin" -v end="$end" '
        function occurrences(line, marker, n, at) {
            n=0; while ((at=index(line, marker)) > 0) { n++; line=substr(line, at+length(marker)) } return n
        }
        {
            line=$0; sub(/^[ \t]+/, "", line)
            if (!started && line == "Final result markers: " begin " ... " end) {
                templates++; if (templates>1) invalid=1
                next
            }
            begins+=occurrences($0,begin); ends+=occurrences($0,end)
            if (!started && index($0,begin)) {
                if (index($0,"• " begin) != 1) invalid=1
                started=1; line=substr($0,length("• " begin)+1)
                if (index(line,end)) { candidate=substr(line,1,index(line,end)-1); completed=1 }
                else { buffer=line; collecting=1 }
                next
            }
            if (!started && index($0,end)) invalid=1
            if (collecting) {
                if (index($0,"•")==1 || index($0,"›")==1) invalid=1
                if (index($0,end)) {
                    head=substr($0,1,index($0,end)-1)
                    candidate=buffer (buffer=="" ? "" : ORS) head
                    completed=1; collecting=0
                } else buffer=buffer (buffer=="" ? "" : ORS) $0
            }
        }
        END {
            if (invalid || begins!=1 || ends!=1 || !completed || collecting || candidate !~ /[^[:space:]]/) exit 1
            print candidate
        }
    '
}
