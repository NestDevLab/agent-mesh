# agent-waker

`bin/agent-waker.py` replaces in-session polling crons. A systemd user timer runs it; it runs a
cheap producer with no model and wakes the owning session through `agent-native-call.mjs` only
when the producer reports something or a previous notification needs attention.

```bash
agent-waker.py run --job daily --session <UUID> --managed-inbox-root <ROOT> -- <producer> [args]
```

- The producer prints `{"new": [...], "errors": [...]}` and owns its own cursor, so every `new`
  item is reported once.
- Nothing new, no new error and no outstanding delivery issue: no wake, `noop` receipt.
- New items: one note listing them, `acted` receipt. If the bridge refuses (exit 78 or any other
  non-queued code), the items stay pending in `$XDG_STATE_HOME/agent-waker/<job>.json` and are
  sent with the next run (`blocked` receipt, exit 3).
- Errors, an unusable producer report, or an unreadable state file wake the session once per
  distinct error set; nothing is dropped silently.
- Overlapping runs are skipped through a lock next to the state file.

Use `run --delivery-only` for notification jobs. The native call still validates the managed
inbox, single writer and watcher before appending and syncing the record, then returns zero
without asking the recipient to produce result markers. This proves queuing only. Result
collection remains the default. Successful delivery saves `lastDelivery.itemKeys` (the
SHA-256 of sorted-key JSON, UTF-8 with ensure_ascii=False, first 16 hex digits),
`correlationId` and `at` in the waker state so a producer can retain its checkpoint until
transport acknowledgement. Refused delivery keeps pending items and the previous acknowledgement.

For an idle Codex owner, explicit `--agent codex --resume` forwards native
`--resume` through the existing transport and communications gate. It is opt-in;
Claude resume is rejected. A queue receipt still does not prove an actor response.

Delivery-only acknowledgement requires native JSON `status: queued`, matching
agent/session/correlation and no `held: true`. Except for the bound delivered
duplicate described below, held, refused, malformed or missing receipts retain pending items
and the previous `lastDelivery`, even when the process exits zero. Result mode
keeps its existing result/timeout exit contract; explicit held receipts still
fail closed. This adapter check does not drain or bypass the communications gate.

A durable `inFlight` envelope freezes the correlation, exact message, recipient,
options and item keys before invoking transport. Held retries reuse that envelope
across restarts; newly arriving items remain pending for a later batch. A gate
`held: true, status: delivered` duplicate acknowledges only that frozen batch,
and only with matching agent, session and correlation. It proves the prior gate
replay reached transport, not actor response. Queued, unknown and refused status
never acknowledge. A hold bound to this flight with status `expired` or `refused`
is terminal for that correlation. The run reports blocked. Regular flights retire
and pending items are available for a new flight on the next run. For an alert,
the waker atomically replaces just the correlation ID and retries on the next run.
Recipient/config changes block existing flights. Old state without `inFlight`
keeps its pending items and creates a flight on the next send.
A flight carries at most 40 items; the rest stay pending for the following wake.
State replacement fsyncs the private temporary file and containing directory.

## Unconfirmed managed inbox deliveries

With `--delivery-only` and a managed Claude inbox, the waker tracks the last 64
deliveries, including error-only wakes, mixed wakes and alerts, in the same
private (0600) state file. Existing state starts with an empty
history. Each run checks the matching recipient's `<session>.jsonl.unconfirmed.jsonl`
for tracked delivery IDs, including on idle runs. Changing the job's session stops
tracking the old session while the new one is selected. If a read or decoding error
interrupts detection, the summary includes `detectionFailed: true` and ordinary
delivery continues. A transcript enqueue for the exact inbox batch suppresses an
alert only before it is frozen. A held alert still goes out if the original receipt
arrives after that point.

If a wake still lacks that receipt, the waker queues one alert with a fresh ID.
It includes the original correlation and the `NEW` and `ERROR` lines and asks the
recipient to check for prior handling before acting. The alert keeps the producer's `lastDelivery`
intact and uses the same durable flight and gate as a regular wake. New items wait
for the next available run. Distinct errors observed during an alert, a held flight
or an exit-4 run wait in private state, one error set per subsequent regular wake.
The queue holds up to 64 distinct sets of 40 lines each (400 characters per error).
Excess errors are summarized. If the alert itself is unconfirmed, the waker retires
it, prints `alert-unconfirmed`, records a `failed` receipt and exits 4 once.
Run summaries and receipts omit message text.

