# ln2oc watchdog

Bot de Telegram que **mira** una instancia de ln2oc y le avisa al operador. **No mueve fondos, ni puede**:

- A LND entra **solo con `readonly.macaroon`**, y lo verifica al arrancar: decodifica el macaroon (formato binario v2 y el identifier de LND) y **no arranca** si alguna permission no es `read`, o si no lo entiende del todo (`ln2oc_watchdog/macaroon.py`). Con el `admin.macaroon` se niega. Aunque el código tuviera un bug, LND rechazaría cualquier escritura. Usa solo `GetInfo`, `WalletBalance`, `ChannelBalance`, `LookupInvoice` y `GetTransactions` (la minería real de un payout), con TLS verificado (falla cerrado).
- Ve la SQLite de ln2oc **de solo lectura** (volumen montado `:ro` y `mode=ro`). No lee la preimage, la raw tx ni el `contact` de las comunidades: esas columnas ni se seleccionan.
- Lo único que escribe es el archivo de **HALT** (`/control/HALT`) en un volumen aparte, que ln2oc monta de solo lectura.
- No resuelve nada: informa y ofrece el botón rojo. Lo demás es manual.

Python 3.12; dependencias: solo `grpcio` y `protobuf` (para LND, stubs de `proto/lightning.proto` generados en el build). Un hilo, un loop: long-poll de Telegram (`WATCHDOG_POLL_SECONDS`, 5 s), lectura de la DB, `GET /healthz` de ln2oc y, cada `WATCHDOG_LND_CHECK_SECONDS` (60 s), LND.

## Qué avisa

A todos los `TELEGRAM_ALLOWED_USERS`, en un mensaje por vuelta (como mucho 5; si hay más eventos, un "… y N más"):

| Evento | Mensaje |
|---|---|
| Swap creado | 🆕 #id, monto, destino, comunidad |
| Pago entrante (`PENDING → INVOICE_HOLD`) | ⚡ pago retenido |
| Pago saliente (`→ SUCCESS`) | ₿ un bloque por tx: txid, minería cobrada, sat/vB; por swap: payout y destino, invoice cobrada (bolt11 y monto), comisión cobrada y el reparto (usuario, minería cobrada, operador, comunidad); minería de la tx: pagada (`GetTransactions` de LND), cobrada y la diferencia para el operador; neto (usuarios, minería pagada, operador = comisión ± minería, comunidad; suma lo cobrado); saldos on-chain, LN y total después del payout |
| Reembolso (`→ FAILED`) | ↩️ con el motivo |
| Expirado (`PENDING → EXPIRED`) | ⌛ |
| `MANUAL_REVIEW` | 🚨 con el error (también si salta desde `FAILED`) |
| Otro cambio (p. ej. resuelto a mano) | ✏️ estado viejo → nuevo |
| ln2oc deja de responder / vuelve | 🔴 / 🟢 (`/healthz`) |
| Aparece o se borra el HALT | 🔴 / 🟢 |
| Pago retenido más de `WATCHDOG_HELD_ALERT_MINUTES` (30) | ⏳ una vez por swap (p. ej. la wallet trabada con una tx sin confirmar, TODO 14) |
| LND no responde / no sincronizado / vuelve | 🔴 / 🟠 / 🟢 |
| Saldo on-chain gastable por debajo de `WATCHDOG_LOW_BALANCE_SAT` (200.000; 0 = apagado) y cuando se repone | 🪫 / 🔋 (confirmado − reserva de anchors, como el worker) |
| Un `FAILED` de las últimas 24 h con la invoice todavía `ACCEPTED` | ⚠️ cada 10 min mientras siga, con el `lncli cancelinvoice <hash>` para resolverlo a mano. No cancela nada |

Marca con ⚠️ si los montos no cierran (`monto ≠ gross + comisiones`, `payout + minería ≠ gross`). Al arrancar manda un resumen del estado. **No se pierde ningún aviso**: lo ya avisado se guarda en `WATCHDOG_MONITOR_FILE` (`/control/watchdog-monitor.json`) recién cuando Telegram aceptó los mensajes, así que después de un reinicio avisa uno por uno todo lo que pasó mientras estaba caído (como mucho, un aviso se repite). Si un swap pasó por varios estados en el medio, se avisa el salto (`PENDING → SUCCESS` sale como payout). La primera vez (sin el archivo) arranca desde la DB como está y lo dice.

