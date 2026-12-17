"""Seeded randomized property tests for the basket and integer quote rounding.

Covers the property-test acceptance of issue #7 (``normalise_weights``), issue #10
(quote rounding) and deterministic replay of the basket spec.

``hypothesis`` is not a dependency of this repository, so each test draws from its
own ``random.Random`` with a fixed seed: the runs are reproducible and add no
dependency. Every assertion message carries the offending input.
"""

from __future__ import annotations

import random

from bt.actors import VOTEBANK_DAO, Actor, ActorRegistry
from bt.basket import (
    COMMODITY,
    CRYPTO_TRADE,
    CURRENCY_ANCHOR,
    FIAT_TRADE,
    REQUIRED_COMPONENTS,
    WEIGHT_SCALE,
    BasketSpec,
    VBankWeightPoint,
    bt_genesis_spec,
    derive_weights_from_vbank_series,
    normalise_weights,
)
from bt.keys import Keypair
from bt.models import BUY, SELL, Order, SignedOrder
from bt.money import BT_MAX_ATOMS, BT_SCALE, max_atoms_for_decimals, quote_amount_atoms
from bt.orderbook import OrderBook

COMPONENTS = sorted(REQUIRED_COMPONENTS)


def _is_plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# --- #7: normalise_weights -------------------------------------------------------------


def test_normalise_weights_sums_to_exactly_one_million_for_random_positive_vectors():
    rng = random.Random(0x0007_0001)
    for upper in (3, 1_000, 10**6, 10**12, 10**30):
        for _ in range(2_000):
            raw = {name: rng.randint(1, upper) for name in COMPONENTS}
            weights = normalise_weights(raw)
            total = sum(raw.values())

            assert set(weights) == REQUIRED_COMPONENTS, raw
            assert all(_is_plain_int(value) for value in weights.values()), raw
            assert all(0 <= value <= WEIGHT_SCALE for value in weights.values()), (raw, weights)
            assert sum(weights.values()) == WEIGHT_SCALE, (raw, weights)
            for name, value in weights.items():
                floor_share = raw[name] * WEIGHT_SCALE // total
                # The residual ppm is handed out one atom at a time (largest remainder).
                assert floor_share <= value <= floor_share + 1, (raw, name, value)


def test_normalise_weights_sums_to_exactly_one_million_with_zero_components():
    rng = random.Random(0x0007_0002)
    for _ in range(4_000):
        raw = {name: rng.choice((0, 0, rng.randint(1, 10**9))) for name in COMPONENTS}
        if not any(raw.values()):
            raw[rng.choice(COMPONENTS)] = rng.randint(1, 10**9)
        weights = normalise_weights(raw)

        assert sum(weights.values()) == WEIGHT_SCALE, (raw, weights)
        assert all(_is_plain_int(value) and value >= 0 for value in weights.values()), (raw, weights)
        for name, value in raw.items():
            if value == 0:
                assert weights[name] == 0, (raw, weights)


def test_normalise_weights_extreme_vectors_still_sum_to_one_million():
    extremes = (
        (1, 10**18, 1, 1),
        (10**18, 1, 1, 1),
        (1, 1, 1, 1),
        (1, 1, 1, 0),
        (7, 7, 7, 7),
        (3, 2, 1, 1),
        (1, 0, 0, 0),
        (WEIGHT_SCALE, WEIGHT_SCALE, WEIGHT_SCALE, WEIGHT_SCALE - 1),
    )
    for values in extremes:
        raw = dict(zip(COMPONENTS, values))
        weights = normalise_weights(raw)
        assert sum(weights.values()) == WEIGHT_SCALE, (raw, weights)
        assert all(_is_plain_int(value) and value >= 0 for value in weights.values()), (raw, weights)

    assert set(normalise_weights(dict.fromkeys(COMPONENTS, 5)).values()) == {250_000}


def test_normalise_weights_residual_rule_is_deterministic_and_order_independent():
    rng = random.Random(0x0007_0003)
    for _ in range(3_000):
        raw = {name: rng.randint(0, 10**rng.randint(1, 15)) for name in COMPONENTS}
        if not any(raw.values()):
            raw[COMPONENTS[0]] = 1
        expected = normalise_weights(raw)

        assert normalise_weights(dict(raw)) == expected, raw
        names = COMPONENTS[:]
        rng.shuffle(names)
        reordered = {name: raw[name] for name in names}
        assert normalise_weights(reordered) == expected, (raw, names)

        # Scaling every input by the same factor must not move a single ppm.
        factor = rng.randint(2, 10**6)
        assert normalise_weights({name: value * factor for name, value in raw.items()}) == expected, (raw, factor)


