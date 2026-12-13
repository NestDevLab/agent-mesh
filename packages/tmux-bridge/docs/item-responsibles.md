# Item responsible claims

An item has zero, one or two operational responsible sessions. These claims do
not change its owner, grant permission, assign priority or select a lead group.
They use the existing append-only Plexus role events and graph mutation lock.
The session must already be registered in the catalog.

## Claim and query

Use an opaque item reference with a scheme and nonempty identifier. Slot `1` is
the first responsible and slot `2` is the fallback. Claiming slot `2` first is
allowed; slots never renumber automatically. A third slot is rejected. One
session cannot occupy both slots of the same item, but may serve several items
and hold its existing Director (or other ordinary) role alongside these claims.
No project option is required for a responsible claim.

```sh
mesh-graph role claim --session "$SESSION" --role responsible --ref work:ITEM-42 --order 1
mesh-graph role claim --session "$SECOND_SESSION" --role responsible --ref work:ITEM-42 --order 2
mesh-graph role list --role responsible --ref work:ITEM-42
```

The query returns `{ "claims": [...] }`, ordered by item reference and then
numeric `order`. It includes historical claims; select `status: "active"` for
current eligible leases. Each claim exposes `id`, `key`, `role: "responsible"`,
`itemRef`, numeric `order`, `session`, `status`, `ttl`, `claimedAt`, `heartbeatAt`
and `expiresAt`. The key identifies the item and slot, independent of session.
Catalog session rows also retain all of that session's claims and history.
History remains available after event replay and compaction.

## Lease, replacement and release

The default lease is 4200 seconds; `--ttl` accepts 1 through 86400 seconds.
Expiry is shown as `stale` by role and catalog queries. An expired holder cannot
heartbeat or check. Expiry never silently frees a slot: replacement requires
the exact incumbent claim ID and a reason, even for the same session.
A repeat claim by the live holder is idempotent and does not extend its lease.

```sh
mesh-graph role heartbeat --session "$SESSION" --role responsible --ref work:ITEM-42 --order 1 --claim-id "$CLAIM"
mesh-graph role check --session "$SESSION" --role responsible --ref work:ITEM-42 --order 1 --claim-id "$CLAIM"
mesh-graph role claim --session "$REPLACEMENT" --role responsible --ref work:ITEM-42 --order 1 --take-over "$CLAIM" --reason 'Explicit replacement'
mesh-graph role release --session "$REPLACEMENT" --role responsible --ref work:ITEM-42 --order 1 --claim-id "$NEW_CLAIM"
```

Heartbeat, check and release require the same session, item reference, slot and
claim ID. Heartbeat extends the existing lease by its original TTL. Release is
also allowed after expiry and makes the slot available for a new claim. Old
claim IDs are fenced after replacement or release. Released and superseded
records remain in history. Replacement records its predecessor, reason and
whether the predecessor had expired.

An item-slot takeover does not relabel or supersede either session, close or
inherit links or edges, or alter other item claims or ordinary role grants.
Existing singleton exclusivity and fencing for other roles remain in force.
A responsible lease alone is not delivery eligibility: consumers must also
check the item's unique lead group and the recipient's active membership at
dispatch time. They must never switch recipients after an unknown enqueue
outcome.
