#!/usr/bin/env python3
"""Run a cheap producer and wake the owning session only when it reports something new.

The producer prints one JSON object {"new": [...], "errors": [...]}; it owns its own cursor, so
every item it returns is new. Undelivered items stay pending in the waker state and are retried, so
a refused delivery never drops them. Errors wake the session once per distinct error set.
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tempfile
import uuid
from typing import Any

BIN = Path(__file__).resolve().parent
RECEIPT_HELPER = BIN / "agent-run-receipt.py"
SCHEMA = "agent-mesh.waker-state.v1"
# agent-native-call exit codes that mean the turn was queued: result seen, empty result, wait timed out.
QUEUED = {0, 65, 124}
# The comms row for this correlation is terminal and undelivered; retrying it can never succeed.
DEAD_FLIGHT = 79
MAX_LISTED = 40
MAX_LINE = 400
MAX_RECENT = 64

spec = importlib.util.spec_from_file_location("native_inbox_delivery", BIN / "agent-inbox-native.py")
inbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inbox)


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "agent-waker"


def item_key(item: Any) -> str:
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def error_signature(errors: list[Any]) -> str | None:
    if not errors:
        return None
    canonical = sorted(json.dumps(error, sort_keys=True, ensure_ascii=False) for error in errors)
    return hashlib.sha256("\n".join(canonical).encode()).hexdigest()[:16]


def load_state(path: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    empty = {"schema": SCHEMA, "pending": [], "errorSignature": None}
    if not path.exists():
        return empty, []
    try:
        state = json.loads(path.read_text())
        if not isinstance(state.get("pending"), list):
            raise ValueError("pending is not a list")
        return state, []
    except (OSError, ValueError) as error:
        return empty, [{"source": "waker-state", "error": f"unreadable state reset: {error}"}]


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".waker-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def run_producer(command: list[str], timeout: int) -> tuple[list[Any], list[Any]]:
    try:
        done = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return [], [{"source": "producer", "error": f"{type(error).__name__}: {error}"}]
    try:
        report = json.loads(done.stdout)
        new, errors = report["new"], report.get("errors") or []
        if not isinstance(new, list) or not isinstance(errors, list):
            raise ValueError("new/errors must be lists")
    except (ValueError, KeyError, TypeError) as error:
        tail = (done.stderr or done.stdout).strip()[-300:]
        return [], [{"source": "producer", "error": f"exit {done.returncode}, unusable report ({error}): {tail}"}]
    return new, errors


def error_lines(errors: list[Any]) -> list[str]:
    lines = ["ERROR " + json.dumps(error, ensure_ascii=False)[:MAX_LINE] for error in errors[:MAX_LISTED]]
    if len(errors) > MAX_LISTED:
        lines.append(f"ERROR {len(errors) - MAX_LISTED} additional source errors omitted.")
    return lines


def compose(job: str, pending: list[dict[str, Any]], errors: list[str]) -> str:
    lines = [f"agent-waker {job}: {min(len(pending), MAX_LISTED)} new item(s), {len(errors)} source error(s). "
             "Act on these; the waker already advanced the cursor and will not resend them."]
    for entry in pending[:MAX_LISTED]:
        lines.append("NEW " + json.dumps(entry["item"], ensure_ascii=False)[:MAX_LINE])
    if len(pending) > MAX_LISTED:
        lines.append(f"... {len(pending) - MAX_LISTED} more stay queued for the next wake.")
    lines.extend(errors)
    return "\n".join(lines)


def dead_letters(path: Path):
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("schema") == "agent-mesh.inbox-unconfirmed.v1":
                    batch = row.get("batch")
                    if isinstance(batch, list) and all(isinstance(part, str) for part in batch):
                        yield batch
    except FileNotFoundError:
        return


def unconfirmed(recent: dict[str, Any], recipient: dict[str, Any]) -> dict[str, str]:
    """Retire late receipts and return only this recipient's dead-lettered prompts."""
    watching = {key for key, entry in recent.items() if entry["recipient"] == recipient}
    if not watching:
        return {}
    session = recipient["session"]
    path = Path(recipient["inboxRoot"]) / f"{session}.jsonl.unconfirmed.jsonl"
    missing = {}
    for batch in dead_letters(path):
        matches = {}
        for part in batch:
            if not part.startswith("AGENT_MESH_INBOX "):
                continue
            try:
                record = json.loads(part.removeprefix("AGENT_MESH_INBOX "))
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get("schema") != "agent-mesh.monitor-inbox.v1":
                continue
            key = record.get("deliveryId")
            if isinstance(key, str) and key in watching and isinstance(record.get("prompt"), str):
                matches[key] = record["prompt"]
        if not matches:
            continue
        if not inbox.receipt_seen(session, inbox.delivery_message(session, batch)):
            missing.update(matches)
            continue
        for key in matches:
            recent.pop(key)
            watching.remove(key)
            missing.pop(key, None)
    return missing


