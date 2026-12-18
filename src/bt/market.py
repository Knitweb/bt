"""High-level BT market facade."""

from __future__ import annotations

from .actors import Actor, ActorRegistry
from .bluetooth import clock_skew
from .models import Pair, SignedOrder, Trade
from .orderbook import OrderBook
from .p2p import Envelope, PeerStore
from .readiness import REAL_FUNDS, SIGNED_DRY_RUN, DexReadinessReport, assess_pair_readiness
from .settlement import SettlementPlan, plan_settlement
from .trust import SignedAttestation, TrustBook


class BtMarket:
    def __init__(
        self, pair: Pair, trust_book: TrustBook | None = None, actor_registry: ActorRegistry | None = None,
        max_clock_skew: int | None = None,
    ) -> None:
        self.pair = pair
        self.max_clock_skew = clock_skew(max_clock_skew)
        self.orderbook = OrderBook(pair)
        self.trust_book = trust_book or TrustBook()
        self.actor_registry = actor_registry or ActorRegistry()
        self.peer_store = PeerStore()
        self._real_funds_orders: set[str] = set()

    def register_actor(self, actor: Actor) -> None:
        self.actor_registry.add(actor)

    def submit_order(self, signed_order: SignedOrder, now: int | None = None) -> str:
        self.actor_registry.require_transactor(signed_order.order.maker)
        return self.orderbook.add(signed_order, now=now)

    def submit_real_funds_order(
        self,
        signed_order: SignedOrder,
        *,
        settlement_contract: str,
        audit_reference: str,
        receipt_checks: str,
        now: int | None = None,
    ) -> str:
        report = self.readiness_report(
            mode=REAL_FUNDS,
            settlement_contract=settlement_contract,
            audit_reference=audit_reference,
            receipt_checks=receipt_checks,
        )
        if not report.real_funds_ready:
            raise ValueError(report.explain())
        if signed_order.order_id in self.orderbook and self.order_mode(signed_order.order_id) == SIGNED_DRY_RUN:
            raise ValueError(
                f"order {signed_order.order_id} is already booked as a signed dry-run and stays one; "
                "sign a new order to submit real funds"
            )
        order_id = self.submit_order(signed_order, now=now)
        self._real_funds_orders.add(order_id)
        return order_id

    def order_mode(self, order_id: str) -> str:
        """``real_funds`` only for an order accepted by ``submit_real_funds_order``; any other is a signed dry-run.

        An order booked as a signed dry-run keeps that label: ``submit_real_funds_order``
        refuses its order ID, the canonical hash of the order content, so the same
        content signed again is refused too.
        """
        return REAL_FUNDS if order_id in self._real_funds_orders else SIGNED_DRY_RUN

    def readiness_report(
        self,
        *,
        mode: str = SIGNED_DRY_RUN,
        settlement_contract: str = "",
        audit_reference: str = "",
        receipt_checks: str = "",
    ) -> DexReadinessReport:
        return assess_pair_readiness(
            self.pair,
            mode=mode,
            settlement_contract=settlement_contract,
            audit_reference=audit_reference,
            receipt_checks=receipt_checks,
        )

    def submit_attestation(self, signed_attestation: SignedAttestation, now: int | None = None) -> str:
        return self.trust_book.add(signed_attestation, now=now)

    def ingest_envelope(self, envelope: Envelope, now: int | None = None) -> bool:
        # Verify and de-duplicate first; nothing is recorded yet.
        if not envelope.verify():
            raise ValueError("envelope signature is invalid")
        if envelope.envelope_id in self.peer_store:
            return False
        # Like order expiry, the clock is the caller's: with ``now`` an envelope dated more than
        # ``max_clock_skew`` ahead of it is refused (#79). How old it is is never the skew's business.
        if now is not None and envelope.created_at - now > self.max_clock_skew:
            raise ValueError("envelope is dated too far in the future")

        # SECURITY: bind the envelope sender to the inner payload's authority.
        # The envelope signature (→ sender) and the inner order/attestation signature
        # are verified independently, but without this check peer X could relay peer
        # Y's validly-signed order/attestation in an envelope X signed: both signatures
        # verify, yet the message would be recorded and reputation-/attribution-keyed
        # to the wrong peer (sender X, author Y). Reject the mismatch before it ever
        # enters the peer store.
        parsed: SignedOrder | SignedAttestation | None = None
        if envelope.message_type == "order":
            parsed = SignedOrder.from_dict(envelope.payload)
            if envelope.sender != parsed.order.maker:
                raise ValueError("envelope sender does not match order maker")
        elif envelope.message_type == "attestation":
            parsed = SignedAttestation.from_dict(envelope.payload)
            if envelope.sender != parsed.attestation.issuer:
                raise ValueError("envelope sender does not match attestation issuer")

        # Authorise and validate (actor registry, pair, expiry, inner signature) BEFORE
        # the envelope is recorded. A rejected message must not be kept in the peer
        # store: the store de-duplicates by envelope id, so a recorded-but-rejected
        # order could never be accepted once its actor registers.
        if isinstance(parsed, SignedOrder):
            self.submit_order(parsed, now=now)
        elif isinstance(parsed, SignedAttestation):
            self.submit_attestation(parsed, now=now)
        self.peer_store.ingest(envelope, verify_signature=False)  # verified above
        return True

    def match(self, now: int | None = None) -> list[Trade]:
        return self.orderbook.match(now=now, trust_book=self.trust_book)

    def settlement_plan(self, trade: Trade) -> SettlementPlan:
        return plan_settlement(trade)

    def explain_peer(self, peer_id: str, now: int | None = None) -> str:
        return self.trust_book.explain(peer_id, now=now)
