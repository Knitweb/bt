"""I9 real-funds readiness gate, exhaustively (#107).

Every combination of the readiness conditions is built on test networks, and an
order is pushed through every entry point that puts it in the order book. The
expected blockers come from an independent restatement of FORMAL_SPEC I9 and
ARCHITECTURE "PULSE Real-Funds Gate", not from ``readiness.py``.

Only test networks, generated keys and in-memory markets are used: no endpoint
is called and no funds exist.
"""

from __future__ import annotations

import dataclasses
import inspect
import itertools

import pytest

from bt import chains
from bt.actors import PERSON, Actor
from bt.chains import KNITWEB, PULSE, AssetProfile, asset_key
from bt.keys import Keypair
from bt.market import BtMarket
from bt.models import BUY, Asset, Order, Pair, SignedOrder
from bt.p2p import Envelope
from bt.readiness import REAL_FUNDS, SIGNED_DRY_RUN

LOCKS = {"lock-a": True, "lock-b": True, "nolock": False}
"""Registered test networks and whether each supports contract locks."""
NETWORKS = (*LOCKS, "offnet")
"""``offnet`` is never registered."""
PROFILES = ("eligible", "ineligible", "missing", "wrong-decimals")

GOOD_CONTRACT = "knitweb:escrow:prod-1"
GOOD_AUDIT = "audit://example/report-1"
GOOD_RECEIPTS = "receipts://knitweb/confirmations-12"
CONTRACTS = (GOOD_CONTRACT, "", "   ", "demo:escrow", "DEMO:escrow", " demo:escrow")
AUDITS = (GOOD_AUDIT, "", " \n", None)
RECEIPTS = (GOOD_RECEIPTS, "", "\t", None)

MAKER = Keypair.from_private_hex("00" * 31 + "07")


def _asset(side: str, network: str, profile: str) -> Asset:
    return Asset(f"{side}{profile[:3].upper()}", network, address=f"{network}:{side}:{profile}", decimals=8)


@pytest.fixture
def test_networks(monkeypatch):
    for network, locks in LOCKS.items():
        profile = dataclasses.replace(chains.CHAIN_PROFILES[KNITWEB], key=network, supports_contract_locks=locks)
        monkeypatch.setitem(chains.CHAIN_PROFILES, network, profile)
    for side, network in itertools.product("BQ", NETWORKS):
        for kind, registered in (
            ("eligible", True),
            ("ineligible", False),
            ("wrong-decimals", True),
        ):
            asset = _asset(side, network, kind)
            declared = dataclasses.replace(asset, decimals=6) if kind == "wrong-decimals" else asset
            monkeypatch.setitem(
                chains.ASSET_PROFILES,
                asset_key(asset),
                AssetProfile(asset=declared, real_funds_eligible=registered, grade="test", note="test fixture"),
            )


def _expected_blockers(base: tuple[str, str], quote: tuple[str, str], contract, audit, receipts) -> set[str]:
    """The I9 preconditions, restated: each one that fails is a blocker."""
    expected = set()
    for side, (network, profile) in (("base", base), ("quote", quote)):
        if network not in LOCKS:
            expected.add(f"{side}_chain_supported")
        if profile in ("missing", "wrong-decimals"):
            expected.add(f"{side}_asset_profile")
        elif profile == "ineligible":
            expected.add(f"{side}_asset_real_funds")
    if not (base[0] == quote[0] and LOCKS.get(base[0], False)):
        expected.add("settlement_route")
    if contract != GOOD_CONTRACT:
        expected.add("settlement_contract")
    if audit != GOOD_AUDIT:
        expected.add("audit_reference")
    if receipts != GOOD_RECEIPTS:
        expected.add("receipt_checks")
    return expected


def _market(pair: Pair) -> tuple[BtMarket, SignedOrder]:
    market = BtMarket(pair)
    market.register_actor(Actor("person:maker", PERSON, MAKER.peer_id, identified=True))
    order = Order.from_human(
        maker=MAKER.peer_id, pair=pair, side=BUY, price="1", quantity="10", created_at=100, expires_at=200, nonce="i9"
    )
    return market, SignedOrder.sign(order, MAKER)


SIDES = list(itertools.product(NETWORKS, PROFILES))


