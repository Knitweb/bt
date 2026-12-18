from __future__ import annotations

import pytest

from bt.actors import AGENT, PERSON, VOTEBANK_DAO, Actor
from bt.market import BtMarket
from bt.models import SELL, SignedOrder
from bt.p2p import Envelope
from bt.trust import Attestation, SignedAttestation

from .conftest import make_order


def add_trust(market: BtMarket, auditor, subject: str, score: int, now: int) -> None:
    attestation = Attestation(
        issuer=auditor.peer_id,
        subject=subject,
        kind="settlement_history",
        score_delta=score,
        issued_at=now,
        expires_at=now + 1000,
        evidence=f"demo://{subject}",
        note="demo settlement history",
    )
    signed = SignedAttestation.sign(attestation, auditor)
    envelope = Envelope.sign("attestation", signed.to_dict(), auditor, created_at=now, nonce=f"att-{subject}")
    market.ingest_envelope(envelope, now=now)


def test_market_ingests_p2p_orders_and_applies_trust(pair, buyer, seller, auditor):
    market = BtMarket(pair)
    now = 100
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    market.register_actor(Actor("agent:seller", AGENT, seller.peer_id, owner_person_id="person:seller-owner", identified=True))
    add_trust(market, auditor, buyer.peer_id, 60, now)
    add_trust(market, auditor, seller.peer_id, 60, now)

    buy = SignedOrder.sign(
        make_order(buyer, pair, price="100", quantity="1", created_at=101, trust_min=50, nonce="buy"),
        buyer,
    )
    sell = SignedOrder.sign(
        make_order(seller, pair, side=SELL, price="99", quantity="1", created_at=102, trust_min=50, nonce="sell"),
        seller,
    )
    for keypair, signed in ((buyer, buy), (seller, sell)):
        envelope = Envelope.sign("order", signed.to_dict(), keypair, created_at=signed.order.created_at, nonce=signed.order.nonce)
        assert market.ingest_envelope(envelope, now=now)

    trades = market.match(now=103)

    assert len(trades) == 1
    plan = market.settlement_plan(trades[0])
    assert plan.trade_id == trades[0].trade_id
    assert "Settlement route" in plan.explain()


def test_market_blocks_match_when_trust_is_missing(pair, buyer, seller):
    market = BtMarket(pair)
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    market.register_actor(Actor("agent:seller", AGENT, seller.peer_id, owner_person_id="person:seller-owner", identified=True))
    buy = SignedOrder.sign(
        make_order(buyer, pair, price="100", quantity="1", created_at=101, trust_min=50, nonce="buy"),
        buyer,
    )
    sell = SignedOrder.sign(
        make_order(seller, pair, side=SELL, price="99", quantity="1", created_at=102, trust_min=50, nonce="sell"),
        seller,
    )

    market.submit_order(buy)
    market.submit_order(sell)

    assert market.match(now=103) == []


def test_market_rejects_unregistered_actor(pair, buyer):
    market = BtMarket(pair)
    order = SignedOrder.sign(make_order(buyer, pair, nonce="buy"), buyer)

    with pytest.raises(ValueError, match="not registered"):
        market.submit_order(order)


def test_votebank_dao_actor_can_transact(pair, buyer):
    market = BtMarket(pair)
    market.register_actor(Actor("dao:vbank", VOTEBANK_DAO, buyer.peer_id, identified=True))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="dao"), buyer)

    assert market.submit_order(order) == order.order_id


def test_ingest_rejects_envelope_sender_maker_mismatch(pair, buyer, seller):
    # SECURITY regression: a peer may not relay another peer's validly-signed
    # order in an envelope it signed itself. buyer's order, wrapped + signed by
    # seller, has a valid envelope sig AND a valid order sig — but the sender
    # (seller) does not match the order maker (buyer), so it must be refused
    # before it enters the peer store.
    market = BtMarket(pair)
    now = 100
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))

    order = SignedOrder.sign(make_order(buyer, pair, nonce="buy"), buyer)
    forged = Envelope.sign("order", order.to_dict(), seller, created_at=order.order.created_at, nonce="buy")

    with pytest.raises(ValueError, match="sender does not match order maker"):
        market.ingest_envelope(forged, now=now)
    # The forgery never reached the order book.
    assert market.match(now=now + 1) == []