def alert_message(original: str, prompt: str) -> str:
    lines = [line for line in prompt.split("\n") if line.startswith(("NEW ", "ERROR "))]
    message = (f"Earlier wake {original} may not have arrived. "
               "Check whether these items were already handled before acting.")
    return "\n".join([message, *lines])


def deliver(agent: str, session: str, correlation: str, message: str, inbox_root: str | None, delivery_only: bool = False, resume: bool = False) -> int:
    command = ["node", str(BIN / "agent-native-call.mjs"), "--agent", agent, "--session", session,
               "--correlation-id", correlation, "--timeout", "5", "--message", message]
    if resume:
        if agent != "codex":
            raise ValueError("waker resume is supported only for Codex")
        command += ["--resume"]
    if delivery_only:
        command += ["--delivery-only"]
    if inbox_root:
        command += ["--managed-inbox-root", inbox_root]
    result = subprocess.run(command, text=True, capture_output=True)
    try:
        receipt = json.loads(result.stdout)
    except (ValueError, TypeError):
        receipt = None
    bound = (isinstance(receipt, dict) and receipt.get("agent") == agent and
             receipt.get("sessionId") == session and receipt.get("correlationId") == correlation)
    if delivery_only and isinstance(receipt, dict) and receipt.get("status") == "queued" and not bound:
        return 78
    # A comms hold can exit zero: process success is not native queue acceptance.
    if isinstance(receipt, dict) and receipt.get("held") is True:
        # The gate's delivered duplicate is a receipt for this exact frozen flight.
        if (result.returncode == 0 and receipt.get("status") == "delivered" and
                receipt.get("agent") == agent and receipt.get("sessionId") == session and
                receipt.get("correlationId") == correlation):
            return 0
        if (receipt.get("status") in ("expired", "refused") and receipt.get("agent") == agent and
                receipt.get("sessionId") == session and receipt.get("correlationId") == correlation):
            return DEAD_FLIGHT
        return 78
    if delivery_only and (not isinstance(receipt, dict) or receipt.get("status") != "queued"):
        return 78
    return result.returncode


def record(job: str, outcome: str, session: str, note: str, trigger: str = "timer") -> int:
    done = subprocess.run([sys.executable, "-I", str(RECEIPT_HELPER), "record", "--job", job,
                           "--outcome", outcome, "--trigger", trigger, "--session", session, "--note", note],
                          capture_output=True)
    return done.returncode