def test_normalise_weights_residual_ppm_goes_to_the_greatest_name_on_equal_remainders():
    # 1_000_000 / 3 leaves a one-ppm residual and three equal fractional remainders.
    # The replay rule is: ties on the remainder go to the lexicographically greatest name.
    weights = normalise_weights({CURRENCY_ANCHOR: 1, FIAT_TRADE: 1, CRYPTO_TRADE: 1, COMMODITY: 0})

    assert weights == {CURRENCY_ANCHOR: 333_333, FIAT_TRADE: 333_334, CRYPTO_TRADE: 333_333, COMMODITY: 0}


def _random_point(rng: random.Random, index: int, now: int, window: int) -> VBankWeightPoint:
    return VBankWeightPoint(
        point_id=f"prop:{index}",
        observed_at=now - rng.randint(-50, 3 * window),  # from slightly in the future to well past the window
        weights_ppm={name: rng.randint(1, WEIGHT_SCALE) for name in COMPONENTS},
        participation_ppm=rng.randint(1, WEIGHT_SCALE),
        confidence_ppm=rng.randint(1, WEIGHT_SCALE),
        source=f"vbank://prop/{index}",
    )


def test_vbank_derived_weights_sum_to_exactly_one_million_after_influence():
    rng = random.Random(0x0007_0004)
    for trial in range(1_500):
        window = rng.randint(1, 10**7)
        now = rng.randint(10**6, 10**9)
        points = tuple(_random_point(rng, index, now, window) for index in range(rng.randint(1, 6)))

        weights = derive_weights_from_vbank_series(points, now=now, window_seconds=window)
        shuffled = list(points)
        rng.shuffle(shuffled)

        assert sum(weights.values()) == WEIGHT_SCALE, (trial, now, window, points)
        assert all(_is_plain_int(value) and 0 <= value <= WEIGHT_SCALE for value in weights.values()), (trial, weights)
        assert derive_weights_from_vbank_series(tuple(shuffled), now=now, window_seconds=window) == weights, (trial, points)


# --- #10: integer quote rounding ----------------------------------------------------------


