"""wa_gateway: gateway WhatsApp HTTP API (Python, neonize + FastAPI), kompatibel dengan subset API WAHA.

    GET  /health                          publik
    GET  /qr                              halaman scan QR (Basic auth DASHBOARD_*)
    GET  /api/sessions/{session}          status session            (X-Api-Key)
    GET  /api/{session}/auth/qr           QR sebagai PNG           (X-Api-Key)
    POST /api/sendText                    {session, chatId, text}  (X-Api-Key)
    GET  /api/{session}/lids/{lid}        @lid -> nomor HP          (X-Api-Key)
    POST /api/sessions/{session}/logout                             (X-Api-Key)
Pesan masuk dikirim ke WEBHOOK_URL (event "message", HMAC-SHA512) seperti WAHA.

Jalankan:  uvicorn app.main:app --port 3000
"""
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.responses import HTMLResponse, Response
from fastapi.security import APIKeyHeader, HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from app.config import Settings  # noqa: E402  (setelah load_dotenv)
from app.wa import WhatsAppSession  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not hasattr(app.state, "wa"):  # test menyuntikkan session palsu
        settings = Settings()
        if not settings.api_key:
            log.warning("GATEWAY_API_KEY kosong: semua endpoint /api terbuka. Isi di .env!")
        app.state.settings = settings
        app.state.wa = WhatsAppSession(settings)
        if settings.wa_enabled:
            await app.state.wa.start()
    yield
    await app.state.wa.stop()


app = FastAPI(title="wa_gateway", version="1.0", lifespan=lifespan)
api_key_header = APIKeyHeader(name="X-Api-Key", auto_error=False)
basic = HTTPBasic(auto_error=False)


def require_api_key(request: Request, key: str | None = Security(api_key_header)) -> None:
    expected = request.app.state.settings.api_key
    if expected and not (key and hmac.compare_digest(key, expected)):
        raise HTTPException(401, "Unauthorized")


def require_dashboard(request: Request, cred: HTTPBasicCredentials | None = Depends(basic)) -> None:
    s = request.app.state.settings
    ok = bool(s.dashboard_password) and cred is not None \
        and secrets.compare_digest(cred.username, s.dashboard_user) \
        and secrets.compare_digest(cred.password, s.dashboard_password)
    if not ok:
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})


def session_of(request: Request, name: str) -> WhatsAppSession:
    if name != request.app.state.settings.session:
        raise HTTPException(404, f"session {name!r} tidak ada")
    return request.app.state.wa


@app.get("/health")
def health(request: Request):
    return {"ok": True, "status": request.app.state.wa.status}


@app.get("/api/sessions/{name}", dependencies=[Depends(require_api_key)])
def session_status(name: str, request: Request):
    wa = session_of(request, name)
    return {"name": name, "status": wa.status, "me": wa.me, "engine": {"engine": "NEONIZE"}}


@app.get("/api/{name}/auth/qr", dependencies=[Depends(require_api_key)])
def session_qr(name: str, request: Request):
    png = session_of(request, name).qr_png()
    if not png:
        raise HTTPException(404, "QR tidak tersedia (session sudah WORKING atau belum siap)")
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


class SendText(BaseModel):
    session: str = "default"
    chatId: str = Field(examples=["6281234567890@c.us"])
    text: str = Field(min_length=1, max_length=4096)


@app.post("/api/sendText", status_code=201, dependencies=[Depends(require_api_key)])
async def send_text(body: SendText, request: Request):
    wa = session_of(request, body.session)
    try:
        msg_id = await wa.send_text(body.chatId, body.text)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))
    except Exception as e:  # error dari WhatsApp/neonize: catat lengkap, kembalikan alasannya
        log.exception("sendText ke %s gagal", body.chatId[-8:])
        raise HTTPException(502, f"WhatsApp menolak pesan: {type(e).__name__}: {e}")
    return {"id": msg_id, "chatId": body.chatId}


@app.get("/api/{name}/lids/{lid}", dependencies=[Depends(require_api_key)])
async def lid_to_pn(name: str, lid: str, request: Request):
    wa = session_of(request, name)
    try:
        pn = await wa.pn_from_lid(lid)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception:
        log.warning("lid %s tidak ditemukan", lid[-6:])
        pn = None
    return {"lid": lid, "pn": pn}


@app.post("/api/sessions/{name}/logout", dependencies=[Depends(require_api_key)])
async def logout(name: str, request: Request):
    await session_of(request, name).logout()
    return {"name": name, "status": "FAILED"}


# ---------------------------------------------------------------- halaman QR (manusia)
QR_PAGE = """<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>wa_gateway</title>
<style>body{{font-family:system-ui,sans-serif;max-width:420px;margin:40px auto;padding:0 16px;color:#1f2328}}
img{{width:100%;image-rendering:pixelated;border:1px solid #d0d7de;border-radius:8px}}
.s{{font-weight:600}}</style></head><body>
<h1>wa_gateway</h1><p>Status: <span class="s">{status}</span> {me}</p>{body}
<script>setTimeout(()=>location.reload(), {refresh});</script></body></html>"""


@app.get("/qr", response_class=HTMLResponse, dependencies=[Depends(require_dashboard)])
def qr_page(request: Request):
    wa: WhatsAppSession = request.app.state.wa
    png = wa.qr_png()
    if png:
        import base64

        body = ('<p>Di HP: WhatsApp &rarr; Perangkat tertaut &rarr; Tautkan perangkat, lalu scan.</p>'
                f'<img alt="QR" src="data:image/png;base64,{base64.b64encode(png).decode()}">')
        refresh = 15000
    elif wa.status == "WORKING":
        body, refresh = "<p>Sudah tersambung. Tidak perlu scan.</p>", 60000
    else:
        body, refresh = "<p>Menunggu QR&hellip;</p>", 3000
    me = f"({wa.me['id']})" if wa.me else ""
    return QR_PAGE.format(status=wa.status, me=me, body=body, refresh=refresh)
