"""Communities: ?community=<name> in the LNURL-pay request, the fee split frozen on the
swap, and what is owed (SUCCESS swaps minus withdrawals). A plain wallet must see no
difference at all."""
import hashlib
import os

import pytest
from sqlalchemy.exc import IntegrityError

from app.community import CommunityError, owed_sat, record_withdrawal, register, set_telegram_username
from app.config import Settings, settings
from app.fees import calculate_gross, split_service_fee
from app.models import Community, Swap, SwapStatus
from tests.conftest import get_swap, mine_blocks, new_dest_address, tick_until

REGTEST_ADDR = "bcrt1qac9zasaevp62vwnnuylkm3vsy99gxahlm5n0tz"
_DONE = {SwapStatus.SUCCESS, SwapStatus.FAILED, SwapStatus.MANUAL_REVIEW}


def _community(env, name="mi-comunidad", contact="Telegram: @alguien"):
    with env["Session"]() as db:
        return register(db, name, contact).id


def _swap_row(Session, community_id, status, community_fee_sat, amount_sat=100_000):
    """A swap row in a given status, without LND: only for what is owed."""
    preimage = os.urandom(32)
    with Session() as db:
        db.add(Swap(payment_hash=hashlib.sha256(preimage).hexdigest(), preimage=preimage.hex(),
                    btc_address=REGTEST_ADDR, amount_sat=amount_sat, gross_sat=amount_sat - 700,
                    operator_fee_sat=700 - community_fee_sat, community_fee_sat=community_fee_sat,
                    community_id=community_id, invoice="lnbcrt-test", status=status))
        db.commit()


# --------------------------------------------------------------------- fee split


@pytest.mark.parametrize("amount", [1000, 1001, 1999, 100_000, 123_457, 1_000_000])
def test_fee_split_adds_up_and_rounds_for_the_house(amount):
    gross = calculate_gross(amount)
    assert split_service_fee(amount, gross, with_community=False) == (amount - gross, 0)
    operator, community = split_service_fee(amount, gross, with_community=True)
    assert community == amount * 10 // 10_000  # 0.1 %, rounded down
    assert gross + operator + community == amount


def test_fee_split_of_100k():
    assert split_service_fee(100_000, calculate_gross(100_000), True) == (600, 100)


@pytest.mark.parametrize("rate", [0.008, -0.001, 0.00015])
def test_invalid_community_fee_rate_refuses_to_start(rate):
    with pytest.raises(ValueError, match="COMMUNITY_FEE_RATE"):
        Settings(COMMUNITY_FEE_RATE=rate)


# --------------------------------------------------------------------- registry and debt


# Not DNS labels (or not lowercase), so neither a valid subdomain nor a valid name.
_BAD_NAMES = ["", "MiComunidad", "mi comunidad", "a&b", "x" * 33, "ñandú", "-abc", "abc-", "-",
              "xn--abc", "ab--c", "a.b", "a_b"]


@pytest.mark.parametrize("name", _BAD_NAMES)
def test_register_rejects_invalid_names(env, name):
    with env["Session"]() as db, pytest.raises(CommunityError, match="invalid name"):
        register(db, name, "contact")


@pytest.mark.parametrize("name", ["a", "9", "mi-comunidad", "a--b", "x" * 32])
def test_register_accepts_dns_labels(env, name):
    with env["Session"]() as db:
        assert register(db, name, "contact").name == name


@pytest.mark.parametrize("name", _BAD_NAMES)
def test_database_refuses_invalid_names_inserted_by_hand(env, name):
    """The CHECK constraint: not even a row inserted bypassing register() gets in."""
    with env["Session"]() as db, pytest.raises(IntegrityError, match="ck_communities_name_dns_label"):
        db.add(Community(name=name, contact="contact"))
        db.commit()


@pytest.mark.parametrize("raw,stored", [("@Fulano_99", "fulano_99"), ("fulano", "fulano"), ("", None),
                                       (None, None), ("  @abcde  ", "abcde")])
def test_telegram_username_is_stored_lowercase_without_at(env, raw, stored):
    with env["Session"]() as db:
        assert register(db, "mi-comunidad", "contact", raw).telegram_username == stored


@pytest.mark.parametrize("raw", ["abcd", "x" * 33, "fu-lano", "fu lano", "@@fulano", "ñandú"])
def test_invalid_telegram_username_is_refused(env, raw):
    with env["Session"]() as db, pytest.raises(CommunityError, match="invalid Telegram username"):
        register(db, "mi-comunidad", "contact", raw)