def run(args: argparse.Namespace) -> int:
    path = Path(args.state) if args.state else state_dir() / f"{args.job}.json"
    with locked(path) as acquired:
        if not acquired:
            print(json.dumps({"job": args.job, "outcome": "noop", "reason": "previous run still active"}))
            return 0
        state, state_errors = load_state(path)
        new, errors = run_producer(args.producer, args.producer_timeout)
        errors = state_errors + errors
        known = {entry["key"] for entry in state["pending"]}
        for item in new:
            key = item_key(item)
            if key not in known:
                known.add(key)
                state["pending"].append({"key": key, "item": item})
        signature = error_signature(errors)
        flight = state.get("inFlight")
        deferred = state.setdefault("pendingErrors", {})
        # A frozen flight or an alert can outlast a transient producer failure.
        if signature and signature not in deferred and signature not in (
                state.get("errorSignature"), (flight or {}).get("errorSignature")):
            if len(deferred) < MAX_RECENT:
                deferred[signature] = error_lines(errors)
            else:
                deferred.setdefault("overflow", ["ERROR Additional producer error sets exceeded the queue limit."])
        if not errors:
            state["errorSignature"] = None
        # Persist before delivering so a crash after the producer advanced its cursor keeps the items.
        save_state(path, state)
        summary = {"job": args.job, "new": len(new), "pending": len(state["pending"]), "errors": len(errors)}
        recipient = {"agent": args.agent, "session": args.session, "inboxRoot": args.managed_inbox_root,
                     "deliveryOnly": args.delivery_only, "resume": args.resume}
        if flight and flight.get("recipient") != recipient:
            print(json.dumps({**summary, "outcome": "blocked", "reason": "in-flight recipient/configuration changed"}))
            return 3
        managed = args.agent == "claude" and args.delivery_only and args.managed_inbox_root
        recent = state.get("recentDeliveries", {})
        previous_count = len(recent)
        missing = {}
        if managed:
            try:
                missing = unconfirmed(recent, recipient)
            except (OSError, UnicodeError):
                summary["detectionFailed"] = True
        for key in missing:
            if recent[key]["alertFor"]:
                del recent[key]
                save_state(path, state)
                record(args.job, "failed", args.session, "alert-unconfirmed")
                print(json.dumps({**summary, "outcome": "alert-unconfirmed", "correlationId": key}))
                return 4
        if not state["pending"] and not deferred and not flight and not missing:
            if len(recent) != previous_count:
                save_state(path, state)
            record(args.job, "noop", args.session, "nothing new")
            print(json.dumps({**summary, "outcome": "noop"}))
            return 0
        if not flight:
            flight = {"correlationId": f"waker-{args.job}-{uuid.uuid4()}", "recipient": recipient}
            if missing:
                # Retire the original and freeze the alert in the same atomic replacement.
                original = next(iter(missing))
                del recent[original]
                flight.update(alertFor=original, message=alert_message(original, missing[original]),
                              itemKeys=[], errorSignature=None)
            else:
                signature = next(iter(deferred), None)
                wake_errors = deferred.pop(signature, [])
                flight.update(message=compose(args.job, state["pending"], wake_errors),
                              itemKeys=[entry["key"] for entry in state["pending"][:MAX_LISTED]],
                              errorSignature=signature)
            state["inFlight"] = flight
            save_state(path, state)
        correlation = flight["correlationId"]
        code = deliver(args.agent, args.session, correlation, flight["message"],
                       args.managed_inbox_root, args.delivery_only, **({"resume": True} if args.resume else {}))
        if code == DEAD_FLIGHT:
            if "alertFor" in flight:
                # The original was retired at freeze time. Only the ID is spent.
                flight["correlationId"] = f"waker-{args.job}-{uuid.uuid4()}"
            else:
                del state["inFlight"]
            save_state(path, state)
        if code not in QUEUED:
            record(args.job, "blocked", args.session, f"delivery refused rc={code}")
            print(json.dumps({**summary, "outcome": "blocked", "deliveryExit": code}))
            return 3
        if managed:
            recent[correlation] = {"recipient": recipient, "alertFor": flight.get("alertFor")}
            while len(recent) > MAX_RECENT:
                del recent[next(iter(recent))]
            state["recentDeliveries"] = recent
        if "alertFor" not in flight:
            state["lastDelivery"] = {"correlationId": correlation, "at": time.time(),
                                     "itemKeys": flight["itemKeys"]}
        accepted = set(flight["itemKeys"])
        state["pending"] = [entry for entry in state["pending"] if entry["key"] not in accepted]
        state.pop("inFlight", None)
        if flight["errorSignature"]:
            state["errorSignature"] = flight["errorSignature"] if errors else None
        save_state(path, state)
        note = "unconfirmed wake alert queued" if "alertFor" in flight else (
            f"transport accepted {len(accepted)} item(s); actor response unverified")
        record(args.job, "acted", args.session, note)
        print(json.dumps({**summary, "outcome": "acted", "correlationId": correlation, "deliveryExit": code}))
        return 0


# retire refuses any other field: a different version may keep undelivered work there.
STATE_FIELDS = {"schema", "pending", "errorSignature", "pendingErrors", "inFlight", "lastDelivery", "recentDeliveries"}
FLIGHT_FIELDS = {"correlationId", "recipient", "message", "itemKeys", "errorSignature", "alertFor"}


