#!/usr/bin/env bash
# Generates the watchdog's LND stubs (lightning.proto only: GetInfo, WalletBalance, GetTransactions,
# LookupInvoice) from the repo's vendored protos into ln2oc_watchdog/lnrpc/.
set -euo pipefail
cd "$(dirname "$0")"
PY="${PYTHON:-python}"
PROTO="${PROTO_DIR:-../proto}"
OUT=ln2oc_watchdog/lnrpc
rm -rf "$OUT"
mkdir -p "$OUT"
"$PY" -m grpc_tools.protoc -I "$PROTO" --python_out="$OUT" --grpc_python_out="$OUT" "$PROTO/lightning.proto"
sed -i -E 's/^import (lightning_pb2)( as .*)$/from ln2oc_watchdog.lnrpc import \1\2/' "$OUT"/*.py
touch "$OUT/__init__.py"
echo "Generated LND gRPC stubs in $OUT"