def test_quote_amount_atoms_never_underpays_seller_for_random_price_and_quantity():
    rng = random.Random(0x0010_0001)
    caps = (10, 1_000, BT_SCALE, 10**11, BT_MAX_ATOMS)
    for _ in range(20_000):
        price = rng.randint(1, rng.choice(caps))
        quantity = rng.randint(1, rng.choice(caps))
        if rng.random() < 0.15:
            quantity = rng.randint(1, 1_000) * BT_SCALE  # divisible by construction
        exact = price * quantity
        floor = exact // BT_SCALE

        quote = quote_amount_atoms(price, quantity)

        assert _is_plain_int(quote), (price, quantity)
        assert quote >= floor, (price, quantity, quote)
        assert quote * BT_SCALE >= exact, (price, quantity, quote)
        assert quote * BT_SCALE - exact < BT_SCALE, (price, quantity, quote)  # never a whole atom too much
        assert quote == -(-exact // BT_SCALE), (price, quantity, quote)
        # Ceiling adds exactly one atom on a non-divisible product and nothing otherwise.
        assert quote == floor + (1 if exact % BT_SCALE else 0), (price, quantity, quote)


def test_quote_amount_atoms_boundary_cases():
    assert quote_amount_atoms(1, 1) == 1  # 1e-8 truncates to 0 atoms; the seller still gets one
    assert quote_amount_atoms(3, 33_333_334) == 2  # 100_000_002 / 1e8: floor 1, ceiling 2
    assert quote_amount_atoms(BT_SCALE, 5) == 5  # divisible: exact, no extra atom
    assert quote_amount_atoms(BT_MAX_ATOMS, BT_SCALE) == BT_MAX_ATOMS


def test_quote_amount_atoms_uses_each_assets_decimal_scale():
    rng = random.Random(0x0010_0002)
    for decimals in (0, 1, 6, 8, 12, 18):
        scale = 10**decimals
        cap = max_atoms_for_decimals(decimals)
        for _ in range(3_000):
            price = rng.randint(1, rng.choice((10, scale, cap)))
            quantity = rng.randint(1, rng.choice((10, scale, cap)))
            exact = price * quantity

            quote = quote_amount_atoms(
                price,
                quantity,
                decimals,
                max_price_atoms=cap,
                max_quantity_atoms=cap,
            )

            assert quote * scale >= exact, (decimals, price, quantity, quote)
            assert quote == exact // scale + (1 if exact % scale else 0), (decimals, price, quantity, quote)


def test_quote_amount_atoms_never_underpays_across_partial_fills():
    rng = random.Random(0x0010_0003)
    for _ in range(5_000):
        price = rng.randint(1, rng.choice((7, 1_000, BT_SCALE, 10**10)))
        parts = [rng.randint(1, rng.choice((3, 10**3, 10**7))) for _ in range(rng.randint(1, 8))]
        total = sum(parts)

        quotes = [quote_amount_atoms(price, part) for part in parts]
        whole = quote_amount_atoms(price, total)

        for part, quote in zip(parts, quotes):
            assert quote * BT_SCALE >= price * part, (price, part, quote)
        assert sum(quotes) * BT_SCALE >= price * total, (price, parts)
        assert sum(quotes) >= whole, (price, parts)
        assert sum(quotes) - whole <= len(parts) - 1, (price, parts)  # at most one extra atom per fill


def test_orderbook_fills_never_underpay_seller_including_partial_and_min_quantity_fills(pair):
    rng = random.Random(0x0010_0004)
    makers = [Keypair.from_private_hex(f"{index + 1:02x}" * 32) for index in range(6)]
    for trial in range(300):
        book = OrderBook(pair)
        for index in range(rng.randint(2, 6)):
            maker = makers[index]
            side = BUY if index % 2 == 0 else SELL
            quantity = rng.randint(1, rng.choice((5, 10**4, 10**9)))
            order = Order(
                maker=maker.peer_id,
                pair=pair,
                side=side,
                price_atoms=rng.randint(100, 120) if side == SELL else rng.randint(120, 140),
                quantity_atoms=quantity,
                min_quantity_atoms=rng.randint(0, quantity) if rng.random() < 0.4 else 0,
                expires_at=10_000,
                nonce=f"t{trial}-{index}",
                created_at=100 + index,
            )
            book.add(SignedOrder.sign(order, maker), now=200)

        for trade in book.match(now=200):
            exact = trade.price_atoms * trade.quantity_atoms
            quote = trade.quote_quantity_atoms

            assert quote * BT_SCALE >= exact, (trial, trade.to_dict())
            assert quote == exact // BT_SCALE + (1 if exact % BT_SCALE else 0), (trial, trade.to_dict())


# --- deterministic replay of the basket spec ------------------------------------------------


def test_basket_spec_replay_is_deterministic_for_random_vbank_series():
    rng = random.Random(0x0007_0005)
    votebank = Keypair.from_private_hex("11" * 32)
    registry = ActorRegistry()
    registry.add(Actor("dao:vbank", VOTEBANK_DAO, votebank.peer_id, identified=True))
    for trial in range(150):
        now = rng.randint(10**7, 10**9)
        points = tuple(
            VBankWeightPoint(
                point_id=f"replay:{trial}:{index}",
                # Keep every component comfortably positive: a zero derived weight is
                # rejected by BasketComponent validation, which is not a replay concern.
                observed_at=now - rng.randint(0, 40 * 86_400),
                weights_ppm={name: rng.randint(50_000, 400_000) for name in COMPONENTS},
                participation_ppm=rng.randint(1, WEIGHT_SCALE),
                confidence_ppm=rng.randint(1, WEIGHT_SCALE),
                source=f"vbank://replay/{index}",
            )
            for index in range(rng.randint(1, 6))
        )
        shuffled = list(points)
        rng.shuffle(shuffled)

        first = bt_genesis_spec(votebank, registry, now, points)
        second = bt_genesis_spec(votebank, registry, now, points)
        reordered = bt_genesis_spec(votebank, registry, now, tuple(shuffled))

        assert first.verify(registry), trial
        assert first.spec_id == second.spec_id == reordered.spec_id, (trial, points)
        assert first.signature == second.signature == reordered.signature, (trial, points)
        assert first.spec.target_index_atoms() == reordered.spec.target_index_atoms(), (trial, points)
        assert sum(component.weight_ppm for component in first.spec.components) == WEIGHT_SCALE, (trial, points)
        # A node that only has the serialised spec derives the same identity.
        assert BasketSpec.from_dict(first.spec.to_dict()).spec_id == first.spec_id, trial