@pytest.mark.parametrize("base", SIDES, ids="-".join)
def test_i9_every_combination_of_conditions_is_refused_iff_a_blocker_is_active(test_networks, base):
    """4 networks x 4 profiles per side, x 6 x 4 x 4 evidence values: 24,576 combinations."""
    for quote in SIDES:
        market, order = _market(Pair(_asset("B", *base), _asset("Q", *quote)))
        for contract, audit, receipts in itertools.product(CONTRACTS, AUDITS, RECEIPTS):
            evidence = {"settlement_contract": contract, "audit_reference": audit, "receipt_checks": receipts}
            expected = _expected_blockers(base, quote, contract, audit, receipts)

            report = market.readiness_report(mode=REAL_FUNDS, **evidence)
            assert {check.code for check in report.blockers} == expected
            assert report.real_funds_ready is not expected
            for check in report.blockers:  # the reason names what is missing
                if check.code in {"settlement_contract", "audit_reference", "receipt_checks"}:
                    assert check.message.startswith("No ")

            if expected:
                with pytest.raises(ValueError) as refused:
                    market.submit_real_funds_order(order, **evidence, now=101)
                assert str(refused.value) == report.explain()
                assert report.blockers[0].message in str(refused.value)
                assert market.orderbook._entries == {}
                assert market.order_mode(order.order_id) == SIGNED_DRY_RUN
            else:
                fresh, same = _market(market.pair)
                assert fresh.submit_real_funds_order(same, **evidence, now=101) == same.order_id
                assert fresh.order_mode(same.order_id) == REAL_FUNDS


def _via_submit_order(market: BtMarket, order: SignedOrder) -> None:
    market.submit_order(order, now=101)


def _via_envelope(market: BtMarket, order: SignedOrder) -> None:
    market.ingest_envelope(Envelope.sign("order", order.to_dict(), MAKER, created_at=100, nonce="i9"), now=101)


def _via_order_book(market: BtMarket, order: SignedOrder) -> None:
    market.orderbook.add(order, now=101)


ENTRIES = pytest.mark.parametrize(
    "entry", [_via_submit_order, _via_envelope, _via_order_book], ids=["submit_order", "ingest_envelope", "orderbook.add"],
)


@ENTRIES
def test_i9_other_entry_points_accept_only_dry_run_orders(test_networks, entry):
    """No other way into the book labels an order real-funds, and the gate never relabels it later."""
    evidence = {"settlement_contract": GOOD_CONTRACT, "audit_reference": GOOD_AUDIT, "receipt_checks": GOOD_RECEIPTS}
    for base, quote in itertools.product(SIDES, SIDES):
        market, order = _market(Pair(_asset("B", *base), _asset("Q", *quote)))
        entry(market, order)
        assert [held.order_id for held in market.orderbook.open_orders()] == [order.order_id]
        assert market.order_mode(order.order_id) == SIGNED_DRY_RUN

        if _expected_blockers(base, quote, GOOD_CONTRACT, GOOD_AUDIT, GOOD_RECEIPTS):
            with pytest.raises(ValueError, match="not ready"):
                market.submit_real_funds_order(order, **evidence, now=101)
            assert market.order_mode(order.order_id) == SIGNED_DRY_RUN
        else:
            with pytest.raises(ValueError, match="already booked as a signed dry-run"):
                market.submit_real_funds_order(order, **evidence, now=101)
            assert market.order_mode(order.order_id) == SIGNED_DRY_RUN


READY_EVIDENCE = {"settlement_contract": GOOD_CONTRACT, "audit_reference": GOOD_AUDIT, "receipt_checks": GOOD_RECEIPTS}


def _ready_market() -> tuple[BtMarket, SignedOrder]:
    market, order = _market(Pair(_asset("B", "lock-a", "eligible"), _asset("Q", "lock-a", "eligible")))
    assert market.readiness_report(mode=REAL_FUNDS, **READY_EVIDENCE).real_funds_ready
    return market, order


@ENTRIES
def test_i9_a_dry_run_order_is_never_relabelled_real_funds(test_networks, entry):
    """Owner decision on #134: the same order ID or the same content signed again is refused; the label stays."""
    market, order = _ready_market()
    entry(market, order)
    same_content = SignedOrder.sign(Order.from_dict(order.order.to_dict()), MAKER)
    for attempt in (order, same_content):
        assert attempt.order_id == order.order_id
        with pytest.raises(ValueError, match="already booked as a signed dry-run"):
            market.submit_real_funds_order(attempt, **READY_EVIDENCE, now=101)
        assert market.order_mode(order.order_id) == SIGNED_DRY_RUN
    assert [held.order_id for held in market.orderbook.open_orders()] == [order.order_id]


