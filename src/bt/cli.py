"""Command line entrypoint."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Callable

from .actors import Actor, AGENT, PERSON, VOTEBANK_DAO
from .basket import bt_genesis_spec
from .chains import BT_ON_KNITWEB, PULSE
from .keys import Keypair
from .market import BtMarket
from .models import BUY, SELL, Asset, Order, Pair, SignedOrder
from .p2p import Envelope
from .readiness import REAL_FUNDS, SIGNED_DRY_RUN
from .trust import Attestation, SignedAttestation
from .bluetooth import (
    CLOCK_SKEW_ENV, MAX_CLOCK_SKEW, MessageStore, SignedMessage, bluetooth_peer_id, clock_skew,
)
from .descriptor import PeerBook, PeerDescriptor
from .gossip import Gossip
from .mailbox import Mailbox
from .merge import CAPTURE_MAX_AGE
from . import sync as log_sync
from .status import MeshStatus, mesh_status
from .status_server import DEFAULT_PORT, StatusServer


def build_demo() -> dict[str, object]:
    now = 1_750_000_000
    buyer = Keypair.generate()
    seller = Keypair.generate()
    auditor = Keypair.generate()
    votebank = Keypair.generate()

    btc = Asset("BTC", "bitcoin", decimals=8)
    bt = Asset("BT", "ethereum", address="demo:bt", decimals=8)
    pair = Pair(btc, bt)
    market = BtMarket(pair)
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    market.register_actor(Actor("agent:seller", AGENT, seller.peer_id, owner_person_id="person:seller-owner", identified=True))
    market.register_actor(Actor("dao:vbank", VOTEBANK_DAO, votebank.peer_id, identified=True))
    basket = bt_genesis_spec(votebank, market.actor_registry, now)

    for subject, note in (
        (buyer.peer_id, "buyer has completed small anchor-currency settlements before"),
        (seller.peer_id, "seller published recent reserve evidence for BTC liquidity"),
    ):
        attestation = Attestation(
            issuer=auditor.peer_id,
            subject=subject,
            kind="settlement_history",
            score_delta=60,
            issued_at=now,
            expires_at=now + 86_400,
            evidence=f"demo://{subject}",
            note=note,
        )
        signed = SignedAttestation.sign(attestation, auditor)
        envelope = Envelope.sign("attestation", signed.to_dict(), auditor, created_at=now, nonce=f"att-{subject}")
        market.ingest_envelope(envelope, now=now)

    buy_order = Order.from_human(
        maker=buyer.peer_id,
        pair=pair,
        side=BUY,
        price="61000",
        quantity="0.05",
        min_quantity="0.01",
        trust_min=50,
        created_at=now + 1,
        expires_at=now + 3600,
        nonce="buyer-1",
    )
    sell_order = Order.from_human(
        maker=seller.peer_id,
        pair=pair,
        side=SELL,
        price="60950",
        quantity="0.03",
        min_quantity="0.01",
        trust_min=50,
        created_at=now + 2,
        expires_at=now + 3600,
        nonce="seller-1",
    )
    for keypair, order in ((buyer, buy_order), (seller, sell_order)):
        signed = SignedOrder.sign(order, keypair)
        envelope = Envelope.sign("order", signed.to_dict(), keypair, created_at=order.created_at, nonce=order.nonce)
        market.ingest_envelope(envelope, now=now)

    trades = market.match(now=now + 3)
    plans = [market.settlement_plan(trade).to_dict() for trade in trades]
    return {
        "pair": pair.symbol,
        "basket": basket.spec.to_dict(),
        "basket_explanation": basket.spec.explain(),
        "trades": [trade.to_dict() for trade in trades],
        "settlement_plans": plans,
        "buyer_trust": market.explain_peer(buyer.peer_id, now=now + 3),
        "seller_trust": market.explain_peer(seller.peer_id, now=now + 3),
    }


def build_pulse_demo() -> dict[str, object]:
    now = 1_750_000_000
    buyer = Keypair.generate()
    seller = Keypair.generate()
    auditor = Keypair.generate()
    pair = Pair(PULSE, BT_ON_KNITWEB)
    market = BtMarket(pair)
    market.register_actor(Actor("person:pulse-buyer", PERSON, buyer.peer_id, identified=True))
    market.register_actor(Actor("person:pulse-seller", PERSON, seller.peer_id, identified=True))

    for subject, note in (
        (buyer.peer_id, "buyer has prior Knitweb settlement evidence"),
        (seller.peer_id, "seller controls the PULSE offer key and has no open disputes"),
    ):
        attestation = Attestation(
            issuer=auditor.peer_id,
            subject=subject,
            kind="settlement_history",
            score_delta=75,
            issued_at=now,
            expires_at=now + 86_400,
            evidence=f"pulse-demo://{subject}",
            note=note,
        )
        market.submit_attestation(SignedAttestation.sign(attestation, auditor), now=now)

    buy_order = Order.from_human(
        maker=buyer.peer_id,
        pair=pair,
        side=BUY,
        price="1.01",
        quantity="500",
        min_quantity="25",
        trust_min=70,
        created_at=now + 1,
        expires_at=now + 3600,
        nonce="pulse-buyer-1",
        settlement="knitweb-escrow",
    )
    sell_order = Order.from_human(
        maker=seller.peer_id,
        pair=pair,
        side=SELL,
        price="1.00",
        quantity="250",
        min_quantity="25",
        trust_min=70,
        created_at=now + 2,
        expires_at=now + 3600,
        nonce="pulse-seller-1",
        settlement="knitweb-escrow",
    )
    for keypair, order in ((buyer, buy_order), (seller, sell_order)):
        market.submit_order(SignedOrder.sign(order, keypair), now=now)

    trades = market.match(now=now + 3)
    plans = [market.settlement_plan(trade).to_dict() for trade in trades]
    dry_run = market.readiness_report(mode=SIGNED_DRY_RUN)
    real_funds = market.readiness_report(mode=REAL_FUNDS)
    return {
        "pair": pair.symbol,
        "dry_run_readiness": dry_run.to_dict(),
        "real_funds_readiness": real_funds.to_dict(),
        "trades": [trade.to_dict() for trade in trades],
        "settlement_plans": plans,
        "buyer_trust": market.explain_peer(buyer.peer_id, now=now + 3),
        "seller_trust": market.explain_peer(seller.peer_id, now=now + 3),
    }


def build_status_demo(now: int | None = None) -> Callable[[int], MeshStatus]:
    """A small test node with real transport state; returns ``status(now)`` for it.

    Two devices are in reach, one of them a relay with a fresh profile. This
    node shares its own profile, has passed one dry-run order on to the relay
    and keeps mail for a device that is offline.
    """
    now = int(time.time()) if now is None else now
    me, relay, phone, offline = (Keypair.generate() for _ in range(4))
    gossip = Gossip(MessageStore(clock=lambda: now))
    book = PeerBook(clock=lambda: now)

    def profile(key: Keypair, transports: tuple[str, ...]) -> SignedMessage:
        return PeerDescriptor.for_key(
            key, kind="bt-node", platform={}, jobs=("relay",), budget={}, software="bt/0.1.0",
            created_at=now, transports=transports,
        ).sign(key)

    book.learn(profile(relay, ("relay:https://relay.example/",)))
    order = SignedMessage.sign("record", {"cid": "sha256:demo-order"}, me, created_at=now, nonce="demo-order")
    for message in (profile(me, ()), order):
        gossip.receive(message, now=now)
    relay_id = bluetooth_peer_id(relay.public_hex)
    gossip.outbox(relay_id, now=now)
    mailbox = Mailbox(gossip)
    mailbox.deposit(SignedMessage.sign(
        "dm-ciphertext", {"ciphertext_cid": "cid:demo", "recipient": bluetooth_peer_id(offline.public_hex)},
        phone, created_at=now, nonce="demo-mail",
    ), now=now)
    linked = (relay_id, bluetooth_peer_id(phone.public_hex))
    orders = {order.message_id: "demo-order"}

    def status(at: int) -> MeshStatus:
        return mesh_status(
            gossip, own_sender=bluetooth_peer_id(me.public_hex), now=at, linked=linked,
            peer_book=book, mailbox=mailbox, orders=orders,
        )

    return status


def serve_status_demo(port: int, docs: str | None, interval: float = 2.0) -> int:
    status = build_status_demo()
    server = StatusServer(port=port, docs=docs)
    server.publish(status(int(time.time())))
    server.start()
    print(f"bt test node status: {server.url}status" + (f"  page: {server.url}" if docs else ""), flush=True)
    try:
        while True:
            time.sleep(interval)
            server.publish(status(int(time.time())))
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


def run_sync(
    log: str, sources: list[str], *, now: int | None, max_age: int, apply: bool, max_clock_skew: int | None = None,
) -> int:
    """``bt sync``: print the diff; write the reconciled log only with ``apply``."""
    now = int(time.time()) if now is None else now
    try:
        plan = log_sync.plan(log, sources, now=now, max_age=max_age, max_clock_skew=clock_skew(max_clock_skew))
        print(log_sync.render(plan), end="")
        if not apply:
            print("dry run: nothing written; --apply writes this result")
        elif log_sync.apply(log, plan):
            print("applied")
        else:
            print("applied: nothing to write")
    except (OSError, ValueError) as exc:
        print(f"bt sync: refused: {exc}", file=sys.stderr)
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bt")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("demo", help="run a local signed-order DEX demo")
    sub.add_parser("pulse-demo", help="run a Knitweb PULSE signed-order safety demo")
    sub.add_parser("bluetooth-demo", help="emit a signed BT Bluetooth capability record")
    status_demo = sub.add_parser("status-demo", help="run a test node that serves its plain-language status on 127.0.0.1")
    status_demo.add_argument("--port", type=int, default=DEFAULT_PORT)
    status_demo.add_argument("--docs", help="also serve the trade page from this directory, on the same origin")
    sync = sub.add_parser(
        "sync", help="reconcile this node's message log with peer or capture logs; a dry run unless --apply",
    )
    sync.add_argument("log", help="this node's message log; written only with --apply, while the node is stopped")
    sync.add_argument("sources", nargs="+", help="peer or capture message logs to take in")
    sync.add_argument("--now", type=int, help="reference time for capture expiry, in Unix seconds (default: the clock)")
    sync.add_argument("--max-age", type=int, default=CAPTURE_MAX_AGE, help="oldest capture to take in, in seconds")
    sync.add_argument(
        "--max-clock-skew", type=int,
        help=f"furthest a capture may be dated ahead of --now, in seconds (default: ${CLOCK_SKEW_ENV}, else {MAX_CLOCK_SKEW})",
    )
    mode = sync.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the diff and write nothing (the default)")
    mode.add_argument("--apply", action="store_true", help="print the diff, then write the reconciled log")
    args = parser.parse_args(argv)
    if args.command == "sync":
        return run_sync(
            args.log, args.sources, now=args.now, max_age=args.max_age, apply=args.apply, max_clock_skew=args.max_clock_skew,
        )
    if args.command == "demo":
        print(json.dumps(build_demo(), indent=2, sort_keys=True))
        return 0
    if args.command == "pulse-demo":
        print(json.dumps(build_pulse_demo(), indent=2, sort_keys=True))
        return 0
    if args.command == "bluetooth-demo":
        key = Keypair.generate()
        message = SignedMessage.sign("capability", {"features": ["artifact-v1", "vank-local-market-v1"]}, key, created_at=1_750_000_000, nonce="demo")
        print(json.dumps(message.to_dict(), indent=2, sort_keys=True))
        return 0
    if args.command == "status-demo":
        return serve_status_demo(args.port, args.docs)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