def test_ingest_rejects_attestation_sender_issuer_mismatch(pair, buyer, seller, auditor):
    # Same binding for attestations: only the issuer may relay their own
    # attestation. auditor's attestation wrapped + signed by seller is refused.
    market = BtMarket(pair)
    now = 100
    attestation = Attestation(
        issuer=auditor.peer_id,
        subject=buyer.peer_id,
        kind="settlement_history",
        score_delta=50,
        issued_at=now,
        expires_at=now + 1000,
        evidence=f"demo://{buyer.peer_id}",
        note="demo",
    )
    signed = SignedAttestation.sign(attestation, auditor)
    forged = Envelope.sign("attestation", signed.to_dict(), seller, created_at=now, nonce="att")

    with pytest.raises(ValueError, match="sender does not match attestation issuer"):
        market.ingest_envelope(forged, now=now)
    # The forged attestation never reached the trust book: subject score is unchanged (0).
    assert market.trust_book.score(buyer.peer_id, now=now) == 0


def _owner_less_agent(peer_id: str) -> Actor:
    return Actor("agent:orphan", AGENT, peer_id, owner_person_id="", identified=True)


def _unidentified_person(peer_id: str) -> Actor:
    return Actor("person:anon", PERSON, peer_id, identified=False)


def _unidentified_owned_agent(peer_id: str) -> Actor:
    return Actor("agent:unvetted", AGENT, peer_id, owner_person_id="person:owner", identified=False)


def _unidentified_dao(peer_id: str) -> Actor:
    return Actor("dao:unvetted", VOTEBANK_DAO, peer_id, identified=False)


@pytest.mark.parametrize(
    ("actor_factory", "reason"),
    [
        (None, "not registered"),
        (_owner_less_agent, "not authorised"),
        (_unidentified_person, "not authorised"),
        (_unidentified_owned_agent, "not authorised"),
        (_unidentified_dao, "not authorised"),
    ],
    ids=["unregistered-key", "owner-less-agent", "unidentified-person", "unidentified-owned-agent", "unidentified-dao"],
)
def test_order_path_rejects_unauthorised_actors_with_explicit_reason(pair, buyer, actor_factory, reason):
    market = BtMarket(pair)
    if actor_factory is not None:
        market.register_actor(actor_factory(buyer.peer_id))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="sybil"), buyer)

    assert order.verify()  # the signature is fine; only the actor gate can stop it
    with pytest.raises(ValueError, match=reason):
        market.submit_order(order)
    assert market.orderbook.open_orders() == []


def test_order_path_rejects_owner_less_agent_before_the_order_reaches_the_book(pair, buyer, seller):
    market = BtMarket(pair)
    market.register_actor(_owner_less_agent(buyer.peer_id))
    market.register_actor(Actor("person:seller", PERSON, seller.peer_id, identified=True))
    buy = SignedOrder.sign(make_order(buyer, pair, price="100", quantity="1", nonce="orphan-buy"), buyer)
    sell = SignedOrder.sign(make_order(seller, pair, side=SELL, price="99", quantity="1", nonce="sell"), seller)

    with pytest.raises(ValueError, match="not authorised"):
        market.submit_order(buy)
    market.submit_order(sell)

    # The owner-less agent's crossing order never rests in the book, so nothing can match it.
    assert [entry.order_id for entry in market.orderbook.open_orders()] == [sell.order_id]
    assert market.match(now=103) == []


def test_order_path_rejects_owner_less_agent_order_relayed_through_an_envelope(pair, buyer):
    market = BtMarket(pair)
    market.register_actor(_owner_less_agent(buyer.peer_id))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="orphan-env"), buyer)
    envelope = Envelope.sign("order", order.to_dict(), buyer, created_at=order.order.created_at, nonce="orphan-env")

    with pytest.raises(ValueError, match="not authorised"):
        market.ingest_envelope(envelope, now=101)
    assert market.orderbook.open_orders() == []


@pytest.mark.parametrize(
    "actor_factory",
    [
        lambda peer_id: Actor("person:ok", PERSON, peer_id, identified=True),
        lambda peer_id: Actor("agent:ok", AGENT, peer_id, owner_person_id="person:owner", identified=True),
        lambda peer_id: Actor("dao:vbank", VOTEBANK_DAO, peer_id, identified=True),
    ],
    ids=["identified-person", "owner-linked-agent", "votebank-dao"],
)
def test_order_path_accepts_person_owner_linked_agent_and_dao(pair, buyer, actor_factory):
    market = BtMarket(pair)
    market.register_actor(actor_factory(buyer.peer_id))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="ok"), buyer)

    assert market.submit_order(order) == order.order_id
    assert [entry.order_id for entry in market.orderbook.open_orders()] == [order.order_id]


