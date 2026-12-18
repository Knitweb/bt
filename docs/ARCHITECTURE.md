# BT Architecture

BT separates the DEX into four layers:

1. **Signed market intent**: a maker signs an order that can be verified anywhere.
2. **Integer transaction base**: balances, fills, transfers, and settlement amounts
   are stored as 8-decimal integer atoms.
3. **Authorised actors**: only identified people, agents with owner people, and the
   VoteBank DAO can submit transactions.
4. **Serverless distribution**: orders and attestations move as signed P2P envelopes.
5. **Deterministic matching**: every node can derive the same candidate trades from the
   same order set.
6. **Settlement adapters**: matched trades produce explicit settlement plans; chain or
   payment integrations execute those plans later.

The basket policy is implemented in `src/bt/basket.py`. Weights are derived from
vBank time-series points instead of fixed config.

## Why Not Just AMM

AMMs are highly serverless at the settlement layer, but they are not user-to-user P2P:
traders swap against a pool and inherit LP, MEV, oracle, routing, and slippage risks.
For an anchor-currency market, the trust problem is broader because fiat rails,
stablecoin issuers, and redemption promises must be explained to users.

BT therefore starts with signed maker/taker intent and trust attestations. Liquidity
can later be pooled, but the base primitive stays portable and peer-verifiable.

## Integer Base

Money values use integer atoms, not floats:

- `1.00000000` equals `100_000_000` atoms.
- `0.00000001` is the minimum displayable atom.
- `888888.00000000` is the ordinary maximum transaction value.

The maximum is `88_888_800_000_000` atoms, well below signed 64-bit limits. vBank can
use floating values for governance weights or basket scoring where approximation is
acceptable, but transaction amounts must stay integer.

## Trust Model

Trust is not a binary "verified" badge. It is an explainable score composed from signed
attestations:

- reserve evidence;
- settlement history;
- dispute history;
- identity or business checks;
- uptime and responsiveness.

The software shows common-language explanations such as "this maker has strong reserve
evidence but only a short settlement history." The scoring engine never hides the input
signals.

## Actor Rule

A transaction is valid only when the signer is one of:

- an identified person;
- an agent with an identified owner person;
- the VoteBank DAO.

The receiver can show `instant_accepted` once the signature and actor registry check
pass. That status is a receiver UX state, not a claim that every external settlement
rail has finalised.

## PULSE Real-Funds Gate

PULSE markets use the same signed-order and deterministic matching core, but real-funds
submission has an additional readiness gate. A market can accept signed dry-run orders
when chains and assets are known. It must reject real-funds orders unless:

- both assets have real-funds-eligible asset profiles;
- the settlement route has a deployed adapter or escrow contract;
- an audit or formal verification reference is attached;
- chain receipt and confirmation checks are available for release decisions.

This prevents the UI from treating a PULSE offer as safe just because the local order
signature and actor checks are valid.

An order already booked as a signed dry-run stays a dry-run. `submit_real_funds_order`
refuses its order ID even when the gate is ready, and the order ID is the canonical
hash of the order content, so the same content signed again is refused too. To trade
real funds, the maker signs a new order, for example with a new nonce, and submits
it through the gate. An order that is already real-funds may be submitted again
without changing its label.

## Serverless Target

The target architecture avoids privileged hosts:

- order propagation can happen over gossip, DHT, mailbox relays, or Knitweb;
- matching is local and deterministic;
- settlement plans are signed artifacts that any adapter can inspect;
- relays may exist, but they are replaceable caches, not authorities.

## Bluetooth Wire Format (frozen)

`SignedMessage` in `src/bt/bluetooth.py` is the active transport record. The
`bt.bluetooth.v1` wire format below is frozen: `tests/test_bluetooth.py` pins a
golden frame, so any byte change fails CI.

