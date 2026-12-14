#!/usr/bin/env python3
"""Follow persisted Codex or Claude session events without attaching to the TUI.

The watcher is transport-only: it reads a transcript, advances a caller-owned
cursor file, and emits normalized events. It never writes to or resumes the
watched session. A host may consume the JSONL output and pass final events to an
existing Agent Mesh transport.
"""

from __future__ import annotations

import argparse
import datetime
import glob
import hashlib
import json
import os
import re
import resource
import sqlite3
import sys
import time
from itertools import islice
from pathlib import Path
from typing import Any, Iterable


DEFAULT_ROOTS = {
    "codex": Path.home() / ".codex" / "sessions",
    "claude": Path.home() / ".claude" / "projects",
}
ROOT_ENV = {
    "codex": "CODEX_SESSION_ROOT",
    "claude": "CLAUDE_SESSION_ROOT",
}
MAX_BODY = 4096
MAX_REASONING = 300
CURSOR_ANCHOR_BYTES = 256
DISCOVERY_BOOTSTRAP_BYTES = 262144
MAX_RECORD_BYTES = int(os.environ.get("AGENT_WATCH_MAX_RECORD_BYTES", 32 * 1024 * 1024))
SEARCH_DEADLINE_SECONDS = float(os.environ.get("AGENT_WATCH_SEARCH_DEADLINE_SECONDS", 30))
READ_MEMORY_LIMIT_BYTES = int(os.environ.get("AGENT_WATCH_READ_MEMORY_BYTES", 1024 * 1024 * 1024))
MATCHES_PER_SESSION = 3
# keys are never escaped, so a record without these bytes can't move cwd
CWD_KEY = b'"cwd"'
EXIT_RESOURCE_LIMIT = 75
INCOMPLETE_KEYS = ("skipped_oversized_records", "unscoped_sessions", "timed_out_sessions")
# Codex mints v7 UUIDs, Claude v4. Don't pin the version nibble.
SESSION_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"


def session_root(agent: str) -> Path:
    override = os.environ.get(ROOT_ENV[agent])
    return Path(override).expanduser() if override else DEFAULT_ROOTS[agent]


def resolve_transcript(agent: str, session_id: str) -> Path | None:
    root = session_root(agent)
    hits = [Path(path) for path in glob.glob(str(root / "**" / f"*{session_id}*.jsonl"), recursive=True)]
    existing = [path for path in hits if path.is_file()]
    return max(existing, key=lambda path: path.stat().st_mtime_ns, default=None)


def transcript_facts(agent: str, session_id: str, transcript: Path) -> dict[str, Any]:
    """Read the same normalized facts as cached discovery, without persisting state."""
    facts = read_appended_facts(agent, session_id, transcript, None, full=True)
    return {key: value for key, value in facts.items() if not key.startswith("_")}


def transcript_candidates(agent: str) -> list[tuple[str, Path]]:
    root = session_root(agent)
    if not root.is_dir():
        return []
    sessions: dict[str, Path] = {}
    for candidate in root.glob("**/*.jsonl"):
        match = re.search(SESSION_UUID, candidate.name, re.I)
        if not candidate.is_file():
            continue
        if not match:
            continue
        session_id = match.group(0).lower()
        previous = sessions.get(session_id)
        if previous is None or candidate.stat().st_mtime_ns > previous.stat().st_mtime_ns:
            sessions[session_id] = candidate
    return sorted(
        sessions.items(), key=lambda item: item[1].stat().st_mtime_ns, reverse=True
    )


def first_real_prompt(body: str) -> str:
    if body.lstrip().startswith("# AGENTS.md"):
        return ""
    # Claude launch wrappers put the actual brief after the closing note.
    text = body.split("</note>", 1)[-1] if "</note>" in body else body
    text = text.split("My request for Codex:", 1)[-1] if "My request for Codex:" in text else text
    return next((line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith(("<", "# AGENTS.md"))), "")[:240]


def update_facts(facts: dict[str, Any], agent: str, session_id: str, record: dict[str, Any]) -> None:
    payload = record.get("payload") or {}
    if agent == "codex" and record.get("type") in {"session_meta", "turn_context"}:
        facts["cwd"] = str(payload.get("cwd") or facts.get("cwd") or "")
    elif agent == "claude":
        facts["cwd"] = str(record.get("cwd") or facts.get("cwd") or "")
    for item in events_for(agent, record, session_id):
        kind = item["kind"]
        timestamp = item.get("timestamp")
        if kind == "human_message":
            body = str(item.get("body") or "")
            if body == facts.get("_last_human_body") and (agent != "claude" or facts.get("turn_active") is True):
                continue
            facts["last_speaker"] = "user"
            facts["last_question"] = None
            facts["_last_human_body"] = body
            facts["human_turns"] += 1
            facts["last_human_at"] = timestamp
            if not facts["first_real_prompt"]:
                facts["first_real_prompt"] = first_real_prompt(body)
            facts["pending_question"] = False
            facts["turn_active"] = True
            facts["last_error"] = None
        elif kind == "turn_started":
            facts.pop("_last_human_body", None)
            facts["turn_active"] = True
            facts["last_error"] = None
            facts["last_turn_id"] = item.get("turn_id")
        elif kind == "agent_message":
            body = str(item.get("body") or "")
            # Explicit machine-readable self-description, never raw transcript text.
            marker = re.search(r"^\[\[mesh-summary: ([^\r\n]{1,240})\]\]$", body, re.MULTILINE)
            if marker and timestamp and marker.group(1).strip() and marker.group(1).strip() != facts.get("session_summary"):
                facts["session_summary"] = marker.group(1).strip()
                facts["session_summary_at"] = timestamp
            facts["last_speaker"] = "assistant"
            if body != facts.get("_last_agent_body"):
                facts["assistant_turns"] += 1
            facts["_last_agent_body"] = body
            facts["last_assistant"] = body
            if item.get("phase") == "final" or agent == "claude":
                facts["last_final_at"] = timestamp
                facts["pending_question"] = body.rstrip().endswith("?")
        elif kind == "tool":
            name = str(item.get("tool_name") or "")
            if name in {"Edit", "Write", "NotebookEdit", "apply_patch"}:
                facts["mutating_tool_calls"] += 1
            if name in {"AskUserQuestion", "request_user_input", "request_user_input_async"}:
                facts["pending_question"] = True
        elif kind == "question":
            facts["pending_question"] = True
            facts["last_question"] = str(item.get("body") or "")
        elif kind == "turn_complete":
            facts["turn_active"] = False
            facts["last_outcome"] = item.get("outcome")
            facts["last_error"] = item.get("error")
            facts["last_turn_id"] = item.get("turn_id")
            facts["last_complete_at"] = timestamp
            facts["last_completion"] = item.get("completion", "turn")
            if item.get("reply"):
                facts["last_assistant"] = str(item["reply"])
                facts["last_final_at"] = timestamp
                facts["last_speaker"] = "assistant"
                facts["pending_question"] = str(item["reply"]).rstrip().endswith("?")
        if kind in {"human_message", "agent_message", "tool", "question", "turn_started", "turn_complete"}:
            if timestamp:
                facts["last_activity_at"] = timestamp
            facts["last_event_kind"] = kind
            facts["last_event_id"] = item.get("source_event_id")


