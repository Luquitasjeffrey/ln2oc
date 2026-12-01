"""Communities: Lightning services that send us their users (?community=<name> in the
LNURL-pay request, or the subdomain of the Lightning Address: <address>@<name>.<domain>) and are owed a share of the service fee of every SUCCESS swap.

Nothing here moves money: the operator pays each community by hand and records it as a
withdrawal. What is owed is derived from the swaps, never kept as a counter:

    owed = sum(community_fee_sat of its SUCCESS swaps) - sum(its withdrawals)

so the worker never touches communities, and a swap resolved by hand to SUCCESS counts."""
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Community, CommunityWithdrawal, Swap, SwapStatus

# Goes into URLs as is: lowercase like a Lightning Address name, nothing to escape.
# A DNS label too (<address>@<name>.<domain>); the database enforces the same rule
# (models.Community): no '-' at either end, no '--' at positions 3-4 (punycode "xn--").
NAME_RULE = "1-32 characters: a-z, 0-9 and '-', not at either end, no '--' as 3rd-4th"
_NAME_RE = re.compile(r"(?!..--)[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")
# A name is also a subdomain (<address>@<name>.<domain>): never one we use, or might, for
# something else.
RESERVED_NAMES = frozenset({
    "www", "api", "docs", "lnd", "admin", "app", "web", "static", "status", "watchdog",
    "mail", "smtp", "ftp", "ns1", "ns2", "dev", "test", "staging",
    "mainnet", "testnet", "testnet4", "regtest", "signet",
})


# Telegram usernames: 5-32 of letters, digits and '_', case-insensitive. Stored lowercase,
# without "@" (the database enforces it too: models.Community).
TELEGRAM_RULE = "5-32 characters: a-z, 0-9 and '_' (with or without '@')"
_TELEGRAM_RE = re.compile(r"[a-z0-9_]{5,32}")


class CommunityError(Exception):
    pass


def valid_name(name: str) -> bool:
    return _NAME_RE.fullmatch(name) is not None


def normalize_telegram_username(raw: str | None) -> str | None:
    """'@Fulano' -> 'fulano'; empty -> None (no admin to notify)."""
    raw = (raw or "").strip().removeprefix("@").lower()
    if not raw:
        return None
    if _TELEGRAM_RE.fullmatch(raw) is None:
        raise CommunityError(f"invalid Telegram username {raw!r} ({TELEGRAM_RULE})")
    return raw


def get_by_name(db: Session, name: str) -> Community | None:
    if not valid_name(name):
        return None
    return db.execute(select(Community).where(Community.name == name)).scalar_one_or_none()


def register(db: Session, name: str, contact: str, telegram_username: str | None = None) -> Community:
    if not valid_name(name):
        raise CommunityError(f"invalid name {name!r} ({NAME_RULE})")
    if name in RESERVED_NAMES:
        raise CommunityError(f"reserved name {name!r}: it is (or may be) a subdomain of the service")
    contact = contact.strip()
    if not contact:
        raise CommunityError("contact is required")
    if get_by_name(db, name) is not None:
        raise CommunityError(f"community {name!r} already exists")
    community = Community(name=name, contact=contact,
                          telegram_username=normalize_telegram_username(telegram_username))
    db.add(community)
    db.commit()
    db.refresh(community)
    return community


def set_telegram_username(db: Session, name: str, telegram_username: str | None) -> Community:
    """Changes (or with None/empty, removes) the admin's Telegram username. The watchdog
    drops a subscription whose username no longer matches."""
    community = get_by_name(db, name)
    if community is None:
        raise CommunityError(f"community {name!r} does not exist")
    community.telegram_username = normalize_telegram_username(telegram_username)
    db.commit()
    db.refresh(community)
    return community


def owed_sat(db: Session, community_id: int) -> int:
    earned = db.execute(select(func.coalesce(func.sum(Swap.community_fee_sat), 0)).where(
        Swap.community_id == community_id, Swap.status == SwapStatus.SUCCESS)).scalar_one()
    paid = db.execute(select(func.coalesce(func.sum(CommunityWithdrawal.amount_sat), 0)).where(
        CommunityWithdrawal.community_id == community_id)).scalar_one()
    owed = earned - paid
    if owed < 0:
        raise CommunityError(f"community {community_id}: paid {paid} sat, more than the {earned} sat earned")
    return owed


def record_withdrawal(db: Session, community_id: int, amount_sat: int) -> CommunityWithdrawal:
    """Records that the operator pays amount_sat to the community: the amount shown to
    them, not "everything": a swap that succeeds meanwhile stays owed."""
    owed = owed_sat(db, community_id)
    if not (0 < amount_sat <= owed):
        raise CommunityError(f"cannot withdraw {amount_sat} sat: {owed} sat owed")
    w = CommunityWithdrawal(community_id=community_id, amount_sat=amount_sat)
    db.add(w)
    db.commit()
    db.refresh(w)
    return w
