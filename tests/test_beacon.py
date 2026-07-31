from __future__ import annotations

import pytest

from bt.beacon import LISTING_TTL_SECONDS, MarketBeacon
from bt.bluetooth import SignedMessage
from bt.keys import Keypair


def _message(key, kind, payload, nonce):
    return SignedMessage.sign(kind, payload, key, created_at=100, nonce=nonce)


def test_beacon_tracks_opt_in_presence_offers_and_reaps_expired_records():
    alice = Keypair.generate(); beacon = MarketBeacon()
    beacon.ingest(_message(alice, "presence", {"channel": "#near/zone:abc", "nickname": "Alice", "zone_cid": "zone:abc"}, "p"), now=101)
    beacon.ingest(_message(alice, "offer", {"channel": "#market/PLS", "summary": "AR route credit", "price_pls_wei": 800, "expires_at": 100 + LISTING_TTL_SECONDS}, "o"), now=101)
    assert beacon.who("#near/zone:abc", now=102)[0]["nickname"] == "Alice"
    assert beacon.offers("#market/PLS", now=102)[0]["price_pls_wei"] == 800
    assert beacon.channels(now=102)
    snapshot = beacon.snapshot(now=102)
    assert snapshot["protocol"] == "bt.market-beacon.v1"
    assert snapshot["people"][0]["peer"].startswith("bt:")
    assert beacon.who("#near/zone:abc", now=200) == []


def test_beacon_requires_valid_channel_and_consent_addressed_dm():
    key = Keypair.generate(); beacon = MarketBeacon()
    with pytest.raises(ValueError):
        beacon.ingest(_message(key, "presence", {"channel": "#global", "nickname": "Alice", "zone_cid": "z"}, "bad"), now=100)
    invite = _message(key, "dm-invite", {"recipient": "bt:peer", "ciphertext_cid": "cid:opaque"}, "dm")
    assert beacon.ingest(invite, now=100)
    assert beacon.direct_messages_for("bt:peer") == [invite]