@pytest.mark.parametrize("raw", ["Fulano", "abcd", "fu-lano", "@fulano", "x" * 33])
def test_database_refuses_invalid_telegram_usernames_inserted_by_hand(env, raw):
    with env["Session"]() as db, pytest.raises(IntegrityError, match="ck_communities_telegram_username"):
        db.add(Community(name="mi-comunidad", contact="contact", telegram_username=raw))
        db.commit()


def test_set_telegram_username_changes_and_removes_it(env):
    _community(env)
    with env["Session"]() as db:
        assert set_telegram_username(db, "mi-comunidad", "@Otro_Admin").telegram_username == "otro_admin"
        assert set_telegram_username(db, "mi-comunidad", "").telegram_username is None
        with pytest.raises(CommunityError, match="does not exist"):
            set_telegram_username(db, "no-existe", "fulano")


def test_database_without_the_name_check_refuses_to_start(tmp_path, monkeypatch):
    """A database created before the CHECK existed must not start (no migrations)."""
    from sqlalchemy import create_engine
    from app import db as app_db
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        for table in app_db.Base.metadata.sorted_tables:
            if table.name != "communities":
                table.create(conn)
        conn.exec_driver_sql("CREATE TABLE communities (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                             "name VARCHAR(32) NOT NULL UNIQUE, contact TEXT NOT NULL, telegram_username VARCHAR(32), "
                             "created_at DATETIME NOT NULL)")
    monkeypatch.setattr(app_db, "engine", engine)
    with pytest.raises(RuntimeError, match="missing=\\['ck_communities_name_dns_label', 'ck_communities_telegram_username'\\]"):
        app_db.verify_schema()


@pytest.mark.parametrize("name", ["www", "api", "docs", "lnd", "testnet"])
def test_register_rejects_reserved_subdomains(env, name):
    with env["Session"]() as db, pytest.raises(CommunityError, match="reserved name"):
        register(db, name, "contact")


def test_register_rejects_duplicates_and_empty_contact(env):
    _community(env)
    with env["Session"]() as db:
        with pytest.raises(CommunityError, match="already exists"):
            register(db, "mi-comunidad", "otro")
        with pytest.raises(CommunityError, match="contact is required"):
            register(db, "otra", "   ")


def test_only_success_swaps_are_owed(env):
    cid = _community(env)
    other = _community(env, "otra")
    for status in SwapStatus:
        _swap_row(env["Session"], cid, status, 100)
    _swap_row(env["Session"], other, SwapStatus.SUCCESS, 50)
    _swap_row(env["Session"], None, SwapStatus.SUCCESS, 0)
    with env["Session"]() as db:
        assert owed_sat(db, cid) == 100
        assert owed_sat(db, other) == 50


def test_withdrawal_pays_what_was_shown_and_later_swaps_stay_owed(env):
    cid = _community(env)
    _swap_row(env["Session"], cid, SwapStatus.SUCCESS, 100)
    _swap_row(env["Session"], cid, SwapStatus.SUCCESS, 30)
    with env["Session"]() as db:
        shown = owed_sat(db, cid)
        assert shown == 130
        _swap_row(env["Session"], cid, SwapStatus.SUCCESS, 100)  # succeeds while the operator pays
        record_withdrawal(db, cid, shown)
        assert owed_sat(db, cid) == 100
        with pytest.raises(CommunityError, match="cannot withdraw"):
            record_withdrawal(db, cid, 101)
        with pytest.raises(CommunityError, match="cannot withdraw"):
            record_withdrawal(db, cid, 0)
        record_withdrawal(db, cid, 100)
        assert owed_sat(db, cid) == 0


# --------------------------------------------------------------------- LNURL


@pytest.mark.asyncio
async def test_plain_wallet_sees_exactly_the_same_lnurl_response(client):
    """No ?community=: the payRequest is the one every wallet got before communities."""
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}")
    assert res.status_code == 200
    base = settings.EXTERNAL_URL.rstrip("/")
    assert res.json() == {
        "tag": "payRequest",
        "callback": f"{base}/lnurlp/cb?btc_address={REGTEST_ADDR}",
        "minSendable": settings.MIN_SWAP_SAT * 1000,
        "maxSendable": settings.MAX_SWAP_SAT * 1000,
        "metadata": f'[["text/plain", "Swap out BTC to {REGTEST_ADDR}"], '
                    f'["text/identifier", "{REGTEST_ADDR}@{settings.DOMAIN}"]]',
        "commentAllowed": 0,
    }


