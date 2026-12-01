"""Held-payment alert, LND checks with a fake LND, the macaroon check, and an
integration test against Polar's Kross with its real readonly.macaroon."""
import os
from datetime import timedelta

import pytest

from conftest import ADMIN, TOKEN
from ln2oc_watchdog.bot import STUCK_REPEAT_SECONDS, Watchdog, _utcnow
from ln2oc_watchdog.config import ConfigError, load
from ln2oc_watchdog.macaroon import MacaroonError, permissions, require_read_only

POLAR = "/home/lucas/.polar/networks/3/volumes/lnd/Kross"
MACAROONS = f"{POLAR}/data/chain/bitcoin/regtest"


def _ago(minutes):
    return (_utcnow() - timedelta(minutes=minutes)).isoformat(sep=" ")


def _next_lnd_check(bot, clock):
    clock.t += bot.cfg.lnd_check_seconds


# ---------------------------------------------------------------- config

def test_config_ranges():
    base = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USERS": "1", "CONTACT_TELEGRAM": "operador"}
    cfg = load(base)
    assert (cfg.held_alert_minutes, cfg.lnd_check_seconds, cfg.low_balance_sat) == (30, 60, 200_000)
    assert cfg.lnd_macaroon_path == "/lnd/readonly.macaroon"
    for bad in ({"WATCHDOG_HELD_ALERT_MINUTES": "0"}, {"WATCHDOG_HELD_ALERT_MINUTES": "abc"},
                {"WATCHDOG_LND_CHECK_SECONDS": "5"}, {"WATCHDOG_LOW_BALANCE_SAT": "-1"}):
        with pytest.raises(ConfigError, match=list(bad)[0]):
            load({**base, **bad})
    assert load({**base, "WATCHDOG_LOW_BALANCE_SAT": "0"}).low_balance_sat == 0


# ---------------------------------------------------------------- held payments

def test_held_payment_alert_once(bot, tg, db):
    young = db.add_swap(status="INVOICE_HOLD", updated_at=_ago(29))
    old = db.add_swap(50_000, status="INVOICE_HOLD", updated_at=_ago(31))
    tg.clear()
    bot.run_once()
    text = tg.texts()
    assert f"⏳ #{old} retenido hace 31 min (umbral 30): 50.000 sats" in text
    assert f"#{young} retenido" not in text

    tg.clear()
    bot.run_once()
    assert "retenido hace" not in tg.texts()  # once per swap

    db.set(young, status="INVOICE_HOLD")
    db.conn.execute("UPDATE swaps SET updated_at = ? WHERE id = ?", (_ago(45), young))
    bot.run_once()
    assert f"⏳ #{young} retenido hace 45 min" in tg.texts()


def test_held_alert_memory_is_pruned(bot, db):
    a = db.add_swap(status="INVOICE_HOLD", updated_at=_ago(60))
    bot.run_once()
    assert bot._held_alerted == {a}
    db.pay([a], "aa" * 32)
    bot.run_once()
    assert bot._held_alerted == set()


# ---------------------------------------------------------------- LND checks

def test_startup_shows_lnd_and_balance(bot, tg):
    text = tg.texts()
    assert "LND: 🟢 sincronizado (bloque 100) · saldo on-chain gastable 1.000.000 sats" in text


def test_lnd_transitions_only_every_check_interval(bot, tg, lnd, clock):
    tg.clear()
    lnd.down = True
    bot.run_once()
    assert tg.sent() == []  # not checked yet: once per WATCHDOG_LND_CHECK_SECONDS
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert "🔴 LND no responde: <code>UNAVAILABLE: connection refused</code>" in tg.texts()

    tg.clear()
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert tg.sent() == []  # still down: no repeat

    lnd.down = False
    lnd.snap.synced = False
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert "🟠 LND responde pero NO está sincronizado" in tg.texts()

    lnd.snap.synced = True
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert "🟢 LND responde y está sincronizado" in tg.texts()


def test_low_balance(bot, tg, lnd, clock):
    tg.clear()
    lnd.snap.spendable_sat = 150_000
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert "🪫 Saldo on-chain gastable bajo: 150.000 sats (umbral 200.000)" in tg.texts()
    tg.clear()
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert tg.sent() == []
    lnd.snap.spendable_sat = 500_000
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert "🔋 Saldo on-chain repuesto: 500.000 sats" in tg.texts()


def test_low_balance_at_startup(cfg, tg, lnd, clock):
    lnd.snap.spendable_sat = 10
    Watchdog(cfg, clock=clock, lnd=lnd).start()
    assert "🪫 Saldo on-chain gastable bajo: 10 sats" in tg.texts()