- **Record**: one JSON object with the keys `created_at`, `message_id`,
  `message_type`, `nonce`, `payload`, `protocol`, `public_key`, `sender` and
  `signature`. A receiver may get it without `message_id`, but if the key is present
  it must match. Unknown keys are rejected.
- **Types**: `created_at` is integer seconds, `payload` is an object and the rest are
  strings. `public_key` is 64 and `signature` 128 lowercase hex characters.
- **Signed content**: the six keys `created_at`, `message_type`, `nonce`, `payload`,
  `protocol` and `sender`, as canonical JSON (`canonical_bytes`: sorted keys, no
  whitespace, ASCII escapes, UTF-8). The Ed25519 signature covers exactly these bytes.
- **Sender**: `bt:` plus the first 32 hex characters of SHA-256 over the raw 32-byte
  public key. `verify()` fails if the sender does not match the public key.
- **Message ID**: `record_id("btmsg", unsigned_dict())`, which is `btmsg_` plus the
  first 32 hex characters of SHA-256 over the signed content. It is identical on
  every node.
- **Frame**: `frame()` is the canonical JSON of the whole record. These are the bytes
  sent over BLE or a Pulse relay.
- **Version**: the signed `protocol` value `bt.bluetooth.v<N>` is the schema
  version. A node interprets only the versions it supports (v1). If a message has
  a newer N and a valid envelope signature, the node stores it and relays it
  byte-for-byte, but never interprets it: `verify()` is False, `MessageStore.ingest`
  returns False and the message is listed in `relay_inventory()`. Any other
  `protocol` value is rejected. A newer version may add message types and payload
  schemas. It must keep the keys, types, canonical JSON, signature, sender and ID
  rules above, so that older nodes can still relay it.
- **Ingest limits**: `MessageStore` returns False for an exact duplicate (same
  message ID). It rejects a new message that reuses a nonce this sender used
  recently. It caps each sender at `rate_limit` messages per `rate_window` seconds
  (default 60 per 60 s). Per-sender state is bounded: at most `nonce_capacity`
  nonces per sender and `max_peers` senders, and the sender whose last accepted
  message is oldest is evicted first. Duplicates use no quota. A rate-limited
  message is not remembered, so the sender can send it again in a later window.