@pytest.mark.asyncio
async def test_community_is_carried_in_the_callback_and_nothing_else_changes(env, client):
    _community(env)
    plain = (await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}")).json()
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}?community=mi-comunidad")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body.pop("callback") == plain.pop("callback") + "&community=mi-comunidad"
    assert body == plain


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["no-existe", "", "Mi-Comunidad", "a%26b", "x" * 33])
async def test_unknown_or_invalid_community_is_400(env, client, name):
    _community(env)
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}?community={name}")
    assert res.status_code == 400 and "Unknown community" in res.json()["reason"]
    assert res.headers["access-control-allow-origin"] == "*"
    res = await client.get(f"/lnurlp/cb?btc_address={REGTEST_ADDR}&amount=100000000&community={name}")
    assert res.status_code == 400 and "Unknown community" in res.json()["reason"]
    with env["Session"]() as db:
        assert db.query(Swap).count() == 0


# --------------------------------------------------------------------- subdomain: <address>@<name>.DOMAIN


def _at(name):
    return {"host": f"{name}.{settings.DOMAIN}"}


@pytest.mark.asyncio
async def test_subdomain_is_the_community_and_the_identifier(env, client):
    """<address>@mi-comunidad.DOMAIN: same as ?community=mi-comunidad, except that
    text/identifier is the address the wallet resolved."""
    _community(env)
    by_query = (await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}?community=mi-comunidad")).json()
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}", headers=_at("mi-comunidad"))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body.pop("metadata") == (f'[["text/plain", "Swap out BTC to {REGTEST_ADDR}"], '
                                    f'["text/identifier", "{REGTEST_ADDR}@mi-comunidad.{settings.DOMAIN}"]]')
    by_query.pop("metadata")
    assert body == by_query  # the callback carries &community=mi-comunidad, on the main domain


@pytest.mark.asyncio
async def test_host_is_case_insensitive(env, client):
    _community(env)
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}", headers={"host": f"MI-Comunidad.{settings.DOMAIN.upper()}"})
    assert res.status_code == 200, res.text
    assert f"@mi-comunidad.{settings.DOMAIN.lower()}" in res.json()["metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["otra", "no-existe", "'Kmbalache'"])
async def test_subdomain_wins_over_the_query(env, client, query):
    """The address the user wrote wins: ?community= is ignored, even if invalid."""
    _community(env)
    _community(env, "otra")
    plain = (await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}", headers=_at("mi-comunidad"))).json()
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}?community={query}", headers=_at("mi-comunidad"))
    assert res.status_code == 200, res.text
    assert res.json() == plain
    assert plain["callback"].endswith("&community=mi-comunidad")


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["no-existe.{d}", "www.{d}", "a.mi-comunidad.{d}", "Mi_Comunidad.{d}",
                                  ".{d}", "otro-dominio.com", "mi-comunidad.otro-dominio.com", "x{d}", "testserver"])
async def test_unknown_subdomain_or_host_is_400(env, client, host):
    _community(env)
    res = await client.get(f"/.well-known/lnurlp/{REGTEST_ADDR}", headers={"host": host.format(d=settings.DOMAIN)})
    assert res.status_code == 400
    assert res.json()["reason"].startswith(("Unknown host", "Unknown community"))
    assert res.headers["access-control-allow-origin"] == "*"


@pytest.mark.asyncio
async def test_api_info_reports_the_community_fee_rate(client):
    data = (await client.get("/api/info")).json()
    assert data["community_fee_rate_bps"] == round(settings.COMMUNITY_FEE_RATE * 10_000)


@pytest.mark.asyncio
async def test_community_swap_end_to_end_is_owed_on_success(env, client, payer):
    """A wallet following the callback of ?community=: same payout as without a
    community; the community is owed its share only once the swap is SUCCESS."""
    cid = _community(env)
    dest = new_dest_address()
    pay_request = (await client.get(f"/.well-known/lnurlp/{dest}?community=mi-comunidad")).json()
    path = pay_request["callback"][len(settings.EXTERNAL_URL.rstrip("/")):]
    res = await client.get(f"{path}&amount={100_000 * 1000}")
    assert res.status_code == 200, res.text
    with env["Session"]() as db:
        swap_id = db.query(Swap).filter_by(invoice=res.json()["pr"]).one().id
        assert owed_sat(db, cid) == 0  # issued, not paid: nothing owed
    swap = get_swap(env["Session"], swap_id)
    assert (swap.community_id, swap.gross_sat, swap.operator_fee_sat, swap.community_fee_sat) == (cid, 99_300, 600, 100)

    payment = payer.pay(swap.invoice)
    swap = tick_until(env, swap_id, _DONE)
    assert not env["fatal"].reasons, env["fatal"].reasons
    assert swap.status == SwapStatus.SUCCESS, swap.error
    assert payment.result(timeout=60).payment_error == ""
    assert swap.payout_sat + swap.actual_fee_sat == swap.gross_sat == 99_300  # the user sees no difference
    with env["Session"]() as db:
        assert owed_sat(db, cid) == 100
    mine_blocks(1)
