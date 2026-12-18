"""Executable FORMAL_SPEC invariants (docs/FORMAL_SPEC.md, issue #108).

Each invariant I1..I10 has at least one test whose name starts with ``test_iN_``:

    I1 integer money            I6  DAO policy authority
    I2 basket completeness      I7  deterministic replay
    I3 exact weight sum         I8  instant is not final
    I4 vBank-derived weights    I9  real-funds readiness gate
    I5 active claims only       I10 source and event availability

Tests that expose a divergence from the spec in a legacy module are marked ``xfail``
(strict) with the reason; the module is not changed here.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import random
import subprocess
from pathlib import Path

import pytest

from bt import chains
from bt.actors import AGENT, PERSON, VOTEBANK_DAO, Actor, ActorRegistry
from bt.basket import (
    COMMODITY,
    CRYPTO_TRADE,
    CURRENCY_ANCHOR,
    FIAT_TRADE,
    INFLATION,
    REQUIRED_COMPONENTS,
    BasketSpec,
    KnowledgeClaim,
    SignedBasketSpec,
    SignedKnowledgeClaim,
    VBankWeightPoint,
    bt_genesis_spec,
    component_from_claim,
    default_vbank_weight_series,
    derive_weights_from_vbank_series,
    normalise_weights,
)
from bt.canonical import canonical_bytes
from bt.chains import BT_ON_KNITWEB, ETHEREUM, KNITWEB, PULSE, AssetProfile, asset_key
from bt.keys import Keypair
from bt.market import BtMarket
from bt.models import BUY, SELL, Asset, Order, Pair, SignedOrder, Trade
from bt.money import BT_MAX_ATOMS, BT_SCALE, parse_units, quote_amount_atoms
from bt.p2p import Envelope
from bt.readiness import REAL_FUNDS, SIGNED_DRY_RUN
from bt.settlement import plan_settlement
from bt.transactions import INSTANT_ACCEPTED, PENDING_SETTLEMENT, SignedTransfer, Transfer, receive_transfer
from bt.trust import Attestation, SignedAttestation

from .conftest import make_order

ROOT = Path(__file__).resolve().parents[1]
CORE = sorted(REQUIRED_COMPONENTS)


def _signed_claim(keypair: Keypair, claim_type: str, *, observed_at: int = 100, expires_at: int = 200) -> SignedKnowledgeClaim:
    return SignedKnowledgeClaim.sign(
        KnowledgeClaim(
            issuer=keypair.peer_id,
            subject=claim_type,
            claim_type=claim_type,
            value_atoms=BT_SCALE,
            confidence_ppm=1_000_000,
            observed_at=observed_at,
            expires_at=expires_at,
            source=f"test://{claim_type}",
            note="invariant fixture",
        ),
        keypair,
    )


def _component(keypair: Keypair, claim_type: str, weight_ppm: int, now: int = 120):
    return component_from_claim(
        _signed_claim(keypair, claim_type),
        component_id=f"inv:{claim_type}",
        label=claim_type,
        weight_ppm=weight_ppm,
        now=now,
    )


def _spec(creator: Keypair, components) -> BasketSpec:
    return BasketSpec(
        basket_id="invariant",
        currency_code="BT",
        anchor_currency="EUR",
        components=tuple(components),
        created_by=creator.peer_id,
        created_at=100,
    )


def _full_components(keypair: Keypair):
    return [_component(keypair, claim_type, 250_000) for claim_type in CORE]


def _registry_with_dao(dao: Keypair) -> ActorRegistry:
    registry = ActorRegistry()
    registry.add(Actor("dao:vbank", VOTEBANK_DAO, dao.peer_id, identified=True))
    return registry


# --- pre-existing invariant tests (I1, I3, I7 renamed to carry their ids) -------------------------


def test_i3_normalise_weights_always_sums_to_weight_scale():
    weights = normalise_weights({CURRENCY_ANCHOR: 3, FIAT_TRADE: 2, CRYPTO_TRADE: 1, COMMODITY: 1})

    assert sum(weights.values()) == 1_000_000
    assert weights[CURRENCY_ANCHOR] >= weights[FIAT_TRADE] >= weights[CRYPTO_TRADE]


def test_i1_integer_money_rejects_float_and_caps_maximum():
    assert parse_units("888888.00000000") == BT_MAX_ATOMS
    with pytest.raises(TypeError):
        parse_units(1.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="exceeds"):
        parse_units("888888.00000001")


def test_invariant_quote_rounding_never_underpays_seller():
    price_atoms = 3
    quantity_atoms = 1

    assert quote_amount_atoms(price_atoms, quantity_atoms) == 1
    assert quote_amount_atoms(BT_SCALE, parse_units("0.00000001")) == 1


def test_i7_replay_same_inputs_same_basket_spec_id(auditor):
    registry = ActorRegistry()
    registry.add(Actor("dao:vbank", VOTEBANK_DAO, auditor.peer_id, identified=True))
    now = 100

    first = bt_genesis_spec(auditor, registry, now=now)
    second = bt_genesis_spec(auditor, registry, now=now)

    assert first.spec_id == second.spec_id
    assert first.spec.target_index_atoms() == second.spec.target_index_atoms()


def test_invariant_fresh_high_participation_vbank_point_dominates_stale_low_quality():
    now = 10_000
    stale = VBankWeightPoint(
        point_id="stale",
        observed_at=now - 10_000,
        weights_ppm={CURRENCY_ANCHOR: 900_000, FIAT_TRADE: 50_000, CRYPTO_TRADE: 25_000, COMMODITY: 25_000},
        participation_ppm=100_000,
        confidence_ppm=100_000,
        source="vbank://stale",
    )
    fresh = VBankWeightPoint(
        point_id="fresh",
        observed_at=now,
        weights_ppm={CURRENCY_ANCHOR: 200_000, FIAT_TRADE: 300_000, CRYPTO_TRADE: 250_000, COMMODITY: 250_000},
        participation_ppm=1_000_000,
        confidence_ppm=1_000_000,
        source="vbank://fresh",
    )

    weights = derive_weights_from_vbank_series((stale, fresh), now=now, window_seconds=1_000)

    assert weights[CURRENCY_ANCHOR] < 205_000
    assert weights[FIAT_TRADE] > 298_000
    assert weights[COMMODITY] > 247_000


def test_invariant_market_requires_actor_authority(pair, buyer):
    from bt.market import BtMarket

    market = BtMarket(pair)
    order = SignedOrder.sign(make_order(buyer, pair), buyer)

    with pytest.raises(ValueError, match="not registered"):
        market.submit_order(order)

    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    assert market.submit_order(order) == order.order_id



# --- I1: integer money (additions) -------------------------------------------------------


def test_i1_orders_transfers_and_weights_reject_float_and_bool_atoms(pair, buyer, seller):
    order = make_order(buyer, pair)
    for bad in (1.5, 2.0, True):
        with pytest.raises(TypeError):
            dataclasses.replace(order, price_atoms=bad)
        with pytest.raises(TypeError):
            dataclasses.replace(order, quantity_atoms=bad)
        with pytest.raises(TypeError):
            Transfer(sender=buyer.peer_id, receiver=seller.peer_id, asset=pair.quote, amount_atoms=bad, created_at=100, nonce="f")
        with pytest.raises(TypeError):
            quote_amount_atoms(bad, 1)
    with pytest.raises(TypeError):
        normalise_weights({CURRENCY_ANCHOR: 1.5, FIAT_TRADE: 1, CRYPTO_TRADE: 1, COMMODITY: 1})  # type: ignore[dict-item]


# --- I2: basket completeness -------------------------------------------------------------


@pytest.mark.parametrize("missing", CORE)
def test_i2_basket_spec_without_a_core_component_is_invalid(auditor, missing):
    kept = [claim_type for claim_type in CORE if claim_type != missing]
    # The remaining weights still sum to 1_000_000, so only the missing type can be the cause.
    components = [_component(auditor, claim_type, weight) for claim_type, weight in zip(kept, (333_334, 333_333, 333_333))]

    with pytest.raises(ValueError, match=f"missing required component type.*{missing}"):
        _spec(auditor, components)
    with pytest.raises(ValueError, match=f"missing: {missing}"):
        normalise_weights({claim_type: 1 for claim_type in kept})


def test_i2_inflation_component_cannot_stand_in_for_a_core_component(auditor):
    components = [_component(auditor, claim_type, 250_000) for claim_type in (CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE)]
    components.append(_component(auditor, INFLATION, 250_000))

    with pytest.raises(ValueError, match="missing required component type.*commodity"):
        _spec(auditor, components)


def test_i2_complete_basket_spec_has_all_four_core_components(auditor):
    spec = _spec(auditor, _full_components(auditor))

    assert {component.component_type for component in spec.components} >= {
        "currency_anchor",
        "fiat_trade",
        "crypto_trade",
        "commodity",
    }
    genesis = bt_genesis_spec(auditor, _registry_with_dao(auditor), now=100)
    assert {component.component_type for component in genesis.spec.components} == REQUIRED_COMPONENTS


# --- I3: exact weight sum (addition) -----------------------------------------------------


@pytest.mark.parametrize("last_weight", [249_999, 250_001])
def test_i3_basket_spec_rejects_any_weight_sum_other_than_one_million(auditor, last_weight):
    components = [_component(auditor, claim_type, 250_000) for claim_type in CORE[:3]]
    components.append(_component(auditor, CORE[3], last_weight))

    with pytest.raises(ValueError, match="weights must sum to 1_000_000 ppm"):
        _spec(auditor, components)
    assert _spec(auditor, _full_components(auditor)).target_index_atoms() == BT_SCALE


# --- I4: vBank-derived weights -----------------------------------------------------------


def test_i4_basket_weights_are_derived_from_the_vbank_series_not_a_fixed_table(auditor):
    registry = _registry_with_dao(auditor)
    now = 5_000_000
    default = bt_genesis_spec(auditor, registry, now=now)
    skewed_series = (
        VBankWeightPoint(
            point_id="skew",
            observed_at=now,
            weights_ppm={CURRENCY_ANCHOR: 100_000, FIAT_TRADE: 100_000, CRYPTO_TRADE: 100_000, COMMODITY: 700_000},
            participation_ppm=1_000_000,
            confidence_ppm=1_000_000,
            source="vbank://skew",
        ),
    )
    skewed = bt_genesis_spec(auditor, registry, now=now, vbank_series=skewed_series)

    def weights(signed: SignedBasketSpec) -> dict[str, int]:
        return {component.component_type: component.weight_ppm for component in signed.spec.components}

    assert weights(default) == derive_weights_from_vbank_series(default_vbank_weight_series(now), now=now)
    assert weights(skewed) == derive_weights_from_vbank_series(skewed_series, now=now)
    assert weights(skewed)[COMMODITY] == 700_000
    assert weights(default) != weights(skewed)
    assert default.spec_id != skewed.spec_id
    with pytest.raises(ValueError, match="at least one vBank weight point"):
        derive_weights_from_vbank_series((), now=now)


# --- I5: active claims only --------------------------------------------------------------


def test_i5_expired_claim_cannot_form_a_component(auditor):
    signed = _signed_claim(auditor, COMMODITY, observed_at=100, expires_at=200)

    assert component_from_claim(signed, component_id="live", label="live", weight_ppm=250_000, now=199).claim_ids == (signed.claim_id,)
    for now in (200, 201, 10_000):  # expiry is exclusive: now == expires_at is already expired
        with pytest.raises(ValueError, match="expired"):
            component_from_claim(signed, component_id="dead", label="dead", weight_ppm=250_000, now=now)


def test_i5_invalidly_signed_claim_cannot_form_a_component(auditor, buyer):
    signed = _signed_claim(auditor, COMMODITY)
    payload = signed.to_dict()
    payload["claim"]["value_atoms"] += 1
    payload.pop("claim_id")
    tampered = {
        "flipped-signature": dataclasses.replace(signed, signature=signed.signature[:-1] + ("0" if signed.signature[-1] != "0" else "1")),
        "edited-payload": SignedKnowledgeClaim.from_dict(payload),
        "other-public-key": dataclasses.replace(signed, public_key=buyer.public_hex),
    }

    for name, claim in tampered.items():
        assert not claim.verify(), name
        with pytest.raises(ValueError, match="signature is invalid"):
            component_from_claim(claim, component_id=name, label=name, weight_ppm=250_000, now=120)
    assert component_from_claim(signed, component_id="ok", label="ok", weight_ppm=250_000, now=120).claim_ids


def test_i5_basket_needs_an_active_signed_claim_behind_every_component(auditor):
    components = [_component(auditor, claim_type, 250_000) for claim_type in CORE[:3]]
    stale = _signed_claim(auditor, CORE[3], observed_at=100, expires_at=110)
    with pytest.raises(ValueError, match="expired"):
        components.append(component_from_claim(stale, component_id="stale", label="stale", weight_ppm=250_000, now=120))

    with pytest.raises(ValueError, match="missing required component type"):
        _spec(auditor, components)

    components.append(_component(auditor, CORE[3], 250_000))
    assert all(component.claim_ids for component in _spec(auditor, components).components)


# --- I6: DAO policy authority ------------------------------------------------------------


@pytest.mark.parametrize(
    ("actor_factory", "reason"),
    [
        (lambda peer: Actor("person:p", PERSON, peer, identified=True), "VoteBank DAO"),
        (lambda peer: Actor("agent:a", AGENT, peer, owner_person_id="person:o", identified=True), "VoteBank DAO"),
        (lambda peer: Actor("dao:unvetted", VOTEBANK_DAO, peer, identified=False), "not authorised"),
        (None, "not registered"),
    ],
    ids=["person", "owner-linked-agent", "unidentified-dao", "unregistered-key"],
)
def test_i6_only_the_votebank_dao_actor_can_sign_basket_specs(auditor, buyer, actor_factory, reason):
    registry = ActorRegistry()
    if actor_factory is not None:
        registry.add(actor_factory(buyer.peer_id))
    spec = _spec(buyer, _full_components(auditor))

    with pytest.raises(ValueError, match=reason):
        SignedBasketSpec.sign(spec, buyer, registry)

    dao = Keypair.generate()
    registry.add(Actor("dao:vbank", VOTEBANK_DAO, dao.peer_id, identified=True))
    signed = SignedBasketSpec.sign(_spec(dao, _full_components(auditor)), dao, registry)
    assert signed.verify(registry)
    with pytest.raises(ValueError, match="does not match signing key"):
        SignedBasketSpec.sign(_spec(dao, _full_components(auditor)), buyer, registry)


def test_i6_verify_with_registry_rejects_non_dao_and_tampered_specs(auditor, buyer):
    dao = Keypair.generate()
    registry = _registry_with_dao(dao)
    registry.add(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    dao_spec = SignedBasketSpec.sign(_spec(dao, _full_components(auditor)), dao, registry)
    person_spec_body = _spec(buyer, _full_components(auditor))
    # Skip sign(): a person produces a cryptographically valid signature over their own spec.
    person_spec = SignedBasketSpec(person_spec_body, buyer.public_hex, buyer.sign(canonical_bytes(person_spec_body)))

    assert dao_spec.verify(registry)
    assert not person_spec.verify(registry)
    flipped = dao_spec.signature[:-1] + ("0" if dao_spec.signature[-1] != "0" else "1")
    assert not dataclasses.replace(dao_spec, signature=flipped).verify(registry)
    assert not dataclasses.replace(dao_spec, public_key=buyer.public_hex).verify(registry)
    # A DAO actor that is no longer identified loses the authority to publish.
    registry.add(Actor("dao:vbank", VOTEBANK_DAO, dao.peer_id, identified=False))
    assert not dao_spec.verify(registry)


def test_i6_verify_without_registry_must_not_pass_a_non_dao_spec(auditor, buyer):
    body = _spec(buyer, _full_components(auditor))
    person_spec = SignedBasketSpec(body, buyer.public_hex, buyer.sign(canonical_bytes(body)))

    assert not person_spec.verify()
    # Fail closed: without a registry nothing can show the signer is the DAO, so even a
    # DAO-signed spec is not accepted; callers must pass the actor registry.
    dao = Keypair.generate()
    dao_spec = SignedBasketSpec.sign(_spec(dao, _full_components(auditor)), dao, _registry_with_dao(dao))
    assert not dao_spec.verify()
    assert dao_spec.verify(_registry_with_dao(dao))


# --- I7: deterministic replay (see also test_basket_properties.py) -----------------------


def test_i7_replay_is_independent_of_vbank_point_order(auditor):
    registry = _registry_with_dao(auditor)
    now = 3_000_000
    series = default_vbank_weight_series(now)

    forward = bt_genesis_spec(auditor, registry, now=now, vbank_series=series)
    backward = bt_genesis_spec(auditor, registry, now=now, vbank_series=tuple(reversed(series)))

    assert forward.spec_id == backward.spec_id
    assert forward.spec.target_index_atoms() == backward.spec.target_index_atoms()


# --- I8: instant is not final ------------------------------------------------------------


def test_i8_instant_accepted_receipt_makes_no_finality_custody_or_redemption_claim(pair, buyer, seller):
    registry = ActorRegistry()
    registry.add(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    registry.add(Actor("person:seller", PERSON, seller.peer_id, identified=True))
    transfer = Transfer(buyer.peer_id, seller.peer_id, pair.quote, parse_units("1"), created_at=100, nonce="i8")
    signed = SignedTransfer.sign(transfer, buyer)

    receipt = receive_transfer(signed, registry)

    assert receipt.status == INSTANT_ACCEPTED
    assert receipt.status != PENDING_SETTLEMENT
    assert set(receipt.to_dict()) == {"reason", "receiver", "status", "transfer_id"}  # no finality/custody fields
    assert not any(word in receipt.reason.lower() for word in ("final", "settled", "custody", "redeem", "redemption", "dispute"))


def test_i8_instant_accepted_only_means_signature_and_registry_checks_passed(pair, buyer, seller, auditor):
    registry = ActorRegistry()
    registry.add(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    registry.add(Actor("person:seller", PERSON, seller.peer_id, identified=True))
    transfer = Transfer(buyer.peer_id, seller.peer_id, pair.quote, parse_units("1"), created_at=100, nonce="i8-checks")
    signed = SignedTransfer.sign(transfer, buyer)

    tampered = dataclasses.replace(signed, transfer=dataclasses.replace(transfer, amount_atoms=transfer.amount_atoms + 1))
    with pytest.raises(ValueError, match="signature is invalid"):
        receive_transfer(tampered, registry)
    with pytest.raises(ValueError, match="not registered"):
        receive_transfer(SignedTransfer.sign(dataclasses.replace(transfer, sender=auditor.peer_id, nonce="x"), auditor), registry)
    registry.add(Actor("person:seller", PERSON, seller.peer_id, identified=False))
    with pytest.raises(ValueError, match="receiver is not"):
        receive_transfer(signed, registry)


def test_i8_finality_is_a_settlement_property_not_part_of_the_receipt():
    pair = Pair(PULSE, BT_ON_KNITWEB)
    trade = Trade(
        pair=pair,
        price_atoms=parse_units("1.00"),
        quantity_atoms=parse_units("1", pair.base.decimals, max_atoms=None),
        buy_order_id="ord_buy",
        sell_order_id="ord_sell",
        buy_maker="peer_buyer",
        sell_maker="peer_seller",
        created_at=100,
    )

    plan = plan_settlement(trade)

    finality_blocks = chains.CHAIN_PROFILES[KNITWEB].finality_blocks
    assert finality_blocks > 0
    assert f"{finality_blocks} settlement confirmations" in plan.legs[0].condition


# --- I9: real-funds readiness gate -------------------------------------------------------

KUSD = Asset("KUSD", KNITWEB, address="knitweb:kusd", decimals=8)
WETHX = Asset("WETHX", ETHEREUM, address="0xabc", decimals=18)
SOLX = Asset("SOLX", "solana", address="sol:x", decimals=8)
GOOD_CONTRACT = "knitweb:escrow:prod-1"
GOOD_AUDIT = "audit://example/report-1"
GOOD_RECEIPTS = "receipts://knitweb/confirmations-12"


@pytest.fixture
def eligible_assets(monkeypatch):
    for asset in (KUSD, WETHX, SOLX):
        monkeypatch.setitem(
            chains.ASSET_PROFILES,
            asset_key(asset),
            AssetProfile(asset=asset, real_funds_eligible=True, grade="test-eligible", note="test fixture"),
        )


def _real_funds_market(pair: Pair, maker: Keypair) -> tuple[BtMarket, SignedOrder]:
    market = BtMarket(pair)
    market.register_actor(Actor("person:maker", PERSON, maker.peer_id, identified=True))
    order = Order.from_human(
        maker=maker.peer_id, pair=pair, side=BUY, price="1.00", quantity="10", created_at=100, expires_at=200, nonce="i9"
    )
    return market, SignedOrder.sign(order, maker)


def test_i9_real_funds_order_is_accepted_only_when_every_artifact_is_present(buyer, eligible_assets):
    market, order = _real_funds_market(Pair(PULSE, KUSD), buyer)

    evidence = {"settlement_contract": GOOD_CONTRACT, "audit_reference": GOOD_AUDIT, "receipt_checks": GOOD_RECEIPTS}
    assert market.readiness_report(mode=REAL_FUNDS, **evidence).real_funds_ready
    assert market.submit_real_funds_order(order, **evidence, now=101) == order.order_id
    assert [entry.order_id for entry in market.orderbook.open_orders()] == [order.order_id]
    assert market.order_mode(order.order_id) == REAL_FUNDS


@pytest.mark.parametrize(
    ("quote", "contract", "audit", "receipts", "blocker"),
    [
        (SOLX, GOOD_CONTRACT, GOOD_AUDIT, GOOD_RECEIPTS, "quote_chain_supported"),
        (BT_ON_KNITWEB, GOOD_CONTRACT, GOOD_AUDIT, GOOD_RECEIPTS, "quote_asset_real_funds"),
        (WETHX, GOOD_CONTRACT, GOOD_AUDIT, GOOD_RECEIPTS, "settlement_route"),
        (KUSD, "", GOOD_AUDIT, GOOD_RECEIPTS, "settlement_contract"),
        (KUSD, "demo:escrow", GOOD_AUDIT, GOOD_RECEIPTS, "settlement_contract"),
        (KUSD, GOOD_CONTRACT, "", GOOD_RECEIPTS, "audit_reference"),
        (KUSD, GOOD_CONTRACT, GOOD_AUDIT, "", "receipt_checks"),
    ],
    ids=["unsupported-chain", "ineligible-asset", "cross-chain-no-adapter", "no-contract", "demo-contract", "no-audit", "no-receipt-checks"],
)
def test_i9_each_missing_real_funds_artifact_alone_blocks_the_order(buyer, eligible_assets, quote, contract, audit, receipts, blocker):
    pair = Pair(PULSE, quote)
    market, order = _real_funds_market(pair, buyer)
    evidence = {"settlement_contract": contract, "audit_reference": audit, "receipt_checks": receipts}

    report = market.readiness_report(mode=REAL_FUNDS, **evidence)
    assert not report.real_funds_ready
    assert report.blockers[0].code == blocker  # an unsupported chain is also a cross-network route
    with pytest.raises(ValueError, match="not ready") as refused:
        market.submit_real_funds_order(order, **evidence, now=101)
    assert report.blockers[0].message in str(refused.value)
    assert market.orderbook.open_orders() == []
    assert market.order_mode(order.order_id) == SIGNED_DRY_RUN


def test_i9_signed_dry_run_orders_need_no_production_artifacts_and_are_labelled_dry_run(buyer):
    pair = Pair(PULSE, BT_ON_KNITWEB)  # BT is demo-only: not real-funds eligible
    market, order = _real_funds_market(pair, buyer)

    report = market.readiness_report()
    assert report.mode == SIGNED_DRY_RUN
    assert report.ready
    assert not report.real_funds_ready
    assert "dry-run" in report.explain()
    assert report.to_dict()["mode"] == "signed_dry_run"
    assert market.submit_order(order, now=101) == order.order_id
    # The same pair stays blocked for real funds.
    assert not market.readiness_report(mode=REAL_FUNDS).ready


# --- I10: source and event availability --------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=bt-test", "-c", "user.email=bt-test@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _load_bundle_script():
    spec = importlib.util.spec_from_file_location("make_source_bundle", ROOT / "scripts" / "make_source_bundle.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_i10_release_identity_is_recoverable_from_bundle_and_manifest_without_any_forge(tmp_path, monkeypatch):
    # A throwaway repository with no remote at all: nothing here can lean on GitHub.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "bt.txt").write_text("release payload\n")
    _git(repo, "add", "bt.txt")
    _git(repo, "commit", "-q", "-m", "release")
    head = _git(repo, "rev-parse", "HEAD")
    out = tmp_path / "out"
    monkeypatch.chdir(repo)

    assert _load_bundle_script().main(["--output-dir", str(out)]) == 0

    manifest_path = out / f"bt-{head[:12]}.manifest.json"
    bundle_path = out / f"bt-{head[:12]}.bundle"
    manifest = json.loads(manifest_path.read_text())
    assert manifest["head_commit"] == head
    assert manifest["recovery_routes"] and all(route["github"] is False for route in manifest["recovery_routes"])
    assert manifest["bundle"]["sha256"] == hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    assert manifest["bundle"]["bytes"] == bundle_path.stat().st_size
    assert "Verify the commit hash." in manifest["authority_rule"]
    assert "Verify the bundle SHA-256." in manifest["authority_rule"]
    _git(repo, "bundle", "verify", str(bundle_path))
    restored = tmp_path / "restored"
    _git(tmp_path, "clone", "-q", str(bundle_path), str(restored))
    assert _git(restored, "rev-parse", "HEAD") == head
    _git(restored, "fsck", "--strict")


def test_i10_bundle_script_refuses_a_dirty_tree(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "a")
    (repo / "uncommitted.txt").write_text("not in the release\n")
    monkeypatch.chdir(repo)

    with pytest.raises(SystemExit, match="dirty"):
        _load_bundle_script().main(["--output-dir", str(tmp_path / "out")])


def test_i10_market_state_is_replayable_from_a_signed_event_log_on_any_node(pair, auditor, tmp_path):
    rng = random.Random(0x0108_0010)
    makers = [Keypair.from_private_hex(f"{index + 1:02x}" * 32) for index in range(8)]
    now = 2_000
    total_trades = 0

    for trial in range(15):
        envelopes: list[Envelope] = []
        for index, maker in enumerate(makers):
            side = BUY if rng.random() < 0.5 else SELL
            quantity = rng.randint(10**7, 5 * 10**8)
            order = Order(
                maker=maker.peer_id,
                pair=pair,
                side=side,
                price_atoms=rng.randint(95, 105) * 10**6,
                quantity_atoms=quantity,
                min_quantity_atoms=rng.choice((0, quantity // 2)),
                trust_min=rng.choice((0, 0, 40)),
                created_at=100 + rng.randint(0, 50),
                expires_at=10_000,
                nonce=f"t{trial}-{index}",
            )
            signed = SignedOrder.sign(order, maker)
            envelopes.append(Envelope.sign("order", signed.to_dict(), maker, order.created_at, order.nonce))
        for index, maker in enumerate(makers[:5]):
            attestation = Attestation(
                issuer=auditor.peer_id,
                subject=maker.peer_id,
                kind="settlement_history",
                score_delta=60,
                issued_at=100,
                expires_at=10_000,
                evidence=f"demo://{index}",
                note="replay fixture",
            )
            envelopes.append(
                Envelope.sign("attestation", SignedAttestation.sign(attestation, auditor).to_dict(), auditor, 100, f"att-{trial}-{index}")
            )

        log = tmp_path / f"events-{trial}.jsonl"
        log.write_text("".join(json.dumps(envelope.to_dict(), sort_keys=True) + "\n" for envelope in envelopes))
        lines = log.read_text().splitlines()

        def replay(order_of_lines: list[str]):
            market = BtMarket(pair)
            for maker in makers:
                market.register_actor(Actor(f"person:{maker.peer_id}", PERSON, maker.peer_id, identified=True))
            for line in order_of_lines:
                assert market.ingest_envelope(Envelope.from_dict(json.loads(line)), now=now)
            trades = market.match(now=now)
            return [trade.to_dict() for trade in trades], [market.settlement_plan(trade).to_dict() for trade in trades]

        reference = replay(lines)
        total_trades += len(reference[0])
        for _ in range(3):
            shuffled = lines[:]
            rng.shuffle(shuffled)
            assert replay(shuffled) == reference, trial

    assert total_trades > 0  # guard against a vacuous replay
