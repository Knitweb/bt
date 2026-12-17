from __future__ import annotations

import dataclasses

import pytest

from bt.actors import PERSON, VOTEBANK_DAO, Actor, ActorRegistry
from bt.basket import (
    COMMODITY,
    CRYPTO_TRADE,
    CURRENCY_ANCHOR,
    FIAT_TRADE,
    BasketComponent,
    BasketSpec,
    KnowledgeClaim,
    SignedBasketSpec,
    SignedKnowledgeClaim,
    VBankWeightPoint,
    claim_rejection_reason,
    component_from_claim,
    derive_weights_from_vbank_series,
    bt_genesis_spec,
    select_active_claims,
)
from bt.canonical import canonical_bytes
from bt.money import BT_SCALE


def registry_with_votebank(votebank) -> ActorRegistry:
    registry = ActorRegistry()
    registry.add(Actor("dao:vbank", VOTEBANK_DAO, votebank.peer_id, identified=True))
    return registry


def claim(keypair, claim_type: str, value_atoms: int = BT_SCALE) -> SignedKnowledgeClaim:
    return SignedKnowledgeClaim.sign(
        KnowledgeClaim(
            issuer=keypair.peer_id,
            subject=claim_type,
            claim_type=claim_type,
            value_atoms=value_atoms,
            confidence_ppm=1_000_000,
            observed_at=100,
            expires_at=200,
            source=f"test://{claim_type}",
            note="test claim",
        ),
        keypair,
    )


def component(keypair, claim_type: str, weight_ppm: int, value_atoms: int = BT_SCALE) -> BasketComponent:
    return component_from_claim(
        claim(keypair, claim_type, value_atoms),
        component_id=f"test:{claim_type}",
        label=claim_type,
        weight_ppm=weight_ppm,
        now=120,
    )


def test_bt_genesis_spec_is_votebank_signed_and_deterministic(auditor):
    registry = registry_with_votebank(auditor)

    signed = bt_genesis_spec(auditor, registry, now=100)

    assert signed.verify(registry)
    assert signed.spec.anchor_currency == "EUR"
    assert signed.spec.currency_code == "BT"
    assert {component.component_type: component.weight_ppm for component in signed.spec.components} == {
        COMMODITY: 200_000,
        CRYPTO_TRADE: 168_949,
        CURRENCY_ANCHOR: 391_051,
        FIAT_TRADE: 240_000,
    }
    assert signed.spec.target_index_atoms() == 100_756_637
    assert "BT target is 1.00756637" in signed.spec.explain()


def test_vbank_timeseries_recency_drives_dynamic_weights():
    now = 1_000
    older = VBankWeightPoint(
        point_id="old",
        observed_at=now - 900,
        weights_ppm={CURRENCY_ANCHOR: 800_000, FIAT_TRADE: 100_000, CRYPTO_TRADE: 50_000, COMMODITY: 50_000},
        participation_ppm=1_000_000,
        confidence_ppm=1_000_000,
        source="vbank://old",
    )
    fresh = VBankWeightPoint(
        point_id="fresh",
        observed_at=now,
        weights_ppm={CURRENCY_ANCHOR: 200_000, FIAT_TRADE: 300_000, CRYPTO_TRADE: 300_000, COMMODITY: 200_000},
        participation_ppm=1_000_000,
        confidence_ppm=1_000_000,
        source="vbank://fresh",
    )

    weights = derive_weights_from_vbank_series((older, fresh), now=now, window_seconds=1_000)

    assert sum(weights.values()) == 1_000_000
    assert weights[CRYPTO_TRADE] > 250_000
    assert weights[CURRENCY_ANCHOR] < 300_000


