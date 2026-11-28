# ln2oc watchdog: Telegram bot that watches ln2oc (and LND, read-only) and offers /halt.
# Build context: the repo root (it needs proto/). Ignore file: watchdog/Dockerfile.dockerignore.

# --- Stage 1: LND stubs (lightning.proto only) from the vendored, version-pinned protos ---
FROM python:3.12-slim AS protos
WORKDIR /build
RUN pip install --no-cache-dir grpcio-tools==1.85.3
COPY proto/ ./proto/
COPY watchdog/gen_protos.sh ./watchdog/
RUN mkdir -p watchdog/ln2oc_watchdog && PYTHON=python PROTO_DIR=../proto watchdog/gen_protos.sh

# --- Stage 2: runtime ---
FROM python:3.12-slim
WORKDIR /app
COPY watchdog/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY watchdog/ln2oc_watchdog/ ./ln2oc_watchdog/
COPY --from=protos /build/watchdog/ln2oc_watchdog/lnrpc ./ln2oc_watchdog/lnrpc

# Same uid as ln2oc: reads its DB (mounted read-only) and the readonly macaroon (LND
# files are 0640), and writes the HALT file in /control.
ARG APP_UID=1000
RUN useradd --system --uid ${APP_UID} watchdog && mkdir -p /control && chown watchdog /control
USER watchdog

CMD ["python", "-m", "ln2oc_watchdog"]
