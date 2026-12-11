"""Riwayat login WhatsApp: kapan QR muncul, nomor mana yang tertaut, kapan dan kenapa logout.

Satu file per hari di HISTORY_DIR (default log/log_history), nama YYYY-MM-DD.jsonl,
satu objek JSON per baris, misalnya:
    {"time": "2026-12-11T09:15:02+07:00", "event": "logged_out", "session": "default",
     "phone": "6281234567890", "pushName": "Toko", "reason": "LOGGED_OUT", "source": "phone"}

Event: qr_shown, paired, connected, logged_out.
Menulis riwayat tidak boleh menghentikan gateway: kegagalan hanya dicatat di log.
"""
import json
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger("history")


def record(directory: str, event: str, session: str, **fields) -> dict | None:
    """Tambahkan satu baris ke file hari ini. Field bernilai None tidak ditulis."""
    if not directory:
        return None
    now = datetime.now().astimezone()
    entry = {"time": now.isoformat(timespec="seconds"), "event": event, "session": session}
    entry.update({k: v for k, v in fields.items() if v is not None})
    try:
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        with open(path / f"{now:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        log.error("gagal menulis riwayat %s ke %s: %s", event, directory, e)
        return None
    return entry


def phone_of(chat_id: str | None) -> str | None:
    """'628xx@c.us' -> '628xx'."""
    return chat_id.split("@", 1)[0] if chat_id else None
