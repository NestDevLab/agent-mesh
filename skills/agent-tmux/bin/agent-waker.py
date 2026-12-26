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
SCHEMA = "agent-mesh.waker-state.v1"
# agent-native-call exit codes that mean the turn was queued: result seen, empty result, wait timed out.
QUEUED = {0, 65, 124}
# The comms row for this correlation is terminal and undelivered; retrying it can never succeed.
DEAD_FLIGHT = 79
MAX_LISTED = 40
MAX_LINE = 400
MAX_RECENT = 64
RECEIPT_TIMEOUT = 600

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
        if not isinstance(state, dict) or not isinstance(state.get("pending"), list):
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


def run_producer(command: list[str], timeout: int) -> tuple[list[Any], list[Any], str | None]:
    try:
        done = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return [], [{"source": "producer", "error": f"{type(error).__name__}: {error}"}], None
    try:
        report = json.loads(done.stdout)
        new, errors = report["new"], report.get("errors") or []
        if not isinstance(new, list) or not isinstance(errors, list):
            raise ValueError("new/errors must be lists")
    except (ValueError, KeyError, TypeError) as error:
        tail = (done.stderr or done.stdout).strip()[-300:]
        return [], [{"source": "producer", "error": f"exit {done.returncode}, unusable report ({error}): {tail}"}], None
    batch = report.get("batch")
    return new, errors, batch if isinstance(batch, str) and len(batch) <= 128 else None


def error_lines(errors: list[Any]) -> list[str]:
    lines = ["ERROR " + json.dumps(error, ensure_ascii=False)[:MAX_LINE] for error in errors[:MAX_LISTED]]
    if len(errors) > MAX_LISTED:
        lines.append(f"ERROR {len(errors) - MAX_LISTED} additional source errors omitted.")
    return lines


def bounded_item(entry):
    """Keep replay identity and revision visible even if a preview exhausts the line."""
    item = entry["item"]
    raw = json.dumps(item, ensure_ascii=False)
    if not isinstance(item, dict) or not isinstance(item.get("observationId"), str) or not item["observationId"]:
        return raw[:MAX_LINE]
    if len(raw) <= MAX_LINE:
        return raw
    # The full item is under the observation ID in pending/awaitingReceipt until receipt.
    ref = {field: item[field] for field in ("observationId", "source", "mailbox", "id") if field in item}
    ref["version"] = entry["key"]
    if len(json.dumps(ref, ensure_ascii=False)) > MAX_LINE:
        ref = {"observationId": item["observationId"][:128], "version": entry["key"]}
    return json.dumps(ref, ensure_ascii=False)


def compose(job: str, pending: list[dict[str, Any]], errors: list[str]) -> str:
    lines = [f"agent-waker {job}: {min(len(pending), MAX_LISTED)} new item(s), {len(errors)} source error(s). "
             "Act on these; the waker already advanced the cursor and will not resend them."]
    for entry in pending[:MAX_LISTED]:
        lines.append("NEW " + bounded_item(entry))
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


def received(session: str, expected: dict[str, str]) -> set[str]:
    """Accept only native enqueue evidence for the entire owner-bound batch."""
    found = set()
    if not expected:
        return found
    if len(session) != 36 or any(char not in "0123456789abcdefABCDEF-" for char in session):
        raise ValueError("invalid managed receiver session")
    for row in inbox.transcript_records(session):
        if row.get("type") != "queue-operation" or row.get("operation") != "enqueue":
            continue
        content = row.get("content")
        if not isinstance(content, str) or "[agent-mesh-delivery:" not in content:
            continue
        batch = []
        matches = set()
        for line in content.splitlines():
            if not line.startswith("AGENT_MESH_INBOX "):
                continue
            try:
                entry, end = json.JSONDecoder().raw_decode(line, len("AGENT_MESH_INBOX "))
            except ValueError:
                continue
            batch.append(line[:end])
            if not isinstance(entry, dict) or entry.get("schema") != "agent-mesh.monitor-inbox.v1":
                continue
            key = entry.get("deliveryId")
            if isinstance(key, str) and key in expected and entry.get("prompt") == expected[key]:
                matches.add(key)
        if matches and inbox.delivery_message(session, batch) in content:
            found.update(matches)
    return found