def test_rejected_envelope_is_not_stored_and_can_be_retried_after_actor_registers(pair, buyer):
    market = BtMarket(pair)
    order = SignedOrder.sign(make_order(buyer, pair, nonce="late-actor"), buyer)
    envelope = Envelope.sign("order", order.to_dict(), buyer, created_at=order.order.created_at, nonce="late-actor")

    with pytest.raises(ValueError, match="not registered"):
        market.ingest_envelope(envelope, now=101)
    assert market.peer_store.messages() == []  # a rejected order must not be recorded as seen

    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    assert market.ingest_envelope(envelope, now=101)
    assert [entry.order_id for entry in market.orderbook.open_orders()] == [order.order_id]


def test_duplicate_envelope_is_ignored_once_accepted(pair, buyer):
    market = BtMarket(pair)
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="dup"), buyer)
    envelope = Envelope.sign("order", order.to_dict(), buyer, created_at=order.order.created_at, nonce="dup")

    assert market.ingest_envelope(envelope, now=101)
    assert not market.ingest_envelope(envelope, now=101)
    assert market.peer_store.messages("order") == [envelope]
    assert [entry.order_id for entry in market.orderbook.open_orders()] == [order.order_id]


def test_envelope_with_expired_order_or_invalid_inner_signature_is_not_stored(pair, buyer):
    market = BtMarket(pair)
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="stale"), buyer)
    expired = Envelope.sign("order", order.to_dict(), buyer, created_at=order.order.created_at, nonce="stale")
    forged_payload = order.to_dict()
    forged_payload["signature"] = forged_payload["signature"][:-1] + ("0" if forged_payload["signature"][-1] != "0" else "1")
    forged = Envelope.sign("order", forged_payload, buyer, created_at=order.order.created_at, nonce="forged")

    with pytest.raises(ValueError, match="expired"):
        market.ingest_envelope(expired, now=order.order.expires_at)
    with pytest.raises(ValueError, match="order signature is invalid"):
        market.ingest_envelope(forged, now=101)

    assert market.peer_store.messages() == []
    assert market.orderbook.open_orders() == []
    # The same expired envelope is still refused with its real reason, not silently deduplicated.
    with pytest.raises(ValueError, match="expired"):
        market.ingest_envelope(expired, now=order.order.expires_at)


def test_envelope_with_invalid_signature_is_refused_and_not_stored(pair, buyer, seller):
    market = BtMarket(pair)
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    order = SignedOrder.sign(make_order(buyer, pair, nonce="bad-env"), buyer)
    envelope = Envelope.sign("order", order.to_dict(), buyer, created_at=order.order.created_at, nonce="bad-env")
    unsigned_edit = {key: value for key, value in envelope.to_dict().items() if key != "envelope_id"}
    tampered = Envelope.from_dict({**unsigned_edit, "nonce": "other"})

    with pytest.raises(ValueError, match="envelope signature is invalid"):
        market.ingest_envelope(tampered, now=101)
    assert market.peer_store.messages() == []


def test_rejected_attestation_envelope_is_not_stored(pair, buyer, auditor):
    market = BtMarket(pair)
    attestation = Attestation(
        issuer=auditor.peer_id,
        subject=buyer.peer_id,
        kind="settlement_history",
        score_delta=50,
        issued_at=100,
        expires_at=200,
        evidence="demo://expired",
        note="demo",
    )
    envelope = Envelope.sign("attestation", SignedAttestation.sign(attestation, auditor).to_dict(), auditor, created_at=100, nonce="att")

    with pytest.raises(ValueError, match="expired"):
        market.ingest_envelope(envelope, now=200)
    assert market.peer_store.messages() == []
    assert market.trust_book.score(buyer.peer_id, now=150) == 0
    assert market.ingest_envelope(envelope, now=150)  # still acceptable while the attestation is live
    assert market.trust_book.score(buyer.peer_id, now=150) == 50


def test_a_replayed_order_after_its_fill_does_not_fill_again(pair, buyer, seller):
    """#32 duplicate-fill: re-injecting a filled order, by envelope or directly, restores no quantity."""
    market = BtMarket(pair)
    for name, key in (("buyer", buyer), ("seller", seller)):
        market.register_actor(Actor(f"person:{name}", PERSON, key.peer_id, identified=True))
    envelopes = []
    for key, side, nonce in ((buyer, "buy", "fill-buy"), (seller, SELL, "fill-sell")):
        signed = SignedOrder.sign(make_order(key, pair, side=side, price="100", quantity="1", created_at=101, nonce=nonce), key)
        envelopes.append(Envelope.sign("order", signed.to_dict(), key, created_at=101, nonce=nonce))
        assert market.ingest_envelope(envelopes[-1], now=102)
    assert len(market.match(now=103)) == 1

    for envelope in envelopes:
        assert not market.ingest_envelope(envelope, now=104)
        market.submit_order(SignedOrder.from_dict(envelope.payload), now=104)
    assert market.match(now=105) == []
    assert market.orderbook.open_orders() == []
