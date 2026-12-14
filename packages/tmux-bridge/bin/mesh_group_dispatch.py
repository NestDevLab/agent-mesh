"""Durable, conservative delivery of one group message to an ordered member list.

The caller must authenticate the actor and choose the permitted destinations.
An accepted transport receipt is not a read or a completed turn.  An interrupted
or uncertain transport attempt is never retried or sent to a fallback member.
"""

from __future__ import annotations

import hashlib
import json
import os
import fcntl
import re
from pathlib import Path
import sqlite3
import subprocess
import sys

from mesh_group_store import GroupActor, GroupStore


class DispatchError(ValueError):
    pass


class PreEnqueueRefusal(DispatchError):
    """Membership admission failed before any message or native attempt."""


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.IGNORECASE)


def _identity(session_id):
    runtime, _, raw_id = session_id.partition(":")
    if runtime not in ("codex", "claude") or not _UUID.fullmatch(raw_id):
        raise DispatchError("unsupported or invalid destination")
    if runtime == "codex":
        return ["--agent", "codex", "--session", session_id[6:], "--delivery-only", "--steer-or-queue", "--resume"]
    if runtime == "claude":
        return ["--agent", "claude", "--session", session_id[7:], "--delivery-only"]
    # Cloud identities require a verified provider and account binding; an opaque
    # group member ID alone is not sufficient to authorize an outbound transport.
    raise DispatchError("unsupported or unverified destination")


def native_transport(session_id, correlation, text, *, inbox_root=None, timeout=45, process_timeout=None, delivery_budget=None):
    argv = ["node", str(Path(__file__).with_name("agent-native-call.mjs")), *_identity(session_id),
            "--correlation-id", correlation, "--message", text, "--timeout", str(timeout)]
    if delivery_budget is not None:
        argv.extend(["--delivery-budget", str(delivery_budget)])
        if session_id.startswith("codex:"):
            argv.extend(["--goal-resume", "off"])
    if inbox_root and session_id.startswith("claude:"):
        argv.extend(["--managed-inbox-root", str(inbox_root)])
    try:
        limit = process_timeout if process_timeout is not None else timeout + 20
        if delivery_budget is None:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=limit, check=False)
        else:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            try:
                stdout, stderr = child.communicate(timeout=limit)
            except subprocess.TimeoutExpired:
                # Give the bounded wrapper its signal handler to reap detached
                # phase children; the final safety net stays conservative unknown.
                child.terminate()
                try:
                    child.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                return {"outcome": "unknown"}
            result = subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)
    except (OSError, subprocess.TimeoutExpired):
        return {"outcome": "unknown"}
    try:
        receipt = json.loads(result.stdout.strip())
    except (ValueError, UnicodeError):
        return {"outcome": "unknown"}
    if not isinstance(receipt, dict):
        return {"outcome": "unknown"}
    runtime, exact_id = session_id.split(":", 1)
    delivery = receipt.get("delivery")
    if (result.returncode == 78 and receipt.get("status") == "blocked"
            and receipt.get("agent") == runtime and receipt.get("sessionId") == exact_id
            and receipt.get("correlationId") == correlation
            and isinstance(delivery, dict) and delivery.get("attempted") is False):
        # Missing inbox alone does not prove a session is down. A complete
        # same-host ownership scan reporting no writer, together with a
        # verified pre-delivery refusal, does establish it cannot currently
        # receive through this active-session transport.
        ownership = receipt.get("ownership")
        discovery = ownership.get("discovery") if isinstance(ownership, dict) else None
        if (runtime == "claude" and isinstance(ownership, dict) and isinstance(discovery, dict)
                and ownership.get("state") == "free"
                and discovery.get("complete") is True
                and ownership.get("writers") == []):
            return {"outcome": "unavailable", "reason": "no_active_writer_and_no_delivery"}
        return {"outcome": "pre_enqueue_refused", "proven_pre_enqueue": True,
                "reason": str(receipt.get("reason", "blocked")), "receipt": receipt}
    if result.returncode == 0 and receipt.get("held") is True:
        if receipt.get("agent") == runtime and receipt.get("sessionId") == exact_id and receipt.get("correlationId") == correlation:
            # The native wrapper marks cached gate refusals held as well.
            # Refusal is not a queued delivery and cannot count as acceptance.
            if receipt.get("status") in ("refused", "expired"):
                return {"outcome": "gate_" + receipt["status"], "reason": "transport_" + receipt["status"], "receipt": receipt}
            if receipt.get("status") in ("queued", "delivered"):
                return {"outcome": "held", "receipt": receipt}
            return {"outcome": "unknown"}
        return {"outcome": "unknown"}
    if result.returncode == 0 and receipt.get("status") in ("queued", "steered"):
        if receipt.get("agent") == runtime and receipt.get("sessionId") == exact_id and receipt.get("correlationId") == correlation:
            return {"outcome": "accepted", "receipt": receipt}
    return {"outcome": "unknown"}


