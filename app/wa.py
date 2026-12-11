"""Satu session WhatsApp (perangkat tertaut) memakai neonize (binding Python untuk whatsmeow).

Status mengikuti WAHA: STARTING -> SCAN_QR_CODE -> WORKING, atau FAILED / STOPPED.
neonize di-import saat start() saja, supaya API dan test bisa jalan tanpa library native.
"""
import asyncio
import io
import logging
from pathlib import Path

from app import history, webhook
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
        self._restarting = False
        self._connect_task: asyncio.Task | None = None
        self.lid_map: dict[str, str] = {}  # '123@lid' -> '628xx@c.us', diisi dari SenderAlt pesan masuk
        self.retry_seconds = 15

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        from neonize.aioze.client import NewAClient
        from neonize.aioze.events import ConnectedEv, LoggedOutEv, MessageEv, PairStatusEv

        Path(self.s.db_path).parent.mkdir(parents=True, exist_ok=True)
        await self._release_client()
        self.client = client = NewAClient(self.s.db_path)
        self.status = "STARTING"

        async def on_qr(_, data: bytes):
            first = self.status != "SCAN_QR_CODE"  # QR berganti tiap ~20 detik: catat sekali per siklus
            self.qr, self.status = data, "SCAN_QR_CODE"
            if first:
                log.info("QR baru tersedia: buka /qr untuk scan")
                self._history("qr_shown")

        async def on_pair(_, ev):
            ok = ev.Status == 2
            log.info("pairing: %s", "berhasil" if ok else f"gagal {ev.Error}")
            if ok:
                self._history("paired", phone=ev.ID.User or None, businessName=ev.BusinessName or None,
                              platform=ev.Platform or None)
            else:
                self._history("pair_failed", error=ev.Error or None)

        async def on_connected(c, _):
            self.qr, self.status = None, "WORKING"
            try:
                dev = await c.get_me()
                self.me = {"id": jid_to_chat_id(dev.JID.User, dev.JID.Server), "pushName": dev.PushName}
            except Exception:
                log.exception("get_me gagal")
            log.info("WORKING sebagai %s", (self.me or {}).get("id"))
            self._history("connected", **self._me_fields())

        async def on_logged_out(_, ev):
            # Perangkat dilepas dari HP (atau sesi ditolak). whatsmeow sudah menghapus kredensial di store,
            # tapi client ini tidak membuat QR baru: jalankan client baru supaya QR muncul di /qr.
            reason = logout_reason(ev.Reason)
            if not (self.status == "FAILED" and self.me is None):  # logout lewat API sudah dicatat
                self._history("logged_out", **self._me_fields(), reason=reason,
                              source="startup" if ev.OnConnect else "phone")
            self.status, self.me, self.qr = "FAILED", None, None
            log.warning("logged out (reason %s): memulai ulang untuk QR baru", reason)
            self._spawn(self.restart())

        async def on_message(_, ev):
            self._spawn(self.forward_message(ev))

        client.qr(on_qr)
        client.event(PairStatusEv)(on_pair)
        client.event(ConnectedEv)(on_connected)
        client.event(LoggedOutEv)(on_logged_out)
        client.event(MessageEv)(on_message)
        self._connect_task = task = await client.connect()
        task.add_done_callback(self._on_connect_done)

    def _on_connect_done(self, task: asyncio.Task) -> None:
        # Task client lama yang sengaja dihentikan (restart) tidak boleh memicu sambung ulang kedua.
        if self._stopping or task.cancelled() or task is not self._connect_task:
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

    async def restart(self, delay: float = 2) -> None:
        """Hentikan client sekarang lalu jalankan yang baru (setelah logout: menghasilkan QR baru)."""
        if self._restarting or self._stopping:
            return
        self._restarting = True
        try:
            await self._release_client()
            await asyncio.sleep(delay)
            if not self._stopping:
                await self.start()
        except Exception:
            log.exception("restart gagal")
            self._spawn(self._reconnect_later())
        finally:
            self._restarting = False

    async def _release_client(self) -> None:
        """Lepas client lama. NewAClient memasang finalizer yang memanggil Stop(uuid) saat objeknya dibuang GC;
        uuid-nya sama untuk client baru (db_path), jadi finalizer dilepas dan Stop dipanggil sekarang."""
        old, self.client, self._connect_task = self.client, None, None
        if old is None:
            return
        finalizer = getattr(old, "_stop_finalizer", None)
        if finalizer is not None:
            finalizer.detach()
        try:
            await old.stop()
        except Exception:
            log.exception("menghentikan client lama gagal")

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
        self._history("logged_out", **self._me_fields(), reason="API", source="api")
        self.status, self.me, self.qr = "FAILED", None, None
        self._spawn(self.restart())

    def _history(self, event: str, **fields) -> None:
        history.record(self.s.history_dir, event, self.s.session, **fields)

    def _me_fields(self) -> dict:
        me = self.me or {}
        return {"phone": history.phone_of(me.get("id")), "pushName": me.get("pushName") or None}

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ pesan masuk -> webhook
    async def forward_message(self, ev) -> None:
        payload = message_payload(ev)
        if payload is None:
            return
        log.info("pesan %s %s%s: %s", "keluar ke" if payload["fromMe"] else "masuk dari", payload["from"],
                 f" ({payload['_data']['pushName']})" if payload["_data"].get("pushName") else "",
                 preview(payload["body"], payload["hasMedia"]))
        if "message" not in self.s.webhook_events and "*" not in self.s.webhook_events:
            log.info("tidak diteruskan: WEBHOOK_EVENTS tidak berisi 'message'")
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


def logout_reason(code) -> str:
    """Kode alasan logout neonize -> nama (LOGGED_OUT, TEMP_BANNED, MAIN_DEVICE_GONE, ...)."""
    try:
        from neonize.proto.Neonize_pb2 import LoggedOut

        return LoggedOut.DESCRIPTOR.fields_by_name["Reason"].enum_type.values_by_number[int(code)].name
    except Exception:
        return str(code)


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


def preview(body: str, has_media: bool, limit: int = 60) -> str:
    """Potongan isi pesan untuk log (satu baris, maksimal `limit` karakter)."""
    text = " ".join(body.split())
    text = text if len(text) <= limit else text[: limit - 1] + "…"
    return (f"[media] {text}" if has_media else repr(text)) if text or not has_media else "[media]"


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