def test_failed_with_accepted_invoice_is_repeated(bot, tg, lnd, db, clock):
    a = db.add_swap(status="FAILED", error="refunded")
    b = db.add_swap(status="FAILED", error="refunded")
    db.add_swap(status="FAILED", updated_at=_ago(25 * 60))  # too old: not looked up
    h = f"{a:064x}"
    lnd.invoices[h] = "ACCEPTED"
    bot.run_once()  # sees the new swaps
    tg.clear()
    _next_lnd_check(bot, clock)
    lookups = lnd.lookups
    bot.run_once()
    assert lnd.lookups - lookups == 2  # a and b, not the old one
    assert f"⚠️ #{a} FAILED con la invoice ACCEPTED" in tg.texts() and f"lncli cancelinvoice {h}" in tg.texts()
    assert f"#{b} FAILED con" not in tg.texts()

    tg.clear()
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert "FAILED con la invoice" not in tg.texts()  # not yet 10 min
    clock.t += STUCK_REPEAT_SECONDS
    bot.run_once()
    assert f"⚠️ #{a} FAILED con la invoice ACCEPTED" in tg.texts()  # still stuck: annoy again

    lnd.invoices[h] = "CANCELED"
    _next_lnd_check(bot, clock)
    bot.run_once()
    assert bot._stuck_alerted == {}


def test_status_shows_lnd_down(bot, tg, lnd, clock):
    lnd.down = True
    _next_lnd_check(bot, clock)
    bot.run_once()
    tg.clear()
    tg.push_message(ADMIN, "/status")
    bot.run_once()
    assert "LND: 🔴 NO responde" in tg.texts() and "saldo" not in tg.texts()


# ---------------------------------------------------------------- macaroon

@pytest.mark.skipif(not os.path.isdir(MACAROONS), reason="Polar not present")
def test_polar_macaroons():
    readonly = open(f"{MACAROONS}/readonly.macaroon", "rb").read()
    assert ("onchain", "read") in require_read_only(readonly)
    for name in ("admin", "invoice", "walletkit"):
        with pytest.raises(MacaroonError, match="more than read"):
            require_read_only(open(f"{MACAROONS}/{name}.macaroon", "rb").read())


@pytest.mark.skipif(not os.path.isdir(MACAROONS), reason="Polar not present")
def test_macaroon_parser_rejects_garbage():
    raw = open(f"{MACAROONS}/readonly.macaroon", "rb").read()
    for bad in (b"", b"\x01" + raw[1:], raw[:-1], raw + b"\x00", raw[:40]):
        with pytest.raises(MacaroonError):
            permissions(bad)


@pytest.mark.skipif(not os.path.isdir(MACAROONS), reason="Polar not present")
def test_admin_macaroon_refused_at_startup(cfg):
    bad = cfg.__class__(**{**cfg.__dict__, "lnd_host": "127.0.0.1:10001",
                           "lnd_macaroon_path": f"{MACAROONS}/admin.macaroon",
                           "lnd_tls_cert_path": f"{POLAR}/tls.cert", "lnd_tls_server_name": "localhost"})
    with pytest.raises(MacaroonError):
        Watchdog(bad)


@pytest.mark.skipif(not os.path.isdir(MACAROONS), reason="Polar not present")
def test_polar_kross_read_only(cfg, tg, db):
    """Real LND: snapshot and LookupInvoice with readonly.macaroon."""
    from ln2oc_watchdog.lnd import LndDown, ReadOnlyLnd
    lnd = ReadOnlyLnd("127.0.0.1:10001", f"{MACAROONS}/readonly.macaroon", f"{POLAR}/tls.cert", "localhost")
    snap = lnd.snapshot()
    assert snap.block_height > 0 and snap.spendable_sat > 0
    bal = lnd.balances()  # WalletBalance + ChannelBalance with the read-only macaroon
    assert bal.onchain_confirmed_sat > 0 and bal.ln_local_sat > 0
    assert bal.total_sat == bal.onchain_confirmed_sat + bal.onchain_unconfirmed_sat + bal.ln_local_sat
    assert lnd.tx_fees({"00" * 32}) == {}  # GetTransactions with the read-only macaroon
    with pytest.raises(LndDown, match="NOT_FOUND|unable to locate"):
        lnd.invoice_state("00" * 32)
    w = Watchdog(cfg.__class__(**{**cfg.__dict__, "lnd_host": "127.0.0.1:10001",
                                  "lnd_macaroon_path": f"{MACAROONS}/readonly.macaroon",
                                  "lnd_tls_cert_path": f"{POLAR}/tls.cert", "lnd_tls_server_name": "localhost"}))
    w.start()
    # Polar's regtest reports synced_to_chain=false when the last block is old: either is fine here.
    assert f"(bloque {snap.block_height}" in tg.texts() and "saldo on-chain gastable" in tg.texts()
