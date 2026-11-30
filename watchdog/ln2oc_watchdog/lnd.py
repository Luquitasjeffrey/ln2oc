"""Read-only LND client: GetInfo, WalletBalance, ChannelBalance, LookupInvoice, GetTransactions.
Nothing else.

Refuses to be built unless the macaroon only grants "read" (ln2oc_watchdog.macaroon),
so even a bug here could not move funds: LND would reject any write. TLS is always
verified against LND's cert (fails closed)."""
import os
from dataclasses import dataclass

import grpc

from ln2oc_watchdog.macaroon import require_read_only


# How far back tx_fees looks for a payout tx: the watchdog reports a payout seconds after
# it is sent, so a day of blocks is plenty.
TX_LOOKBACK_BLOCKS = 144


class LndDown(Exception):
    """LND did not answer, or answered with an error."""


@dataclass
class LndSnapshot:
    synced: bool
    block_height: int
    spendable_sat: int


@dataclass
class Balances:
    onchain_confirmed_sat: int
    onchain_unconfirmed_sat: int
    ln_local_sat: int

    @property
    def onchain_sat(self) -> int:
        return self.onchain_confirmed_sat + self.onchain_unconfirmed_sat

    @property
    def total_sat(self) -> int:
        return self.onchain_sat + self.ln_local_sat


class _MacaroonAuth(grpc.AuthMetadataPlugin):
    def __init__(self, macaroon_hex: str):
        self._macaroon_hex = macaroon_hex

    def __call__(self, context, callback):
        callback((("macaroon", self._macaroon_hex),), None)


class ReadOnlyLnd:
    def __init__(self, host: str, macaroon_path: str, tls_cert_path: str, tls_server_name: str | None = None,
                 timeout: float = 10.0):
        from ln2oc_watchdog.lnrpc import lightning_pb2 as ln
        from ln2oc_watchdog.lnrpc import lightning_pb2_grpc as ln_grpc
        self._ln = ln
        for path in (macaroon_path, tls_cert_path):
            if not os.path.isfile(path):
                raise FileNotFoundError(f"LND file not found: {path}")
        with open(macaroon_path, "rb") as f:
            macaroon = f.read()
        self.permissions = require_read_only(macaroon)
        with open(tls_cert_path, "rb") as f:
            cert = f.read()
        creds = grpc.composite_channel_credentials(
            grpc.ssl_channel_credentials(root_certificates=cert),
            grpc.metadata_call_credentials(_MacaroonAuth(macaroon.hex())))
        options = [("grpc.ssl_target_name_override", tls_server_name)] if tls_server_name else []
        self._stub = ln_grpc.LightningStub(grpc.secure_channel(host, creds, options=options))
        self.timeout = timeout

    def _call(self, method, request):
        try:
            return method(request, timeout=self.timeout)
        except grpc.RpcError as e:
            raise LndDown(f"{e.code().name}: {e.details()}") from None

    def snapshot(self) -> LndSnapshot:
        info = self._call(self._stub.GetInfo, self._ln.GetInfoRequest())
        bal = self._call(self._stub.WalletBalance, self._ln.WalletBalanceRequest())
        return LndSnapshot(synced=bool(info.synced_to_chain), block_height=int(info.block_height),
                           spendable_sat=int(bal.confirmed_balance) - int(bal.reserved_balance_anchor_chan))

    def balances(self) -> Balances:
        bal = self._call(self._stub.WalletBalance, self._ln.WalletBalanceRequest())
        ch = self._call(self._stub.ChannelBalance, self._ln.ChannelBalanceRequest())
        return Balances(onchain_confirmed_sat=int(bal.confirmed_balance),
                        onchain_unconfirmed_sat=int(bal.unconfirmed_balance), ln_local_sat=int(ch.local_balance.sat))

    def invoice_state(self, payment_hash_hex: str) -> str:
        """OPEN / SETTLED / CANCELED / ACCEPTED."""
        inv = self._call(self._stub.LookupInvoice, self._ln.PaymentHash(r_hash=bytes.fromhex(payment_hash_hex)))
        return self._ln.Invoice.InvoiceState.Name(inv.state)

    def tx_fees(self, txids: set[str]) -> dict[str, int]:
        """Miner fee LND recorded for each of these wallet txs (inputs - outputs; ours pay
        it all). Looks at the unconfirmed txs and the last TX_LOOKBACK_BLOCKS blocks; a
        txid not found there is left out."""
        info = self._call(self._stub.GetInfo, self._ln.GetInfoRequest())
        req = self._ln.GetTransactionsRequest(start_height=max(0, int(info.block_height) - TX_LOOKBACK_BLOCKS),
                                              end_height=-1)
        resp = self._call(self._stub.GetTransactions, req)
        return {t.tx_hash: int(t.total_fees) for t in resp.transactions if t.tx_hash in txids}