- **Clock skew (#79)**: `ingest` rejects a message whose signed `created_at` is
  more than `max_clock_skew` seconds ahead of the clock (`now`, or the store's
  injected clock). The default is `MAX_CLOCK_SKEW`, 300 s, and it is
  configurable (see Clock Skew and Relay Expiry below). The rejected message
  leaves no trace: no nonce, no quota, no log line. A message from the past is
  never refused for its age alone.

## Bluetooth Message Log and Relay Expiry

These rules sit on top of the frozen wire format and do not change it.

- **Log**: with `log_path`, `MessageStore` appends every accepted message as one
  JSONL line holding its exact `frame()` bytes, before it stores the message.
  Duplicates and rejected messages are not logged. `fsync=True` (the default) makes
  each append durable before `ingest` returns. A log has one writer. A failed append
  is rolled back; if that fails too, the store refuses appends until reopened.
- **Restart**: a new store on the same path replays the log in order. It rebuilds
  the same inventories and the same nonce caches and sender order; rate counters
  start empty. A line that is not the last and does not parse, verify or re-frame
  to the same bytes stops the load. Bytes after the last newline are a torn append:
  they are skipped and cut off, so the next append starts on a fresh line.
- **Relay expiry**: a relay-only message (a newer schema version) expires
  `relay_ttl` seconds (default one day) after its signed `created_at`, measured
  with `now` or the injected clock, so every node with the same clock agrees. An
  expired relay leaves `relay_inventory()` and `get()`, and `ingest` refuses it
  again without spending quota. Messages this node can interpret never expire
  from the store; `Gossip` and `Mailbox` stop relaying them by the same rule
  (see Clock Skew and Relay Expiry).
- **Hard maximum**: `relay_ttl` may not exceed `MAX_RELAY_TTL` (seven days). Relay
  and mailbox storage is therefore always garbage-collected, however a node is
  configured.
- **Compaction**: `compact()` drops expired relays and atomically rewrites the log
  with the remaining lines, in order and byte for byte. After a restart from a
  compacted log the nonces of dropped relays are gone; those relays are expired,
  so they are still refused.

## Bluetooth Gossip Fan-out

These rules sit on top of the frozen wire format and do not change it.

- **Seen-set**: `Gossip` (`src/bt/gossip.py`) wraps a `MessageStore`. For each
  neighbour it records the message IDs that neighbour already has, because this
  node sent them or received them from it. `outbox(peer, budget)` is
  `forward_order(budget, exclude=seen)`, so priority classes and
  `FORWARD_QUOTA` (see Forwarding Priority below) apply unchanged. A message
  never goes back to the neighbour it came from, and never twice over one link.
  On a line of n nodes a message crosses each of the n−1 links exactly once.
  Injecting it again causes no forwards, because the store drops it by message
  ID.
- **Hops**: the hop count travels beside the frame, for example as a separate
  BLE value or a relay field. It is never inside the frame, which is signed and
  frozen.
  - A local message starts at 0, and every forward adds 1.
  - A node keeps the lowest count it has seen for a message, and stops
    forwarding it at `max_hops` (default 7).
  - A relay can lie about hops, so the limit only bounds how far honest nodes
    carry a message. Message-ID dedup and the seen-sets are what bound loops and
    amplification.
- **Bounds**: each neighbour has at most `seen_capacity` IDs, and there are at most
  `max_peers` neighbours; the least recently used goes first. Gossip forwards
  nothing older than the store's `relay_ttl`, and it drops seen entries past that
  age, so the TTL never causes a repeat send. Seen-sets and hop counts are kept in
  memory. After a restart a node may send a message once more; the receiver
  drops it by message ID without spending quota.
- **Age**: gossip never refuses a message for its age. `relay_ttl` bounds how
  long it is forwarded, and `max_clock_skew` (#79) bounds how far ahead it may
  be dated. A correctly signed copy of a message the node already holds is
  never refused; it only marks its sender.
- **Forgeries**: a frame the store rejects raises in `receive` and leaves no seen
  entry and no hop count, so it is never forwarded. `tests/test_gossip.py` replays
  the transport-conformance attacks through gossip.

## Clock Skew and Relay Expiry

These rules sit on top of the frozen wire format and do not change it. The
frame carries no TTL, expiry or hop field of its own that a relay could rewrite.

- **Future bound (#79)**: a signed `created_at` more than `max_clock_skew`
  seconds ahead of the local clock is rejected at ingest: `MessageStore.ingest`
  and so gossip and BLE, `Mailbox.deposit`, `reconcile` (`bt sync`) and
  `BtMarket.ingest_envelope` (which, like order expiry, checks only when the
  caller passes `now`). The comparison is on integer seconds only. The default
  is `MAX_CLOCK_SKEW`, 300 s. It is a choice that the owner may adjust.
- **Configuration**: `max_clock_skew` is an argument of `MessageStore` and
  `BtMarket`. If it is not given, the environment variable `BT_MAX_CLOCK_SKEW`
  (whole seconds) is read when the object is built, and then the constant. For
  `bt sync` the flag is `--max-clock-skew`. A value that is not an integer from
  0 to `MAX_RELAY_TTL` is refused with an error; it is never replaced by the
  default. The pure functions `merge` and `reconcile` take the value as an
  argument and never read the environment.
- **The past is not bounded by the skew**: a message of any age is accepted by
  ingest. How long it lives is the TTL's business. `max_age` of `ingest` is an
  opt-in freshness window; it is off by default.
- **Absolute expiry (#87)**: `relay_expired(message, clock, relay_ttl)` is the one
  rule by which a relay stops holding and forwarding a message. It is true
  `relay_ttl` seconds after the signed `created_at`, or when the signed
  `expires_at` of an offer has passed, whichever comes first. `relay_ttl` is at
  most `MAX_RELAY_TTL` (seven days). The expiry is absolute and derived from
  signed content, so every node with the same clock agrees. A per-hop TTL
  decrement is deliberately not used: a relay could rewrite it, like the hop
  count, which is why `max_hops` only bounds how far honest nodes carry a
  message.
- **Bounded retention**: because the future side is bounded, a message is held
  at most `relay_ttl` plus `max_clock_skew` seconds from its arrival, so at most
  `2 × MAX_RELAY_TTL`. Before #79 a relay-only message dated far ahead was never
  past its TTL and was kept and forwarded until that date had come and gone.
- **Where it applies**: `Gossip.outbox` forwards nothing past `relay_expired`.
  `Mailbox` holds no mail past it and collects it on `expire`. The store's
  `relay_inventory` drops a relay-only message by the TTL. `mesh_status` counts
  the same messages as waiting or sent. What the node can interpret stays in
  the store and its log. A log is a grow-only set: `reconcile` applies the
  window to captures as they come in and never to what the log holds.
- **Offers**: `offer` is the only v1 type with a signed expiry (`payload.expires_at`
  as an integer); it is read for interpreted messages only. Other types (records,
  chunks, the receipts and captures that ride in them) have none, and no field a
  relay could add to them changes their relaying.
- **Conformance**: `tests/test_transport_adapters.py` runs one suite against
  every adapter: in-memory, mailbox, BLE over a simulated radio, and log sync.

## Bluetooth Forwarding Priority

These rules sit on top of the frozen wire format and do not change it.

- **Class**: `priority_class()` reads only signed content. A message is critical
  if this node interprets its version and its signed payload holds
  `"priority": "critical"`. Every other message is normal, including any other
  value and every relay-only newer version. A relay cannot add, change or
  remove the tag without breaking the signature, so it cannot upgrade a
  message.
- **Order**: `MessageStore.forward_order(budget)` lists every message the node
  would forward (`inventory()` plus the unexpired `relay_inventory()`) in
  transmit order. Inside a class, the oldest signed `created_at` goes first,
  then the lower message ID. Arrival order plays no part, so two nodes holding
  the same messages pick the same order, and a smaller budget picks a prefix of
  a larger one. `exclude` skips the IDs a peer already has but keeps everything
  else in place, so repeated short contacts with one peer walk the same order.
- **Quota**: classes take turns, critical first, with `FORWARD_QUOTA = (3, 1)`
  slots per round. While both classes are waiting, the k-th normal message is
  sent within the first 4k slots, also when those slots are spread over several
  contacts with `exclude`. A class with nothing waiting gives its slots to the
  other.
- **Scope**: priority changes only transmit order. It never changes
  `verify()`, dedup, the replay cache, rate limits or the log.

## Peer Descriptors and Discovery

These rules sit on top of the frozen wire format and do not change it.

- **Record**: a peer descriptor (`src/bt/descriptor.py`) is an ordinary `capability`
  message. Its payload says who the signing node is and how to reach it. It is
  gossiped, deduplicated, logged and ordered like every other message, so a node
  that knows one bootstrap peer learns that peer's other peers in one sync.
  Older v1 nodes relay it unchanged, because `capability` is already a v1 type.
- **Binding**: `PeerBook.learn` keeps a descriptor only if all of these hold:
  - the envelope verifies;
  - `pubkey` is `{alg: "ed25519", key}` and `key` equals the envelope's `public_key`;
  - `node_id` is the `did:key` of that key.

  The envelope's `sender` is already bound to the same key. Anything else,
  including a valid message signed by another key that names this node, is
  dropped and never offered by `dial_candidates()`. Such a message is still an
  ordinary message: the node stores and relays it, but never dials it.
- **Versions**: a newer signed `created_at` replaces the held descriptor, and the
  lower message ID breaks a tie. `prev` names the previous version's message ID
  for audit. It is not enforced, because gossip may skip versions.
- **Dialing**: `withdrawn` or `offline` takes a node off `dial_candidates()`. So
  does a descriptor older than `DESCRIPTOR_TTL` (one day). A live node re-signs
  before that.
- **Profileless peers**: a node may publish no descriptor. It still relays,
  because a receiver checks each message's author, never the relay that handed
  it over. Every peer has `BASE_TRUST` and the default `MessageStore` limits,
  with or without a descriptor. A descriptor makes a peer dialable and
  attributable; it buys no extra trust or quota.

The fields follow the browser light-node profile of Knitweb/pulse (`web/lightnode.js`,
`docs/LIGHTNODE.md`). `tests/test_descriptor.py` round-trips the pulse Ed25519
profile vector through this mapping and checks that BT derives the same
`did:key`.

| Pulse `node-profile` | BT descriptor | Note |
|---|---|---|
| `node_id` | `node_id` | The same `did:key` (`z6Mk…`) for the same Ed25519 key. |
| `pubkey {alg, key}` | `pubkey {alg, key}` | Only `ed25519`: a BT envelope is Ed25519. A P-256 browser node stays profileless on BT and can still relay. |
| `delegation` | `delegation` | The owner-DID delegation CID, or `null`. Carried as is; BT does not resolve it. |
| `kind`, `platform`, `software`, `status` | same | `platform` holds only `brand` and `platform`. |
| `jobs` | `jobs` | The same job classes, stored sorted. |
| `budget` | `budget` | The same integers (`duty_pct`, `max_threads`). |
| `created_at` (ms) | envelope `created_at` (s) | ms ÷ 1000. It is not repeated in the payload. |
| `prev` (CBOR CID `bafy…`) | `prev` (`btmsg_…`) | The same role. A version chain lives in one network. |
| — | `transports`, `features` | BT only: the addresses to dial, and the protocol features. |
| `type`, `ns`, `version` | `message_type`, `protocol` | `capability` in `bt.bluetooth.v1`. |
| `sig` over canonical CBOR | envelope `signature` over canonical JSON | Each network signs its own encoding; one key can sign both. |
| `channel`, `schedule` | — | Not carried: these are local policy. |

## Bluetooth Mailbox Relay

These rules sit on top of the frozen wire format and do not change it.

- **Addressing**: a `Mailbox` (`src/bt/mailbox.py`) holds mail for a peer that is
  offline. Mail is a verified `bt.bluetooth.v1` message whose signed payload
  names a `recipient`, the field the market beacon's direct messages already
  use. The recipient comes only from signed content, so a relay cannot redirect
  mail. Unaddressed messages, and relay-only newer versions whose payload this
  node never interprets, are refused with ValueError and leave no trace.
- **Replay**: when the recipient reconnects, `replay(recipient, budget)` returns
  its mail in `forward_order`'s transmit order: priority classes, then
  `FORWARD_QUOTA`, then age and message ID. It skips what the recipient's gossip
  seen-set already holds, and marks what it returns there. Neither replay nor
  `Gossip.outbox` then sends that mail to the same peer again, in either order.
  The node sends `frame(message)`, which is the author's exact bytes, and the
  recipient checks the author, never the mailbox. Delivery to the addressee is
  the last hop, so `max_hops` never blocks it.
- **Bounds**: mail is bounded per signed author (`quota`, default 32), per
  recipient (256) and in total (4096). Over a bound the mailbox keeps the oldest
  mail by signed `created_at`, then the lower message ID. For each bound on its
  own, the kept set does not depend on arrival order.
- **Profileless authors**: a peer without a descriptor deposits like any other
  and gets the same default quota. A descriptor buys no extra quota (see Peer
  Descriptors). The quota follows the signed sender, not the link peer that
  handed the message over, because only the sender is authenticated.
- **Expiry**: mail lives while the clock is within `relay_ttl` of its signed
  `created_at`, either way, so a future date cannot stretch the hold, and a
  `deposit` dated more than the store's `max_clock_skew` ahead of the clock is
  refused with ValueError (#79). The TTL is the store's `relay_ttl`, at most
  `MAX_RELAY_TTL`. An offer's signed `expires_at` ends the hold earlier. Mail leaves only by expiry or
  eviction, never by delivery; the seen-set is what stops a second delivery.
  Expiry never touches the store: a message the node can
  interpret stays in its inventory and log.
- **Swapping mailboxes**: two mailboxes holding the same mail replay the same
  frames in the same order. A recipient served by both drops the second copy by
  message ID without spending quota. `tests/test_transport_conformance.py` runs
  the transport-conformance attacks through deposit and replay.
- **Scope**: mail is kept in memory and is not put in the gossip store. A node
  that should also spread the mail by gossip calls `Gossip.receive` as well. The
  recipient's identity at replay is the caller's word, as it is for
  `Gossip.outbox`, so authenticate the link first. Replay uses the seen-set
  keyed by the recipient's `bt:` sender ID, so a node that keys `Gossip` peers
  another way (by BLE address, say) loses the dedup between replay and gossip;
  the recipient then drops the second copy by message ID.

## Bluetooth Log Merge and Replay Order

These rules sit on top of the frozen wire format and do not change it.

- **Set**: a message log, such as the `MessageStore` log one device captured
  offline, is a grow-only set keyed on message ID, the canonical hash of the
  signed content. `merge(*logs)` (`src/bt/merge.py`) is the union by message
  ID. It is idempotent, commutative and associative, so devices may merge in
  any order and any number of times and reach the same set. Nothing is
  removed, so there are no tombstones and nothing to conflict.
- **Checks**: every message must verify as a restart from a log checks it.
  A relay-only newer version is kept unchanged. Anything else raises and
  nothing is merged. `read_log(path)` reads a log the same way, without
  changing the file, and skips a torn last line.
- **One frame per ID**: the message ID covers the signed content, not the
  signature. An author can sign the same content twice, because Ed25519 allows
  more than one valid signature. A store keeps whichever copy arrives first;
  the merge keeps the smaller `frame()`, so its result does not depend on which
  log held which copy.
- **Order**: derived, never stored. The merged messages are sorted by signed
  `created_at`, then by the lower message ID, which is the same as the
  ascending canonical hash. This is `order_key`, the key `forward_order` uses
  inside a priority class. `merged_log(*logs)` writes the sequence as log
  bytes, one `frame()` per line. Every node with the same union writes the
  same bytes, and a `MessageStore` opened on them holds exactly the merged
  messages.
- **No clock, no ingest limits**: the merge reads no clock, and it applies no
  `max_age`, clock-skew bound, rate limit or nonce check. Those guard live
  ingest; in a merge they would make the result depend on the local clock or
  on merge order, and an offline capture may arrive days later. A node takes
  captures in with `reconcile`, which applies the clock bounds. A sender that
  reused a nonce on two devices signed two different messages, and both are
  kept.
- **Capture expiry (#32)**: a node syncs offline captures into the log it
  holds with `reconcile(held, *captures, now=...)`. A captured message the node
  lacks is left out, with the reason `expired capture`, when its signed
  `created_at` is more than `max_age` before `now`; the default is
  `CAPTURE_MAX_AGE`, equal to `MAX_RELAY_TTL` (7 days). Messages already held
  are never checked again or removed, so syncing the same capture twice changes
  nothing. `now` is passed, not read from a clock. `max_future_skew` bounds
  future-dated captures (`future capture`); it defaults to `MAX_CLOCK_SKEW`
  (300 s, #79) and, like `max_age`, is an argument: `reconcile` never reads the
  environment.
- **`bt sync` (#33)**: `bt sync LOG SOURCE...` (`src/bt/sync.py`) runs
  `reconcile` on this node's log and the peer or capture logs. By default, or
  with `--dry-run`, it prints a diff and writes nothing. The diff lists the
  events added, the captures rejected (with the reason), each message ID
  whose kept frame came out of a conflict, the duplicates dropped, whether
  held lines move into replay order, and the SHA-256 of the result. Its text
  depends only on the log contents, `--now`, `--max-age` and
  `--max-clock-skew`, not on paths or source order. `--apply` atomically writes `merged_log` of the result. It
  refuses if the log changed since the plan, and writes nothing when the log
  already holds the result, so applying again is a no-op. Run `--apply` only
  while the node that owns the log is stopped: a log has one writer.
  `--max-clock-skew` sets the future bound for the run. Without it the command
  reads `BT_MAX_CLOCK_SKEW`, and then `MAX_CLOCK_SKEW`; the diff prints the
  value it used.

## Bluetooth LE Transport

These rules sit on top of the frozen wire format and do not change it.

- **Adapter**: `BleTransport` (`src/bt/ble.py`) binds a node's `Gossip` to a
  radio, any `RadioBridge`. A BLE peer is just another gossip link, keyed by
  the radio's address for it, so seen-sets, hops, priority classes and
  `FORWARD_QUOTA` apply unchanged. `step()` drains what arrived, acknowledges
  it, re-offers what was never acknowledged and sends each link its
  `Gossip.outbox`; `run()` repeats that, so relaying needs no user action. A
  node without a profile relays like any other.
- **Identity binding**: with `own_sender` set, `step()` advertises the 16
  digest bytes of its own `bt:` sender ID and reads the same bytes back from a
  peer's advertisement, so that peer is keyed by its `bt:` ID instead of its
  (rotating) address for `Gossip.receive`/`outbox`/`forget` and for `links`.
  Fragment reassembly and acknowledgement retries always stay keyed by the
  physical address, never the identity, so one link cannot complete or spoil
  another's transfer. Binding is unambiguous only: two addresses advertising
  the same ID in one round bind neither, and any earlier binding of either is
  dropped. This is what lets `Mailbox.replay` (keyed by `bt:` ID) and BLE
  gossip share one seen-set, and what lets a bound peer's history survive its
  BLE address rotating. See docs/BLE_MESH_TRANSPORT.md for what proves this
  in simulation and the security and hardware gaps this does not close.
- **Fragments**: a link takes at most `mtu` bytes per write (the negotiated ATT
  MTU minus 3; default 182, at least 64). A frame crosses as fragments with a
  26-byte link header: kind, the first 16 bytes of the frame's SHA-256, hops,
  frame size, index and count. Hops travel in this header, never in the frame.
- **Integrity**: the receiver puts fragments back together per link and frame
  key, checks size and SHA-256, parses the bytes strictly and hands the
  message to `Gossip.receive`, which checks the author's signature. A relay
  never changes a byte. Lost, reordered and duplicated fragments only delay a
  frame; a corrupted or conflicting fragment drops the partial frame.
- **Bounds**: a frame is at most `MAX_FRAME_BYTES` (128 KiB, enough for a
  `chunk` message of `MAX_CHUNK_BYTES` hex data). A larger frame never goes
  out over BLE, and a receiver refuses it from the announced size before
  keeping anything. At most 16 partial frames per link and 64 in all are kept,
  oldest dropped first, each for 60 s after its last fragment.
- **Acknowledgement**: a receiver acknowledges every frame gossip took, new or
  a copy, with kind `0x02` plus the frame key. A message without an
  acknowledgement within `ack_timeout` (30 s) is forgotten in that link's
  seen-set (`Gossip.forget`) and offered again. A lost fragment, a link that
  drops mid-transfer or a rate-limited backlog therefore only delays
  delivery. A forged acknowledgement can only stop retries over that one
  link; a forged advertisement is not bounded that way once identity binding
  is in use (see "Identity binding" above and docs/BLE_MESH_TRANSPORT.md).
- **Clock**: the transport never passes `now` to gossip, so nothing refuses a
  record for waiting hours for a link; the store's `relay_ttl` bounds that
  instead, and the store's `max_clock_skew` refuses one dated ahead of the
  clock (#79). Partial frames and unacknowledged
  sends live in memory; after a restart a node offers its messages again and
  receivers drop the copies by message ID.
- **Radios**: `SimulatedAir` is an in-memory radio with injectable loss,
  duplication, corruption and reordering. `tests/test_ble_conformance.py` runs
  the transport-conformance suite through it, and `tests/test_ble.py` covers
  the link faults and the capture-to-base path. `BleakLinuxBridge`
  (`pip install 'bt[ble]'`) is a BLE central: it connects to peripherals that
  advertise `BLE_SERVICE_UUID`, writes fragments to `BLE_WRITE_UUID` and
  receives them as notifications on `BLE_NOTIFY_UUID`. The peripheral side
  needs a BlueZ GATT server, which node operators provide. Neither has run on
  real devices yet.

## Mesh Status in Plain Words

`bt.status` (#84) tells a user what the mesh is doing without protocol words,
so Low- and Medium-literacy roles can tell whether an order left the device.

- **Counts**: `mesh_status(gossip, own_sender=..., now=..., linked=...)` reads
  the store, gossip seen-sets, `Mailbox`, `PeerBook`, a `reconcile` result and
  `BtMarket.order_mode`. It only reads inventories and seen-sets, never
  `outbox` or `replay`, so checking status never marks a message as sent.
- **Nearby and relays**: `linked` is the link layer's word for who is in reach
  now. A linked peer without a profile counts as nearby. It counts as a relay
  only with a fresh, active descriptor naming a `relay:` transport.
- **Waiting and sealed**: a message of this node waits, and an order stays
  sealed, until some peer's seen-set holds it. Seen-sets live in memory, so
  after a restart an item can count as waiting again until the next contact.
  Only messages inside the relay window (`relay_ttl`) count as waiting or
  sent, because gossip never sends older ones and forgets who had them.
- **Lines**: `MeshStatus.describe(lang)` gives one line per state, the
  connection line first (the badge). Each line has an icon and a text, never
  colour alone, in English and Dutch. No line contains envelope, nonce, DHT,
  signature or ID jargon; `tests/test_mesh_status.py` checks both languages.
- **Browser**: `docs/mesh-status.js` holds the same `describe`, checked against
  Python case by case. Without a node the trade page shows itself as offline,
  with each order signed there sealed and a dry-run.
- **Live feed**: `bt.status_server.StatusServer` answers `GET /status` with the
  last `MeshStatus` the node published, as `to_dict()` JSON. The node computes
  status on its own thread and calls `publish`, so a request never touches the
  store or gossip. It binds to 127.0.0.1, answers only loopback `Host` names,
  sends no CORS headers, allows only GET and HEAD, and with `docs` serves the
  trade page from the same origin. On localhost the page polls the relative
  `status` every 3 seconds; with no answer it falls back to its own offline
  counts. Orders signed in the page stay sealed there: the endpoint is
  read-only. `bt status-demo --docs docs` runs a test node with real gossip,
  profile and mailbox state.
- **Simple view**: a toggle in the top bar, stored in `localStorage`
  (`bt.simple`, `bt.lang`), swaps every `data-plain` label for a plain one in
  English or Dutch from `docs/simple-mode.js` ("Sign Order" becomes "Confirm
  order" / "Order bevestigen"), names devices "you" or "device N" instead of
  showing IDs, and hides the basket, proof and code panels. Expert view is the
  default.

## Non-Goals For This First Version

- No real BT token issuance.
- No custody.
- No production chain transactions.
- No legal claim that BT is regulated, backed, or redeemable.
