# ln2oc watchdog

Bot de Telegram que **mira** una instancia de ln2oc y le avisa al operador. **No mueve fondos, ni puede**:

- No tiene acceso a LND: ni macaroon, ni cert, ni gRPC.
- Ve la SQLite de ln2oc **de solo lectura** (volumen montado `:ro` y `mode=ro`). No lee la preimage, la raw tx, la invoice ni el `contact` de las comunidades: esas columnas ni se seleccionan.
- Lo único que escribe es el archivo de **HALT** (`/control/HALT`) en un volumen aparte, que ln2oc monta de solo lectura.
- No resuelve nada: informa y ofrece el botón rojo. Lo demás es manual.

Solo stdlib de Python 3.12 (sin dependencias). Un hilo, un loop: long-poll de Telegram (`WATCHDOG_POLL_SECONDS`, 5 s), lectura de la DB y `GET /healthz` de ln2oc.

## Qué avisa

A todos los `TELEGRAM_ALLOWED_USERS`, en un mensaje por vuelta (como mucho 5; si hay más eventos, un "… y N más"):

| Evento | Mensaje |
|---|---|
| Swap creado | 🆕 #id, monto, destino, comunidad |
| Pago entrante (`PENDING → INVOICE_HOLD`) | ⚡ pago retenido |
| Pago saliente (`→ SUCCESS`) | ₿ un bloque por tx: txid, payout de cada swap, minería cobrada, sat/vB |
| Reembolso (`→ FAILED`) | ↩️ con el motivo |
| Expirado (`PENDING → EXPIRED`) | ⌛ |
| `MANUAL_REVIEW` | 🚨 con el error (también si salta desde `FAILED`) |
| Otro cambio (p. ej. resuelto a mano) | ✏️ estado viejo → nuevo |
| ln2oc deja de responder / vuelve | 🔴 / 🟢 (`/healthz`) |
| Aparece o se borra el HALT | 🔴 / 🟢 |

Marca con ⚠️ si los montos no cierran (`monto ≠ gross + comisiones`, `payout + minería ≠ gross`). Al arrancar manda un resumen del estado (si se reinicia, lo que pasó mientras estaba caído no se avisa evento por evento: queda en el resumen).

## Comandos

| Comando | Qué hace |
|---|---|
| `/status` | ln2oc responde o no, HALT, totales por estado, retenidos, `MANUAL_REVIEW`, último payout |
| `/swaps [n]` | últimos n swaps (10; máx. 50) |
| `/swap <id>` | detalle: montos, reparto de la comisión, payout, txid, payment_hash, error |
| `/communities` | por comunidad: adeudado (= ganado en `SUCCESS` − pagado, igual que `app/community.py`), ganado, pagado |
| `/halt` | 🔴 pide confirmación con un botón (vence a los 120 s, se usa una vez) |

Solo responde a chats **privados** de los usuarios permitidos; el resto se ignora (y se loguea el id, útil para saber el tuyo).

## Cómo frena `/halt`

1. El botón crea `/control/HALT` (con quién y cuándo).
2. El worker de ln2oc mira ese archivo **entre vueltas** (cada ~1 s mientras espera): nunca corta un payout a mitad de camino. Cuando lo ve, termina el proceso (`halt_process`).
3. Con el archivo presente ln2oc **no arranca** (`startup_checks`), igual que con un `MANUAL_REVIEW`. Docker lo reintenta y falla cada vez.
4. El watchdog confirma "✅ HALT efectivo" cuando `/healthz` deja de responder; si a los 30 s sigue respondiendo, avisa ⚠️ (frenalo a mano: `docker compose stop ln2oc`).

Para levantar el HALT, después de revisar todo:

```bash
docker compose exec watchdog rm /control/HALT     # ln2oc vuelve a arrancar en el próximo reintento
docker compose restart ln2oc                      # o forzarlo ya
```

## Configuración

En `.env` (el compose le pasa al contenedor **solo** estas variables, no el `.env` entero):

| Variable | |
|---|---|
| `TELEGRAM_BOT_TOKEN` | token de @BotFather (obligatorio) |
| `TELEGRAM_ALLOWED_USERS` | ids numéricos de Telegram separados por coma (obligatorio). Para saber el tuyo: @userinfobot, o mandale algo al bot y mirá el log |
| `TELEGRAM_TEST_ENV` | `1` = [entorno de pruebas de Telegram](https://core.telegram.org/bots/features#testing-your-bot) (`/bot<token>/test/…`) |
| `TELEGRAM_API_URL` | por defecto `https://api.telegram.org` (los tests apuntan a un servidor falso) |
| `COMPOSE_PROFILES` | sumar `watchdog` |

Cada usuario permitido tiene que haberle mandado `/start` al bot antes: Telegram no deja que un bot le escriba primero. Si no, el watchdog falla al arrancar (a propósito: un aviso que no llega es peor que un error visible).

```bash
# .env: COMPOSE_PROFILES=...,watchdog  TELEGRAM_BOT_TOKEN=...  TELEGRAM_ALLOWED_USERS=...
docker compose up -d --build ln2oc watchdog     # ln2oc se recrea: suma el volumen de control
docker compose logs -f watchdog
```

Cualquier error que no sea un comando mal escrito (Telegram caído, DB ilegible, un usuario que no hizo `/start`) termina el proceso y docker lo reinicia.

### Probar con el entorno de pruebas de Telegram

Telegram tiene servidores de prueba separados de los reales, con sus propias cuentas y su propio @BotFather. Se entra con Telegram Desktop (Ajustes → con Shift+Alt, clic derecho en "Agregar cuenta" → "Test Server") o con la app de iOS (tocar 10 veces el ícono de Ajustes → "Accounts" → "Login to another account" → "Test"). Ahí se crea el bot con @BotFather y se usa ese token con `TELEGRAM_TEST_ENV=1`.

## Tests

No necesitan Telegram ni Polar: levantan un servidor falso de la Bot API y un `/healthz` falso, y arman la DB con los modelos reales de ln2oc (`app.models`), así el SQL del watchdog se prueba contra el schema real.

```bash
cd watchdog && ../.venv/bin/python -m pytest tests -q -p no:cacheprovider
```

| Archivo | |
|---|---|
| `ln2oc_watchdog/bot.py` | el loop, comandos, `/halt` |
| `ln2oc_watchdog/monitor.py` | diferencias entre lecturas → eventos (memoria acotada: solo swaps no terminales) |
| `ln2oc_watchdog/db.py` | consultas de solo lectura; verifica al arrancar las columnas que usa |
| `ln2oc_watchdog/control.py` | crear el HALT y `GET /healthz` |
| `ln2oc_watchdog/telegram.py` | cliente mínimo de la Bot API (`urllib`) |
| `ln2oc_watchdog/format.py` | textos |
