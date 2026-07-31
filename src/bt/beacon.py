"""mIRC-like local market discovery over a BT Bluetooth beacon.

The beacon is a replaceable neighbourhood carrier, not a market authority. It
keeps only short-lived, signed presence and offer metadata; direct messages are
consent handoffs whose ciphertext remains opaque to the beacon.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .bluetooth import SignedMessage

PROTOCOL = "bt.market-beacon.v1"
SERVICE_UUID = "e6e0b4c8-9591-4a0b-8b22-64c10ab40a01"
REQUEST_CHARACTERISTIC_UUID = "e6e0b4c8-9591-4a0b-8b22-64c10ab40a02"
EVENT_CHARACTERISTIC_UUID = "e6e0b4c8-9591-4a0b-8b22-64c10ab40a03"
PRESENCE_TTL_SECONDS = 90
LISTING_TTL_SECONDS = 900
_CHANNEL = re.compile(r"^#(?:near/[a-z0-9:_-]+|market/PLS|game/[a-z0-9:_-]+)$")
_NICK = re.compile(r"^[A-Za-z0-9_-]{2,24}$")


def validate_channel(channel: str) -> str:
    if not isinstance(channel, str) or not _CHANNEL.fullmatch(channel):
        raise ValueError("unsupported local market channel")
    return channel


@dataclass(frozen=True)
class Presence:
    peer: str
    nickname: str
    channel: str
    zone_cid: str
    seen_at: int
    identity_cid: str = ""

    def active(self, now: int) -> bool:
        return now - self.seen_at <= PRESENCE_TTL_SECONDS

    def to_dict(self) -> dict[str, object]:
        return {"channel": self.channel, "identity_cid": self.identity_cid, "nickname": self.nickname,
                "peer": self.peer, "seen_at": self.seen_at, "zone_cid": self.zone_cid}


@dataclass(frozen=True)
class LocalOffer:
    offer_id: str
    peer: str
    channel: str
    summary: str
    price_pls_wei: int
    expires_at: int

    def active(self, now: int) -> bool:
        return now <= self.expires_at

    def to_dict(self) -> dict[str, object]:
        return {"channel": self.channel, "expires_at": self.expires_at, "offer_id": self.offer_id,
                "peer": self.peer, "price_pls_wei": self.price_pls_wei, "summary": self.summary}


class MarketBeacon:
    """Deterministic in-memory state behind a BlueZ GATT peripheral."""

    def __init__(self) -> None:
        self._presence: dict[tuple[str, str], Presence] = {}
        self._offers: dict[str, LocalOffer] = {}
        self._dms: list[SignedMessage] = []

    def ingest(self, message: SignedMessage, *, now: int) -> bool:
        if not message.verify():
            raise ValueError("market beacon rejects invalid signature")
        if message.created_at > now or now - message.created_at > PRESENCE_TTL_SECONDS:
            raise ValueError("market beacon rejects stale message")
        payload = message.payload
        if message.message_type == "presence":
            channel = validate_channel(str(payload.get("channel", "")))
            nick, zone = str(payload.get("nickname", "")), str(payload.get("zone_cid", ""))
            if not _NICK.fullmatch(nick) or not zone:
                raise ValueError("presence needs valid nickname and zone CID")
            self._presence[(message.sender, channel)] = Presence(message.sender, nick, channel, zone, message.created_at, str(payload.get("identity_cid", "")))
            return True
        if message.message_type == "offer":
            channel = validate_channel(str(payload.get("channel", "")))
            expiry, price = payload.get("expires_at"), payload.get("price_pls_wei")
            if not isinstance(expiry, int) or not isinstance(price, int) or price <= 0 or expiry <= now or expiry - now > LISTING_TTL_SECONDS:
                raise ValueError("invalid local offer expiry or PLS price")
            summary = str(payload.get("summary", "")).strip()
            if not summary or len(summary) > 160:
                raise ValueError("offer summary is required and limited to 160 characters")
            self._offers[message.message_id] = LocalOffer(message.message_id, message.sender, channel, summary, price, expiry)
            return True
        if message.message_type in {"dm-invite", "dm-accept", "dm-ciphertext"}:
            recipient = str(payload.get("recipient", ""))
            if not recipient or len(self._dms) >= 256:
                raise ValueError("direct message requires recipient or inbox is full")
            self._dms.append(message)
            return True
        raise ValueError("message is not accepted by the market beacon")

    def who(self, channel: str, *, now: int) -> list[dict[str, object]]:
        channel = validate_channel(channel)
        self._reap(now)
        return [item.to_dict() for item in sorted(self._presence.values(), key=lambda p: (p.nickname.casefold(), p.peer)) if item.channel == channel]

    def offers(self, channel: str, *, now: int) -> list[dict[str, object]]:
        channel = validate_channel(channel)
        self._reap(now)
        return [item.to_dict() for item in sorted(self._offers.values(), key=lambda o: (o.price_pls_wei, o.offer_id)) if item.channel == channel]

    def channels(self, *, now: int) -> list[dict[str, object]]:
        self._reap(now)
        names = sorted({item.channel for item in self._presence.values()} | {item.channel for item in self._offers.values()})
        return [{"channel": name, "members": len(self.who(name, now=now)), "offers": len(self.offers(name, now=now))} for name in names]

    def snapshot(self, *, now: int) -> dict[str, object]:
        """A deterministic, public-only response for an IRC-style ``/WHO`` view."""
        return {
            "protocol": PROTOCOL,
            "channels": self.channels(now=now),
            "people": [item for channel in self.channels(now=now) for item in self.who(str(channel["channel"]), now=now)],
        }

    def direct_messages_for(self, peer: str) -> list[SignedMessage]:
        return [message for message in self._dms if message.payload.get("recipient") == peer]

    def _reap(self, now: int) -> None:
        self._presence = {key: value for key, value in self._presence.items() if value.active(now)}
        self._offers = {key: value for key, value in self._offers.items() if value.active(now)}