def empty_facts(agent: str, session_id: str, transcript: Path) -> dict[str, Any]:
    return {
        "agent": agent, "runtime_uuid": session_id, "path": str(transcript), "cwd": "", "title": "",
        "last_assistant": "", "assistant_turns": 0, "human_turns": 0,
        "mutating_tool_calls": 0, "last_human_at": None, "last_final_at": None,
        "last_event_kind": None, "last_event_id": None, "pending_question": False, "first_real_prompt": "", "turn_active": False,
        "createdAt": None, "origin": "human", "parent": None,
        "last_outcome": None, "last_error": None, "last_turn_id": None,
        "last_complete_at": None, "last_completion": None,
        "last_speaker": None, "last_question": None,
    }


def transcript_created_at(agent: str, transcript: Path, first_timestamp: Any = None) -> str | None:
    if agent == "codex":
        stamp = re.search(r"(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})", transcript.name)
        if stamp:
            return stamp.group(1)[:11] + stamp.group(1)[11:].replace("-", ":") + "Z"
    return str(first_timestamp) if isinstance(first_timestamp, str) and first_timestamp else None


def cursor_stamp(handle: Any, offset: int, stat: Any) -> dict[str, Any]:
    """Bound a cursor to its file and a small prefix/tail anchor, without rescanning."""
    position = handle.tell()
    handle.seek(0)
    prefix = handle.read(min(offset, CURSOR_ANCHOR_BYTES))
    handle.seek(max(0, offset - CURSOR_ANCHOR_BYTES))
    anchor = handle.read(min(offset, CURSOR_ANCHOR_BYTES))
    handle.seek(position)
    return {"dev": stat.st_dev, "ino": stat.st_ino,
            "prefix": hashlib.sha256(prefix).hexdigest(), "anchor": hashlib.sha256(anchor).hexdigest()}


def cursor_matches(handle: Any, cursor: dict[str, Any], stat: Any) -> bool:
    offset = cursor.get("offset", 0)
    if not isinstance(offset, int) or offset < 0 or offset > stat.st_size:
        return False
    stamp = cursor.get("stamp")
    # Old cursors remain readable. Their first read upgrades them in place.
    return not stamp or stamp == cursor_stamp(handle, offset, stat)


def read_appended_facts(agent: str, session_id: str, transcript: Path, prior: dict[str, Any] | None, *, full: bool = False) -> dict[str, Any]:
    stat = transcript.stat()
    reusable = (not full and prior is not None and prior.get("path") == str(transcript)
                and isinstance(prior.get("offset"), int) and prior["offset"] <= stat.st_size
                and (prior["offset"] < stat.st_size or prior.get("mtime_ns") == stat.st_mtime_ns))
    with transcript.open("rb") as handle:
        reusable = reusable and cursor_matches(handle, prior, stat)
        facts = dict(prior) if reusable else empty_facts(agent, session_id, transcript)
        offset = int(facts.get("offset", 0)) if reusable else (0 if full else max(0, stat.st_size - DISCOVERY_BOOTSTRAP_BYTES))
        facts["history_complete"] = facts.get("history_complete", True) if reusable else offset == 0
        handle.seek(offset)
        if not reusable and offset:
            # The first bounded record is incomplete; never interpret its suffix.
            handle.readline(stat.st_size - handle.tell())
            offset = handle.tell()
        while handle.tell() < stat.st_size:
            line = handle.readline(stat.st_size - handle.tell())
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            try:
                record = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(record, dict):
                if not facts.get("createdAt") and facts["history_complete"]:
                    facts["createdAt"] = transcript_created_at(agent, transcript, record.get("timestamp"))
                update_facts(facts, agent, session_id, record)
        facts["stamp"] = cursor_stamp(handle, offset, stat)
    facts.update(offset=offset, mtime_ns=stat.st_mtime_ns, size=stat.st_size, updated_at=stat.st_mtime_ns)
    facts["title"] = facts.get("title") or facts["first_real_prompt"]
    return facts