def test_vbank_timeseries_participation_and_confidence_affect_influence():
    now = 1_000
    weak = VBankWeightPoint(
        point_id="weak",
        observed_at=now,
        weights_ppm={CURRENCY_ANCHOR: 900_000, FIAT_TRADE: 50_000, CRYPTO_TRADE: 25_000, COMMODITY: 25_000},
        participation_ppm=100_000,
        confidence_ppm=100_000,
        source="vbank://weak",
    )
    strong = VBankWeightPoint(
        point_id="strong",
        observed_at=now,
        weights_ppm={CURRENCY_ANCHOR: 200_000, FIAT_TRADE: 300_000, CRYPTO_TRADE: 250_000, COMMODITY: 250_000},
        participation_ppm=1_000_000,
        confidence_ppm=1_000_000,
        source="vbank://strong",
    )

    weights = derive_weights_from_vbank_series((weak, strong), now=now)

    assert weights[CURRENCY_ANCHOR] < 210_000
    assert weights[FIAT_TRADE] > 295_000


def test_basket_requires_all_core_component_types(auditor):
    components = (
        component(auditor, CURRENCY_ANCHOR, 400_000),
        component(auditor, FIAT_TRADE, 300_000),
        component(auditor, CRYPTO_TRADE, 300_000),
    )

    with pytest.raises(ValueError, match="commodity"):
        BasketSpec(
            basket_id="bad",
            currency_code="BT",
            anchor_currency="EUR",
            components=components,
            created_by=auditor.peer_id,
            created_at=100,
        )


def test_basket_rejects_non_one_million_weight_sum(auditor):
    components = (
        component(auditor, CURRENCY_ANCHOR, 250_000),
        component(auditor, FIAT_TRADE, 250_000),
        component(auditor, CRYPTO_TRADE, 250_000),
        component(auditor, COMMODITY, 249_999),
    )

    with pytest.raises(ValueError, match="weights"):
        BasketSpec(
            basket_id="bad-weights",
            currency_code="BT",
            anchor_currency="EUR",
            components=components,
            created_by=auditor.peer_id,
            created_at=100,
        )


def test_basket_allows_dao_approved_alternate_anchor_currency(auditor):
    components = (
        component(auditor, CURRENCY_ANCHOR, 250_000),
        component(auditor, FIAT_TRADE, 250_000),
        component(auditor, CRYPTO_TRADE, 250_000),
        component(auditor, COMMODITY, 250_000),
    )

    spec = BasketSpec(
        basket_id="bt-usd-research",
        currency_code="BT",
        anchor_currency="USD",
        components=components,
        created_by=auditor.peer_id,
        created_at=100,
    )

    assert spec.anchor_currency == "USD"
    assert "USD-anchored atoms" in spec.explain()


def test_basket_rejects_missing_anchor_currency(auditor):
    components = (
        component(auditor, CURRENCY_ANCHOR, 250_000),
        component(auditor, FIAT_TRADE, 250_000),
        component(auditor, CRYPTO_TRADE, 250_000),
        component(auditor, COMMODITY, 250_000),
    )

    with pytest.raises(ValueError, match="anchor_currency"):
        BasketSpec(
            basket_id="bt-missing-anchor",
            currency_code="BT",
            anchor_currency="",
            components=components,
            created_by=auditor.peer_id,
            created_at=100,
        )


