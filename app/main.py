import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import select

from app.config import APP_VERSION, settings
from app.db import SessionLocal, init_db, verify_schema
from app.lnd import lnd_client
from app.info import router as info_router
from app.lnurl import router as lnurl_router
from app.models import Instance, Swap, SwapStatus
from app.worker import swap_worker

logging.basicConfig(
    level=settings.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s (%(threadName)s): %(message)s",
)
logger = logging.getLogger("ln2oc")

# BITCOIN_NETWORK -> what LND's GetInfo reports in chains[].network (lncfg.NormalizeNetwork:
# testnet3 is reported as "testnet", testnet4 as "testnet4").
_LND_NETWORK = {"mainnet": "mainnet", "testnet": "testnet", "testnet4": "testnet4", "regtest": "regtest"}


def startup_checks() -> None:
    """Every check here refuses to start the service rather than run in a bad state."""
    halt_file = settings.MANUAL_HALT_FILE
    if halt_file:
        if not os.path.isdir(os.path.dirname(halt_file) or "."):
            raise RuntimeError(f"MANUAL_HALT_FILE={halt_file}: its directory does not exist (control volume not mounted?)")
        if os.path.exists(halt_file):
            raise RuntimeError(f"manual HALT requested ({halt_file} exists); remove it to start")

    init_db()
    verify_schema()

    with SessionLocal() as db:
        review = list(db.execute(select(Swap).where(Swap.status == SwapStatus.MANUAL_REVIEW)).scalars())
    if review:
        details = "; ".join(f"swap {s.id}: {s.error}" for s in review)
        raise RuntimeError(f"{len(review)} swap(s) in MANUAL_REVIEW, resolve them before starting: {details}")

    info = lnd_client.get_info()
    networks = {(c.chain, c.network) for c in info.chains}
    expected = ("bitcoin", _LND_NETWORK[settings.BITCOIN_NETWORK.lower()])
    if networks != {expected}:
        raise RuntimeError(f"LND is on {networks}, but BITCOIN_NETWORK={settings.BITCOIN_NETWORK}")
    logger.info("LND %s on %s, block %d, synced=%s", info.version, expected[1], info.block_height, info.synced_to_chain)
    bind_database(settings.BITCOIN_NETWORK.lower(), info.identity_pubkey)


def bind_database(network: str, lnd_pubkey: str) -> None:
    """The database belongs to one network and one LND node, recorded on its first start.
    Anything else (another network, another node: e.g. dev pointed at prod's data, or prod
    at a dev node) refuses to start, before the worker touches anything."""
    if not lnd_pubkey:
        raise RuntimeError("LND did not report its identity pubkey")
    with SessionLocal() as db:
        row = db.get(Instance, 1)
        if row is None:
            # Only a brand-new database is bound on its own: one that already has swaps
            # may belong to another node, and guessing would defeat the point.
            if db.execute(select(Swap.id).limit(1)).first() is not None:
                raise RuntimeError("This database has swaps but no instance record (network and LND node): "
                                   "refusing to guess which node it belongs to. Archive it, or bind it by hand.")
            db.add(Instance(id=1, bitcoin_network=network, lnd_pubkey=lnd_pubkey))
            db.commit()
            logger.warning("New database: bound to %s and LND node %s", network, lnd_pubkey)
            return
        if (row.bitcoin_network, row.lnd_pubkey) != (network, lnd_pubkey):
            raise RuntimeError(
                f"This database belongs to {row.bitcoin_network} / LND node {row.lnd_pubkey}, but this instance "
                f"runs {network} / LND node {lnd_pubkey}. Refusing to start: a database must never be used "
                f"with another node (is this dev pointed at prod's data, or the other way around?)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Lock first: a second process must not even run the checks concurrently.
    swap_worker.acquire_process_lock()
    try:
        startup_checks()
        swap_worker.start()
    except Exception:
        swap_worker.release_process_lock()
        raise
    yield
    swap_worker.stop()


app = FastAPI(
    title="ln2oc - Lightning to On-Chain Swap Service",
    description="Minimal Lightning Address to Bitcoin on-chain swap-out service.",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.include_router(lnurl_router)
app.include_router(info_router)


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
