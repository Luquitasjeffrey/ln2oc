# Producción (piloto en mainnet)

Todo corre en una sola máquina, con el usuario del operador, en `/home/lucas/ln2oc/prod/` (checkout del repo). Los datos viven en `prod/data/` (en `.gitignore`):

```
/home/lucas/ln2oc/prod/
├── .env                 ← copia de .env.prod, completada
├── deploy/lnd/mainnet.conf
├── scripts/lnd/*.sh
└── data/
    ├── lnd/             ← siempre ./data/lnd (fijo en el compose y en scripts/lnd/): wallet.db, wallet_password, macaroons, tls, channel.backup
    └── ln2oc/           ← LN2OC_DATA=./data/ln2oc: ln2oc.db (preimages, raw tx)
```

Servicios del compose (`COMPOSE_PROJECT_NAME=ln2oc-prod`, `COMPOSE_PROFILES=lnd`):

| Servicio | Qué es | Puertos en el host |
|---|---|---|
| `lnd` | LND v0.20.0-beta, mainnet, **neutrino** (sin blockchain local), uid 1000 | ninguno (gRPC y P2P solo en la red del compose) |
| `ln2oc` | API + worker; llega a LND por `lnd:10009` | `127.0.0.1:8100` |
| `web` | sitio estático (nginx) | `127.0.0.1:8180` |

| `cloudflared` | túnel de Cloudflare (perfil `tunnel`) | ninguno |
| `watchdog` | bot de Telegram (perfil `watchdog`): avisa y ofrece `/halt`, no mueve fondos | ninguno |

Afuera se entra solo por el túnel: `/.well-known/lnurlp/`, `/lnurlp/` y `/api/` → `ln2oc:8000`; el resto → `web:8080`. En los subdominios (`<comunidad>.ln2oc.com`, comunidad por subdominio) solo `/.well-known/lnurlp/` → `ln2oc:8000`; el resto, 404.

## Dev y prod en la misma máquina

Cada instancia es **un checkout con su `.env`**: dev en `~/proj/ln2oc` (`.env.dev`), prod en `~/ln2oc/prod` (`.env.prod`). No comparten nada:

| | dev | prod |
|---|---|---|
| `COMPOSE_PROJECT_NAME` (obligatorio) | `ln2oc` | `ln2oc-prod` |
| Red de Docker | `ln2oc_default` | `ln2oc-prod_default` |
| LND | Polar, en el host (`host.docker.internal:10001`), regtest | servicio `lnd` (perfil `lnd`), mainnet, gRPC sin publicar: desde dev no se llega |
| Wallet de LND | la de Polar | `~/ln2oc/prod/data/lnd`, **fijo** en el compose y en `scripts/lnd/` (sin variable) |
| Base de ln2oc | volumen `ln2oc_ln2oc_data` | `~/ln2oc/prod/data/ln2oc` |
| Puertos del host | `127.0.0.1:8000` / `8080` | `127.0.0.1:8100` / `8180` |
| Túnel (`ln2oc.com`) | **no** (`DOMAIN=127.0.0.1:8000`) | sí (perfil `tunnel`) |
| Bot de Telegram | uno propio de dev (o sin watchdog) | el bot de prod |

Por qué dev no puede tocar la wallet ni la base de prod, en capas:

1. **La wallet**: el LND de prod monta `./data/lnd` del checkout donde se corre el compose, y `scripts/lnd/*.sh` operan sobre ese mismo directorio (si un `.env` trae otro `LND_DIR`, frenan). Desde el checkout de dev no hay forma de apuntarle. El gRPC de prod no se publica: los contenedores de dev no llegan.
2. **La base**: ln2oc la ata a la red y al nodo LND (identity pubkey) con que se creó (tabla `instance`). Con otra red u otro nodo no arranca: dev (regtest, Polar) nunca corre sobre la base de prod, ni prod sobre una de dev. Además, el lock exclusivo impide dos procesos sobre la misma base.
3. **Sin defaults**: la red, el host de LND, las rutas de LND, la base, el dominio y el nombre del proyecto son obligatorios en `.env` (`app/config.py`, `${VAR:?}` en el compose). Un `.env` incompleto no arranca, en vez de caer en el nodo de la otra instancia. `init-dirs.sh` se niega a crear un `LN2OC_DATA` fuera del checkout.
4. **Un bot por instancia**: el mismo token en dos watchdogs da un 409 de Telegram; el watchdog termina con "Another instance is using this bot token".