def test_only_votebank_dao_can_sign_basket_spec(auditor, buyer):
    registry = ActorRegistry()
    registry.add(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    components = (
        component(auditor, CURRENCY_ANCHOR, 250_000),
        component(auditor, FIAT_TRADE, 250_000),
        component(auditor, CRYPTO_TRADE, 250_000),
        component(auditor, COMMODITY, 250_000),
    )
    spec = BasketSpec(
        basket_id="person-update",
        currency_code="BT",
        anchor_currency="EUR",
        components=components,
        created_by=buyer.peer_id,
        created_at=100,
    )

    with pytest.raises(ValueError, match="VoteBank DAO"):
        SignedBasketSpec.sign(spec, buyer, registry)


def test_expired_knowledge_claim_cannot_become_component(auditor):
    signed = SignedKnowledgeClaim.sign(
        KnowledgeClaim(
            issuer=auditor.peer_id,
            subject="old commodity",
            claim_type=COMMODITY,
            value_atoms=BT_SCALE,
            confidence_ppm=1_000_000,
            observed_at=100,
            expires_at=110,
            source="test://old",
            note="expired",
        ),
        auditor,
    )

    with pytest.raises(ValueError, match="expired"):
        component_from_claim(signed, component_id="old", label="old", weight_ppm=250_000, now=120)


def flip_last_hex_digit(value: str) -> str:
    return value[:-1] + ("0" if value[-1] != "0" else "1")


def basket_from_components(keypair, components) -> BasketSpec:
    return BasketSpec(
        basket_id="claims-test",
        currency_code="BT",
        anchor_currency="EUR",
        components=tuple(components),
        created_by=keypair.peer_id,
        created_at=100,
    )


def three_valid_components(keypair):
    return [
        component(keypair, CURRENCY_ANCHOR, 250_000),
        component(keypair, FIAT_TRADE, 250_000),
        component(keypair, CRYPTO_TRADE, 250_000),
    ]


@pytest.mark.parametrize("position", [0, 1, 63, 64, 126, 127])
def test_tampered_claim_signature_fails_verification_and_cannot_become_component(auditor, position):
    signed = claim(auditor, COMMODITY)
    assert signed.verify()
    flipped_digit = "0" if signed.signature[position] != "0" else "1"
    signature = signed.signature[:position] + flipped_digit + signed.signature[position + 1 :]
    tampered = dataclasses.replace(signed, signature=signature)

    assert len(tampered.signature) == len(signed.signature)
    assert not tampered.verify()
    with pytest.raises(ValueError, match="signature is invalid"):
        component_from_claim(tampered, component_id="bad-sig", label="bad-sig", weight_ppm=250_000, now=120)


def test_claim_payload_changed_after_signing_fails_verification(auditor):
    signed = claim(auditor, COMMODITY, value_atoms=BT_SCALE)
    payload = signed.to_dict()
    payload["claim"]["value_atoms"] = BT_SCALE * 2

    # The claim id binds the payload, so a naive edit is refused when loading...
    with pytest.raises(ValueError, match="claim id"):
        SignedKnowledgeClaim.from_dict(payload)
    # ...and even with the id stripped the old signature does not cover the new value.
    payload.pop("claim_id")
    tampered = SignedKnowledgeClaim.from_dict(payload)

    assert tampered.claim.value_atoms == BT_SCALE * 2
    assert not tampered.verify()
    with pytest.raises(ValueError, match="signature is invalid"):
        component_from_claim(tampered, component_id="bad-value", label="bad-value", weight_ppm=250_000, now=120)


def test_claim_signed_by_a_different_key_is_rejected(auditor, buyer):
    signed = claim(auditor, COMMODITY)
    swapped = dataclasses.replace(signed, public_key=buyer.public_hex)

    assert not swapped.verify()
    with pytest.raises(ValueError, match="signature is invalid"):
        component_from_claim(swapped, component_id="swapped", label="swapped", weight_ppm=250_000, now=120)


def test_claim_cannot_be_forged_in_another_issuers_name(auditor, buyer):
    forged = KnowledgeClaim(
        issuer=auditor.peer_id,  # the victim
        subject=COMMODITY,
        claim_type=COMMODITY,
        value_atoms=BT_SCALE * 5,
        confidence_ppm=1_000_000,
        observed_at=100,
        expires_at=200,
        source="test://forged",
        note="forged",
    )
    with pytest.raises(ValueError, match="does not match signing key"):
        SignedKnowledgeClaim.sign(forged, buyer)

    # Bypass sign(): the attacker signs the victim-issued claim with their own key.
    smuggled = SignedKnowledgeClaim(
        claim=forged,
        public_key=buyer.public_hex,
        signature=buyer.sign(canonical_bytes(forged)),
    )

    assert not smuggled.verify()
    with pytest.raises(ValueError, match="signature is invalid"):
        component_from_claim(smuggled, component_id="forged", label="forged", weight_ppm=250_000, now=120)


def test_basket_is_incomplete_while_its_only_commodity_claim_has_a_tampered_signature(auditor):
    signed = claim(auditor, COMMODITY)
    tampered = dataclasses.replace(signed, signature=flip_last_hex_digit(signed.signature))
    components = three_valid_components(auditor)
    with pytest.raises(ValueError, match="signature is invalid"):
        components.append(component_from_claim(tampered, component_id="bt:commodity", label="c", weight_ppm=250_000, now=120))

    with pytest.raises(ValueError, match="missing required component type.*commodity"):
        basket_from_components(auditor, components)

    # Replacing the tampered claim with an active, validly signed one restores the component.
    components.append(component(auditor, COMMODITY, 250_000))
    spec = basket_from_components(auditor, components)
    assert {item.component_type for item in spec.components} == {CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE, COMMODITY}
    assert spec.target_index_atoms() == BT_SCALE


def test_basket_is_incomplete_while_its_only_commodity_claim_is_expired(auditor):
    expired = claim(auditor, COMMODITY)  # expires_at == 200
    components = three_valid_components(auditor)
    with pytest.raises(ValueError, match="expired"):
        components.append(component_from_claim(expired, component_id="bt:commodity", label="c", weight_ppm=250_000, now=300))

    with pytest.raises(ValueError, match="missing required component type.*commodity"):
        basket_from_components(auditor, components)

    fresh = SignedKnowledgeClaim.sign(
        KnowledgeClaim(
            issuer=auditor.peer_id,
            subject=COMMODITY,
            claim_type=COMMODITY,
            value_atoms=BT_SCALE,
            confidence_ppm=1_000_000,
            observed_at=250,
            expires_at=400,
            source="test://commodity-fresh",
            note="active replacement",
        ),
        auditor,
    )
    components.append(component_from_claim(fresh, component_id="bt:commodity", label="c", weight_ppm=250_000, now=300))
    assert basket_from_components(auditor, components).target_index_atoms() == BT_SCALE


def test_claim_expiry_boundary_is_exclusive(auditor):
    signed = claim(auditor, COMMODITY)  # expires_at == 200

    assert component_from_claim(signed, component_id="live", label="live", weight_ppm=250_000, now=199).claim_ids
    for now in (200, 201):
        with pytest.raises(ValueError, match="expired"):
            component_from_claim(signed, component_id="dead", label="dead", weight_ppm=250_000, now=now)


def components_from_selection(selection, now: int = 120) -> list[BasketComponent]:
    return [
        component_from_claim(
            signed,
            component_id=f"sel:{signed.claim.claim_type}",
            label=signed.claim.claim_type,
            weight_ppm=250_000,
            now=now,
        )
        for signed in selection.active
    ]


def test_select_active_claims_keeps_active_valid_claims_and_reports_a_complete_basket(auditor):
    claims = tuple(claim(auditor, claim_type) for claim_type in (CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE, COMMODITY))

    selection = select_active_claims(claims, now=120)

    assert selection.active == claims
    assert selection.dropped == ()
    assert selection.complete
    assert selection.missing_component_types == frozenset()
    assert basket_from_components(auditor, components_from_selection(selection)).target_index_atoms() == BT_SCALE


def test_select_active_claims_drops_expired_claim_and_reports_basket_incomplete(auditor):
    def commodity_claim(observed_at: int, expires_at: int, source: str) -> SignedKnowledgeClaim:
        return SignedKnowledgeClaim.sign(
            KnowledgeClaim(
                issuer=auditor.peer_id,
                subject=COMMODITY,
                claim_type=COMMODITY,
                value_atoms=BT_SCALE,
                confidence_ppm=1_000_000,
                observed_at=observed_at,
                expires_at=expires_at,
                source=source,
                note="commodity",
            ),
            auditor,
        )

    expired = commodity_claim(100, 110, "test://expired")
    others = [claim(auditor, claim_type) for claim_type in (CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE)]

    selection = select_active_claims([*others, expired], now=120)

    assert [signed.claim.claim_type for signed in selection.active] == [CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE]
    assert selection.dropped == ((expired, "knowledge claim is expired"),)
    assert not selection.complete
    assert selection.missing_component_types == {COMMODITY}
    with pytest.raises(ValueError, match="missing required component type.*commodity"):
        basket_from_components(auditor, components_from_selection(selection))

    # An active valid claim in place of the expired one restores the component.
    replacement = commodity_claim(100, 300, "test://replacement")
    restored = select_active_claims([*others, expired, replacement], now=120)
    assert restored.complete
    assert restored.dropped == ((expired, "knowledge claim is expired"),)
    assert basket_from_components(auditor, components_from_selection(restored)).target_index_atoms() == BT_SCALE


def test_select_active_claims_drops_tampered_claim_and_target_excludes_it(auditor):
    inflated = SignedKnowledgeClaim.sign(
        KnowledgeClaim(
            issuer=auditor.peer_id,
            subject=COMMODITY,
            claim_type=COMMODITY,
            value_atoms=BT_SCALE * 10,
            confidence_ppm=1_000_000,
            observed_at=100,
            expires_at=200,
            source="test://inflated",
            note="value later edited",
        ),
        auditor,
    )
    tampered = dataclasses.replace(inflated, claim=dataclasses.replace(inflated.claim, value_atoms=BT_SCALE * 99))
    honest = [claim(auditor, claim_type) for claim_type in (CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE, COMMODITY)]

    selection = select_active_claims([*honest, tampered], now=120)

    assert selection.dropped == ((tampered, "knowledge claim signature is invalid"),)
    assert selection.complete
    spec = basket_from_components(auditor, components_from_selection(selection))
    assert spec.target_index_atoms() == BT_SCALE  # the tampered 99x value does not move the target
    assert tampered.claim_id not in {claim_id for item in spec.components for claim_id in item.claim_ids}


def test_select_active_claims_reports_incomplete_when_only_claim_is_tampered(auditor):
    others = [claim(auditor, claim_type) for claim_type in (CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE)]
    only = claim(auditor, COMMODITY)
    tampered = dataclasses.replace(only, signature=flip_last_hex_digit(only.signature))

    selection = select_active_claims([*others, tampered], now=120)

    assert selection.missing_component_types == {COMMODITY}
    assert not selection.complete
    assert selection.dropped == ((tampered, "knowledge claim signature is invalid"),)


def test_select_active_claims_treats_malformed_signature_material_as_invalid(auditor):
    signed = claim(auditor, COMMODITY)
    garbage_signature = dataclasses.replace(signed, signature="not-hex")
    garbage_key = dataclasses.replace(signed, public_key="zz")

    selection = select_active_claims([garbage_signature, garbage_key], now=120)

    assert selection.active == ()
    assert [reason for _, reason in selection.dropped] == ["knowledge claim signature is invalid"] * 2
    assert claim_rejection_reason(signed, 120) is None
    assert claim_rejection_reason(signed, 200) == "knowledge claim is expired"


def test_select_active_claims_reports_invalid_signature_before_expiry(auditor):
    signed = claim(auditor, COMMODITY)
    tampered_and_expired = dataclasses.replace(signed, signature=flip_last_hex_digit(signed.signature))

    assert claim_rejection_reason(tampered_and_expired, now=999) == "knowledge claim signature is invalid"
    assert select_active_claims([], now=120).missing_component_types == {CURRENCY_ANCHOR, FIAT_TRADE, CRYPTO_TRADE, COMMODITY}
