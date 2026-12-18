# BT — Bluetooth Knit Transport

BT is the short-range Bluetooth P2P transport for signed Knitweb records and
immutable artifacts. It carries records between nearby peers without assuming
an internet relay, while preserving byte identity and signatures end to end.

The historical signed-order DEX prototype remains in this repository for
compatibility and research only. **New token-market and Base settlement work is
owned by Vank.** BT never matches orders, stores wallet keys, or moves funds.
The goal is a market that is as decentralized as possible while still giving users
plain-language trust signals before they trade.

This repository starts from a current DEX architecture review instead of copying
today's default AMM pattern. The short finding is that most high-volume "DEX" venues
are not true peer-to-peer networks. They are usually peer-to-pool smart contracts,
chain-level order books, appchain order books, or intent/RFQ systems with solver
infrastructure. BT therefore uses:

- signed, portable orders;
- integer transaction amounts with 8-decimal fixed-point atoms;
- deterministic local matching;
- P2P message envelopes that can be gossiped without a central API;
- authorised actors: identified people, agents with owner persons, and the VoteBank DAO;
- human-readable trust explanations;
- settlement plans that separate non-custodial crypto locks from anchor-currency
  payment proofs.

BT's active protocol is `bt.bluetooth.v1`: capability advertisements, inventory,
want/record exchange and payload chunks are signed, replay-safe messages. A
node can publish a signed peer descriptor (a `capability` message), so a new
node that knows one bootstrap peer learns that peer's other verified peers;
profileless nodes still relay. A mailbox relay holds signed, addressed messages
for an offline peer and replays them, unchanged, when it reconnects. Message
logs captured offline on several devices merge by message ID without
conflicts, into one order that every node derives. Over Bluetooth LE, a
transport adapter fragments each frame to the link's MTU, checks the
reassembled bytes and treats every BLE peer as one more gossip link. The
optional `bt[ble]` extra supplies a BLE central; a BlueZ GATT backend is
required by node operators for real peripheral serving. A signed `created_at`
more than `MAX_CLOCK_SKEW` (300 s, configurable) ahead of the clock is rejected
at ingest, and a relay stops forwarding a message a bounded time after it was
signed (at most `MAX_RELAY_TTL`, seven days), so a date far in the future cannot
keep a message in circulation.

## Local Market Beacon

`bt.market-beacon.v1` is an IRC-shaped discovery protocol for nearby AR
participants. A local beacon accepts only signed, short-lived records for
`#near/<zone-cid-fragment>`, `#market/PLS`, and `#game/<game>`. The zone CID is
an explicit opt-in label; no GPS coordinate is part of the protocol. Presence
expires after 90 seconds and offer metadata after 15 minutes. A DM is a consent
handoff (`dm-invite` → `dm-accept` → opaque `dm-ciphertext`), not public chat.

The browser client is a Web Bluetooth central and therefore needs a nearby
BlueZ/GATT market-beacon peripheral; it cannot advertise a browser tab as a
BLE peripheral. The beacon stores no keys, no custody balances and does not
match or settle a trade. Vank owns the local PLS price quote and any later
settlement workflow.

## Gither verification and memory intake

BT can be used without Gither, but a node that wants durable, provenance-bound
memory exports BT records to Gither. Gither independently verifies the BT v1
Ed25519 envelope, stores a `bt.signed-message.v1` record in its local CAS and
can then project the record into its PostgreSQL, graph and vector adapters.
For an artifact it verifies both the SHA-256 payload CID and byte length before
storing metadata separately from the raw bytes.

```bash
bt bluetooth-demo > /tmp/bt-message.json
gither import-bt-message --record /tmp/bt-message.json --cas .gither/bt-memory
```

This is an audit/memory path only. It never turns a BT sighting into a trade,
wallet action, reputation fact or Pulse settlement. A later Pulse anchor still
requires a valid Gither-signed receipt bound to the applicable index root.

Numeric data travels as a signed manifest plus immutable bytes. Integer and
Vank fixed-point (`vfloat`) data are canonical-safe; raw IEEE-754 files may be
carried only as payload bytes with explicit schema and encoding metadata.

## Research

- `docs/DEX_RESEARCH.md` explains the top-100 DEX snapshot and classification.
- `docs/INTEGER_TRANSACTIONS.md` explains the integer base and actor transaction policy.
- `docs/BASKET_POLICY.md` explains the anchor-currency plus trade, crypto, and commodity basket.
- `docs/FORMAL_SPEC.md` defines the current protocol invariants.
- `docs/ACADEMIC_ROADMAP.md` lists the research work needed before production claims.
- `docs/PULSE_READINESS.md` explains what is still blocking real PULSE trading.
- `docs/DECENTRALIZED_MARKET_CORRECTNESS.md` defines the next correctness and UX targets.
- `docs/SOVEREIGN_DISTRIBUTION.md` explains how BT survives loss of GitHub as a platform.
- `docs/SOVEREIGN_RELEASE_CHECKLIST.md` lists what a release must pass before it counts as sovereign-distributable.
- `docs/BLE_MESH_TRANSPORT.md` explains the BLE mesh transport's identity binding and states plainly what still needs real BLE hardware to verify.
- `docs/memorials/` preserves Wayback front-page memorials for Intersango, Cryptsy,
  and Mt. Gox as design warnings against custodial exchange failure modes.
- `docs/legacy/` reconstructs the older EURBT exchange design from recovered
  screenshots and documents, then maps its deal flow into BT's non-custodial direction.
- `data/dex_top100_2026-06-21.json` stores the generated top-100 matrix.

## Website

GitHub Pages serves the browser DEX from `docs/`.

Expected public URL after Pages deployment:

```text
https://knitweb.github.io/bt/
```

Data source: DeFiLlama DEX overview snapshot from `https://api.llama.fi/overview/dexs`.

## Development

```bash
python -m pip install -e .
python -m pytest -q
bt demo
bt pulse-demo
bt status-demo --docs docs   # test node: trade page and live status on http://127.0.0.1:8790/
bt sync --dry-run node.jsonl peer.jsonl   # diff of a log reconciliation (the default); --apply writes it
python scripts/make_source_bundle.py
git bundle verify dist/bt-<commit>.bundle
```

## Legacy DEX position

The modules under `src/bt/` still expose the former DEX API and tests so existing
research artifacts remain reproducible. They are not the active market roadmap.
Vank is the sole owner of verified token listings, matching and Base settlement.

## Design Position

Strictly true P2P means that peers can discover, negotiate, verify, and settle without
a privileged website, matching server, solver API, or custodial operator. A blockchain
or validator network can still be part of settlement, but the user-facing market should
not depend on one host.

BT starts with signed order gossip plus deterministic local state. Future settlement
adapters can settle matched trades through Knitweb records, Bitcoin-style HTLCs, or
other verified networks without changing the order format.

The project should also be distributed as signed Git commits, source bundles, and
non-GitHub mirrors. A GitHub URL is a public convenience route, not the canonical
identity of a BT release.