Lo que sigue dependiendo de vos: no copiar el `.env` de prod en el checkout de dev. Con `COMPOSE_PROJECT_NAME=ln2oc-prod` desde otro directorio, compose recrearía los contenedores de prod montando el `data/` de **ese** checkout (la wallet de prod no se toca, pero prod queda caído).

### Pasar el túnel de dev a prod

```bash
# en dev (~/proj/ln2oc): sacar "tunnel" de COMPOSE_PROFILES, DOMAIN/EXTERNAL_URL/FRONTEND_URL/PUBLIC_API_URL a 127.0.0.1
docker compose stop cloudflared && docker compose rm -f cloudflared
docker compose up -d --build                     # dev queda solo local
# en prod (~/ln2oc/prod): "tunnel" en COMPOSE_PROFILES
docker compose up -d cloudflared
```

Nunca los dos `cloudflared` a la vez (mismas credenciales: Cloudflare reparte el tráfico entre los dos).

## Túnel de Cloudflare y DNS

- Túnel **manejado localmente** `ln2oc` (`135e26ce-e011-47fe-a969-fb9c23254dac`), creado con `cloudflared tunnel create ln2oc` usando el `~/.cloudflared/cert.pem` de la cuenta. Las credenciales quedan en `~/.cloudflared/135e26ce-….json` (fuera del repo) y se montan desde `CLOUDFLARED_CREDENTIALS`. Ingress versionado en `deploy/cloudflared/config.yml`.
- **Un solo conector a la vez.** Si dos compose (dev y prod) corren `cloudflared` con las mismas credenciales, Cloudflare reparte el tráfico entre los dos: las Lightning Address caerían a veces en regtest y a veces en mainnet. Al pasar a prod: `docker compose stop cloudflared` en el checkout de dev y sacar `tunnel` de su `COMPOSE_PROFILES`.
- DNS (zona `ln2oc.com` en Cloudflare; los nameservers de Dynadot ya apuntan ahí): `ln2oc.com` y `www` son CNAME proxied a `135e26ce-….cfargotunnel.com`. Redirect Rule `www` → raíz (301, conserva query). "Always Use HTTPS" prendido. **Comunidades por subdominio**: un CNAME comodín `*` proxied al mismo `135e26ce-….cfargotunnel.com` (a mano en el panel; Universal SSL ya cubre `*.ln2oc.com`, un nivel). Los registros explícitos (`www`, `testnet`) le ganan al comodín. ln2oc saca la comunidad del `Host`: un `Host` que no sea `DOMAIN` ni `<comunidad>.DOMAIN` da 400, así que `DOMAIN` tiene que ser exactamente el dominio público. Bot Fight Mode apagado (bloquearía a las wallets que consultan LNURL).
- No usar `cloudflared tunnel route dns`: el `cert.pem` es de la zona de otro proyecto y crearía el registro ahí.

## LND

Config en `deploy/lnd/mainnet.conf`:

- `bitcoin.node=neutrino` y `fee.url`: con neutrino LND no tiene mempool, y la tasa de minería de los payouts (`EstimateFee`) sale de esa URL externa. Por eso `.env.prod` baja `MAX_SAT_PER_VBYTE` a 100.
- `tlsextradomain=lnd`: ln2oc verifica el TLS contra el nombre `lnd`.
- `wallet-unlock-password-file=/lnd/wallet_password`: se desbloquea solo en cada arranque. La contraseña queda en texto plano junto a la wallet (aceptado para el piloto).
- `wallet-unlock-allow-create`: sin wallet, LND arranca y espera. Pero el archivo de contraseña tiene que existir antes de arrancar: por eso LND lo levantan `create-wallet.sh` / `recover-wallet.sh`, después de escribirlo.
- Sin REST, sin puertos publicados. Los canales tienen que ser **públicos**: las hold invoices salen sin route hints.

## Primera vez

