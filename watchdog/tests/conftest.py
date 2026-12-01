"""Fixtures: a fake Telegram Bot API server, a fake ln2oc /healthz and an ln2oc DB built
from the real models (app.models), so the watchdog's SQL is tested against the real schema."""
import json
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import os

import pytest
from sqlalchemy import create_engine

# app.models loads ln2oc's settings, which have no default for anything that picks a
# network or a node. These tests only use the models: point at nothing real.
for _k, _v in {"BITCOIN_NETWORK": "regtest", "LND_GRPC_HOST": "unused:0", "LND_MACAROON_PATH": "/nonexistent",
               "LND_TLS_CERT_PATH": "/nonexistent", "DOMAIN": "example.invalid",
               "EXTERNAL_URL": "https://example.invalid", "DATABASE_URL": "sqlite://"}.items():
    os.environ.setdefault(_k, _v)

from app.db import Base
import app.models  # noqa: F401

from ln2oc_watchdog.config import load

TOKEN = "123456:TEST-token-abcdefghijklmnopqrstuvwxyz"
ADMIN = 1111
ADMIN2 = 2222
STRANGER = 9999
OPERATOR = 3333              # allowed by @username only
OPERATOR_NAME = "Op_User"    # usernames are case-insensitive


class FakeTelegram:
    """Implements the handful of Bot API methods the watchdog uses."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []  # (path prefix, method, params)
        self.updates: list[dict] = []
        self.failures: list[list] = []  # [method, calls to let through first, HTTP code, error body, chat id]
        self._next_update = 1
        self._next_msg = 100
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                params = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                prefix, method = self.path.rsplit("/", 1)
                if not prefix.startswith(f"/bot{TOKEN}"):
                    return self._reply(401, {"ok": False, "description": "Unauthorized"})
                for f in fake.failures:
                    if f[0] == method and f[4] in (None, params.get("chat_id")):
                        if f[1] == 0:
                            fake.failures.remove(f)
                            return self._reply(f[2], {"ok": False, **f[3]})
                        f[1] -= 1
                        break
                fake.calls.append((prefix, method, params))
                result = fake.dispatch(method, params)
                self._reply(200, {"ok": True, "result": result})

            def _reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def dispatch(self, method, params):
        if method == "getMe":
            return {"id": 42, "is_bot": True, "username": "ln2oc_test_bot"}
        if method == "getUpdates":
            offset = params.get("offset") or 0
            return [u for u in self.updates if u["update_id"] >= offset]
        if method == "sendMessage":
            self._next_msg += 1
            return {"message_id": self._next_msg, "chat": {"id": params["chat_id"]}}
        return True

    # helpers for the tests
    def fail(self, method, code, description="Bad Gateway", after=0, retry_after=None, chat_id=None):
        """The (after+1)-th next call to `method` (to `chat_id`, if given) fails with HTTP `code`."""
        body = {"error_code": code, "description": description}
        if retry_after is not None:
            body["parameters"] = {"retry_after": retry_after}
        self.failures.append([method, after, code, body, chat_id])

    def push_message(self, user_id, text, chat_type="private", username=None):
        self._push({"message": {"message_id": 1, "from": {"id": user_id, "username": username or f"u{user_id}"},
                                "chat": {"id": user_id, "type": chat_type}, "text": text}})

    def push_button(self, user_id, data, message_id=7):
        self._push({"callback_query": {"id": f"cb{self._next_update}", "data": data,
                                       "from": {"id": user_id, "username": f"u{user_id}"},
                                       "message": {"message_id": message_id, "chat": {"id": user_id}}}})

    def _push(self, update):
        update["update_id"] = self._next_update
        self._next_update += 1
        self.updates.append(update)

    def sent(self, chat_id=None) -> list[dict]:
        return [p for _, m, p in self.calls if m == "sendMessage" and (chat_id is None or p["chat_id"] == chat_id)]

    def texts(self, chat_id=ADMIN) -> str:
        return "\n---\n".join(p["text"] for p in self.sent(chat_id))

    def clear(self):
        self.calls.clear()


class FakeLn2oc:
    def __init__(self):
        self.up = True
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                code, body = (200, b'{"status":"ok"}') if fake.up and self.path == "/healthz" else (503, b"{}")
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class Ln2ocDB:
    """Writes like ln2oc would (the test is the only writer)."""

    def __init__(self, path):
        self.path = path
        Base.metadata.create_all(create_engine(f"sqlite:///{path}"))
        self.conn = sqlite3.connect(path, isolation_level=None)
        self._n = 0

    def add_swap(self, amount=100_000, address="bcrt1qdest", status="PENDING", community_id=None,
                 community_fee=0, **fields) -> int:
        self._n += 1
        fee = amount * 7 // 1000
        row = dict(payment_hash=f"{self._n:064x}", preimage="ab" * 32, btc_address=f"{address}{self._n}",
                   amount_sat=amount, gross_sat=amount - fee, operator_fee_sat=fee - community_fee,
                   community_fee_sat=community_fee, community_id=community_id, invoice=f"lnbcrt{amount}n1testinvoice{self._n}",
                   status=status, created_at=_now(), updated_at=_now())
        row.update(fields)
        cur = self.conn.execute(f"INSERT INTO swaps ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                                tuple(row.values()))
        return cur.lastrowid

    def set(self, swap_id, **fields):
        fields["updated_at"] = _now()
        self.conn.execute(f"UPDATE swaps SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                          (*fields.values(), swap_id))

    def pay(self, swap_ids, txid, share=200):
        for i in swap_ids:
            gross = self.conn.execute("SELECT gross_sat FROM swaps WHERE id = ?", (i,)).fetchone()[0]
            self.set(i, status="SUCCESS", txid=txid, raw_tx="deadbeef", actual_fee_sat=share,
                     payout_sat=gross - share, fee_rate_sat_vb=3)

    def add_community(self, name, contact="secret-contact@example", telegram=None) -> int:
        return self.conn.execute("INSERT INTO communities (name, contact, telegram_username, created_at) "
                                 "VALUES (?, ?, ?, ?)", (name, contact, telegram, _now())).lastrowid

    def set_community_admin(self, community_id, telegram):
        self.conn.execute("UPDATE communities SET telegram_username = ? WHERE id = ?", (telegram, community_id))

    def add_withdrawal(self, community_id, amount):
        self.conn.execute("INSERT INTO community_withdrawals (community_id, amount_sat, created_at) VALUES (?, ?, ?)",
                          (community_id, amount, _now()))


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")


class FakeLnd:
    """Stands in for ReadOnlyLnd."""

    def __init__(self):
        from ln2oc_watchdog.lnd import LndSnapshot
        self.snap = LndSnapshot(synced=True, block_height=100, spendable_sat=1_000_000)
        self.down = False
        from ln2oc_watchdog.lnd import Balances
        self.bal = Balances(onchain_confirmed_sat=1_000_000, onchain_unconfirmed_sat=850_000, ln_local_sat=2_500_000)
        self.invoices: dict[str, str] = {}  # payment_hash -> state; default CANCELED
        self.lookups = 0
        self.fees: dict[str, int] = {}  # txid -> real miner fee; missing: not found by LND

    def snapshot(self):
        from ln2oc_watchdog.lnd import LndDown
        if self.down:
            raise LndDown("UNAVAILABLE: connection refused")
        return self.snap

    def balances(self):
        from ln2oc_watchdog.lnd import Balances, LndDown
        if self.down:
            raise LndDown("UNAVAILABLE: connection refused")
        return self.bal

    def tx_fees(self, txids):
        from ln2oc_watchdog.lnd import LndDown
        if self.down:
            raise LndDown("UNAVAILABLE: connection refused")
        return {t: self.fees[t] for t in txids if t in self.fees}

    def invoice_state(self, payment_hash):
        self.lookups += 1
        return self.invoices.get(payment_hash, "CANCELED")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def tg():
    fake = FakeTelegram()
    yield fake
    fake.server.shutdown()


@pytest.fixture
def ln2oc():
    fake = FakeLn2oc()
    yield fake
    fake.server.shutdown()


@pytest.fixture
def db(tmp_path):
    return Ln2ocDB(str(tmp_path / "ln2oc.db"))


@pytest.fixture
def cfg(tmp_path, tg, ln2oc, db):
    control = tmp_path / "control"
    control.mkdir()
    return load({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USERS": f"{ADMIN}, {ADMIN2}, @{OPERATOR_NAME}",
                 "WATCHDOG_STATE_FILE": str(control / "watchdog-users.json"),
                 "WATCHDOG_MONITOR_FILE": str(control / "watchdog-monitor.json"),
                 "WATCHDOG_COMMUNITY_SUBS_FILE": str(control / "watchdog-communities.json"),
                 "CONTACT_TELEGRAM": "@Operador_LN",
                 "TELEGRAM_API_URL": tg.url, "WATCHDOG_DB_PATH": db.path,
                 "WATCHDOG_HALT_FILE": str(control / "HALT"), "WATCHDOG_LN2OC_URL": ln2oc.url,
                 "WATCHDOG_POLL_SECONDS": "1"})


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def lnd():
    return FakeLnd()


@pytest.fixture
def bot(cfg, tg, clock, lnd):
    from ln2oc_watchdog.bot import Watchdog
    w = Watchdog(cfg, clock=clock, lnd=lnd)
    w.start()
    return w