## Comandos

| Comando | Qué hace |
|---|---|
| `/status` | ln2oc responde o no, LND (sincronizado, bloque, saldo gastable), HALT, totales por estado, retenidos, `MANUAL_REVIEW`, último payout |
| `/swaps [n]` | últimos n swaps (10; máx. 50) |
| `/swap <id>` | detalle: montos, reparto de la comisión, payout, txid, payment_hash, error |
| `/communities` | por comunidad: adeudado (= ganado en `SUCCESS` − pagado, igual que `app/community.py`), ganado, pagado |
| `/halt` | 🔴 pide confirmación con un botón (vence a los 120 s, se usa una vez) |

Solo responde a chats **privados** de los usuarios permitidos; el resto se ignora (y se loguea el id, útil para saber el tuyo).

## Admins de comunidad

Además de los operadores, el bot atiende a los **admins de comunidad**: el `telegram_username` que el operador carga en la comunidad (`scripts/register_community.sh` al darla de alta, `scripts/set_community_telegram.sh` para cambiarlo o borrarlo). Es intencionalmente chico:

| Comando | Qué hace |
|---|---|
| `/subscribe` | si tu `@username` es el admin de una o más comunidades, quedás suscripto a sus avisos |
| `/unsubscribe` | dejás de recibirlos |

Cualquier otro texto le devuelve al admin esa ayuda; los comandos de operador (`/status`, `/swaps`, `/halt`…) y los botones **no existen** para él. A quien no es operador ni admin: "No estás autorizado para realizar esta operación."

El único aviso, uno por comunidad y por vuelta, cuando swaps de esa comunidad pasan a `SUCCESS`:

> ✅ Se completó un swap exitoso en tu comunidad `mostro`: ganaste **100 sats**. Tu saldo a favor ahora es de **2.000 sats**.
> Para cobrarlo, contactate con @<CONTACT_TELEGRAM>.

Nada más: ni id, ni monto, ni dirección, ni txid, ni hora. El saldo es el mismo que `/communities` (ganado en `SUCCESS` − pagado).

