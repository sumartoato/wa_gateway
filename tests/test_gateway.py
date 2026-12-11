"""Test tanpa WhatsApp sungguhan: session diganti FakeSession, webhook memakai httpx.MockTransport."""
import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from app import history, webhook
from app.config import Settings
from app.jids import chat_id_to_parts, jid_to_chat_id
from app.main import app
from app.wa import WhatsAppSession, logout_reason, message_payload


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


SETTINGS = Settings(api_key="kunci", dashboard_password="rahasia", wa_enabled=False, history_dir="")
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


# ------------------------------------------------------------------ logout -> QR baru
class _OldClient:
    def __init__(self):
        self.stopped, self.logged_out = False, False
        self._stop_finalizer = NS(detached=False)
        self._stop_finalizer.detach = lambda: setattr(self._stop_finalizer, "detached", True)

    async def stop(self):
        self.stopped = True

    async def logout(self):
        self.logged_out = True


class _RestartSession(WhatsAppSession):
    def __init__(self, settings):
        super().__init__(settings)
        self.starts = 0

    async def start(self):
        await self._release_client()
        self.starts += 1
        self.status = "STARTING"


def test_restart_lepas_client_lama_lalu_start_lagi():
    wa = _RestartSession(SETTINGS)
    old = wa.client = _OldClient()
    wa.status = "FAILED"
    asyncio.run(wa.restart(delay=0))
    # finalizer dilepas: GC client lama tidak boleh memanggil Stop(uuid) milik client baru
    assert old.stopped and old._stop_finalizer.detached
    assert wa.starts == 1 and wa.status == "STARTING" and wa.client is None


def test_restart_tidak_jalan_dua_kali_atau_saat_stop():
    wa = _RestartSession(SETTINGS)

    async def dua_kali():
        await asyncio.gather(wa.restart(delay=0.01), wa.restart(delay=0.01))

    asyncio.run(dua_kali())
    assert wa.starts == 1
    wa._stopping = True
    asyncio.run(wa.restart(delay=0))
    assert wa.starts == 1


def test_logout_api_memicu_restart():
    wa = _RestartSession(SETTINGS)
    old = wa.client = _OldClient()
    wa.status, wa.me = "WORKING", {"id": "628@c.us"}

    async def jalan():
        await wa.logout()
        assert wa.status == "FAILED" and wa.me is None
        await asyncio.gather(*wa._tasks)

    asyncio.run(jalan())
    assert old.logged_out and wa.starts == 1


def test_task_connect_lama_tidak_memicu_reconnect():
    wa = WhatsAppSession(SETTINGS)

    async def jalan():
        old_task = asyncio.create_task(asyncio.sleep(0))
        await old_task
        wa.status, wa._connect_task = "SCAN_QR_CODE", None  # client lama sudah dilepas restart()
        wa._on_connect_done(old_task)
        assert wa.status == "SCAN_QR_CODE" and not wa._tasks

    asyncio.run(jalan())


# ------------------------------------------------------------------ riwayat login (log/log_history)
def _read_history(directory):
    files = list(directory.glob("*.jsonl"))
    assert len(files) == 1
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


def test_riwayat_ditulis_json_per_baris(tmp_path):
    d = tmp_path / "log" / "log_history"
    history.record(str(d), "qr_shown", "default")
    history.record(str(d), "connected", "default", phone="628123", pushName=None)
    rows = _read_history(d)
    assert [r["event"] for r in rows] == ["qr_shown", "connected"]
    assert rows[1]["phone"] == "628123" and "pushName" not in rows[1]  # None tidak ditulis
    assert rows[0]["session"] == "default" and rows[0]["time"][10] == "T"
    assert history.record("", "qr_shown", "default") is None  # HISTORY_DIR kosong = mati


def test_riwayat_gagal_tulis_tidak_error(tmp_path):
    blocker = tmp_path / "bukan-folder"
    blocker.write_text("x")
    assert history.record(str(blocker / "sub"), "qr_shown", "default") is None


def test_logout_api_mencatat_nomor(tmp_path):
    from dataclasses import replace

    wa = _RestartSession(replace(SETTINGS, history_dir=str(tmp_path)))
    wa.client = _OldClient()
    wa.status, wa.me = "WORKING", {"id": "6281234567890@c.us", "pushName": "Toko"}

    async def jalan():
        await wa.logout()
        await asyncio.gather(*wa._tasks)

    asyncio.run(jalan())
    (row,) = _read_history(tmp_path)
    assert row["event"] == "logged_out" and row["source"] == "api"
    assert row["phone"] == "6281234567890" and row["pushName"] == "Toko"


def test_nama_alasan_logout():
    try:
        import neonize  # noqa: F401
    except Exception:
        pytest.skip("neonize (Python 3.11+) tidak terpasang")
    assert logout_reason(2) == "LOGGED_OUT" and logout_reason(3) == "TEMP_BANNED"
    assert logout_reason(999) == "999"


def test_preview_isi_pesan_untuk_log():
    from app.wa import preview

    assert preview("halo\napa kabar", False) == "'halo apa kabar'"
    assert preview("", True) == "[media]"
    assert preview("foto", True) == "[media] foto"
    assert len(preview("x" * 200, False)) <= 62