```bash
git clone git@github-freelance:Luquitasjeffrey/ln2oc.git /home/lucas/ln2oc/prod
cd /home/lucas/ln2oc/prod
cp .env.prod .env                  # y revisar lo marcado REVISAR / __COMPLETAR__
scripts/lnd/init-dirs.sh           # crea data/lnd y data/ln2oc con tu usuario (antes del primer up)
scripts/lnd/create-wallet.sh       # o recover-wallet.sh: escribe la contraseña y levanta LND
scripts/lnd/lncli.sh getinfo       # esperar synced_to_chain: true (neutrino: decenas de minutos)
```

Recién con LND sincronizado, fondos on-chain y un canal con liquidez entrante:

```bash
GIT_COMMIT=$(git rev-parse --short HEAD) docker compose up -d --build ln2oc web
docker compose logs -f ln2oc       # tiene que decir "LND v0.20.0-beta ... on mainnet"
```

ln2oc no arranca mientras no exista el macaroon (la wallet no está creada): falla a propósito, no se crea nada en su lugar.

## Watchdog (Telegram)

En `.env`: `TELEGRAM_BOT_TOKEN` (el bot de **prod**; dev usa otro), `TELEGRAM_ALLOWED_USERS`, `LND_READONLY_MACAROON_PATH` (el `readonly.macaroon` que LND crea junto al `admin.macaroon`, en `data/lnd/data/chain/bitcoin/mainnet/`) y `watchdog` en `COMPOSE_PROFILES`. El watchdog no arranca si el macaroon da algo más que `read`, ni si todavía no existe (wallet sin crear). `TELEGRAM_ALLOWED_USERS=@LucasJeffreyP2P`: el primer mensaje que le mandes al bot ata el username a tu id (`/control/watchdog-users.json`). El HALT vive en el volumen `ln2oc_control` (`LN2OC_CONTROL` para usar un directorio del host, con dueño `APP_UID`).

```bash
docker compose up -d --build ln2oc watchdog
docker compose exec watchdog rm /control/HALT    # levantar un HALT, después de revisar
```

Ver `watchdog/README.md`.

## Wallet: crear, recuperar, backups

| Script | Para qué |
|---|---|
| `scripts/lnd/create-wallet.sh` | Wallet nueva. Pide la contraseña (la guarda en `data/lnd/wallet_password`) y corre `lncli create`: misma contraseña, `n`, passphrase del seed opcional. **Las 24 palabras, en papel.** Al final reinicia LND y verifica que se desbloquee solo. |
| `scripts/lnd/recover-wallet.sh` | Recuperar desde las 24 palabras + la passphrase del seed (si tenía). Mismo flujo, respondiendo `y`. Recupera lo on-chain (reescaneo con neutrino, puede tardar). |
| `scripts/lnd/restore-channels.sh <channel.backup>` | Después de recuperar: pide a los peers que **fuercen el cierre** de los canales del SCB. Los fondos llegan on-chain tras el timelock. Nunca con el nodo original vivo. |
| `scripts/lnd/backup-scb.sh <dir>` | Copia `channel.backup` con fecha. Correrlo después de abrir o cerrar un canal (o por cron), a otro disco. |
| `scripts/lnd/lncli.sh ...` | `lncli` contra el LND del compose (`getinfo`, `walletbalance`, `newaddress p2tr`, `openchannel`...). |

Los scripts nunca pisan una wallet existente: si `wallet.db` ya está, frenan.

**Qué guardar fuera de la máquina:** las 24 palabras + la passphrase del seed (papel), `channel.backup` (después de cada cambio de canales) y `data/ln2oc/ln2oc.db` (preimages y raw tx: sin eso no se puede reconstruir qué se le debe a quién).

## Recuperación en una máquina nueva

```bash
git clone ... /home/lucas/ln2oc/prod && cd /home/lucas/ln2oc/prod
cp .env.prod .env && scripts/lnd/init-dirs.sh
scripts/lnd/recover-wallet.sh
scripts/lnd/restore-channels.sh /ruta/channel.backup     # si había canales
# copiar la ln2oc.db del backup a data/ln2oc/ antes de levantar ln2oc
```

## Pendiente para salir

- Fondos on-chain al nodo, canal público y liquidez entrante.
- Ajustar `MAX_SWAP_SAT` a la liquidez real.
- Macaroon con permisos mínimos (TODO 3), monitor externo de `/api/info` (el watchdog corre en la misma máquina: si se cae la máquina, no avisa), cron de backup.
- Crear el bot de Telegram del watchdog.
