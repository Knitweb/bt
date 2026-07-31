"""Immutable P2P manifests for numeric and binary artifacts.

The manifest is the thing peers sign and gossip.  Its payload bytes live in a
content-addressed store and are never decoded by the Bluetooth carrier.  This
keeps consensus data integer-only while allowing research files such as Parquet
or NPY to be replicated safely.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from .canonical import record_id

INTEGER = "integer"
VFLOAT = "vfloat"
IEEE754_PAYLOAD = "ieee754-payload"
NUMERIC_MODES = frozenset({INTEGER, VFLOAT, IEEE754_PAYLOAD})


def payload_cid(payload: bytes) -> str:
    if not isinstance(payload, bytes):
        raise TypeError("payload must be bytes")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class ArtifactManifest:
    """Canonical metadata for one immutable payload object.

    ``vfloat`` values are fixed-point integers and require a positive scale.
    Raw IEEE-754 values are permitted only *inside* the payload blob; their
    encoding is identified but no float crosses into this canonical record.
    """

    cid: str
    media_type: str
    schema: str
    numeric_mode: str
    producer: str
    created_at: int
    byte_length: int
    scale: int | None = None
    observed_from: int | None = None
    observed_to: int | None = None

    def __post_init__(self) -> None:
        if not self.cid.startswith("sha256:") or len(self.cid) != 71:
            raise ValueError("cid must be a sha256 payload identifier")
        if not self.media_type or not self.schema or not self.producer:
            raise ValueError("media_type, schema and producer are required")
        if self.numeric_mode not in NUMERIC_MODES:
            raise ValueError("unknown numeric_mode")
        for name, value in (("created_at", self.created_at), ("byte_length", self.byte_length)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.numeric_mode == VFLOAT:
            if isinstance(self.scale, bool) or not isinstance(self.scale, int) or self.scale <= 0:
                raise ValueError("vfloat manifest requires a positive integer scale")
        elif self.scale is not None:
            raise ValueError("scale is allowed only for vfloat manifests")
        if (self.observed_from is None) != (self.observed_to is None):
            raise ValueError("observed range requires both endpoints")
        if self.observed_from is not None:
            if not isinstance(self.observed_from, int) or not isinstance(self.observed_to, int):
                raise TypeError("observed range must use integer timestamps")
            if self.observed_to < self.observed_from:
                raise ValueError("observed_to must not precede observed_from")

    @property
    def manifest_id(self) -> str:
        return record_id("artifact", self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "byte_length": self.byte_length,
            "cid": self.cid,
            "created_at": self.created_at,
            "media_type": self.media_type,
            "numeric_mode": self.numeric_mode,
            "producer": self.producer,
            "schema": self.schema,
        }
        if self.scale is not None:
            value["scale"] = self.scale
        if self.observed_from is not None:
            value["observed_from"] = self.observed_from
            value["observed_to"] = self.observed_to
        return value

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ArtifactManifest":
        return cls(
            cid=str(value["cid"]), media_type=str(value["media_type"]), schema=str(value["schema"]),
            numeric_mode=str(value["numeric_mode"]), producer=str(value["producer"]),
            created_at=int(value["created_at"]), byte_length=int(value["byte_length"]),
            scale=None if value.get("scale") is None else int(value["scale"]),
            observed_from=None if value.get("observed_from") is None else int(value["observed_from"]),
            observed_to=None if value.get("observed_to") is None else int(value["observed_to"]),
        )
