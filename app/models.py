import enum
from datetime import datetime, timezone
from sqlalchemy import (
    Column,
    Integer,
    BigInteger,
    String,
    Text,
    DateTime,
    Enum,
    Index,
    ForeignKey,
    CheckConstraint,
)
from app.db import Base


class SwapStatus(str, enum.Enum):
    """
    Swap lifecycle. The worker is the only writer after PENDING; every transition is
    a compare-and-set on the current status (see worker._transition).

        PENDING ─(paid: invoice ACCEPTED)─► INVOICE_HOLD ─(settle + payout tx sent, same tick)─► SUCCESS
           │                                    │
           ▼                                    ▼
        EXPIRED (never paid)                 FAILED (refunded: hold invoice canceled)

        MANUAL_REVIEW: anything outside the rules (an invariant broke, or an edge case
                       nobody handles yet). The service halts and refuses to start
                       until an operator resolves it.
    """
    PENDING = "PENDING"                # hold invoice issued, waiting for payment
    INVOICE_HOLD = "INVOICE_HOLD"      # paid, hold invoice ACCEPTED: waits for the next payout
    SUCCESS = "SUCCESS"                # invoice settled and payout tx sent (terminal)
    FAILED = "FAILED"                  # refunded: hold invoice canceled, payer keeps their sats (terminal)
    EXPIRED = "EXPIRED"                # invoice expired/canceled unpaid (terminal)
    MANUAL_REVIEW = "MANUAL_REVIEW"


def _now():
    return datetime.now(timezone.utc)


class Swap(Base):
    __tablename__ = "swaps"

    id = Column(Integer, primary_key=True, autoincrement=True)
    payment_hash = Column(String(64), unique=True, nullable=False, index=True)
    preimage = Column(String(64), nullable=False)  # Secret to settle hold invoice
    btc_address = Column(String(128), nullable=False)
    amount_sat = Column(BigInteger, nullable=False)
    gross_sat = Column(BigInteger, nullable=False)  # amount - service fee: payout + miner fee come out of it
    payout_sat = Column(BigInteger, nullable=True)  # set on SUCCESS: gross_sat - actual_fee_sat
    fee_rate_sat_vb = Column(Integer, nullable=True)  # rate the payout tx was funded at
    invoice = Column(Text, nullable=False)

    # Service fee split, fixed at creation: amount_sat = gross_sat + operator_fee_sat + community_fee_sat.
    # The community is owed community_fee_sat only once the swap is SUCCESS (see app/community.py).
    community_id = Column(Integer, ForeignKey("communities.id"), nullable=True, index=True)
    operator_fee_sat = Column(BigInteger, nullable=False)
    community_fee_sat = Column(BigInteger, nullable=False)  # 0 without a community

    # Payout transaction (set on SUCCESS). Shared by every swap paid in the same tick:
    # one tx pays all of them, one output each.
    raw_tx = Column(Text, nullable=True)  # hex
    txid = Column(String(64), nullable=True, index=True)
    actual_fee_sat = Column(BigInteger, nullable=True)  # this swap's share of the miner fee

    status = Column(Enum(SwapStatus), default=SwapStatus.PENDING, nullable=False, index=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=_now, nullable=False)
    updated_at = Column(DateTime, default=_now, onupdate=_now, nullable=False)

    __table_args__ = (
        Index("ix_swaps_status_created_at", "status", "created_at"),
    )


class Community(Base):
    """A Lightning service (exchange, wallet...) that sends us its users and gets a share
    of the service fee. Registered by hand (scripts/register_community.sh) and paid by
    hand: what we owe is derived, never stored (app.community.owed_sat)."""
    __tablename__ = "communities"
    # The name is a DNS label (<address>@<name>.<domain>), enforced by the database too: a
    # row inserted by hand cannot hold uppercase or anything else. Same rule as
    # app.community.valid_name: 1-32 of a-z 0-9 '-', no '-' at either end, and no '--' at
    # positions 3-4 (that is the "xn--" punycode form, shown as unicode by browsers).
    __table_args__ = (CheckConstraint(
        "length(name) BETWEEN 1 AND 32"
        " AND name NOT GLOB '*[^a-z0-9-]*'"
        " AND name NOT GLOB '-*' AND name NOT GLOB '*-'"
        " AND substr(name, 3, 2) <> '--'",
        name="ck_communities_name_dns_label"),
        # Telegram username of the community's admin (app.community.TELEGRAM_RE), lowercase
        # and without "@": the watchdog lets it /subscribe to its community's notices.
        CheckConstraint(
            "telegram_username IS NULL OR (length(telegram_username) BETWEEN 5 AND 32"
            " AND telegram_username NOT GLOB '*[^a-z0-9_]*')",
            name="ck_communities_telegram_username"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(32), unique=True, nullable=False)  # public slug: ?community=<name>
    contact = Column(Text, nullable=False)  # free text for the operator to arrange payments. Private.
    # Admin's Telegram username (lowercase, no "@"): only the watchdog reads it, to send the
    # admin its community's earnings. Never in the API nor in ln2oc's logs.
    telegram_username = Column(String(32), nullable=True)
    created_at = Column(DateTime, default=_now, nullable=False)


class CommunityWithdrawal(Base):
    """A payment of the operator to a community, made by hand outside the service."""
    __tablename__ = "community_withdrawals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    community_id = Column(Integer, ForeignKey("communities.id"), nullable=False, index=True)
    amount_sat = Column(BigInteger, nullable=False)
    created_at = Column(DateTime, default=_now, nullable=False)


class Instance(Base):
    """What this database belongs to: the network and the LND node (identity pubkey) it was
    created with. Written once, on the first start; every later start must match, or the
    service refuses to run. A database holds preimages and invoices of ONE node: it must
    never be used with another one (e.g. a dev instance pointed at prod's data). The node
    key comes from the seed, so a wallet recovered on another machine still matches."""
    __tablename__ = "instance"
    __table_args__ = (CheckConstraint("id = 1", name="ck_instance_single_row"),)

    id = Column(Integer, primary_key=True)
    bitcoin_network = Column(String(16), nullable=False)
    lnd_pubkey = Column(String(66), nullable=False)
    created_at = Column(DateTime, default=_now, nullable=False)
