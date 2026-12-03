"""
One inbound WhatsApp message → (maybe) one answer.

  1. Skip what is not a live, one-to-one message from someone else: our own
     messages, groups, history sync, edits/deletes, and anything already
     handled (waKey is claimed once in store.messages_log).
  2. Identify the sender by their number (tasks.identify). Unknown numbers
     get silence by default: this is a real person's WhatsApp.
  3. Voice note → transcript (voice.transcribe). Other media → ignored.
  4. Claude answers in the sender's language, or decides to stay silent.
  5. Send the text; for a voice question also a spoken voice note.
"""

import logging
import threading
from datetime import datetime, timezone

import assistant
import config
import mcp_client
import store
import tasks
import voice
import whatsapp

log = logging.getLogger("bot")

NOT_CONNECTED_MSG = ("The task system is not connected right now, so I can't check tasks. "
                     "Please try again later.")
UNKNOWN_MSG = ("Sorry, this number isn't linked to an active Alcove employee, so I can't share "
               "task details.")
AMBIGUOUS_MSG = ("This number is registered to more than one employee, so I can't tell who you "
                 "are. Please ask the Systems team to correct it.")

# One answer at a time per chat keeps follow-ups in order.
MAX_AGE_S = 15 * 60          # never answer a message older than this

_chat_locks = {}
_chat_locks_guard = threading.Lock()


def _lock_for(phone):
    with _chat_locks_guard:
        return _chat_locks.setdefault(phone, threading.Lock())


def handle_event(event):
    """Entry point for both the poller and the webhook."""
    if event.get("event") != "message.received" or event.get("isHistorySync"):
        return
    msg = (event.get("data") or {}).get("message") or {}
    if msg:
        handle_message(msg)


def handle_message(msg):
    if msg.get("fromMe") or msg.get("isHistorySync") or msg.get("deleted"):
        return
    chat = msg.get("chat") or {}
    if chat.get("kind") != "user":
        return                                   # groups and broadcasts: never
    phone = (chat.get("phone") or "").lstrip("+")
    wa_key = msg.get("waKey")
    if not phone or not wa_key:
        return
    try:
        sent = datetime.fromisoformat((msg.get("waTimestamp") or "").replace("Z", "+00:00"))
        if (datetime.now(timezone.utc) - sent).total_seconds() > MAX_AGE_S:
            return                               # stale (replay or catch-up after downtime)
    except ValueError:
        pass

    mtype = msg.get("type")
    kind = "voice" if mtype in ("voice", "audio") else ("text" if mtype == "text" else "other")
    name = chat.get("displayName") or ""
    if not store.claim_message(wa_key, phone, name, kind):
        return                                   # already handled
    if kind == "other":
        store.finish_message(wa_key, outcome="ignored", detail=f"type {mtype}")
        return

    with _lock_for(phone):
        try:
            _answer(msg, wa_key, phone, kind)
        except Exception as exc:  # noqa: BLE001 - logged; never crash the poller
            log.exception("message %s failed", wa_key)
            store.finish_message(wa_key, outcome="error", detail=str(exc)[:500])


def _answer(msg, wa_key, phone, kind):
    to = phone

    # Who is asking. Without the data server we cannot know, so we stay
    # silent unless the message is plainly text to a known chat; a polite
    # notice would go to every personal contact too.
    try:
        person = tasks.identify(phone)
    except mcp_client.NotConnected:
        store.finish_message(wa_key, outcome="silent", detail="MCP not connected")
        return
    if not person:
        if config.REPLY_TO_UNKNOWN:
            whatsapp.send_text(to, UNKNOWN_MSG, f"ea-{wa_key}", reply_to=wa_key)
            store.finish_message(wa_key, outcome="replied", reply=UNKNOWN_MSG, detail="unknown number")
        else:
            store.finish_message(wa_key, outcome="silent", detail="unknown number")
        return
    if person.get("ambiguous"):
        store.finish_message(wa_key, outcome="silent",
                             detail="number on several employees: " + ", ".join(person["candidates"]))
        return
    store.finish_message(wa_key, emp_code=person["emp_code"])

    # The question as text.
    if kind == "voice":
        if not config.OPENAI_API_KEY:
            store.finish_message(wa_key, outcome="silent", detail="voice note, no OPENAI_API_KEY")
            return
        audio, mime = whatsapp.download_media(msg)
        text = voice.transcribe(audio, mime)
    else:
        text = (msg.get("text") or "").strip()
    store.finish_message(wa_key, text_in=text)
    if not text:
        store.finish_message(wa_key, outcome="silent", detail="empty")
        return
    quoted = (msg.get("quoted") or {}).get("text")
    if quoted:
        text = f"(Replying to: \"{quoted[:300]}\")\n{text}"

    scope = tasks.scope_for(person, phone)
    history = store.get_history(phone, config.HISTORY_TURNS, config.HISTORY_MAX_AGE_MIN)
    try:
        ans = assistant.answer(scope, text, history, was_voice=(kind == "voice"))
    except mcp_client.NotConnected:
        whatsapp.send_text(to, NOT_CONNECTED_MSG, f"ea-{wa_key}", reply_to=wa_key)
        store.finish_message(wa_key, outcome="replied", reply=NOT_CONNECTED_MSG, detail="MCP not connected")
        return

    if ans.silent:
        store.finish_message(wa_key, outcome="silent", detail=ans.reason[:300])
        return

    whatsapp.send_text(to, ans.text, f"ea-{wa_key}", reply_to=wa_key)
    detail = f"lang {ans.language}"
    if kind == "voice" and config.VOICE_REPLY:
        try:
            audio = voice.speak(ans.spoken_text or ans.text.replace("*", ""), ans.language)
            whatsapp.send_voice(to, audio, f"ea-voice-{wa_key}")
            detail += ", voice reply sent"
        except Exception as exc:  # noqa: BLE001 - the text answer already went
            log.warning("voice reply failed: %s", exc)
            detail += f", voice reply failed: {str(exc)[:120]}"

    store.add_history(phone, "user", text)
    store.add_history(phone, "assistant", ans.text)
    store.finish_message(wa_key, outcome="replied", reply=ans.text, detail=detail)


def simulate(phone, text):
    """Dashboard test box: run the whole pipeline for a typed question without
    sending anything on WhatsApp. Returns (person, Answer)."""
    person = tasks.identify(phone)
    if not person or person.get("ambiguous"):
        return person, None
    scope = tasks.scope_for(person, phone)
    history = store.get_history("sim-" + phone, config.HISTORY_TURNS, config.HISTORY_MAX_AGE_MIN)
    ans = assistant.answer(scope, text, history)
    if not ans.silent:
        store.add_history("sim-" + phone, "user", text)
        store.add_history("sim-" + phone, "assistant", ans.text)
    return person, ans