def observe_receipts(state, recipient):
    waiting = state.setdefault("awaitingReceipt", {})
    session = recipient["session"]
    owners, prompts = {}, {}
    for key, entry in waiting.items():
        if entry["session"] != session:
            continue
        owners[key] = key
        prompts[key] = entry["message"]
        for prior in entry.get("priorAlerts", []):
            owners[prior] = key
            prompts[prior] = entry["alertMessage"]
        if entry.get("alert"):
            if "alertAt" not in entry:
                # Older state knows only when the original was queued.
                entry["alertAt"] = time.time()
            owners[entry["alert"]] = key
            prompts[entry["alert"]] = entry["alertMessage"]
    for key in received(session, prompts):
        original = owners[key]
        entry = waiting.pop(original, None)
        if entry is None:
            continue
        receipt = {"correlationId": original, "via": key, "session": session, "at": time.time(),
                   "itemKeys": entry["itemKeys"]}
        state["lastReceipt"] = receipt
        for source in entry["sources"]:
            receipts = state.setdefault("sourceReceipts", {})
            if entry["at"] >= receipts.get(source, {}).get("queuedAt", 0):
                receipts[source] = {**receipt, "queuedAt": entry["at"]}
    return {key: {"recipient": recipient, "alertFor": None}
            for key, entry in waiting.items() if entry["session"] == recipient["session"]
            and not entry.get("alert")}


def remember_wake(state, flight, session):
    waiting = state.setdefault("awaitingReceipt", {})
    key = flight["correlationId"]
    if "alertFor" in flight:
        original = waiting.get(flight["alertFor"])
        if original:
            if original.pop("retryAlert", False):
                original.setdefault("priorAlerts", []).append(original["alert"])
                state.setdefault("lastOperatorAlert", {})[session] = time.time()
            original.update(alert=key, alertMessage=flight["message"], alertAt=time.time())
        return
    items = [row["item"] for row in state["pending"] if row["key"] in flight["itemKeys"]]
    sources = {item["source"] + (":" + item["mailbox"] if isinstance(item.get("mailbox"), str) else "")
               for item in items if isinstance(item, dict) and isinstance(item.get("source"), str)}
    waiting[key] = {"session": session, "message": flight["message"], "at": time.time(),
                    "itemKeys": flight["itemKeys"], "sources": sorted(sources), "items": items}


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


def record(job: str, outcome: str, session: str, note: str) -> None:
    subprocess.run([sys.executable, "-I", str(BIN / "agent-run-receipt.py"), "record", "--job", job,
                    "--outcome", outcome, "--trigger", "timer", "--session", session, "--note", note],
                   capture_output=True)


def retry_window(state, session):
    """Serialize operator retries across every outstanding wake for this job and owner."""
    for entry in state["awaitingReceipt"].values():
        if entry["session"] == session and (entry.get("retryAlert") or entry.get("priorAlerts")):
            return None
    return state.get("lastOperatorAlert", {}).get(session, 0) + RECEIPT_TIMEOUT


def recover(args: argparse.Namespace) -> int:
    path = Path(args.state) if args.state else state_dir() / f"{args.job}.json"
    with locked(path) as acquired:
        if not acquired:
            return 3
        state, errors = load_state(path)
        waiting = state.get("awaitingReceipt")
        if errors or state.get("schema") != SCHEMA or not isinstance(waiting, dict):
            return 4
        entry = waiting.get(args.original)
        if (not isinstance(entry, dict) or entry.get("alert") != args.alert
                or entry.get("session") != args.session or args.original.rsplit("-", 5)[0] != f"waker-{args.job}"
                or state.get("inFlight")):
            return 3
        now = time.time()
        if args.command == "reconcile-wake":
            if not isinstance(entry.get("at"), (float, int)):
                return 4
            if now - entry["at"] < RECEIPT_TIMEOUT:
                return 3
            # Keep the original payload and its IDs distinct from receiver evidence.
            state.setdefault("operatorHandled", {})[args.original] = {**entry, "handledAt": now}
            del waiting[args.original]
        else:
            window = retry_window(state, args.session)
            if window is None or now < window or not args.alert or "alertAt" not in entry:
                return 3
            since = entry["alertAt"]
            if not isinstance(since, (float, int)) or not isinstance(entry.get("alertMessage"), str):
                return 4
            if now - since < RECEIPT_TIMEOUT:
                return 3
            entry["retryAlert"] = True
        save_state(path, state)
        return 0


