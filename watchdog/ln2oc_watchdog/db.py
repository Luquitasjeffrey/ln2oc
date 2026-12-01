"""Read-only view of ln2oc's SQLite.

Opened with mode=ro (and the volume is mounted :ro): the watchdog cannot write a byte.
It never reads the preimage (the secret that settles a hold invoice), the raw tx, nor
the communities' private contact (the bolt11 is read: it is what the payer saw): those columns are not even selected.
communities.telegram_username is read: it says who may /subscribe to a community's notices.
Every query is a short autocommit read, so ln2oc's writer is never blocked for long."""
import sqlite3

TERMINAL = ("SUCCESS", "FAILED", "EXPIRED")

# Columns the watchdog needs; checked at startup against the schema on disk.
_SWAP_COLS = ("id", "payment_hash", "btc_address", "amount_sat", "gross_sat", "payout_sat", "fee_rate_sat_vb",
              "community_id", "operator_fee_sat", "community_fee_sat", "txid", "actual_fee_sat", "status",
              "error", "created_at", "updated_at", "invoice")
_REQUIRED = {
    "swaps": _SWAP_COLS,
    "communities": ("id", "name", "telegram_username", "created_at"),
    "community_withdrawals": ("id", "community_id", "amount_sat", "created_at"),
}
_SELECT_SWAP = ("SELECT " + ", ".join(f"s.{c}" for c in _SWAP_COLS) + ", c.name AS community "
                "FROM swaps s LEFT JOIN communities c ON c.id = s.community_id ")


class SchemaError(Exception):
    pass


class ReadOnlyDB:
    def __init__(self, path: str):
        # mode=ro: fails if the file does not exist instead of creating an empty one.
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5,
                                    isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._verify_schema()

    def _verify_schema(self) -> None:
        for table, cols in _REQUIRED.items():
            on_disk = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            missing = set(cols) - on_disk
            if missing:
                raise SchemaError(f"table {table!r} lacks columns {sorted(missing)}: watchdog and ln2oc out of sync")

    def _all(self, sql: str, params=()) -> list[dict]:
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # ---------------------------------------------------------------- monitoring

    def max_swap_id(self) -> int:
        return self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM swaps").fetchone()[0]

    def swaps_after(self, swap_id: int, limit: int) -> list[dict]:
        return self._all(_SELECT_SWAP + "WHERE s.id > ? ORDER BY s.id LIMIT ?", (swap_id, limit))

    def swaps_to_watch(self, ids: list[int]) -> list[dict]:
        """The given swaps plus every MANUAL_REVIEW one (a FAILED swap whose cancel failed
        jumps to MANUAL_REVIEW from a terminal status)."""
        marks = ",".join("?" * len(ids)) or "NULL"
        return self._all(_SELECT_SWAP + f"WHERE s.id IN ({marks}) OR s.status = 'MANUAL_REVIEW' ORDER BY s.id",
                         tuple(ids))

    def open_swaps(self) -> list[dict]:
        marks = ",".join("?" * len(TERMINAL))
        return self._all(_SELECT_SWAP + f"WHERE s.status NOT IN ({marks}) ORDER BY s.id", TERMINAL)

    def held_swaps(self) -> list[dict]:
        """INVOICE_HOLD swaps (at most MAX_PENDING_SWAPS). updated_at = when the payment was
        held: the worker does not touch a held swap until it pays or refunds it."""
        return self._all("SELECT id, amount_sat, updated_at FROM swaps WHERE status = 'INVOICE_HOLD' ORDER BY id")

    def recent_failed(self, since: str, limit: int) -> list[dict]:
        """FAILED (refunded) swaps updated since `since` (UTC, the DB's format)."""
        return self._all("SELECT id, payment_hash, updated_at FROM swaps WHERE status = 'FAILED' AND updated_at >= ? "
                         "ORDER BY id DESC LIMIT ?", (since, limit))

    # ---------------------------------------------------------------- commands

    def swap(self, swap_id: int) -> dict | None:
        rows = self._all(_SELECT_SWAP + "WHERE s.id = ?", (swap_id,))
        return rows[0] if rows else None

    def recent_swaps(self, n: int) -> list[dict]:
        return self._all(_SELECT_SWAP + "ORDER BY s.id DESC LIMIT ?", (n,))

    def status_totals(self) -> list[dict]:
        return self._all("SELECT status, COUNT(*) AS n, COALESCE(SUM(amount_sat), 0) AS amount_sat "
                         "FROM swaps GROUP BY status ORDER BY status")

    def last_payout(self) -> dict | None:
        rows = self._all("SELECT txid, MAX(updated_at) AS at, COUNT(*) AS n, SUM(payout_sat) AS payout_sat "
                         "FROM swaps WHERE status = 'SUCCESS' AND txid IS NOT NULL "
                         "GROUP BY txid ORDER BY at DESC LIMIT 1")
        return rows[0] if rows else None

    def communities(self) -> list[dict]:
        """Same derivation as app.community.owed_sat: earned on SUCCESS swaps minus withdrawals."""
        return self._all(
            "SELECT c.id, c.name, c.telegram_username, c.created_at, "
            "  (SELECT COUNT(*) FROM swaps s WHERE s.community_id = c.id AND s.status = 'SUCCESS') AS swaps, "
            "  (SELECT COALESCE(SUM(s.community_fee_sat), 0) FROM swaps s "
            "     WHERE s.community_id = c.id AND s.status = 'SUCCESS') AS earned_sat, "
            "  (SELECT COALESCE(SUM(w.amount_sat), 0) FROM community_withdrawals w "
            "     WHERE w.community_id = c.id) AS paid_sat "
            "FROM communities c ORDER BY c.name")

    # ---------------------------------------------------------------- community admins

    def communities_of_admin(self, telegram_username: str) -> list[dict]:
        """The communities whose admin is this (lowercase) Telegram username."""
        return self._all("SELECT id, name FROM communities WHERE telegram_username = ? ORDER BY name",
                         (telegram_username,))

    def community_balance(self, community_id: int) -> dict | None:
        """Name, admin and what is owed (same derivation as app.community.owed_sat)."""
        rows = self._all(
            "SELECT c.name, c.telegram_username, "
            "  (SELECT COALESCE(SUM(s.community_fee_sat), 0) FROM swaps s "
            "     WHERE s.community_id = c.id AND s.status = 'SUCCESS') "
            "  - (SELECT COALESCE(SUM(w.amount_sat), 0) FROM community_withdrawals w "
            "     WHERE w.community_id = c.id) AS owed_sat "
            "FROM communities c WHERE c.id = ?", (community_id,))
        return rows[0] if rows else None