def codex_metadata() -> dict[str, dict[str, Any]]:
    if os.environ.get("CODEX_SESSION_ROOT") and not os.environ.get("CODEX_STATE_DB"):
        return {}
    path = Path(os.environ.get("CODEX_STATE_DB", Path.home() / ".codex" / "state_5.sqlite"))
    if not path.is_file():
        return {}
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
        needed = {"id", "name", "title", "cwd", "source", "thread_source", "archived", "is_pinned"}
        if not needed <= columns:
            raise RuntimeError("Codex threads schema is missing required metadata columns")
        time_column = "updated_at_ms" if "updated_at_ms" in columns else "NULL"
        created_column = "created_at_ms" if "created_at_ms" in columns else "NULL"
        rows = connection.execute(f"SELECT id,name,title,cwd,source,thread_source,archived,is_pinned,{time_column},{created_column} FROM threads")
        result = {
            row[0]: {"name": row[1] or row[2] or "", "cwd": row[3] or "", "source": row[4],
                     "thread_source": row[5], "archived": bool(row[6]), "pinned": bool(row[7]),
                     "metadata_updated_at_ns": int(row[8] or 0) * 1_000_000, "created_at_ms": row[9]}
            for row in rows
        }
        for sid, row in result.items():
            try:
                source = json.loads(row['source'])
                parent = source.get('subagent', {}).get('thread_spawn', {}).get('parent_thread_id')
            except (ValueError, TypeError, AttributeError):
                parent = None
            row['native_parents'] = [parent] if parent else []
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='thread_spawn_edges'").fetchone():
            for parent, child in connection.execute('SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges'):
                if child in result and parent not in result[child]['native_parents']:
                    result[child]['native_parents'].append(parent)
        return result