def run(args: argparse.Namespace) -> int:
    path = Path(args.state) if args.state else state_dir() / f"{args.job}.json"
    with locked(path) as acquired:
        if not acquired:
            print(json.dumps({"job": args.job, "outcome": "noop", "reason": "previous run still active"}))
            return 0
        state, state_errors = load_state(path)
        require_receipt = getattr(args, "require_inbox_receipt", False)
        if not require_receipt and state.get("awaitingReceipt"):
            record(args.job, "failed", args.session, "receipt mode disabled with outstanding wakes")
            print(json.dumps({"job": args.job, "outcome": "blocked", "reason": "receiver evidence still pending"}))
            return 4
        if require_receipt and (state_errors or not isinstance(state.get("awaitingReceipt", {}), dict)):
            record(args.job, "failed", args.session, "unreadable receipt state preserved")
            print(json.dumps({"job": args.job, "outcome": "state-unreadable"}))
            return 4
        new, errors, batch = run_producer(args.producer, args.producer_timeout)
        errors = state_errors + errors
        known = {entry["key"] for entry in state["pending"]}
        if require_receipt:
            for wake in state.get("awaitingReceipt", {}).values():
                known.update(wake["itemKeys"])
        for item in new:
            key = item_key(item)
            if key not in known:
                known.add(key)
                state["pending"].append({"key": key, "item": item})
        if batch and require_receipt:
            state["producerAck"] = batch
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
        if flight and (flight.get("recipient") != recipient or
                       (flight.get("requireReceipt") and not require_receipt)):
            print(json.dumps({**summary, "outcome": "blocked", "reason": "in-flight recipient/configuration changed"}))
            return 3
        managed = args.agent == "claude" and args.delivery_only and args.managed_inbox_root
        recent = state.get("recentDeliveries", {})
        if require_receipt:
            try:
                recent = observe_receipts(state, recipient)
            except (OSError, ValueError):
                recent = {}
                summary["detectionFailed"] = True
            save_state(path, state)
            summary["awaitingReceipt"] = len(state["awaitingReceipt"])
        previous_count = len(recent)
        missing = {}
        if managed:
            try:
                missing = unconfirmed(recent, recipient)
                if require_receipt:
                    missing = {key: prompt for key, prompt in missing.items()
                               if state["awaitingReceipt"][key]["message"] == prompt}
            except (OSError, UnicodeError):
                summary["detectionFailed"] = True
        if require_receipt and not summary.get("detectionFailed"):
            for key, entry in state["awaitingReceipt"].items():
                if entry["session"] == args.session and entry.get("retryAlert"):
                    missing[key] = entry["message"]
        for key in missing:
            if not require_receipt and recent[key]["alertFor"]:
                del recent[key]
                save_state(path, state)
                record(args.job, "failed", args.session, "alert-unconfirmed")
                print(json.dumps({**summary, "outcome": "alert-unconfirmed", "correlationId": key}))
                return 4
        if not state["pending"] and not deferred and not flight and not missing:
            if len(recent) != previous_count:
                save_state(path, state)
            if summary.get("detectionFailed") and require_receipt:
                record(args.job, "failed", args.session, "receiver evidence unavailable")
                print(json.dumps({**summary, "outcome": "receipt-unknown"}))
                return 4
            if require_receipt and state["awaitingReceipt"]:
                now = time.time()
                overdue = {key: entry for key, entry in state["awaitingReceipt"].items()
                           if now - entry["at"] >= RECEIPT_TIMEOUT}
                if overdue:
                    record(args.job, "failed", args.session, "receiver receipt overdue")
                    summary.update(outcome="receipt-overdue", overdueCount=len(overdue))
                    candidates = [(entry["alertAt"], key) for key, entry in overdue.items()
                                  if entry["session"] == args.session and entry.get("alert")
                                  and not entry.get("retryAlert")]
                    key = min(overdue, key=lambda uid: overdue[uid]["at"])
                    summary.update(reconcileOriginal=key, reconcileSession=overdue[key]["session"],
                                   reconcileAlert=overdue[key].get("alert"))
                    window = retry_window(state, args.session)
                    if candidates and window is not None:
                        since, original = min(candidates)
                        summary.update(correlationId=original, alert=overdue[original]["alert"],
                                       retryAfter=max(window, since + RECEIPT_TIMEOUT))
                    print(json.dumps(summary))
                    return 4
            record(args.job, "noop", args.session, "nothing new")
            print(json.dumps({**summary, "outcome": "noop"}))
            return 0
        if not flight:
            flight = {"correlationId": f"waker-{args.job}-{uuid.uuid4()}", "recipient": recipient}
            if missing and not (require_receipt and state["pending"] and state.get("preferNew")):
                # Retire the original and freeze the alert in the same atomic replacement.
                original = next(iter(missing))
                recent.pop(original, None)
                flight.update(alertFor=original, message=alert_message(original, missing[original]),
                              itemKeys=[], errorSignature=None)
            else:
                signature = next(iter(deferred), None)
                wake_errors = deferred.pop(signature, [])
                flight.update(message=compose(args.job, state["pending"], wake_errors),
                              itemKeys=[entry["key"] for entry in state["pending"][:MAX_LISTED]],
                              errorSignature=signature)
            if require_receipt:
                flight["requireReceipt"] = True
                if "alertFor" not in flight:
                    flight["message"] = flight["message"].replace(
                        "Act on these; the waker already advanced the cursor and will not resend them.",
                        "Check IDs for prior handling before acting. A delivery alert may repeat this batch.", 1)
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
        if require_receipt:
            remember_wake(state, flight, args.session)
            state["preferNew"] = "alertFor" in flight
            summary["awaitingReceipt"] = len(state["awaitingReceipt"])
        elif managed:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    runner = sub.add_parser("run", help="run the producer once and deliver anything new")
    runner.add_argument("--job", required=True)
    runner.add_argument("--agent", default="claude", choices=("claude", "codex"))
    runner.add_argument("--session", required=True, help="owning session UUID")
    runner.add_argument("--managed-inbox-root", help="required for Claude sessions")
    runner.add_argument("--delivery-only", action="store_true", help="acknowledge the native queue, without waiting for a result")
    runner.add_argument("--require-inbox-receipt", action="store_true",
                        help="keep queued wakes until the managed receiver records an exact enqueue")
    runner.add_argument("--resume", action="store_true", help="opt in to native Codex resume when idle")
    runner.add_argument("--state", help="defaults to $XDG_STATE_HOME/agent-waker/<job>.json")
    runner.add_argument("--producer-timeout", type=int, default=280)
    runner.add_argument("producer", nargs=argparse.REMAINDER, help="-- command that prints the JSON report")
    retry = sub.add_parser("retry-alert", help="after checking the receiver, arm one overdue alert retry")
    reconcile = sub.add_parser("reconcile-wake", help="archive one overdue wake after verified manual handling")
    for command in (retry, reconcile):
        command.add_argument("--job", required=True)
        command.add_argument("--state")
        command.add_argument("--session", required=True, help="original owning session UUID")
        command.add_argument("--original", required=True, help="original wake correlation ID")
        command.add_argument("--alert", required=command is retry, help="exact current alert ID if present")
    reconcile.add_argument("--confirm-handled", action="store_true", required=True,
                           help="confirm every observation was checked and handled by the owner")
    args = parser.parse_args(argv)
    if args.command in ("retry-alert", "reconcile-wake"):
        code = recover(args)
        success = "retry-armed" if args.command == "retry-alert" else "operator-handled"
        print(json.dumps({"job": args.job, "outcome": {0: success, 3: "blocked", 4: "state-unreadable"}[code]}))
        return code
    if args.require_inbox_receipt and not (args.agent == "claude" and args.delivery_only and args.managed_inbox_root):
        parser.error("--require-inbox-receipt needs managed Claude delivery-only mode")
    if args.resume and args.agent != "codex":
        parser.error("--resume requires --agent codex")
    if args.producer[:1] == ["--"]:
        args.producer = args.producer[1:]
    if not args.producer:
        parser.error("missing producer command after --")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
