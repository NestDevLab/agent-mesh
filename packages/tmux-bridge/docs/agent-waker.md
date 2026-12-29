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

## Retire superseded items

A flight frozen for a recipient that no longer exists blocks every run that names another
recipient. `retire` drops that flight and all pending items, including those beyond the 40 the
flight carries, without delivering them. It is always a manual step:
`run` never retires a flight because its recipient changed.

```bash
agent-waker.py retire --job daily                       # dry run: writes nothing
agent-waker.py retire --job daily --expect-sha256 <DIGEST> --reason "<why>" \
  --backup <NEW-FILE> --apply
```

The dry run prints the state digest, the pending items, the flight with its recipient and
message, and `wouldRefuse`, the reasons an apply would be refused. Pass the digest back to retire
exactly what you reviewed. The output contains item texts, so treat it as private.

`--apply` takes the same lock as `run`, reads the state again and refuses (exit 3) when a run is
active, the digest differs, the state is unreadable or has another schema, nothing is queued, or
the backup path exists, even as a symlink. It also refuses and names any state field this version
does not know, such as `outbox`, `blocked` or `awaitingReceipt`, even when it is empty.
A backup folder that is a symlink and a missing receipt helper are refused too. From a checkout,
run the `packages/tmux-bridge/bin` copy: the `skills/agent-tmux/bin` one has no receipt helper there.

Otherwise it writes and fsyncs a 0600 backup before replacing the state. A failed write exits 4.
After a crash or a failed state write the backup may already exist, so a retry needs a new
backup path.

Unread errors also refuse: name each one with `--acknowledge-error <NAME>`, using `flightError`
and `keptErrors` from the dry run. An error carried by the flight is retired with it. Errors still
in `pendingErrors` are kept and reach the next recipient. `lastDelivery`, `recentDeliveries`
and `errorSignature` are unchanged; the last one names an already delivered error and clears when
the producer next reports no errors.

The receipt is recorded for `<job>.retire`, so it never counts as a run of the job. It says
`retired, not delivered` and holds the flight, both digests, the backup path, the acknowledged
errors and the reason. If only the receipt fails, the output has `outcome: retired` and
`receipt: failed` and the exit code is 4. The items are already gone, so keep that output as the
record.

Retiring changes only the waker state. It does not recall a message that the communications gate still holds or that already reached an
inbox, and it never changes the job's recipient.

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