def claude_metadata() -> dict[str, dict[str, Any]]:
    if os.environ.get("CLAUDE_SESSION_ROOT") and not os.environ.get("CLAUDE_SESSION_METADATA_ROOT"):
        return {}
    root = Path(os.environ.get("CLAUDE_SESSION_METADATA_ROOT", Path.home() / ".claude" / "sessions"))
    result = {}
    for path in root.glob("*.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and isinstance(value.get("sessionId"), str):
            try:
                os.kill(int(value["pid"]), 0)
                alive = True
            except (KeyError, ValueError, ProcessLookupError, PermissionError):
                alive = False
            entry = {key: value.get(key) for key in ("name", "status", "waitingFor", "hostSessionId", "entrypoint", "kind", "cwd", "startedAt", "updatedAt")}
            entry["live_writer"] = alive and value.get("status") == "busy"
            if not alive:
                entry.update(status=None, waitingFor=None)
            result[value["sessionId"]] = entry
    return result


def bridge_parents(*, exact=False):
    """Map completed bridge launches to their caller without relying on labels."""
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    path = Path(os.environ.get("AGENT_MESH_LAUNCH_EVENTS", state_home / "agent-mesh" / "launches" / "events.jsonl"))
    parents: dict[str, str] = {}
    launches: dict[str, dict[str, Any]] = {}
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("schema") != "agent-mesh.bridge-launch-event.v1":
                    continue
                launch_id = record.get("launchId")
                if not isinstance(launch_id, str):
                    continue
                launch = launches.setdefault(launch_id, {})
                if record.get("event") == "launch.started":
                    launch.update(caller=record.get("caller"), agent=record.get("agent"),
                                  kind=record.get("kind") or ("resume" if record.get("threadId") else "spawn"))
                if record.get("threadId"):
                    launch["threadId"] = record["threadId"]
        for launch in launches.values():
            child, caller = launch.get("threadId"), launch.get("caller")
            if launch.get("kind") == "spawn" and isinstance(child, str) and child:
                # Unknown callers retain provenance but never acquire authority.
                parent = caller if isinstance(caller, str) and caller.strip() not in {"", "unknown"} else "unknown"
                if exact:
                    child = launch['agent'] + ':' + child if launch.get('agent') in {'codex', 'claude'} else child
                    parents.setdefault(child, set()).add(parent)
                else:
                    parents[child] = parent
    except OSError:
        pass
    return parents


def session_origin(agent: str, item: dict[str, Any], parent: str | None) -> str:
    if parent:
        return "bridge-worker"
    if agent == "claude" and "/subagents/" in str(item.get("path") or ""):
        return "subagent"
    source = item.get("source")
    if isinstance(source, str):
        try:
            source = json.loads(source)
        except ValueError:
            pass
    thread_source = str(item.get("thread_source") or "").lower()
    if thread_source in {"subagent", "guardian_review"} or (isinstance(source, dict) and source.get("subagent")):
        return "subagent"
    if thread_source in {"automation", "realtime_voice"}:
        return "automation"
    if item.get("kind") == "task":
        return "desktop-task"
    return "human"


def discover_transcripts(agent: str, cache_path: Path | None = None, *, full: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    root = session_root(agent)
    cached = load_state(cache_path) if cache_path else {}
    entries = cached.get(agent, {}) if cached.get("version") == 1 else {}
    metadata = codex_metadata() if agent == "codex" else claude_metadata()
    parents = bridge_parents()
    facts = []
    for session_id, path in transcript_candidates(agent):
        prior = entries.get(session_id) if cache_path else None
        if prior:
            # Migrate old mixed caches: native metadata is refreshed separately.
            metadata_keys = {"name", "source", "thread_source", "archived", "pinned", "metadata_updated_at_ns", "created_at_ms", "status", "waitingFor", "hostSessionId", "entrypoint", "kind", "startedAt", "updatedAt", "live_writer", "parent", "origin"}
            prior = {key: value for key, value in prior.items() if key not in metadata_keys}
        # Parser upgrades must reach unchanged sessions without truncating history.
        reparse = agent == "claude" and prior is not None and prior.get("facts_version") != 2
        item = read_appended_facts(agent, session_id, path, prior, full=full or reparse)
        if agent == "claude":
            item["facts_version"] = 2
        if cache_path:
            entries[session_id] = dict(item)
        item.update(metadata.get(session_id, {}))
        item["parent"] = parents.get(session_id)
        item["origin"] = session_origin(agent, item, item["parent"])
        if item.get("name"):
            item["title"] = str(item["name"])
        facts.append({key: value for key, value in item.items() if not key.startswith("_")})
    if agent == "codex":
        present = {item["runtime_uuid"] for item in facts}
        for session_id, entry in metadata.items():
            if session_id in present or not re.fullmatch(SESSION_UUID, session_id, re.I):
                continue
            item = empty_facts(agent, session_id, Path(""))
            item.update(entry)
            item["parent"] = parents.get(session_id)
            item["origin"] = session_origin(agent, item, item["parent"])
            if entry.get("created_at_ms"):
                item["createdAt"] = datetime.datetime.fromtimestamp(int(entry["created_at_ms"]) / 1000, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            item.update(path="", title=entry["name"], updated_at=entry["metadata_updated_at_ns"], metadata_only=True)
            facts.append(item)
    else:
        present = {item["runtime_uuid"] for item in facts}
        for session_id, entry in metadata.items():
            if session_id in present or not re.fullmatch(SESSION_UUID, session_id, re.I):
                continue
            item = empty_facts(agent, session_id, Path(""))
            item.update(entry)
            item["parent"] = parents.get(session_id)
            item["origin"] = session_origin(agent, item, item["parent"])
            item["createdAt"] = entry.get("startedAt")
            updated = entry.get("updatedAt") or entry.get("startedAt")
            try:
                updated_ns = int(datetime.datetime.fromisoformat(str(updated).replace("Z", "+00:00")).timestamp() * 1_000_000_000)
            except ValueError:
                updated_ns = 0
            item.update(path="", title=entry.get("name") or "", updated_at=updated_ns, metadata_only=True)
            facts.append(item)
    if cache_path:
        cached.update(version=1, **{agent: entries})
        save_state(cache_path, cached)
    skipped = []
    if root.is_dir():
        for candidate in root.glob("**/*.jsonl"):
            if candidate.is_file() and not re.search(SESSION_UUID, candidate.name, re.I):
                skipped.append({"name": candidate.name, "reason": "unrecognized-session-id"})
    return facts, skipped


class SearchDeadline(Exception):
    pass


OVERSIZED = object()
OVERSIZED_WITH_CWD = object()


def iter_record_lines(
    transcript: Path, stats: dict[str, int] | None = None, deadline: float | None = None
) -> Iterable[Any]:
    """Yield raw JSONL lines; a record over MAX_RECORD_BYTES becomes a marker and is never buffered."""
    with transcript.open("rb") as handle:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise SearchDeadline
            line = handle.readline(MAX_RECORD_BYTES + 1)
            if not line:
                return
            if len(line) > MAX_RECORD_BYTES and not line.endswith(b"\n"):
                has_cwd = CWD_KEY in line
                tail = line[-len(CWD_KEY):]
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise SearchDeadline
                    rest = handle.readline(1024 * 1024)
                    has_cwd = has_cwd or CWD_KEY in tail + rest
                    tail = rest[-len(CWD_KEY):]
                    if not rest or rest.endswith(b"\n"):
                        break
                if stats is not None:
                    stats["skipped_oversized_records"] = stats.get("skipped_oversized_records", 0) + 1
                yield OVERSIZED_WITH_CWD if has_cwd else OVERSIZED
                continue
            yield line


def parse_record(raw_line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(raw_line.decode("utf-8", "replace"))
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def visible_items(
    agent: str, session_id: str, record: dict[str, Any], previous: dict[str, Any] | None
) -> Iterable[dict[str, Any]]:
    for item in events_for(agent, record, session_id):
        if item.get("kind") not in {"human_message", "agent_message"}:
            continue
        role = "user" if item["kind"] == "human_message" else "assistant"
        public = {
            "event_id": item["source_event_id"],
            "role": role,
            "timestamp": item.get("timestamp"),
            "text": item.get("body", ""),
        }
        # Codex can persist equivalent event_msg and response_item records.
        # Suppress only adjacent exact duplicates so distinct repeated turns survive.
        if previous is not None and all(previous.get(key) == public.get(key) for key in ("role", "timestamp", "text")):
            continue
        previous = public
        yield public


def iter_visible_transcript(
    agent: str, session_id: str, transcript: Path, stats: dict[str, int] | None = None
) -> Iterable[dict[str, Any]]:
    """Return only user-visible turns; never expose reasoning, tools, context, or paths."""
    previous: dict[str, Any] | None = None
    for raw_line in iter_record_lines(transcript, stats):
        if raw_line is OVERSIZED or raw_line is OVERSIZED_WITH_CWD:
            continue
        record = parse_record(raw_line)
        if record is None:
            continue
        for public in visible_items(agent, session_id, record, previous):
            previous = public
            yield public


def record_cwd(agent: str, record: dict[str, Any], cwd: str) -> tuple[str, bool]:
    """Track cwd exactly as update_facts does; the flag says this record supplied a value."""
    if agent == "codex" and record.get("type") in {"session_meta", "turn_context"}:
        payload = record.get("payload") or {}
        if isinstance(payload, dict):
            return str(payload.get("cwd") or cwd or ""), bool(payload.get("cwd"))
    elif agent == "claude":
        return str(record.get("cwd") or cwd or ""), bool(record.get("cwd"))
    return cwd, False


def search_transcript(
    agent: str, session_id: str, transcript: Path, needle: str, stats: dict[str, int],
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """One pass: collect the first matches, then keep reading only records that can move cwd.

    cwd is None when a skipped oversized record may have changed it after the last known value.
    """
    matches: list[dict[str, Any]] = []
    cwd = ""
    cwd_unknown = False
    previous: dict[str, Any] | None = None
    for raw_line in iter_record_lines(transcript, stats, deadline):
        if raw_line is OVERSIZED_WITH_CWD:
            cwd_unknown = True
            continue
        if raw_line is OVERSIZED:
            continue
        done = len(matches) >= MATCHES_PER_SESSION
        if done and CWD_KEY not in raw_line:
            continue
        record = parse_record(raw_line)
        if record is None:
            continue
        cwd, supplied = record_cwd(agent, record, cwd)
        if supplied:
            cwd_unknown = False
        if done:
            continue
        for public in visible_items(agent, session_id, record, previous):
            previous = public
            if needle in str(public["text"]).casefold() and len(matches) < MATCHES_PER_SESSION:
                matches.append(public)
    return matches, None if cwd_unknown else cwd


def transcript_page(agent: str, session_id: str, transcript: Path, cursor: int, limit: int) -> dict[str, Any]:
    events = iter_visible_transcript(agent, session_id, transcript)
    window = list(islice(events, cursor, cursor + limit + 1))
    page = window[:limit]
    next_cursor = cursor + len(page)
    return {
        "agent_type": agent,
        "session_id": session_id,
        "events": page,
        "next_cursor": next_cursor if len(window) > limit else None,
    }


def search_transcripts(
    agent: str, query: str, cursor: int, limit: int, scan_limit: int,
    deadline_seconds: float | None = None,
) -> dict[str, Any]:
    needle = query.casefold()
    results: list[dict[str, Any]] = []
    stats: dict[str, int] = {}
    candidates = transcript_candidates(agent)
    position = min(cursor, len(candidates))
    start = position
    stop = min(position + scan_limit, len(candidates))
    seconds = SEARCH_DEADLINE_SECONDS if deadline_seconds is None else deadline_seconds
    deadline = time.monotonic() + seconds
    truncated = False
    while position < stop and len(results) < limit:
        session_id, transcript = candidates[position]
        try:
            matches, cwd = search_transcript(agent, session_id, transcript, needle, stats, deadline)
        except SearchDeadline:
            truncated = True
            if position == start:
                # the caller rejects a cursor that doesn't advance, so give up on this one and say so
                stats["timed_out_sessions"] = stats.get("timed_out_sessions", 0) + 1
                position += 1
            break
        position += 1
        if not matches:
            continue
        if cwd is None:
            stats["unscoped_sessions"] = stats.get("unscoped_sessions", 0) + 1
            continue
        results.append({
            "agent_type": agent,
            "session_id": session_id,
            "cwd": cwd,
            "updated_at": datetime.datetime.fromtimestamp(
                transcript.stat().st_mtime, datetime.timezone.utc
            ).isoformat().replace("+00:00", "Z"),
            "matches": matches,
        })
    report: dict[str, Any] = {
        "agent_type": agent,
        "results": results,
        "next_cursor": position if position < len(candidates) else None,
    }
    if truncated:
        report["truncated"] = "deadline"
    incomplete = {key: stats[key] for key in INCOMPLETE_KEYS if stats.get(key)}
    if incomplete:
        report["incomplete"] = incomplete
    return report


def limit_read_memory() -> None:
    """Fail a read-only scan with MemoryError before it can pressure the host or its service cgroup."""
    if READ_MEMORY_LIMIT_BYTES > 0:
        try:
            _, hard = resource.getrlimit(resource.RLIMIT_AS)
            cap = READ_MEMORY_LIMIT_BYTES if hard == resource.RLIM_INFINITY else min(READ_MEMORY_LIMIT_BYTES, hard)
            resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
        except (ValueError, OSError):
            pass
    try:
        # make this reader the OOM killer's first pick, not the gateway
        Path("/proc/self/oom_score_adj").write_text("1000", encoding="ascii")
    except OSError:
        pass


def valid_session_id(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", value))


def load_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temporary.chmod(0o600)
    os.replace(temporary, path)


def clipped(value: Any, limit: int = MAX_BODY) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[…truncated, {len(text)} characters total]"


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return str(content.get("text") or "")
    if isinstance(content, list):
        return " ".join(
            block if isinstance(block, str) else str(block.get("text") or "")
            for block in content
            if isinstance(block, (str, dict))
        )
    return ""


def event(
    *,
    timestamp: str | None,
    agent: str,
    session_id: str,
    kind: str,
    body: str = "",
    phase: str | None = None,
    tool_name: str | None = None,
    turn_id: str | None = None,
    outcome: str | None = None,
    reply: str | None = None,
    error: dict[str, str] | None = None,
    completion: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": "agent-mesh.event.v2",
        "timestamp": timestamp,
        "agent": agent,
        "session_id": session_id,
        "kind": kind,
        "body": body,
        **({"phase": phase} if phase else {}),
        **({"tool_name": tool_name} if tool_name else {}),
        **({"turn_id": turn_id} if turn_id else {}),
        **({"outcome": outcome} if outcome else {}),
        **({"reply": reply} if reply is not None else {}),
        **({"error": error} if error else {}),
        **({"completion": completion} if completion else {}),
    }


def question_text(value: Any) -> str:
    """Extract human-facing question text from a runtime tool input."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return clipped(value)
    if isinstance(value, dict):
        questions = value.get("questions")
        if isinstance(questions, list):
            return clipped("\n".join(
                str(item.get("question") or item.get("title") or item.get("header") or "")
                for item in questions if isinstance(item, dict)
            ))
        return clipped(value.get("question") or value.get("title") or value.get("prompt") or "")
    return ""


def codex_events(record: dict[str, Any], session_id: str) -> Iterable[dict[str, Any]]:
    record_type = record.get("type")
    payload = record.get("payload") or {}
    payload_type = payload.get("type")
    timestamp = record.get("timestamp")

    if record_type == "event_msg":
        if payload_type == "user_message":
            body = clipped(payload.get("message"))
            if body:
                yield event(timestamp=timestamp, agent="codex", session_id=session_id, kind="human_message", body=body)
        elif payload_type == "agent_message":
            body = clipped(payload.get("message"))
            if body:
                raw_phase = str(payload.get("phase") or "unknown")
                phase = "final" if raw_phase in {"final", "final_answer"} else raw_phase
                yield event(
                    timestamp=timestamp,
                    agent="codex",
                    session_id=session_id,
                    kind="agent_message",
                    body=body,
                    phase=phase,
                )
        elif payload_type == "agent_reasoning":
            body = clipped(payload.get("text"), MAX_REASONING)
            if body:
                yield event(timestamp=timestamp, agent="codex", session_id=session_id, kind="reasoning", body=body)
        elif payload_type == "task_started":
            yield event(timestamp=timestamp, agent="codex", session_id=session_id,
                        kind="turn_started", turn_id=str(payload.get("turn_id") or "") or None)
        elif payload_type in {"error", "turn_aborted"}:
            failure = payload.get("error")
            failure = failure if isinstance(failure, dict) else {}
            yield event(timestamp=timestamp, agent="codex", session_id=session_id,
                        kind="turn_complete", turn_id=str(payload.get("turn_id") or "") or None,
                        outcome="error", completion="task", error={
                            "message": clipped(failure.get("message") or payload.get("message") or payload.get("reason") or payload_type),
                            "code": str(failure.get("codex_error_info") or payload.get("codex_error_info") or payload_type)})
        elif payload_type == "task_complete":
            reply = payload.get("last_agent_message")
            failure = payload.get("error")
            failure = failure if isinstance(failure, dict) else {}
            error = {
                "message": str(failure.get("message") or ""),
                "code": str(failure.get("codex_error_info") or "unknown"),
            } if failure else None
            outcome = "error" if error else "replied" if isinstance(reply, str) and reply else "no_reply"
            yield event(
                timestamp=timestamp, agent="codex", session_id=session_id,
                kind="turn_complete", turn_id=str(payload.get("turn_id") or "") or None,
                outcome=outcome, reply=clipped(reply) if isinstance(reply, str) else None, error=error,
                completion="task",
            )
        return

    if record_type == "response_item" and payload_type in {"custom_tool_call_output", "function_call_output"}:
        # Native goal receipts are structured tool results, not assistant prose.
        output = payload.get("output")
        parts = output if isinstance(output, list) else [{"text": output}]
        for part in parts:
            text = part.get("text") if isinstance(part, dict) else None
            if not isinstance(text, str):
                continue
            for line in text.splitlines():
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                goal = value.get("goal") if isinstance(value, dict) else None
                if isinstance(goal, dict) and goal.get("threadId") == session_id and goal.get("status") in {
                    "active", "complete", "blocked", "budget_limited", "usage_limited"}:
                    yield event(timestamp=timestamp, agent="codex", session_id=session_id,
                                kind="goal_status", body=goal["status"])
        return

    if record_type == "response_item" and payload_type == "message":
        body = clipped(message_text(payload.get("content")))
        if body:
            if payload.get("role") == "user":
                yield event(timestamp=timestamp, agent="codex", session_id=session_id, kind="human_message", body=body)
            elif payload.get("role") == "assistant":
                raw_phase = str(payload.get("phase") or "unknown")
                phase = "final" if raw_phase in {"final", "final_answer"} else raw_phase
                yield event(timestamp=timestamp, agent="codex", session_id=session_id, kind="agent_message", body=body, phase=phase)
        return

    if record_type == "response_item" and payload_type in {"custom_tool_call", "function_call"}:
        body = clipped(payload.get("input") or payload.get("arguments"), 260)
        name = str(payload.get("name") or "unknown")
        yield event(
            timestamp=timestamp,
            agent="codex",
            session_id=session_id,
            kind="tool",
            body=body,
            tool_name=name,
        )
        if name in {"request_user_input", "request_user_input_async", "AskUserQuestion"}:
            question = question_text(payload.get("input") or payload.get("arguments"))
            if question:
                yield event(timestamp=timestamp, agent="codex", session_id=session_id, kind="question", body=question, tool_name=name)
    elif record_type == "turn_context":
        body = json.dumps(
            {
                "model": payload.get("model"),
                "reasoning_effort": payload.get("reasoning_effort"),
                "cwd": payload.get("cwd"),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        yield event(timestamp=timestamp, agent="codex", session_id=session_id, kind="context", body=body)


def monitor_inbox_prompt(notification: Any, inbox: Path | None) -> str:
    text = str(notification or "")
    marker = re.search(r"AGENT_MESH_INBOX\s+(.+?)(?:</event>|$)", text, re.DOTALL)
    if not marker:
        return ""

    inbox_record: dict[str, Any] | None = None
    try:
        parsed = json.loads(marker.group(1))
        if isinstance(parsed, dict):
            inbox_record = parsed
    except (TypeError, ValueError):
        pass

    if inbox_record and inbox_record.get("schema") == "agent-mesh.monitor-inbox.v1":
        prompt = inbox_record.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            return clipped(prompt)

    delivery_match = re.search(r'"deliveryId"\s*:\s*"([^"\\]{1,300})"', marker.group(1))
    delivery_id = delivery_match.group(1) if delivery_match else ""
    if not delivery_id or inbox is None:
        return ""

    resolved_record: dict[str, Any] | None = None
    try:
        with inbox.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    candidate = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if (
                    isinstance(candidate, dict)
                    and candidate.get("schema") == "agent-mesh.monitor-inbox.v1"
                    and candidate.get("deliveryId") == delivery_id
                    and isinstance(candidate.get("prompt"), str)
                ):
                    resolved_record = candidate
    except OSError:
        return ""

    return clipped(resolved_record.get("prompt")) if resolved_record else ""


def claude_events(
    record: dict[str, Any],
    session_id: str,
    inbox: Path | None = None,
) -> Iterable[dict[str, Any]]:
    record_type = record.get("type")
    if record_type == "result":
        reply = clipped(record.get("result"))
        failed = record.get("is_error") or str(record.get("subtype") or "").startswith("error")
        if failed or reply:
            yield event(timestamp=record.get("timestamp"), agent="claude", session_id=session_id,
                        kind="turn_complete", completion="thread",
                        outcome="error" if failed else "replied", reply=reply,
                        error={"message": reply or "thread failed", "code": str(record.get("subtype") or "error")} if failed else None)
        return
    if record.get("isApiErrorMessage") or record.get("error"):
        failure = record.get("error")
        message = str(failure.get("message") or "") if isinstance(failure, dict) else str(failure or "")
        yield event(timestamp=record.get("timestamp"), agent="claude", session_id=session_id,
                    kind="turn_complete", outcome="error", error={"message": clipped(message or message_text((record.get("message") or {}).get("content")) or "session error"), "code": "session_error"})
        return
    if record_type == "attachment":
        attachment = record.get("attachment") or {}
        if attachment.get("type") != "queued_command" or attachment.get("commandMode") != "task-notification":
            return
        body = monitor_inbox_prompt(attachment.get("prompt"), inbox)
        if body:
            yield event(
                timestamp=record.get("timestamp"),
                agent="claude",
                session_id=session_id,
                kind="human_message",
                body=body,
            )
        return
    if record_type not in {"user", "assistant"}:
        return
    if record.get("isSidechain") or record.get("isMeta"):
        return

    message = record.get("message") or {}
    content = message.get("content")
    timestamp = record.get("timestamp")

    if isinstance(content, str):
        if record_type == "user":
            is_monitor_notification = "AGENT_MESH_INBOX" in content
            body = monitor_inbox_prompt(content, inbox) if is_monitor_notification else clipped(content)
            if body:
                yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="human_message", body=body)
        return

    if not isinstance(content, list):
        return

    terminal_no_reply = False
    final_message_seen = False
    final_reply = ""
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if record_type == "user" and block_type == "text":
            text = str(block.get("text") or "")
            is_monitor_notification = "AGENT_MESH_INBOX" in text
            body = monitor_inbox_prompt(text, inbox) if is_monitor_notification else clipped(text)
            if body:
                yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="human_message", body=body)
        elif record_type == "assistant" and block_type == "text":
            body = clipped(block.get("text"))
            if body:
                phase = "final" if message.get("stop_reason") == "end_turn" else "commentary"
                final_message_seen = final_message_seen or phase == "final"
                if phase == "final":
                    final_reply = body
                yield event(
                    timestamp=timestamp,
                    agent="claude",
                    session_id=session_id,
                    kind="agent_message",
                    body=body,
                    phase=phase,
                )
        elif record_type == "assistant" and block_type == "thinking":
            body = clipped(block.get("thinking"), MAX_REASONING)
            if body:
                yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="reasoning", body=body)
        elif record_type == "assistant" and block_type == "tool_use":
            body = clipped(json.dumps(block.get("input") or {}, ensure_ascii=False, sort_keys=True), 260)
            name = str(block.get("name") or "unknown")
            terminal_no_reply |= bool(re.fullmatch(r"mcp__.+__no_reply_needed", name))
            yield event(
                timestamp=timestamp,
                agent="claude",
                session_id=session_id,
                kind="tool",
                body=body,
                tool_name=name,
            )
            if name == "AskUserQuestion":
                question = question_text(block.get("input"))
                if question:
                    yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="question", body=question, tool_name=name)
    if terminal_no_reply:
        yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="turn_complete", outcome="no_reply")
    elif final_message_seen:
        yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="turn_complete", outcome="replied", reply=final_reply)
    elif record_type == "assistant" and message.get("stop_reason") not in {None, "end_turn", "tool_use"}:
        yield event(timestamp=timestamp, agent="claude", session_id=session_id, kind="turn_complete", outcome="error", error={"message": str(message.get("stop_reason")), "code": "unknown"})


def events_for(
    agent: str,
    record: dict[str, Any],
    session_id: str,
    inbox: Path | None = None,
) -> Iterable[dict[str, Any]]:
    rendered = codex_events(record, session_id) if agent == "codex" else claude_events(record, session_id, inbox)
    source_record_id = record.get("uuid")
    for index, item in enumerate(rendered):
        if not isinstance(source_record_id, str) or not source_record_id:
            # hashing multi-MB records is slow, only do it for records that yield an event
            canonical = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            source_record_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        yield {**item, "source_event_id": f"{source_record_id}:{index}"}


def render_text(item: dict[str, Any]) -> str:
    timestamp = str(item.get("timestamp") or "")
    clock = timestamp[11:19] if len(timestamp) >= 19 else ""
    kind = item["kind"]
    labels = {
        "human_message": "HUMAN",
        "agent_message": item["agent"].upper(),
        "reasoning": f"{item['agent']}/reasoning",
        "tool": f"tool:{item.get('tool_name', 'unknown')}",
        "turn_complete": "turn_complete",
        "context": "turn_context",
    }
    phase = f"/{item['phase']}" if item.get("phase") else ""
    header = f"[{clock}] {labels.get(kind, kind)}{phase}".strip()
    return header if not item.get("body") else f"{header} {item['body']}"


def emit(item: dict[str, Any], output_format: str) -> None:
    if output_format == "jsonl":
        print(json.dumps(item, ensure_ascii=False, sort_keys=True), flush=True)
    else:
        print(render_text(item), flush=True)


def consume(
    *,
    agent: str,
    session_id: str,
    state: dict[str, Any],
    output_format: str,
    inbox: Path | None,
) -> tuple[int, bool]:
    path = Path(str(state["path"]))
    try:
        stat = path.stat()
        size = stat.st_size
    except OSError:
        return 0, False

    offset = int(state.get("offset", 0))
    with path.open("rb") as handle:
        if not cursor_matches(handle, state, stat):
            offset = 0
        if size <= offset:
            state["stamp"] = cursor_stamp(handle, offset, stat)
            return 0, True
        handle.seek(offset)
        chunk = handle.read(size - offset)

    newline = chunk.rfind(b"\n")
    if newline < 0:
        return 0, False

    state["offset"] = offset + newline + 1
    with path.open("rb") as handle:
        state["stamp"] = cursor_stamp(handle, state["offset"], stat)
    count = 0
    for raw_line in chunk[: newline + 1].decode("utf-8", "replace").splitlines():
        try:
            record = json.loads(raw_line)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        for item in events_for(agent, record, session_id, inbox):
            emit(item, output_format)
            count += 1
    return count, True


def initial_state(agent: str, session_id: str, transcript: Path) -> dict[str, Any]:
    return {
        "agent": agent,
        "session_id": session_id,
        "path": str(transcript),
        "offset": 0,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("session_id", nargs="?")
    parser.add_argument("--agent", choices=sorted(DEFAULT_ROOTS), required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--inbox", type=Path)
    parser.add_argument("--format", choices=("text", "jsonl"), default="text")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--cursor", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--scan-limit", type=int, default=500)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true")
    mode.add_argument("--drain", action="store_true")
    mode.add_argument("--inspect", action="store_true", help="read transcript facts without a cursor")
    mode.add_argument("--discover", action="store_true", help="read facts for every transcript without cursors")
    mode.add_argument("--transcript", action="store_true", help="read a bounded page of visible user and assistant turns")
    mode.add_argument("--search", metavar="QUERY", help="search visible turns across persisted transcripts")
    parser.add_argument("--report-skipped", action="store_true", help="with --discover, report transcript files skipped for an unrecognized session id")
    parser.add_argument("--full", action="store_true", help="with --discover, explicitly rebuild full transcript history instead of bounded bootstrap and appended bytes")
    parser.add_argument("--cache", type=Path, help="with --discover, retain incremental transcript facts in this file")
    args = parser.parse_args()

    if not args.discover and args.search is None and not args.session_id:
        parser.error("session_id is required unless --discover or --search is used")
    if (args.discover or args.search is not None) and args.session_id:
        parser.error("session_id cannot be combined with --discover or --search")
    if args.report_skipped and not args.discover:
        parser.error("--report-skipped requires --discover")
    if args.full and not args.discover:
        parser.error("--full requires --discover")
    if args.cache and not args.discover:
        parser.error("--cache requires --discover")
    if args.session_id is not None and not valid_session_id(args.session_id):
        parser.error("session_id may contain only letters, numbers, underscores, and hyphens")
    if args.interval <= 0:
        parser.error("--interval must be greater than zero")
    if args.cursor < 0:
        parser.error("--cursor must be zero or greater")
    if args.limit < 1 or args.limit > 1000:
        parser.error("--limit must be from 1 to 1000")
    if args.scan_limit < 1 or args.scan_limit > 1000:
        parser.error("--scan-limit must be from 1 to 1000")
    if not args.inspect and not args.discover and not args.transcript and args.search is None and args.state is None:
        parser.error("--state is required unless a read-only mode is used")
    if args.inbox is not None and args.agent != "claude":
        parser.error("--inbox is supported only for Claude Monitor notifications")
    if args.inbox is not None and not args.inbox.is_file():
        parser.error(f"inbox does not exist: {args.inbox}")

    if args.discover:
        facts, skipped = discover_transcripts(args.agent, args.cache, full=args.full)
        report: Any = {"transcripts": facts, "skipped": skipped} if args.report_skipped else facts
        print(json.dumps(report, ensure_ascii=False, sort_keys=True) if args.format == "jsonl" else json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.search is not None:
        query = args.search.strip()
        if not query or len(query) > 512:
            parser.error("--search must contain from 1 to 512 characters")
        limit_read_memory()
        try:
            matches = search_transcripts(args.agent, query, args.cursor, args.limit, args.scan_limit)
        except MemoryError:
            print("ERROR: transcript search exceeded its memory limit", file=sys.stderr)
            return EXIT_RESOURCE_LIMIT
        print(json.dumps(matches, ensure_ascii=False, sort_keys=True) if args.format == "jsonl" else json.dumps(matches, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    assert args.session_id is not None
    transcript = resolve_transcript(args.agent, args.session_id)
    if transcript is None:
        print(f"ERROR: no {args.agent} transcript for session {args.session_id}", file=sys.stderr)
        return 1

    if args.inspect:
        facts = transcript_facts(args.agent, args.session_id, transcript)
        if args.format == "jsonl":
            print(json.dumps(facts, ensure_ascii=False, sort_keys=True))
        else:
            print(json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    if args.transcript:
        limit_read_memory()
        try:
            page = transcript_page(args.agent, args.session_id, transcript, args.cursor, args.limit)
        except MemoryError:
            print("ERROR: transcript read exceeded its memory limit", file=sys.stderr)
            return EXIT_RESOURCE_LIMIT
        print(json.dumps(page, ensure_ascii=False, sort_keys=True) if args.format == "jsonl" else json.dumps(page, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    assert args.state is not None
    state = load_state(args.state)
    if (
        state.get("agent") != args.agent
        or state.get("session_id") != args.session_id
        or state.get("path") != str(transcript)
    ):
        state = initial_state(args.agent, args.session_id, transcript)

    if args.init:
        state["offset"] = transcript.stat().st_size
        save_state(args.state, state)
        if args.format == "text":
            print(f"[watcher] armed on {transcript.name} at EOF", flush=True)
        return 0

    if args.drain:
        count, changed = consume(
            agent=args.agent,
            session_id=args.session_id,
            state=state,
            output_format=args.format,
            inbox=args.inbox,
        )
        if changed:
            save_state(args.state, state)
        if count == 0 and args.format == "text":
            print("[watcher] no new events", flush=True)
        return 0

    while True:
        current = resolve_transcript(args.agent, args.session_id)
        if current is not None and current != Path(str(state["path"])):
            state = initial_state(args.agent, args.session_id, current)
            if args.format == "text":
                print(f"[watcher] resumed on {current.name}", flush=True)

        _, changed = consume(
            agent=args.agent,
            session_id=args.session_id,
            state=state,
            output_format=args.format,
            inbox=args.inbox,
        )
        if changed:
            save_state(args.state, state)
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
