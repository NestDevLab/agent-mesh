#!/usr/bin/env python3
"""Append and reconcile attributable tmux-bridge launch events."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = "agent-mesh.bridge-launch-event.v1"
CLOCK_SKEW_MS = 1000
LAUNCH_WINDOW_MS = 60_000
LOCK_TIMEOUT = 3.0
# Codex shortens a long terminal title and ends it with dots.
THREAD_TITLE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{5,12})(?:\.\.\.|…)?")


def title_thread(text: str) -> str | None:
    shown = THREAD_TITLE.fullmatch(text.strip())
    return shown.group(1) if shown else None


def in_launch_window(shown: str, started: int) -> bool:
    created = int(shown.replace("-", "")[:12], 16)
    return shown[19] in "89ab" and started - CLOCK_SKEW_MS <= created <= started + LAUNCH_WINDOW_MS


def acquire_lock(lock, mode: int) -> None:
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(f"launch log lock busy at {lock.name}; retry")
            time.sleep(min(0.05, remaining))


def overlaps(launch: dict, other: dict) -> bool:
    return (other.get("agent") == launch["agent"] and other.get("event") == "launch.started"
            and other.get("launchId") != launch["launchId"] and other.get("cwd") == launch["cwd"]
            # Without a timestamp we cannot safely attribute a thread by cwd alone.
            and (not isinstance(other.get("launchedAtMs"), int)
                 or abs(other["launchedAtMs"] - launch["launchedAtMs"]) <= LAUNCH_WINDOW_MS + CLOCK_SKEW_MS))


def claimed(identity: str, other: dict) -> bool:
    claim = other.get("threadId") or other.get("verifiedPrefix")
    return bool(claim and (identity.startswith(claim) or claim.startswith(identity)))


def snapshot_valid(current: bytes, snapshot: list[bytes], event: dict) -> bool:
    # Reread once under the append lock. Only an intact log plus unrelated
    # appends can reuse the title or database result.
    before = b"".join(snapshot)
    if current == before:
        return True
    if not current.startswith(before) or not event.get("launchId"):
        return False
    identity = event.get("threadId") or event.get("verifiedPrefix")
    # Only an unfiltered database match depends on competing launch windows.
    fallback = event.get("reason") == "exact_match"
    if fallback:
        launch = latest_launch(parse_events(snapshot), event["tmuxTarget"], event["agent"])
        if not launch or launch["launchId"] != event["launchId"]:
            return False
    extra = current[len(before):]
    if not before.endswith(b"\n"):
        if not extra.startswith(b"\n"):
            return False
        extra = extra[1:]
    for line in extra.splitlines():
        try:
            other = json.loads(line)
            if not isinstance(other, dict) or not all(other.get(k) for k in ("launchId", "tmuxTarget", "agent")):
                return False
            if other["agent"] != event["agent"]:
                continue
            if other["launchId"] == event["launchId"] or other["tmuxTarget"] == event["tmuxTarget"]:
                return False
            if other.get("event") not in ("launch.started", "launch.thread_resolved", "launch.thread_ambiguous"):
                return False
            if (identity and claimed(identity, other)) or (fallback and overlaps(launch, other)):
                return False
        except (ValueError, KeyError, TypeError, RecursionError, AttributeError):
            return False
    return True


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def append_event(path: Path, event: dict, snapshot: list[bytes] | None = None) -> None:
    if snapshot is None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        os.chmod(lock_path, 0o600)
        acquire_lock(lock, fcntl.LOCK_EX)
        # Title checks and database retries run outside the lock. Never commit
        # their result over a concurrent resolution or a replacement launch.
        if snapshot is not None and not snapshot_valid(path.read_bytes(), snapshot, event):
            raise ValueError(f"{path} changed during verification; retry")
        with path.open("a+", encoding="utf-8") as stream:
            os.chmod(path, 0o600)
            if stream.tell() and os.pread(stream.fileno(), 1, stream.tell() - 1) != b"\n":
                stream.write("\n")
            stream.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def read_lines(path: Path) -> list[bytes]:
    try:
        path.stat()
    except FileNotFoundError:
        return []
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a", encoding="utf-8") as lock:
        acquire_lock(lock, fcntl.LOCK_SH)
        with path.open("rb") as stream:
            return stream.readlines()


def read_events(path: Path) -> list[dict]:
    return parse_events(read_lines(path))


def parse_events(lines: list[bytes]) -> list[dict]:
    events = []
    for line in lines:
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and value.get("schema") == SCHEMA:
            events.append(value)
    return events


def route_fields(raw: str) -> tuple[str | None, str | None]:
    if not raw:
        return None, None
    try:
        route = json.loads(raw)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(route, dict):
        return None, None
    model = route.get("nativeModel")
    effort = route.get("effort")
    return (model if isinstance(model, str) and model else None,
            effort if isinstance(effort, str) and effort else None)


def start(args: argparse.Namespace) -> int:
    launched_at_ms = args.launched_at_ms if args.launched_at_ms is not None else time.time_ns() // 1_000_000
    launched_at = datetime.fromtimestamp(launched_at_ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    model, effort = route_fields(args.route_json)
    if model is None:
        model = args.model
    if effort is None:
        effort = args.effort
    launch_id = str(uuid.uuid4())
    event = {
        "schema": SCHEMA,
        "event": "launch.started",
        "eventId": str(uuid.uuid4()),
        "launchId": launch_id,
        "recordedAt": utc_now(),
        "origin": "tmux-bridge",
        "agent": args.agent,
        "tmuxTarget": args.target,
        "threadId": args.thread_id,
        "profile": args.profile,
        "model": model,
        "effort": effort,
        "cwd": args.cwd,
        "launchedAt": launched_at,
        "launchedAtMs": launched_at_ms,
        "caller": args.caller,
        "route": {"status": args.route_status, "reason": args.route_reason},
    }
    append_event(args.state, event)
    print(json.dumps(event, sort_keys=True))
    return 0


def latest_launch(events: list[dict], target: str, agent: str) -> dict | None:
    for event in reversed(events):
        if (event.get("event") == "launch.started" and event.get("tmuxTarget") == target
                and event.get("agent") == agent):
            return event
    return None


def codex_candidates(db_path: Path, cwd: str, launched_at_ms: int, prefix: str = "") -> list[str]:
    latest = None if prefix else launched_at_ms + LAUNCH_WINDOW_MS
    if prefix:
        launched_at_ms -= CLOCK_SKEW_MS
    uri = f"file:{db_path}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=1) as connection:
        rows = connection.execute(
            """
            SELECT t.id
              FROM threads AS t
             WHERE t.cwd = ?
               AND COALESCE(t.created_at_ms, t.created_at * 1000) >= ?
               AND (? IS NULL OR COALESCE(t.created_at_ms, t.created_at * 1000) <= ?)
               AND NOT EXISTS (
                   SELECT 1 FROM thread_spawn_edges AS e WHERE e.child_thread_id = t.id
               )
             ORDER BY COALESCE(t.created_at_ms, t.created_at * 1000), t.id
            """,
            (cwd, launched_at_ms, latest, latest),
        ).fetchall()
    return [row[0] for row in rows if row[0].startswith(prefix)]


def thread_event(launch: dict, thread_id: str | None, count: int, reason: str) -> dict:
    return {
        "schema": SCHEMA,
        "event": "launch.thread_resolved" if thread_id else "launch.thread_ambiguous",
        "eventId": str(uuid.uuid4()),
        "launchId": launch["launchId"],
        "recordedAt": utc_now(),
        "origin": "tmux-bridge",
        "agent": launch["agent"],
        "tmuxTarget": launch["tmuxTarget"],
        "threadId": thread_id,
        "candidateCount": count,
        "reason": reason,
    }


def reconcile(args: argparse.Namespace) -> int:
    snapshot = read_lines(args.state)
    events = parse_events(snapshot)
    launch = latest_launch(events, args.target, args.agent)
    if launch is None:
        return 0
    shown = title_thread(args.pane_title) if args.agent == "codex" else None
    prefix = ""
    for event in reversed(events):
        if event.get("launchId") != launch["launchId"]:
            continue
        if event.get("threadId"):
            if not shown or event["threadId"].startswith(shown):
                print(event["threadId"])
            return 0
        if not prefix and event.get("event") == "launch.thread_ambiguous":
            prefix = event.get("verifiedPrefix", "")

    if shown and prefix and not (shown.startswith(prefix) or prefix.startswith(shown)):
        return 0
    if shown and not prefix and not in_launch_window(shown, launch["launchedAtMs"]):
        return 0
    previous = prefix
    if shown and len(shown) > len(prefix):
        prefix = shown

    candidates: list[str] = []
    error = None
    if args.agent != "codex":
        error = "unsupported_agent"
    elif not args.codex_db.is_file():
        error = "database_unavailable"
    else:
        for attempt in range(args.attempts):
            try:
                candidates = codex_candidates(args.codex_db, launch["cwd"], launch["launchedAtMs"], prefix)
            except (OSError, sqlite3.Error) as exc:
                error = f"database_error:{type(exc).__name__}"
                break
            if candidates or attempt + 1 == args.attempts:
                break
            time.sleep(args.retry_ms / 1000)

    thread_id = candidates[0] if len(candidates) == 1 else None
    if thread_id and not prefix and any(overlaps(launch, other) for other in events):
        error = "overlapping_launches"
        thread_id = None
    identity = thread_id or prefix
    if identity and any(other.get("tmuxTarget") != args.target and other.get("agent") == args.agent
                        and claimed(identity, other) for other in events):
        error = "claimed_by_another_target"
        thread_id = None
        prefix = ""
    if previous and not thread_id and (not prefix or prefix == previous):
        return 0
    reason = error or ("exact_match" if thread_id else "candidate_count_not_one")
    if prefix and thread_id:
        reason = "pane_title"
    event = thread_event(launch, thread_id, len(candidates), reason)
    if prefix and not thread_id:
        event["verifiedPrefix"] = prefix
    append_event(args.state, event, snapshot)
    if thread_id:
        print(thread_id)
    return 0


def show(args: argparse.Namespace) -> int:
    events = read_events(args.state)
    if args.target:
        events = [event for event in events if event.get("tmuxTarget") == args.target]
    for event in events:
        print(json.dumps(event, sort_keys=True))
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--state", type=Path, required=True)
    commands = result.add_subparsers(dest="command", required=True)

    start_parser = commands.add_parser("start")
    start_parser.add_argument("--agent", required=True)
    start_parser.add_argument("--target", required=True)
    start_parser.add_argument("--cwd", required=True)
    start_parser.add_argument("--thread-id")
    start_parser.add_argument("--profile")
    start_parser.add_argument("--model")
    start_parser.add_argument("--effort")
    start_parser.add_argument("--route-json", default="")
    start_parser.add_argument("--route-status", required=True)
    start_parser.add_argument("--route-reason")
    start_parser.add_argument("--caller", default="unknown")
    start_parser.add_argument("--launched-at-ms", type=int)
    start_parser.set_defaults(handler=start)

    reconcile_parser = commands.add_parser("reconcile")
    reconcile_parser.add_argument("--pane-title", default="")
    reconcile_parser.add_argument("--agent", required=True)
    reconcile_parser.add_argument("--target", required=True)
    reconcile_parser.add_argument("--codex-db", type=Path, required=True)
    reconcile_parser.add_argument("--attempts", type=int, default=10)
    reconcile_parser.add_argument("--retry-ms", type=int, default=100)
    reconcile_parser.set_defaults(handler=reconcile)

    show_parser = commands.add_parser("show")
    show_parser.add_argument("--target")
    show_parser.set_defaults(handler=show)
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        return args.handler(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