## Managed receiver receipts

Opt into `--require-inbox-receipt` with managed Claude delivery-only jobs to retain
the immutable original in private `awaitingReceipt` state after transport acceptance.
This map has no recent-history eviction. Every run checks the pinned session's
queue-operation enqueue record for the exact sender payload inside the verified
full delivery batch. Neither a tool result mentioning the ID nor the absence of a
dead letter proves arrival. `lastDelivery` keeps its transport meaning. Only
`lastReceipt` and per-source `sourceReceipts` prove receiver enqueue, never execution.
Use the optional mailbox name to distinguish source subdivisions.

The existing single cautionary alert carries the original items. Enqueue of either
batch settles the original. If both go missing the wake remains outstanding, with
exit 4 on idle ticks after ten minutes. Inspect the receiver before retrying.
A session change keeps old items visible without sending their contents to a different
owner. Pre-upgrade dead letters outside the tracked state need separate reconciliation.

Removing `--require-inbox-receipt` with pending receipts or a frozen
receipt-mode flight exits 4 before the producer starts and preserves state. Treat this as a service failure. During
rollback, keep the timer paused until reconciliation is complete. A prior
version unaware of an armed retry can produce another alert for that wake.

If both the original and alert are missing, inspect the pinned receiver for prior
handling first. The idle `receipt-overdue` summary counts all overdue wakes and
shows the oldest alert for the current session. Its `retryAfter` Unix timestamp
is ten minutes after the latest alert was queued. For older state lacking an
alert timestamp the interval starts at the first normal receipt check after
upgrade. Once eligible, use the two IDs to arm one retry under the job lock:

```sh
agent-waker.py retry-alert --job "$job" --session "$session" --original "$correlation_id" --alert "$alert_id"
```

Pass the same `--state` if configured. Exit 3 means busy, too early, already armed,
in flight or mismatched IDs or owner. Exit 4 indicates unreadable receipt state.
The command only updates private state. The next normal receipt run for that
session checks for late receipts before freezing a new cautionary alert. A late
enqueue of the original or any previous alert also counts after the retry.
As with other frozen alerts, delivery can race with a late receipt. Check item
IDs before acting. Only one operator retry may be armed or awaiting evidence per job and session.
The ten-minute interval also applies across different alerts in that session.
If the retry is lost, check each original item before deciding how to handle it.
Never clear the state file to recover.

### Reconcile a wake after manual handling

A missing dead letter can leave a wake without an alert. A session change can
also leave evidence in the old owner's inbox. In either case the idle failure
lists the oldest overdue wake as `reconcileOriginal`, `reconcileSession` and
`reconcileAlert`. These IDs are independent of any currently retryable alert.

Inspect the private original, its item IDs and the original receiver's history.
Verify every item was actually handled, including errors. If anything is still
outstanding, keep it pending and have its owner handle it first. Never transfer
the payload to another session. Once handling is verified, use the original
session ID and the exact IDs from the same overdue entry:

```sh
agent-waker.py reconcile-wake --job "$job" --session "$original_session" --original "$original_id" --alert "$current_alert_id" --confirm-handled
```

Omit `--alert` only for a null `reconcileAlert`. Use the same state path and
job as the worker. The command requires an overdue wake, rejects changed IDs,
wrong owners and in-flight work, and runs under the same lock. It archives that
one wake under `operatorHandled` with its full observations and timestamp. It
creates no receiver evidence and runs neither the producer nor delivery.
Check the next normal run for other overdue entries. Manual handling alone
does not qualify as a source receipt.

A producer may report a fresh opaque `batch` string with its delta. Receipt mode
writes `producerAck` in the same atomic snapshot as pending items. Until that exact
value is visible the producer must retain the items and include them in its next report.
Use a single producer per job. This closes the producer cursor to waker-state crash gap.

Producer observations with a stable `observationId` can carry independent changes
with identical display fields. Preserve that ID across retries. A long observation
uses a bounded ID/version reference in the wake. Its complete payload remains
in the protected state until enqueue. Keep the receiver's state accessible only
to the owning user. Receipt mode preserves unreadable state and exits 4 before
starting the producer. Stop the job and reconcile a damaged file through its owner.
