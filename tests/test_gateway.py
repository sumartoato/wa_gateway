"""Test tanpa WhatsApp sungguhan: session diganti FakeSession, webhook memakai httpx.MockTransport."""
import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from app import webhook
from app.config import Settings
from app.jids import chat_id_to_parts, jid_to_chat_id
from app.main import app
from app.wa import WhatsAppSession, message_payload


class FakeSession(WhatsAppSession):
    def __init__(self, settings):
        super().__init__(settings)
        self.status, self.sent = "WORKING", []
        self.me = {"id": "6281200009999@c.us", "pushName": "Bot"}

    async def start(self):
        pass

    async def stop(self):
        pass

    async def send_text(self, chat_id, text):
        chat_id_to_parts(chat_id)
        if self.status != "WORKING":
            raise RuntimeError("session belum WORKING")
        self.sent.append((chat_id, text))
        return "3EB0TEST"

    async def pn_from_lid(self, lid):
        chat_id_to_parts(lid)
        return "6281234567890@c.us"


SETTINGS = Settings(api_key="kunci", dashboard_password="rahasia", wa_enabled=False)
KEY = {"X-Api-Key": "kunci"}


@pytest.fixture
def client():
    app.state.settings, app.state.wa = SETTINGS, FakeSession(SETTINGS)
    with TestClient(app) as c:
        yield c
    del app.state.wa, app.state.settings


# ------------------------------------------------------------------ API
def test_health_publik(client):
    assert client.get("/health").json() == {"ok": True, "status": "WORKING"}


def test_api_butuh_api_key(client):
    assert client.get("/api/sessions/default").status_code == 401
    assert client.get("/api/sessions/default", headers={"X-Api-Key": "salah"}).status_code == 401
    r = client.get("/api/sessions/default", headers=KEY)
    assert r.json()["status"] == "WORKING" and r.json()["me"]["id"] == "6281200009999@c.us"


def test_session_lain_404(client):
    assert client.get("/api/sessions/lain", headers=KEY).status_code == 404


def test_send_text_format_waha(client):
    r = client.post("/api/sendText", headers=KEY,
                    json={"session": "default", "chatId": "6281234567890@c.us", "text": "halo"})
    assert r.status_code == 201 and r.json()["id"] == "3EB0TEST"
    assert client.app.state.wa.sent == [("6281234567890@c.us", "halo")]


def test_send_text_chat_id_salah_dan_belum_working(client):
    assert client.post("/api/sendText", headers=KEY, json={"chatId": "abc@c.us", "text": "x"}).status_code == 422
    client.app.state.wa.status = "SCAN_QR_CODE"
    assert client.post("/api/sendText", headers=KEY, json={"chatId": "628123@c.us", "text": "x"}).status_code == 409


def test_lid_ke_nomor(client):
    r = client.get("/api/default/lids/111111111111111@lid", headers=KEY)
    assert r.json() == {"lid": "111111111111111@lid", "pn": "6281234567890@c.us"}


def test_halaman_qr_butuh_password(client):
    assert client.get("/qr").status_code == 401
    assert client.get("/qr", auth=("admin", "salah")).status_code == 401
    r = client.get("/qr", auth=("admin", "rahasia"))
    assert r.status_code == 200 and "Sudah tersambung" in r.text


def test_qr_png_saat_scan(client):
    wa = client.app.state.wa
    wa.status, wa.qr = "SCAN_QR_CODE", b"2@contoh-isi-qr"
    r = client.get("/api/default/auth/qr", headers=KEY)
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert "data:image/png;base64" in client.get("/qr", auth=("admin", "rahasia")).text


# ------------------------------------------------------------------ JID
def test_konversi_jid():
    assert jid_to_chat_id("628123", "s.whatsapp.net") == "628123@c.us"
    assert jid_to_chat_id("111", "lid") == "111@lid"
    assert chat_id_to_parts("628123@c.us") == ("628123", "s.whatsapp.net")
    assert chat_id_to_parts("628123") == ("628123", "s.whatsapp.net")
    assert chat_id_to_parts("628123:12@s.whatsapp.net") == ("628123", "s.whatsapp.net")
    assert chat_id_to_parts("111@lid") == ("111", "lid")
    with pytest.raises(ValueError):
        chat_id_to_parts("bukan-nomor@c.us")


# ------------------------------------------------------------------ pesan masuk -> payload
def _ev(chat_user="628123", chat_server="s.whatsapp.net", text="halo", from_me=False, group=False,
        alt_user="", media=""):
    jid = lambda u, s: NS(User=u, Server=s)  # noqa: E731
    src = NS(Chat=jid(chat_user, chat_server), Sender=jid(chat_user, chat_server),
             SenderAlt=jid(alt_user, "s.whatsapp.net" if alt_user else ""), IsFromMe=from_me, IsGroup=group)
    msg = NS(conversation=text, extendedTextMessage=NS(text=""))
    return NS(Info=NS(MessageSource=src, ID="ABC", Timestamp=1765400000, MediaType=media, Pushname="Rina"),
              Message=msg)


def test_payload_pesan_format_waha():
    p = message_payload(_ev())
    assert p["id"] == "false_628123@c.us_ABC" and p["from"] == "628123@c.us"
    assert p["body"] == "halo" and p["fromMe"] is False and p["hasMedia"] is False


def test_payload_lid_bawa_sender_alt_dan_status_diabaikan():
    p = message_payload(_ev("111", "lid", alt_user="628123"))
    assert p["from"] == "628123@c.us"  # nomor HP asli dipakai, @lid disimpan di _data
    assert p["_data"]["lid"] == "111@lid" and p["_data"]["senderAlt"] == "628123@c.us"
    assert message_payload(_ev("111", "lid"))["from"] == "111@lid"  # tanpa SenderAlt: tetap @lid
    assert message_payload(_ev("status", "broadcast")) is None


# ------------------------------------------------------------------ webhook
def test_webhook_hmac_sha512_dan_retry():
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        return httpx.Response(503 if len(calls) == 1 else 200)

    event = webhook.build_event("message", "default", {"id": "x", "body": "halo"})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ok = asyncio.run(webhook.deliver("https://contoh/waha/webhook", "rahasia", event, client, delays=(0,)))
    assert ok and len(calls) == 2  # 503 dicoba ulang, lalu 200
    req = calls[-1]
    expected = hmac.new(b"rahasia", req.content, hashlib.sha512).hexdigest()
    assert req.headers["X-Webhook-Hmac"] == expected
    assert req.headers["X-Webhook-Hmac-Algorithm"] == "sha512"
    assert json.loads(req.content)["event"] == "message"


def test_webhook_4xx_tidak_dicoba_ulang():
    calls = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(401)))
    event = webhook.build_event("message", "default", {"id": "x"})
    assert asyncio.run(webhook.deliver("https://contoh", "k", event, client, delays=(0, 0))) is False
    assert len(calls) == 1


def test_send_ke_lid_dialihkan_ke_nomor_hp():
    sent = []

    class Client:
        async def send_message(self, jid, text):
            jid.SerializeToString()  # gagal bila field wajib JID kosong
            sent.append((jid.User, jid.Server))
            return NS(ID="X1")

    wa = WhatsAppSession(SETTINGS)
    wa.status, wa.client = "WORKING", Client()
    wa.lid_map["111@lid"] = "628123@c.us"
    try:
        import neonize  # noqa: F401
    except Exception:
        pytest.skip("neonize (Python 3.11+) tidak terpasang")
    assert asyncio.run(wa.send_text("111@lid", "halo")) == "X1"
    assert sent == [("628123", "s.whatsapp.net")]
