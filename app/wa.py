"""Satu session WhatsApp (perangkat tertaut) memakai neonize (binding Python untuk whatsmeow).

Status mengikuti WAHA: STARTING -> SCAN_QR_CODE -> WORKING, atau FAILED / STOPPED.
neonize di-import saat start() saja, supaya API dan test bisa jalan tanpa library native.
"""
import asyncio
import io
import logging
from pathlib import Path

from app import webhook
from app.config import Settings
from app.jids import chat_id_to_parts, jid_to_chat_id

log = logging.getLogger("wa")


class WhatsAppSession:
    def __init__(self, settings: Settings):
        self.s = settings
        self.status = "STOPPED"
        self.qr: bytes | None = None  # isi QR mentah terakhir (berganti tiap ~20 detik)
        self.me: dict | None = None
        self.client = None
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False
        self.lid_map: dict[str, str] = {}  # '123@lid' -> '628xx@c.us', diisi dari SenderAlt pesan masuk
        self.retry_seconds = 15

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        from neonize.aioze.client import NewAClient
        from neonize.aioze.events import ConnectedEv, LoggedOutEv, MessageEv, PairStatusEv

        Path(self.s.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.client = client = NewAClient(self.s.db_path)
        self.status = "STARTING"

        async def on_qr(_, data: bytes):
            self.qr, self.status = data, "SCAN_QR_CODE"
            log.info("QR baru tersedia: buka /qr untuk scan")

        async def on_pair(_, ev):
            log.info("pairing: %s", "berhasil" if ev.Status == 2 else f"gagal {ev.Error}")

        async def on_connected(c, _):
            self.qr, self.status = None, "WORKING"
            try:
                dev = await c.get_me()
                self.me = {"id": jid_to_chat_id(dev.JID.User, dev.JID.Server), "pushName": dev.PushName}
            except Exception:
                log.exception("get_me gagal")
            log.info("WORKING sebagai %s", (self.me or {}).get("id"))

        async def on_logged_out(_, ev):
            self.status, self.me = "FAILED", None
            log.warning("logged out (reason %s): QR baru akan muncul di /qr", ev.Reason)

        async def on_message(_, ev):
            self._spawn(self.forward_message(ev))

        client.qr(on_qr)
        client.event(PairStatusEv)(on_pair)
        client.event(ConnectedEv)(on_connected)
        client.event(LoggedOutEv)(on_logged_out)
        client.event(MessageEv)(on_message)
        task = await client.connect()
        task.add_done_callback(self._on_connect_done)

    def _on_connect_done(self, task: asyncio.Task) -> None:
        if self._stopping or task.cancelled():
            return
        if task.exception():
            log.error("koneksi WhatsApp berhenti: %s", task.exception())
        self.status = "FAILED"
        self._spawn(self._reconnect_later())

    async def _reconnect_later(self) -> None:
        """Koneksi putus (jaringan, server WhatsApp): coba sambung lagi tanpa scan ulang."""
        log.info("menyambung ulang dalam %d detik", self.retry_seconds)
        await asyncio.sleep(self.retry_seconds)
        if not self._stopping:
            try:
                await self.start()
            except Exception:
                log.exception("sambung ulang gagal")
                self._spawn(self._reconnect_later())

    async def stop(self) -> None:
        self._stopping = True
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                log.exception("disconnect gagal")
        self.status = "STOPPED"

    async def logout(self) -> None:
        if self.client:
            await self.client.logout()
        self.status, self.me = "FAILED", None

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ pesan masuk -> webhook
    async def forward_message(self, ev) -> None:
        if "message" not in self.s.webhook_events and "*" not in self.s.webhook_events:
            return
        payload = message_payload(ev)
        if payload is None:
            return
        lid = payload["_data"].get("lid")
        if lid and payload["from"].endswith("@c.us"):
            self.lid_map[lid] = payload["from"]
        event = webhook.build_event("message", self.s.session, payload, self.me)
        await webhook.deliver(self.s.webhook_url, self.s.webhook_hmac_key, event)

    # ------------------------------------------------------------------ API
    async def send_text(self, chat_id: str, text: str) -> str:
        if self.status != "WORKING" or not self.client:
            raise RuntimeError(f"session belum WORKING (status {self.status})")
        from neonize.utils.jid import build_jid  # isi semua field wajib JID (RawAgent, Device, Integrator)

        if chat_id.endswith("@lid"):  # balas ke nomor HP bila diketahui; alamat @lid sering ditolak
            chat_id = self.lid_map.get(chat_id) or await self.pn_from_lid(chat_id) or chat_id
        user, server = chat_id_to_parts(chat_id)
        resp = await self.client.send_message(build_jid(user, server), text)
        return resp.ID

    async def pn_from_lid(self, lid: str) -> str | None:
        if not self.client:
            raise RuntimeError("session belum berjalan")
        from neonize.utils.jid import build_jid

        user, server = chat_id_to_parts(lid)
        if server != "lid":
            raise ValueError("bukan @lid")
        if lid in self.lid_map:
            return self.lid_map[lid]
        try:
            jid = await self.client.get_pn_from_lid(build_jid(user, "lid"))
        except Exception as e:
            log.warning("lid %s tidak ada di store: %s", user[-6:], e)
            return None
        pn = jid_to_chat_id(jid.User, jid.Server) or None
        if pn:
            self.lid_map[lid] = pn
        return pn

    def qr_png(self, scale: int = 8) -> bytes | None:
        if not self.qr:
            return None
        import segno

        buf = io.BytesIO()
        segno.make_qr(self.qr).save(buf, kind="png", scale=scale, border=2)
        return buf.getvalue()


def message_payload(ev) -> dict | None:
    """MessageEv neonize -> payload event 'message' format WAHA. None = abaikan (status/broadcast)."""
    src = ev.Info.MessageSource
    chat = jid_to_chat_id(src.Chat.User, src.Chat.Server)
    if not chat or src.Chat.Server == "broadcast":
        return None
    sender = jid_to_chat_id(src.Sender.User, src.Sender.Server)
    alt = src.SenderAlt
    sender_alt = jid_to_chat_id(alt.User, alt.Server) if alt.User else None
    body = message_text(ev.Message)
    media = bool(ev.Info.MediaType)
    # Chat pribadi dari ID @lid: pakai nomor HP asli (SenderAlt) sebagai "from", supaya penerima webhook
    # langsung tahu nomornya dan balasan dikirim ke nomor HP. ID @lid tetap ada di _data.lid.
    lid = None
    if src.Chat.Server == "lid" and not src.IsGroup:
        lid = chat
        if sender_alt and sender_alt.endswith("@c.us") and not src.IsFromMe:
            chat = sender_alt
    return {
        "id": f"{str(src.IsFromMe).lower()}_{chat}_{ev.Info.ID}",
        "timestamp": int(ev.Info.Timestamp),
        "from": chat,
        "fromMe": bool(src.IsFromMe),
        "participant": sender if src.IsGroup else None,
        "body": body,
        "hasMedia": media,
        "_data": {"senderAlt": sender_alt, "lid": lid, "pushName": ev.Info.Pushname,
                  "isGroup": bool(src.IsGroup)},
    }


def message_text(msg) -> str:
    """Teks dari pesan biasa, pesan dengan format/balasan, atau caption media."""
    for path in ("conversation", "extendedTextMessage.text", "imageMessage.caption",
                 "videoMessage.caption", "documentMessage.caption"):
        val = msg
        for part in path.split("."):
            val = getattr(val, part, "")
        if val:
            return str(val)
    return ""