def dispatch(store, actor, group_id, message_id, message, destinations, transport=native_transport, *, retry_unavailable=False, retry_pre_enqueue=False, previous_destinations=None):
    """Return the existing receipt or attempt each proven-unavailable member once.

    `destinations` is an explicit ordered preference list. A timeout, a crash, a
    held message or an ambiguous response never causes another delivery attempt.
    An internal scheduler may retry only proven non-delivery. The message and
    sender stay immutable; current recipients may change only after verifying
    the old route digest. A budget-deferred fallback resumes its durable position
    for an unchanged route. The original history message is always reused.
    The local store and the actor binding are trusted host boundaries.
    """
    if not isinstance(actor, GroupActor) or not actor.session_id:
        raise DispatchError("authenticated member actor required")
    if (not isinstance(destinations, list) or not destinations or len(destinations) > 32
            or any(not isinstance(d, str) for d in destinations) or len(set(destinations)) != len(destinations)):
        raise DispatchError("ordered unique destinations required")
    if (not isinstance(message_id, str) or not message_id or len(message_id) > 128
            or message_id != message_id.strip() or not message_id.isprintable()):
        raise DispatchError("message id required")
    if (not isinstance(message, str) or not 0 < len(message) <= 32000
            or not message.strip() or "\0" in message):
        raise DispatchError("message must contain 1 to 32000 characters and no NUL")
    try:
        message.encode("utf-8")
        message_id.encode("utf-8")
    except UnicodeEncodeError:
        raise DispatchError("message and id must be valid UTF-8") from None
    try:
        group = store.get_group(actor, group_id)
    except ValueError as error:
        raise PreEnqueueRefusal(str(error)) from error
    members = {m["session_id"] for m in group["members"]}
    if actor.session_id not in members:
        raise PreEnqueueRefusal("sender must be a member of the group")
    if any(not isinstance(d, str) or d not in members or d == actor.session_id for d in destinations):
        raise PreEnqueueRefusal("destinations must be other members of the group")
    for destination in destinations:
        _identity(destination)
    payload = json.dumps({"group": group_id, "id": message_id, "author": actor.session_id,
                          "text": message, "destinations": destinations}, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode()).hexdigest()
    dbpath = store.state_dir / "group-delivery.sqlite3"
    # Hold a short lock on the directory inode while closing a newly-created
    # file and opening SQLite. Closing a second FD for an existing SQLite inode
    # in this process can silently drop that process's POSIX record locks.
    dirfd = os.open(store.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(dirfd, fcntl.LOCK_EX)
        try:
            fd = os.open(dbpath, os.O_CREAT | os.O_EXCL | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        info = dbpath.lstat()
        if not dbpath.is_file() or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise DispatchError("delivery store must be private and owned")
        db = sqlite3.connect(dbpath, timeout=5, isolation_level=None)
    finally:
        os.close(dirfd)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS deliveries (group_id TEXT, message_id TEXT, digest TEXT NOT NULL, state TEXT NOT NULL, position INTEGER NOT NULL, receipt TEXT, PRIMARY KEY(group_id, message_id))")
        # Schema inspection and migration share the admission write lock, so
        # concurrent old-store openers cannot both add the attempt column.
        columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
        if "attempt" not in columns:
            db.execute("ALTER TABLE deliveries ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1")
        previous = db.execute("SELECT * FROM deliveries WHERE group_id=? AND message_id=?", (group_id, message_id)).fetchone()
        attempt = previous["attempt"] if previous else 1
        start_position = 0
        if previous:
            receipt = json.loads(previous["receipt"]) if previous["receipt"] else None
            proven = isinstance(receipt, dict) and (
                previous["state"] == "unavailable" and receipt.get("outcome") == "unavailable" or
                previous["state"] == "pre_enqueue_refused" and receipt.get("outcome") == "pre_enqueue_refused"
                and receipt.get("proven_pre_enqueue") is True)
            retry = proven and (retry_pre_enqueue is True or
                                retry_unavailable is True and previous["state"] == "unavailable")
            if previous["digest"] != digest:
                # Only a proven non-delivery can bind a new current route. Verify
                # the old route hashes the same immutable message and sender.
                old_payload = json.loads(payload)
                old_payload["destinations"] = previous_destinations
                old_digest = hashlib.sha256(json.dumps(old_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if not (retry_pre_enqueue is True and retry and isinstance(previous_destinations, list)
                        and previous["digest"] == old_digest):
                    raise DispatchError("message id conflicts with existing delivery")
            if retry:
                # BEGIN IMMEDIATE serializes admission: another caller sees
                # dispatching and cannot retry, including across a crash here.
                if previous["digest"] == digest and receipt.get("deferred") is True:
                    start_position = previous["position"]
                attempt += 1
                db.execute("UPDATE deliveries SET state='dispatching', position=?, receipt=NULL, attempt=?, digest=? WHERE group_id=? AND message_id=?",
                           (start_position, attempt, digest, group_id, message_id))
                db.commit()
                record = {"seq": None}
            else:
                db.commit()
                return {"status": "unknown" if previous["state"] in ("preparing", "dispatching") else previous["state"],
                        "receipt": receipt, "duplicate": True, "message_seq": None,
                        "destination": destinations[previous["position"]] if previous["state"] not in ("preparing", "dispatching") else None}
        else:
            # Bind recipients and payload before history or any external call. A
            # crash leaves an uncertain intent rather than permitting substitution.
            db.execute("INSERT INTO deliveries (group_id, message_id, digest, state, position, receipt) VALUES (?, ?, ?, 'preparing', 0, NULL)", (group_id, message_id, digest))
            db.commit()
            appended = store.append_message(actor, group_id, message, message_id=message_id)
            if appended["duplicate"]:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE deliveries SET state='blocked' WHERE group_id=? AND message_id=?", (group_id, message_id))
                db.commit()
                raise DispatchError("message exists without a matching delivery intent")
            record = appended["message"]
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE deliveries SET state='dispatching' WHERE group_id=? AND message_id=? AND state='preparing'", (group_id, message_id))
            db.commit()
        for position in range(start_position, len(destinations)):
            destination = destinations[position]
            # Admission is evaluated at the last group check before each send.
            # Removal after this point cannot revoke an already admitted call.
            try:
                live_group = store.get_group(actor, group_id)
                live_members = {m["session_id"] for m in live_group["members"]}
                authorized = actor.session_id in live_members and destination in live_members
            except ValueError:
                authorized = False
            if not authorized:
                outcome = {"outcome": "pre_enqueue_refused", "reason": "membership_changed", "proven_pre_enqueue": True}
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE deliveries SET state='pre_enqueue_refused', position=?, receipt=? WHERE group_id=? AND message_id=? AND state='dispatching'",
                           (position, json.dumps(outcome), group_id, message_id))
                db.commit()
                return {"status": "pre_enqueue_refused", "receipt": outcome, "duplicate": False,
                        "message_seq": record["seq"], "destination": destination, "read_back": False}
            correlation = "group-" + hashlib.sha256((group_id + "\0" + message_id + "\0" + destination).encode()).hexdigest()[:32]
            # Preserve the original first-attempt correlation. Proven refusals
            # stay cached in the native gate; a newly admitted retry needs a
            # distinct token bound durably before any external transport call.
            if attempt > 1:
                correlation += f"-attempt-{attempt}"
            prompt = (f"[Agent Mesh group {group_id}; message {message_id}; from {actor.session_id}]\n"
                      f"Use the group history for shared context; post replies to the group history.\n{message}")
            try:
                outcome = transport(destination, correlation, prompt)
            except Exception:
                outcome = {"outcome": "unknown"}
            state = outcome.get("outcome", "unknown") if isinstance(outcome, dict) else "unknown"
            if state == "pre_enqueue_refused" and outcome.get("proven_pre_enqueue") is not True:
                state = "unknown"
            if state not in ("accepted", "held", "blocked", "unavailable", "pre_enqueue_refused", "gate_refused", "gate_expired", "unknown"):
                state = "unknown"
            last = position == len(destinations) - 1
            # The next attempt remains durably marked dispatching across crashes.
            persisted = "unavailable" if state == "unavailable" and last else ("dispatching" if state == "unavailable" else state)
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE deliveries SET state=?, position=?, receipt=? WHERE group_id=? AND message_id=? AND state='dispatching'",
                       (persisted, position, json.dumps(outcome), group_id, message_id))
            db.commit()
            if state != "unavailable" or last:
                return {"status": state, "receipt": outcome, "duplicate": False, "message_seq": record["seq"],
                        "destination": destination, "read_back": False}
    finally:
        db.close()