def read_exact_state(path: Path) -> tuple[bytes, dict[str, Any]]:
    """Read bytes and state together; unlike load_state, never reset what cannot be read."""
    raw = path.read_bytes()
    state = json.loads(raw)
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError("not a known waker state schema")
    pending, flight, deferred = state.get("pending"), state.get("inFlight"), state.get("pendingErrors", {})
    if not isinstance(pending, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("key"), str) and "item" in entry for entry in pending):
        raise ValueError("pending is malformed")
    if flight is not None and not (
            isinstance(flight, dict) and isinstance(flight.get("correlationId"), str) and
            isinstance(flight.get("message"), str) and isinstance(flight.get("itemKeys"), list) and
            isinstance(flight.get("recipient"), dict) and isinstance(flight["recipient"].get("session"), str) and
            isinstance(flight.get("errorSignature"), (str, type(None))) and
            isinstance(flight.get("alertFor", ""), str)):
        raise ValueError("inFlight is malformed")
    if not isinstance(deferred, dict) or not all(isinstance(lines, list) for lines in deferred.values()):
        raise ValueError("pendingErrors is malformed")
    return raw, state


def flight_error(flight: dict[str, Any] | None) -> str | None:
    """Name the error a flight carries. An alert repeats ERROR lines without a signature."""
    if not flight:
        return None
    if flight.get("errorSignature"):
        return flight["errorSignature"]
    if any(line.startswith("ERROR ") for line in flight["message"].split("\n")):
        return flight.get("alertFor") or flight["correlationId"]
    return None


def write_backup(path: Path, raw: bytes) -> None:
    # Holding the folder open keeps a symlink swapped in after the check from redirecting the file.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # O_EXCL also refuses a symlink, dangling or not.
        descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
        except BaseException:
            os.unlink(path.name, dir_fd=directory)
            raise
    finally:
        os.close(directory)


