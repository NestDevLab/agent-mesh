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
current assignments. Each claim exposes `id`, `key`, `role: "responsible"`,
`itemRef`, numeric `order`, `session`, `status`, `ttl`, `claimedAt`, `heartbeatAt`
and `expiresAt`. The key identifies the item and slot, independent of session.
Catalog session rows also retain all of that session's claims and history.
History remains available after event replay and compaction.

## Assignment lifetime, replacement and release

New responsible claims are non-expiring assignments by default: `ttl` and
`expiresAt` are `null`. They need no heartbeat, including for daily or weekly
wakes. Readers also accept an absent `expiresAt` as non-expiring for this role
only. Availability is proved at dispatch time, independently of assignment age.

An explicit `--ttl` opts into a finite lease of 1 through 86400 seconds. Finite
legacy records retain their original expiry and TTL; there is no implicit state
migration or expiry extension. Expired finite claims are shown as `stale` and
cannot heartbeat or check. Replace one with an explicitly named takeover and
omit `--ttl` to create a non-expiring successor. Repeating a live claim is
idempotent; it does not change its lifetime, even if `--ttl` differs.
All other roles keep their default 4200-second TTL and existing lease rules.

A responsible assignment ends by release, explicit takeover, or its session
being closed, superseded or archived. Session lifecycle events derive a terminal
`closed`, `superseded` or `archived` claim with `endedAt` and `endedBy` in the
catalog; reopening or unarchiving does not revive it. Its slot can receive a new
assignment. No runtime claims are created or migrated by deploying this code.

```sh
mesh-graph role heartbeat --session "$SESSION" --role responsible --ref work:ITEM-42 --order 1 --claim-id "$CLAIM"
mesh-graph role check --session "$SESSION" --role responsible --ref work:ITEM-42 --order 1 --claim-id "$CLAIM"
mesh-graph role claim --session "$REPLACEMENT" --role responsible --ref work:ITEM-42 --order 1 --take-over "$CLAIM" --reason 'Explicit replacement'
mesh-graph role release --session "$REPLACEMENT" --role responsible --ref work:ITEM-42 --order 1 --claim-id "$NEW_CLAIM"
```

Heartbeat, check and release require the same session, item reference, slot and
claim ID. Heartbeat is optional for non-expiring assignments and preserves their
null expiry. For a finite claim it extends the lease by its original TTL.
Release is also allowed after finite expiry and makes the slot available for a
new claim. Old claim IDs are fenced after replacement or release. Released and
superseded records remain in history. Replacement records its predecessor,
reason and whether the predecessor had expired.

An item-slot takeover does not relabel or supersede either session, close or
inherit links or edges, or alter other item claims or ordinary role grants.
Existing singleton exclusivity and fencing for other roles remain in force.
A responsible assignment alone is not delivery eligibility: consumers must also
check the item's unique lead group and the recipient's active membership at
dispatch time. They must never switch recipients after an unknown enqueue
outcome.
