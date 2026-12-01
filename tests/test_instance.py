"""A database belongs to one network and one LND node: dev must never run on prod's data,
nor prod on a dev node. No LND needed: bind_database gets what GetInfo reported."""
import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import app.main as main
from app.db import Base
from app.models import Instance, Swap, SwapStatus

PROD = "02" + "aa" * 32
DEV = "03" + "bb" * 32


@pytest.fixture
def Session(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'ln2oc.db'}", future=True)
    Base.metadata.create_all(engine)
    S = sessionmaker(bind=engine, future=True)
    monkeypatch.setattr(main, "SessionLocal", S)
    yield S
    engine.dispose()


def test_new_database_is_bound_on_first_start_and_then_must_match(Session):
    main.bind_database("mainnet", PROD)
    main.bind_database("mainnet", PROD)  # same node: fine, every start
    with Session() as db:
        row = db.get(Instance, 1)
        assert (row.bitcoin_network, row.lnd_pubkey) == ("mainnet", PROD)


@pytest.mark.parametrize("network,pubkey", [("regtest", DEV), ("regtest", PROD), ("mainnet", DEV)])
def test_another_network_or_node_refuses_to_start(Session, network, pubkey):
    main.bind_database("mainnet", PROD)
    with pytest.raises(RuntimeError, match="belongs to mainnet / LND node 02aa"):
        main.bind_database(network, pubkey)
    with Session() as db:  # nothing was rewritten
        row = db.get(Instance, 1)
        assert (row.bitcoin_network, row.lnd_pubkey) == ("mainnet", PROD)


def test_database_with_swaps_but_no_record_is_not_guessed(Session):
    with Session() as db:
        db.add(Swap(payment_hash=hashlib.sha256(b"x").hexdigest(), preimage="00" * 32, btc_address="bc1qx",
                    amount_sat=100_000, gross_sat=99_300, operator_fee_sat=700, community_fee_sat=0,
                    invoice="lnbc-test", status=SwapStatus.SUCCESS))
        db.commit()
    with pytest.raises(RuntimeError, match="has swaps but no instance record"):
        main.bind_database("regtest", DEV)
    with Session() as db:
        assert db.get(Instance, 1) is None


def test_missing_pubkey_refuses(Session):
    with pytest.raises(RuntimeError, match="identity pubkey"):
        main.bind_database("mainnet", "")


def test_single_row(Session):
    main.bind_database("mainnet", PROD)
    with Session() as db, pytest.raises(IntegrityError):
        db.add(Instance(id=2, bitcoin_network="regtest", lnd_pubkey=DEV))
        db.commit()