def retire(args: argparse.Namespace) -> int:
    """Drop the frozen flight and the pending items the caller reviewed, without delivering them."""
    path = Path(args.state) if args.state else state_dir() / f"{args.job}.json"
    summary: dict[str, Any] = {"job": args.job, "state": str(path)}

    def stop(outcome: str, reasons: list[str], **extra: Any) -> int:
        print(json.dumps({**summary, "outcome": outcome, "reasons": reasons, **extra}, ensure_ascii=False))
        return 3 if outcome == "refused" else 4

    def inspect() -> tuple[bytes, dict[str, Any], list[str]]:
        raw, state = read_exact_state(path)
        digest = hashlib.sha256(raw).hexdigest()
        flight, deferred = state.get("inFlight"), state.get("pendingErrors", {})
        carried = flight_error(flight)
        errors = set(deferred) | ({carried} if carried else set())
        named = set(args.acknowledge_error)
        reasons = []
        if args.expect_sha256 and args.expect_sha256.lower() != digest:
            reasons.append("state digest differs from --expect-sha256")
        unknown = sorted(set(state) - STATE_FIELDS) + sorted(
            f"inFlight.{field}" for field in set(flight or {}) - FLIGHT_FIELDS)
        if unknown:
            reasons.append("state fields unknown to this version: " + ", ".join(unknown))
        if not flight and not state["pending"]:
            reasons.append("nothing to retire")
        if errors - named:
            reasons.append("unread errors need --acknowledge-error: " + ", ".join(sorted(errors - named)))
        if named - errors:
            reasons.append("acknowledged errors are not in the state: " + ", ".join(sorted(named - errors)))
        if args.backup and os.path.lexists(args.backup):
            reasons.append("backup path already exists")
        if args.backup and Path(args.backup).parent.is_symlink():
            reasons.append("backup folder is a symlink")
        if not RECEIPT_HELPER.is_file():
            reasons.append(f"receipt helper is missing: {RECEIPT_HELPER}")
        summary.update(sha256=digest, pending=len(state["pending"]),
                       correlationId=flight["correlationId"] if flight else None,
                       recipient=flight["recipient"] if flight else None,
                       flightError=carried, keptErrors=sorted(deferred),
                       errorSignature=state.get("errorSignature"))
        return raw, state, reasons

    try:
        _, state, reasons = inspect()
    except (OSError, ValueError) as error:
        return stop("refused", [f"unreadable state: {error}"])
    if not args.apply:
        flight = state.get("inFlight")
        print(json.dumps({**summary, "outcome": "dry-run", "wouldRefuse": reasons, "wouldRemove": {
            "items": state["pending"], "inFlight": flight}, "pendingErrors": state.get("pendingErrors", {})},
            indent=2, ensure_ascii=False))
        return 0
    with locked(path) as acquired:
        if not acquired:
            return stop("refused", ["a waker run holds the lock"])
        try:
            raw, state, reasons = inspect()
        except (OSError, ValueError) as error:
            return stop("refused", [f"unreadable state: {error}"])
        if reasons:
            return stop("refused", reasons)
        try:
            write_backup(Path(args.backup), raw)
        except FileExistsError:
            return stop("refused", ["backup path already exists"])
        except OSError as error:
            return stop("failed", [f"backup failed, state unchanged: {error}"])
        retired = len(state["pending"])
        state["pending"] = []
        state.pop("inFlight", None)
        try:
            save_state(path, state)
            after = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as error:
            return stop("failed", [f"state write failed, inspect the state before retrying: {error}"],
                        backup=args.backup)
        correlation, recipient = summary["correlationId"], summary["recipient"] or {}
        details = {"flight": correlation, "oldSha256": summary["sha256"], "newSha256": after,
                   "backup": args.backup, "acknowledgedErrors": sorted(set(args.acknowledge_error)),
                   "reason": args.reason}
        # A separate name keeps a retirement from counting as a run of the job.
        try:
            code = record(f"{args.job}.retire", "acted", recipient.get("session", ""),
                          f"retired, not delivered: {retired} item(s) {json.dumps(details, ensure_ascii=False)}",
                          trigger="manual")
        except OSError:
            code = 1
        print(json.dumps({"job": args.job, "outcome": "retired", "note": "retired, not delivered",
                          "receipt": "failed" if code else "recorded",
                          "oldSha256": summary["sha256"], "newSha256": after, "backup": args.backup,
                          "correlationId": correlation, "items": retired, "flightError": summary["flightError"],
                          "keptErrors": summary["keptErrors"], "errorSignature": summary["errorSignature"],
                          "reason": args.reason}, ensure_ascii=False))
        return 4 if code else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run", help="run the producer once and deliver anything new")
    runner.add_argument("--job", required=True)
    runner.add_argument("--agent", default="claude", choices=("claude", "codex"))
    runner.add_argument("--session", required=True, help="owning session UUID")
    runner.add_argument("--managed-inbox-root", help="required for Claude sessions")
    runner.add_argument("--delivery-only", action="store_true", help="acknowledge the native queue, without waiting for a result")
    runner.add_argument("--resume", action="store_true", help="opt in to native Codex resume when idle")
    runner.add_argument("--state", help="defaults to $XDG_STATE_HOME/agent-waker/<job>.json")
    runner.add_argument("--producer-timeout", type=int, default=280)
    runner.add_argument("producer", nargs=argparse.REMAINDER, help="-- command that prints the JSON report")
    retirer = sub.add_parser("retire", help="drop superseded items without delivering them (dry run by default)")
    retirer.add_argument("--job", required=True)
    retirer.add_argument("--state", help="defaults to $XDG_STATE_HOME/agent-waker/<job>.json")
    retirer.add_argument("--expect-sha256", help="state digest printed by the dry run; required with --apply")
    retirer.add_argument("--reason", help="why the items are superseded; required with --apply")
    retirer.add_argument("--backup", help="new file for the previous state; required with --apply")
    retirer.add_argument("--acknowledge-error", action="append", default=[], metavar="NAME",
                         help="name an unread error listed by the dry run; repeat for each one")
    retirer.add_argument("--apply", action="store_true", help="write the backup and retire")
    args = parser.parse_args(argv)
    if args.command == "retire":
        if args.apply and not (args.expect_sha256 and args.backup and (args.reason or "").strip()):
            parser.error("--apply requires --expect-sha256, --reason and --backup")
        return retire(args)
    if args.resume and args.agent != "codex":
        parser.error("--resume requires --agent codex")
    if args.producer[:1] == ["--"]:
        args.producer = args.producer[1:]
    if not args.producer:
        parser.error("missing producer command after --")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