- Las suscripciones (`{comunidad: username, chat_id}`) quedan en `WATCHDOG_COMMUNITY_SUBS_FILE` (`/control/watchdog-communities.json`). Antes de cada aviso se compara con el `telegram_username` de la DB: si el operador lo cambió o lo borró, la suscripción se da de baja.
- Cada alta y baja se les avisa a los operadores (🔔 / 🔕); `/communities` muestra el admin de cada comunidad.
- **Un admin (o cualquiera que no sea operador) no puede tirar el watchdog**: si Telegram rechaza un mensaje para él (p. ej. bloqueó el bot), se descarta, se lo da de baja y se avisa a los operadores. Para los operadores sigue siendo fatal.
- Si un operador es también admin de una comunidad, es operador: ve todo y no necesita suscribirse.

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
| `TELEGRAM_ALLOWED_USERS` | `@usernames` y/o ids numéricos, separados por coma (obligatorio). Ej.: `@LucasJeffreyP2P` |
| `TELEGRAM_TEST_ENV` | `1` = [entorno de pruebas de Telegram](https://core.telegram.org/bots/features#testing-your-bot) (`/bot<token>/test/…`) |
| `TELEGRAM_API_URL` | por defecto `https://api.telegram.org` (los tests apuntan a un servidor falso) |
| `LND_READONLY_MACAROON_PATH` | ruta del **host** a `readonly.macaroon` del mismo LND que usa ln2oc (el compose lo monta en `/lnd/`; el cert es `LND_TLS_CERT_PATH` y el host `DOCKER_LND_GRPC_HOST`, los mismos de ln2oc) |
| `WATCHDOG_HELD_ALERT_MINUTES` | 30 (1–1440): hasta 30 min retenido es esperable si los bloques salen lentos |
| `WATCHDOG_LOW_BALANCE_SAT` | 200.000; 0 = sin aviso |
| `WATCHDOG_LND_CHECK_SECONDS` | 60 (10–3600) |
| `CONTACT_TELEGRAM` | tu usuario de Telegram (sin `@`; el mismo del sitio): a quién le escribe un admin de comunidad para cobrar. Obligatorio |
| `COMPOSE_PROFILES` | sumar `watchdog` |

Telegram no deja que un bot le escriba primero, ni a un `@username`: necesita el id numérico, y lo conoce recién cuando le escribís.
- **Con `@username`**: el primer mensaje que le mandes al bot (por ejemplo `/start`) **ata ese username a tu id** y lo guarda en `WATCHDOG_STATE_FILE` (`/control/watchdog-users.json`). Desde ahí recibís los avisos, aunque después te cambies el username. Un username puede cambiar de dueño: si el mismo username escribe desde otro id, se ignora y se avisa a los demás. Para volver a atarlo (cambiaste de cuenta): `docker compose exec watchdog rm /control/watchdog-users.json`. Hasta el primer mensaje, ese usuario no recibe nada (el log dice "not bound yet").
- **Con id numérico**: tiene que haberle mandado `/start` al bot antes de levantarlo; si no, el watchdog falla al arrancar (a propósito: un aviso que no llega es peor que un error visible).

```bash
# .env: COMPOSE_PROFILES=...,watchdog  TELEGRAM_BOT_TOKEN=...  TELEGRAM_ALLOWED_USERS=...
docker compose up -d --build ln2oc watchdog     # ln2oc se recrea: suma el volumen de control
docker compose logs -f watchdog
```

Telegram sin responder, con un 5xx o un 429 (*Too Many Requests*): espera y reintenta en el mismo proceso (de 5 s a 60 s, respetando el `retry_after`), sin perder ni repetir mensajes. Cualquier otro error (DB ilegible, token inválido, un id numérico que no hizo `/start`, un `watchdog-monitor.json` que no corresponde a la DB) termina el proceso y docker lo reinicia. LND caído no: eso se avisa y se sigue mirando. El build usa el repo entero como contexto (necesita `proto/`), filtrado por `watchdog/Dockerfile.dockerignore`.

### Probar con el entorno de pruebas de Telegram

Telegram tiene servidores de prueba separados de los reales, con sus propias cuentas y su propio @BotFather. Se entra con Telegram Desktop (Ajustes → con Shift+Alt, clic derecho en "Agregar cuenta" → "Test Server") o con la app de iOS (tocar 10 veces el ícono de Ajustes → "Accounts" → "Login to another account" → "Test"). Ahí se crea el bot con @BotFather y se usa ese token con `TELEGRAM_TEST_ENV=1`.

## Tests

No necesitan Telegram: levantan un servidor falso de la Bot API, un `/healthz` falso y un LND falso, y arman la DB con los modelos reales de ln2oc (`app.models`), así el SQL del watchdog se prueba contra el schema real. Con Polar presente, además: los macaroons reales de Kross (`readonly` pasa; `admin`, `invoice` y `walletkit` no) y `GetInfo`/`WalletBalance`/`LookupInvoice`/`GetTransactions` contra Kross con el readonly. Para correrlos en el host hacen falta los stubs: `PYTHON=../.venv/bin/python ./gen_protos.sh`.

```bash
cd watchdog && ../.venv/bin/python -m pytest tests -q -p no:cacheprovider
```

| Archivo | |
|---|---|
| `ln2oc_watchdog/bot.py` | el loop, comandos, `/halt` |
| `ln2oc_watchdog/monitor.py` | diferencias entre lecturas → eventos (memoria acotada: solo swaps no terminales) |
| `ln2oc_watchdog/db.py` | consultas de solo lectura; verifica al arrancar las columnas que usa |
| `ln2oc_watchdog/control.py` | crear el HALT y `GET /healthz` |
| `ln2oc_watchdog/lnd.py` | cliente gRPC de solo lectura (`GetInfo`, `WalletBalance`, `ChannelBalance`, `LookupInvoice`, `GetTransactions`) |
| `ln2oc_watchdog/macaroon.py` | parser estricto del macaroon: solo permissions `read` |
| `gen_protos.sh` | stubs de `lightning.proto` en `ln2oc_watchdog/lnrpc/` (no versionado) |
| `ln2oc_watchdog/subscriptions.py` | admins de comunidad suscriptos (`/subscribe`, `/unsubscribe`) |
| `ln2oc_watchdog/telegram.py` | cliente mínimo de la Bot API (`urllib`) |
| `ln2oc_watchdog/format.py` | textos |