@ENTRIES
def test_i9_a_newly_signed_order_with_identical_terms_goes_through_the_gate(test_networks, entry):
    """Same maker, pair, side, price and quantity, but a new nonce: a new order ID, so the gate decides normally."""
    market, order = _ready_market()
    entry(market, order)
    fresh = SignedOrder.sign(dataclasses.replace(order.order, nonce="i9-real"), MAKER)
    assert fresh.order_id != order.order_id
    assert market.submit_real_funds_order(fresh, **READY_EVIDENCE, now=101) == fresh.order_id
    assert market.order_mode(fresh.order_id) == REAL_FUNDS
    assert market.order_mode(order.order_id) == SIGNED_DRY_RUN
    assert market.submit_real_funds_order(fresh, **READY_EVIDENCE, now=101) == fresh.order_id  # resubmitting stays real-funds
    assert market.order_mode(fresh.order_id) == REAL_FUNDS


def test_i9_a_ready_market_refuses_an_order_it_does_not_accept_as_dry_run(test_networks):
    """The gate runs first; an order that submit_order refuses is not labelled real-funds either."""
    evidence = {"settlement_contract": GOOD_CONTRACT, "audit_reference": GOOD_AUDIT, "receipt_checks": GOOD_RECEIPTS}
    ready = Pair(_asset("B", "lock-a", "eligible"), _asset("Q", "lock-a", "eligible"))
    market, _ = _market(ready)
    assert market.readiness_report(mode=REAL_FUNDS, **evidence).real_funds_ready

    _, other_pair = _market(Pair(_asset("B", "lock-a", "eligible"), _asset("Q", "lock-a", "ineligible")))
    with pytest.raises(ValueError, match="does not match book"):
        market.submit_real_funds_order(other_pair, **evidence, now=101)

    stranger = Keypair.from_private_hex("00" * 31 + "08")
    unregistered = SignedOrder.sign(
        Order.from_human(maker=stranger.peer_id, pair=ready, side=BUY, price="1", quantity="1", created_at=100, expires_at=200, nonce="x"),
        stranger,
    )
    with pytest.raises(ValueError, match="not registered"):
        market.submit_real_funds_order(unregistered, **evidence, now=101)

    assert market.orderbook._entries == {}
    assert {market.order_mode(order.order_id) for order in (other_pair, unregistered)} == {SIGNED_DRY_RUN}


def test_i9_real_funds_evidence_cannot_be_left_out():
    """Each piece of evidence is a required keyword: forgetting one fails before any check."""
    parameters = inspect.signature(BtMarket.submit_real_funds_order).parameters
    for name in ("settlement_contract", "audit_reference", "receipt_checks"):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is inspect.Parameter.empty


def test_i9_dry_run_readiness_is_labelled_and_never_real_funds_ready(test_networks):
    for base, quote in itertools.product(SIDES, SIDES):
        market, _ = _market(Pair(_asset("B", *base), _asset("Q", *quote)))
        report = market.readiness_report(
            settlement_contract=GOOD_CONTRACT, audit_reference=GOOD_AUDIT, receipt_checks=GOOD_RECEIPTS
        )
        assert report.mode == SIGNED_DRY_RUN
        assert report.to_dict()["mode"] == "signed_dry_run"
        assert not report.real_funds_ready
        assert not {"settlement_contract", "audit_reference", "receipt_checks"} & {check.code for check in report.checks}
        if report.ready:
            assert "dry-run" in report.explain()


def test_i9_pulse_with_declared_decimals_other_than_its_profile_is_not_eligible():
    kusd = Asset("KUSD", KNITWEB, address="knitweb:kusd", decimals=8)
    pair = Pair(dataclasses.replace(PULSE, decimals=0), kusd)
    report = BtMarket(pair).readiness_report(
        mode=REAL_FUNDS, settlement_contract=GOOD_CONTRACT, audit_reference=GOOD_AUDIT, receipt_checks=GOOD_RECEIPTS
    )
    assert "base_asset_profile" in {check.code for check in report.blockers}
    assert "18" in report.blockers[0].message
