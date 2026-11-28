# ln2oc watchdog: Telegram bot that watches ln2oc and offers /halt. Stdlib only.
FROM python:3.12-slim
WORKDIR /app
COPY ln2oc_watchdog/ ./ln2oc_watchdog/

# Same uid as ln2oc: reads its DB (mounted read-only) and writes the HALT file in /control.
ARG APP_UID=1000
RUN useradd --system --uid ${APP_UID} watchdog && mkdir -p /control && chown watchdog /control
USER watchdog

CMD ["python", "-m", "ln2oc_watchdog"]
