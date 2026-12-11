"""Kirim event ke WEBHOOK_URL dengan format dan header seperti WAHA.

Header: X-Webhook-Hmac (HMAC-SHA512 hex atas body mentah), X-Webhook-Hmac-Algorithm: sha512,
X-Webhook-Request-Id, X-Webhook-Timestamp (ms). Gagal -> dicoba ulang 3x (1 s, 3 s, 9 s).
"""
import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid

import httpx

log = logging.getLogger("webhook")
RETRY_DELAYS = (1, 3, 9)


def sign(body: bytes, key: str) -> str:
    return hmac.new(key.encode(), body, hashlib.sha512).hexdigest()


def build_event(event: str, session: str, payload: dict, me: dict | None = None) -> dict:
    return {"id": f"evt_{uuid.uuid4().hex}", "timestamp": int(time.time() * 1000), "event": event,
            "session": session, "me": me, "payload": payload, "engine": "NEONIZE",
            "environment": {"tier": "CUSTOM", "engine": "NEONIZE"}}


def headers_for(body: bytes, key: str) -> dict:
    h = {"Content-Type": "application/json", "X-Webhook-Request-Id": f"req_{uuid.uuid4().hex}",
         "X-Webhook-Timestamp": str(int(time.time() * 1000))}
    if key:
        h["X-Webhook-Hmac"] = sign(body, key)
        h["X-Webhook-Hmac-Algorithm"] = "sha512"
    return h


async def deliver(url: str, key: str, event: dict, client: httpx.AsyncClient | None = None,
                  delays: tuple[int, ...] = RETRY_DELAYS) -> bool:
    if not url:
        log.info("[DEMO] webhook %s: %s", event["event"], event["payload"].get("id"))
        return False
    body = json.dumps(event, separators=(",", ":")).encode()
    own = client is None
    client = client or httpx.AsyncClient(timeout=15)
    try:
        for attempt, delay in enumerate((0, *delays)):
            if delay:
                await asyncio.sleep(delay)
            try:
                r = await client.post(url, content=body, headers=headers_for(body, key))
                if r.status_code < 500:
                    if r.status_code >= 400:
                        log.warning("webhook ditolak %s (tidak dicoba ulang): %s", r.status_code, r.text[:200])
                    else:
                        log.info("webhook %s terkirim: HTTP %s", event["event"], r.status_code)
                    return r.status_code < 400
                log.warning("webhook %s, percobaan %d", r.status_code, attempt + 1)
            except httpx.HTTPError as e:
                log.warning("webhook gagal (%s: %s), percobaan %d", type(e).__name__, e, attempt + 1)
        log.error("webhook %s ke %s gagal setelah %d percobaan", event["event"], url, len(delays) + 1)
        return False
    finally:
        if own:
            await client.aclose()
