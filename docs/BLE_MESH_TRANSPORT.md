# Bluetooth LE Mesh Transport (#74)

This is the status of the Bluetooth-mesh transport binding for issue #74,
"Implement a Bluetooth-mesh transport adapter for the envelope store". It
names what is built, what the test suite actually proves without real BLE
hardware, and what stays unverified until it runs on real devices. For the
wire format and the general transport rules, see docs/ARCHITECTURE.md,
"Bluetooth LE Transport"; this file does not repeat those.

## What this is, and what it is not

`bt` is a Linux/desktop node and a browser (Web Bluetooth) central. There is
no packaged mobile app, no iOS or Android build, and no code here that asks
for a background-BLE entitlement. `bluetooth.BleakLinuxBridge` is a BLE
*central* only; a real deployment's peripheral side is a BlueZ GATT server
that a node operator runs, not something this repository ships. If BT is
ever meant to run as a phone app, that is a separate, larger piece of work —
a native app with its own OS permission model — and is out of scope here.

## What is built

1. **`BleTransport`** (`src/bt/ble.py`), already merged in #138: fragments a
   `bt.bluetooth.v1` frame to the link's MTU, reassembles it per physical
   link with a SHA-256 integrity check, acknowledges and retries, and treats
   every BLE peer as one more `Gossip` link. `MessageStore`'s append-only log
   lets a node resume after a restart without losing or duplicating what it
   already held.
2. **Identity binding** (this change): with `own_sender` set to a node's
   `bt:` sender ID, `BleTransport.step()` advertises that ID's 16 digest
   bytes (`advertised_identity`) and reads the same bytes back from a peer's
   advertisement (`identity_from_advertisement`). A peer bound this way is
   keyed by its `bt:` ID — for `Gossip.receive`/`outbox`/`forget` and for
   `BleTransport.links` — instead of its BLE address. Fragment reassembly and
   acknowledgement retries stay keyed by the physical address throughout;
   only the gossip-level bookkeeping moves to identity. This closes two gaps
   the #138 PR comment left open:
   - `Mailbox.replay(recipient)` already keys its dedup by `bt:` ID (see
     `mailbox.Mailbox`'s own docstring). Before this change, BLE kept its
     seen-set under the raw address, so the same mail could be sent once by
     mailbox replay and once again by BLE gossip. `tests/test_ble.py::test_mailbox_replay_and_a_later_ble_step_do_not_both_send_the_same_mail`
     proves the fix: a message the mailbox already delivered over "some other
     channel" is not sent again once the same peer is identified over BLE.
   - `status.mesh_status(linked=..., peer_book=...)` expects `linked` to hold
     `bt:` IDs or `node_id`s, to match against a `PeerBook`'s keys. Before
     this change, `BleTransport.links` held raw addresses, so a relay never
     counted. `tests/test_ble.py::test_mesh_status_counts_a_ble_peer_found_only_by_its_advertised_identity_as_a_relay`
     proves a peer found only through its BLE advertisement is counted as a
     relay.

   Binding is unambiguous only: if two addresses advertise the same ID in one
   round, neither is bound, and any earlier binding of either address is
   dropped rather than kept (`tests/test_ble.py::test_two_addresses_claiming_the_same_bt_id_in_one_round_bind_neither`).
   A peer that advertises nothing — "a node without a profile relays like any
   other" — keeps using its address, exactly as before this change
   (`test_a_profileless_peer_with_no_advertisement_stays_keyed_by_its_address`).
   A bound peer's history (seen-set, hop counts) survives its BLE address
   rotating, because it is kept under the identity, not the address that
   changed (`test_a_bound_identity_follows_its_peer_across_a_rotated_ble_address`).

## What the simulated tests actually prove

Everything above, and the #74 acceptance path itself
(`test_an_offline_capture_hops_over_ble_survives_restarts_and_lands_byte_identical_at_the_base`,
already in #138), run only against `ble.SimulatedAir`: an in-memory radio
medium with injectable loss, duplication, reordering and corruption, driven
by `asyncio`. No real radio, no real OS Bluetooth stack, and no second
physical machine is involved. What this proves is the **relay logic**: that
given two or more BLE links behaving the way `SimulatedAir` can be told to
behave, a record captured offline on device A reaches a base node through
device B, unchanged byte-for-byte, surviving a restart and an hours-long gap,
with no step that is a user action, and that the new identity binding does
the same without breaking any of it.

What it cannot prove, because nothing here has run against a real radio:

- **Real BLE range, signal and interference behaviour.** `SimulatedAir`'s
  notion of "in range" is a test calling `air.link(a, b)`; nothing here models
  RSSI, obstruction, or the actual physical layer.
- **Real discovery, pairing and connection churn.** `BleakLinuxBridge` is
  exercised only against a fake `bleak` module in
  `tests/test_ble.py::test_the_bleak_bridge_scans_for_the_bt_service_writes_fragments_and_takes_notifications`,
  which checks that it calls the right bleak methods, not that a real BlueZ
  stack behaves as assumed. It has not run against real hardware.
- **A real BLE peripheral.** No BlueZ GATT server exists in this repository.
  `bleak` supplies a BLE central, not a portable peripheral; two machines
  each only running `BleakLinuxBridge` cannot talk to each other today. A
  real peripheral is Linux- and D-Bus-specific (a BlueZ GATT server), needs a
  real Bluetooth adapter, and cannot be built or smoke-tested in this
  environment (no Linux BlueZ stack, no Bluetooth hardware here). It should
  be its own follow-up issue, built and tested where real hardware exists.
- **The real advertisement budget.** `advertised_identity` returns 16 raw
  bytes so that, together with the 128-bit BT service UUID, the beacon has a
  chance of fitting a legacy BLE advertisement (roughly 26 usable bytes once
  the UUID is in it) or a scan response. Whether it actually fits a real
  adapter's advertisement packet, and whether `BleakLinuxBridge.nearby()` —
  which reports an empty advertisement today — can be made to return the
  peer's real advertisement or scan-response bytes at all, is unverified.
  Until that is wired and checked on real hardware, identity binding over
  `BleakLinuxBridge` silently degrades to address keys, the same as a
  profile-less peer.
- **Battery and power behaviour**, and **OS-level background BLE limits**
  (iOS and Android background scanning/advertising restrictions): moot for
  the Linux/desktop node and browser-central scope this repository actually
  has, since neither a mobile app nor its OS permission model exists here;
  would only become relevant if a phone app is built later.
- **Authenticated identity binding.** The advertised `bt:` ID is not signed,
  so it carries the same trust as the BLE address it replaces: a receiver
  still checks every message's author, never the link or the advertisement.
  But because a bound identity now follows a peer across address rotations,
  a forged advertisement has a wider (though still bounded, and reviewable
  per-run) effect than a forged acknowledgement, which only ever affected one
  link. Closing that gap wants a signed, challenge-answered `presence`
  message (the message type already exists in `bluetooth.MESSAGE_TYPES`) so
  a peer proves it holds the private key for the ID it advertises; that is
  not built here and would be its own change.

## Running this environment's tests

```
python -m pytest -q tests/test_ble.py tests/test_ble_conformance.py
```

This is a software-only check: it does not, and cannot, exercise a BLE
radio.
