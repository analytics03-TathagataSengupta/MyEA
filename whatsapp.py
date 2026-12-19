"""
Client for the Alcove WhatsApp Gateway, API v1
(https://togetherwecan.alcoverealty.in/whatsapp/docs, together-we-can/WhatsApp_Gateway/docs/API.md).

  * Inbound: poll GET /v1/numbers/{id}/events with the stored cursor
    (WA_INBOUND_MODE=poll, the default: no public URL needed), or receive the
    same events on /wa/webhook with an HMAC signature (WA_INBOUND_MODE=webhook).
  * Outbound: POST /v1/numbers/{id}/messages with an Idempotency-Key derived
    from the inbound waKey, so a retry never sends the answer twice.
"""

import base64
import hashlib
import hmac
import time

import requests

import config

TIMEOUT = 30


class GatewayError(Exception):
    pass


def _headers(extra=None):
    if not config.WA_TOKEN:
        raise GatewayError("WA_TOKEN is empty: create an API key for this phone in the gateway portal.")
    h = {"Authorization": "Bearer " + config.WA_TOKEN}
    if extra:
        h.update(extra)
    return h


def _url(path):
    return config.WA_API_BASE + path


def _check(r):
    if r.status_code >= 400:
        try:
            body = r.json()
            msg = f"{body.get('error')}: {body.get('message')}"
        except ValueError:
            msg = r.text[:300]
        raise GatewayError(f"Gateway {r.status_code} {msg}")
    return r.json() if r.content else {}


# ── status ──────────────────────────────────────────────────────────────────
def number_status():
    return _check(requests.get(_url(f"/v1/numbers/{config.WA_PHONE_ID}"), headers=_headers(), timeout=TIMEOUT))


def number_health():
    return _check(requests.get(_url(f"/v1/numbers/{config.WA_PHONE_ID}/health"), headers=_headers(),
                               timeout=TIMEOUT))


# ── inbound ─────────────────────────────────────────────────────────────────
def fetch_events(after, limit=100):
    # The gateway does not honour `since` (checked 03-Dec-2026: it returned
    # the whole day), so a first start skips the backlog in worker.py instead.
    params = {"limit": limit, "types": "message.received", "after": after or 0}
    return _check(requests.get(_url(f"/v1/numbers/{config.WA_PHONE_ID}/events"), params=params,
                               headers=_headers(), timeout=TIMEOUT))


def get_message(wa_key):
    return _check(requests.get(_url(f"/v1/numbers/{config.WA_PHONE_ID}/messages/{wa_key}"),
                               headers=_headers(), timeout=TIMEOUT))


def download_media(message, wait_s=20):
    """Bytes and mime type of a message's media. The gateway downloads media
    in the background, so wait briefly until it is stored; an expired link
    is refreshed by reading the message again."""
    deadline = time.time() + wait_s
    msg = message
    while True:
        media = msg.get("media") or {}
        if media.get("state") == "stored" and media.get("url") and \
                (media.get("urlExpiresAt") or 0) > time.time() + 5:
            r = requests.get(media["url"], headers=_headers(), timeout=60)
            if r.status_code == 200:
                return r.content, media.get("mimeType") or r.headers.get("Content-Type", "")
        if time.time() > deadline:
            raise GatewayError(f"Media not available (state {media.get('state')}).")
        time.sleep(2)
        msg = get_message(message["waKey"])


def verify_signature(raw_body: bytes, header: str) -> bool:
    if not config.WA_WEBHOOK_SECRET or not header:
        return False
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        t, v1 = parts["t"], parts["v1"]
    except (ValueError, KeyError):
        return False
    want = hmac.new(config.WA_WEBHOOK_SECRET.encode(), f"{t}.".encode() + raw_body,
                    hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, v1) and abs(time.time() - int(t)) < 300


# ── outbound ────────────────────────────────────────────────────────────────
# Every app's notifications go out from this same number (owner 18-Dec-2026),
# so the gateway's queue can hold a burst of them. priority="high" (a person's
# answer, an owner alert) is sent before those (gateway sql/003_outbox_priority);
# a gateway without it ignores the field.
def _send(body, idem_key, priority="normal"):
    if priority == "high":
        body["priority"] = "high"
    r = requests.post(_url(f"/v1/numbers/{config.WA_PHONE_ID}/messages"), json=body,
                      headers=_headers({"Idempotency-Key": idem_key[:200],
                                        "Content-Type": "application/json"}), timeout=TIMEOUT)
    return _check(r)


PART_CHARS = 4000     # long answers go out as several messages, split on line breaks


def _parts(text, size=PART_CHARS):
    text = text or ""
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut < size // 2:
            cut = size
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    out.append(text)
    return [p for p in out if p.strip()] or [""]


def send_text(to, text, idem_key, reply_to=None, priority="normal"):
    """One WhatsApp text; a very long one is sent as numbered parts (the first
    replies to the question). Returns the first part's result."""
    parts = _parts(text)
    first = None
    for i, p in enumerate(parts):
        body = {"to": to, "type": "text",
                "text": p if len(parts) == 1 else f"({i + 1}/{len(parts)})\n{p}"}
        if reply_to and i == 0:
            body["replyToWaKey"] = reply_to
        r = _send(body, idem_key if i == 0 else f"{idem_key}-p{i + 1}", priority)
        first = first if first is not None else r
    return first


def send_document(to, data, file_name, idem_key, caption="", mime="application/pdf", reply_to=None,
                  priority="normal"):
    body = {"to": to, "type": "document", "text": caption or None,
            "media": {"base64": base64.b64encode(data).decode(), "mimeType": mime, "fileName": file_name}}
    if not caption:
        body.pop("text")
    if reply_to:
        body["replyToWaKey"] = reply_to
    return _send(body, idem_key, priority)


def send_voice(to, audio_bytes, idem_key, mime="audio/ogg; codecs=opus", reply_to=None, priority="normal"):
    body = {"to": to, "type": "voice",
            "media": {"base64": base64.b64encode(audio_bytes).decode(), "mimeType": mime}}
    if reply_to:
        body["replyToWaKey"] = reply_to
    return _send(body, idem_key, priority)
