# wa_gateway

A small self-hosted **WhatsApp HTTP API gateway** in Python (FastAPI + [neonize](https://github.com/krypton-byte/neonize), a Python binding for the Go library whatsmeow). It logs in to one WhatsApp number as a linked device (QR scan), forwards incoming messages to a webhook, and sends replies over a REST API.

The API is a **compatible subset of [WAHA](https://waha.devlike.pro/)**, so a client written for WAHA (for example [wa_collection](https://github.com/sumartoato/wa_collection)) works by changing only the base URL.

> Not an official WhatsApp/Meta product. Use a dedicated number for testing. Production messaging for regulated clients (banks) should use the official WhatsApp Business Cloud API.

```
phone ──WA──► wa_gateway (gw.atoai.id) ──POST WEBHOOK_URL (event "message", HMAC-SHA512)──► your app
your app ──POST /api/sendText (X-Api-Key)──► wa_gateway ──WA──► phone
```

## API

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/health` | public | `{"ok": true, "status": "WORKING"}` |
| GET | `/qr` | Basic auth | Page to scan the QR code (auto refresh) |
| GET | `/api/sessions/{session}` | `X-Api-Key` | Status: `STARTING`, `SCAN_QR_CODE`, `WORKING`, `FAILED`, `STOPPED` |
| GET | `/api/{session}/auth/qr` | `X-Api-Key` | Current QR code as PNG |
| POST | `/api/sendText` | `X-Api-Key` | `{"session": "default", "chatId": "628xx@c.us", "text": "..."}` |
| GET | `/api/{session}/lids/{lid}` | `X-Api-Key` | Map a hidden `@lid` sender to `{"pn": "628xx@c.us"}` |
| POST | `/api/sessions/{session}/logout` | `X-Api-Key` | Unlink the device (a new QR appears) |

**Webhook** (`WEBHOOK_URL`): `{"id", "timestamp", "event": "message", "session", "me", "payload": {"id", "from", "fromMe", "body", "hasMedia", "participant", "_data": {"senderAlt", "pushName", "isGroup"}}}` with headers `X-Webhook-Hmac` (HMAC-SHA512 hex of the raw body), `X-Webhook-Hmac-Algorithm: sha512`, `X-Webhook-Request-Id`, `X-Webhook-Timestamp`. Server errors and network failures are retried 3 times (1 s, 3 s, 9 s); 4xx responses are not retried.

## Design notes

- **One session per container.** The login state lives in SQLite (`/data/session.db`, Docker volume), so restarts do not need a new QR scan.
- **Reconnects** automatically 15 s after the connection drops; after a logout (from the phone or the API) the client restarts by itself and a new QR appears on `/qr` within a few seconds.
- **Login history:** every QR shown, successful pairing, connection and logout is appended to `log/log_history/YYYY-MM-DD.jsonl` (one JSON object per line: `time`, `event` = `qr_shown` | `paired` | `pair_failed` | `connected` | `logged_out`, `session`, `phone`, `pushName`, and for logouts `reason` + `source` = `phone` | `api` | `startup`). On the VPS it is the host folder `/home/deploy/apps/gw/log/log_history/`. Set `HISTORY_DIR=` empty to turn it off.
- **Security:** every `/api` call needs `X-Api-Key` (constant-time compare), `/qr` needs Basic auth, webhooks are HMAC-signed, the container runs as a non-root user, and Nginx hides `/docs`.
- **Testable without WhatsApp:** neonize is imported only when the session starts; tests use a fake session and `httpx.MockTransport` (`pytest`, 23 tests).

## Run locally

Requires Python 3.11+.

```bash
python -m venv .venv && .venv\Scripts\activate      # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env                               # fill GATEWAY_API_KEY, DASHBOARD_PASSWORD, WEBHOOK_*
uvicorn app.main:app --port 3006
```

Open `http://localhost:3006/qr`, then on the phone: WhatsApp → Linked devices → Link a device.

Tests: `pip install -r requirements-dev.txt && pytest`

## Deploy (VPS, gw.atoai.id)

```bash
git clone https://github.com/<you>/wa_gateway.git && cd wa_gateway
cp .env.example .env && nano .env        # GATEWAY_API_KEY, DASHBOARD_PASSWORD, WEBHOOK_URL, WEBHOOK_HMAC_KEY
docker compose up -d --build             # listens on 127.0.0.1:3006
curl http://127.0.0.1:3006/health
```

Then add the DNS record `gw.atoai.id`, install `deploy/nginx/gw.atoai.id.conf` and run `certbot --nginx -d gw.atoai.id`, and scan the QR at `https://gw.atoai.id/qr`.

## CI/CD (GitHub Actions)

[.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml): every push and pull request to `main` runs `pytest` and a Docker build. A push to `main` (or a manual run) then deploys: the source is copied with `rsync` to `/home/deploy/apps/gw/` on the VPS, `docker compose up -d --build` restarts the container, and the job checks `http://127.0.0.1:3006/health` on the server and `https://gw.atoai.id/health`. The server's `.env` and the WhatsApp session volume are never touched.

One-time setup on the VPS (user `deploy`, member of the `docker` group, `rsync` installed):

```bash
ssh-keygen -t ed25519 -f ~/.ssh/gh_deploy -N ""           # on your PC
ssh-copy-id -i ~/.ssh/gh_deploy.pub deploy@<vps>
ssh deploy@<vps> 'mkdir -p /home/deploy/apps/gw && sudo apt-get install -y rsync'
scp .env deploy@<vps>:/home/deploy/apps/gw/.env            # or create it from .env.example on the server
```

Repository secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
| --- | --- |
| `SSH_HOST` | VPS IP or hostname |
| `SSH_PRIVATE_KEY` | contents of `~/.ssh/gh_deploy` |
| `SSH_USER` | optional, default `deploy` |
| `SSH_PORT` | optional, default `22` |
| `SSH_KNOWN_HOSTS` | optional, output of `ssh-keyscan <vps>` (otherwise scanned on each run) |

## Use with wa_collection

In wa_collection's `.env`:

```
WAHA_URL=https://gw.atoai.id
WAHA_API_KEY=<GATEWAY_API_KEY>
WAHA_SESSION=default
WAHA_WEBHOOK_SECRET=<WEBHOOK_HMAC_KEY>
```

and in wa_gateway's `.env`: `WEBHOOK_URL=https://wa.atoai.id/waha/webhook`.
"# wa_gateway" 
