"""
One inbound WhatsApp message → (maybe) one answer.

  1. Skip what is not a live message from someone else: our own messages,
     broadcasts, history sync, edits/deletes, and anything already handled
     (waKey is claimed once in store.messages_log). In a group, only a message
     that tags the bot (@its number or a GROUP_TAGS word) counts.
  2. Identify the sender by their number (tasks.identify). Numbers not in
     Employee_Master, and INACTIVE employees, are ignored, tag or not.
  3. Voice note → transcript (voice.transcribe). Other media → ignored.
  4. Claude answers in the sender's language, or decides to stay silent.
  5. Send the text, a PDF / portal attachments if any, and for a voice question also a
     spoken voice note.
"""

import logging
import re
import threading
import time
from datetime import datetime, timezone

import actions
import assistant
import chat_memory
import config
import mcp_client
import store
import tasks
import voice
import whatsapp

log = logging.getLogger("bot")

NOT_CONNECTED_MSG = ("The task system is not connected right now, so I can't check tasks. "
                     "Please try again later.")
AMBIGUOUS_MSG = ("This number is registered to more than one employee, so I can't tell who you "
                 "are. Please ask the Systems team to correct it.")

# One answer at a time per chat keeps follow-ups in order.
MAX_AGE_S = 15 * 60          # never answer a message the gateway got longer ago than this
MAX_LATE_S = 6 * 3600        # nor one SENT longer ago than this, however late it arrived
LATE_NOTE_MIN = 10           # a reply to a message that arrived this late says so
_TAG_RE = (re.compile(r"(?<![\w#])" + re.escape(config.TRIGGER_TAG) + r"\b", re.IGNORECASE)
           if config.TRIGGER_TAG else None)
NO_VOICE_MSG = ("Voice notes need a working speech service, which isn't set up yet. "
                "Please type your question instead.")


def tag_present(text):
    return bool(_TAG_RE and _TAG_RE.search(text or ""))


def strip_tag(text):
    return _TAG_RE.sub(" ", text).strip() if _TAG_RE else (text or "").strip()


def _voice_window_open(phone):
    t = store.get("tag." + phone)
    return bool(t and config.VOICE_AFTER_TAG_MIN and time.time() - t < config.VOICE_AFTER_TAG_MIN * 60)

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
    group = None
    if chat.get("kind") == "group":
        # Groups: only when tagged; the asker is the sender (their own number).
        if not config.GROUPS_ENABLED:
            return
        phone = ((msg.get("sender") or {}).get("phone") or "").lstrip("+")
        group = {"jid": chat.get("groupJid"), "name": chat.get("name") or chat.get("displayName") or "group"}
        if not group["jid"]:
            return
    elif chat.get("kind") == "user":
        phone = (chat.get("phone") or "").lstrip("+")
    else:
        return                                   # broadcasts, channels: never
    wa_key = msg.get("waKey")
    if not phone or not wa_key:
        return
    if phone in config.IGNORE_PHONES:
        return                                   # known bots / auto-responders
    # Stale = the GATEWAY got it more than MAX_AGE_S ago (a replay, or catch-up
    # after the bot was down). Not the phone's send time: when the gateway's
    # WhatsApp session is reconnecting, messages reach it 20-70 min late
    # (7-Dec-2026) and were dropped unseen; those are answered now, with a note.
    sent, got = _ts(msg.get("waTimestamp")), _ts(msg.get("receivedAt")) or _ts(msg.get("waTimestamp"))
    now_ = datetime.now(timezone.utc)
    stale = None
    if got and (now_ - got).total_seconds() > MAX_AGE_S:
        stale = f"reached the bot {int((now_ - got).total_seconds() // 60)} min ago (bot was down?)"
    elif sent and (now_ - sent).total_seconds() > MAX_LATE_S:
        stale = f"sent {int((now_ - sent).total_seconds() // 3600)} h ago"
    if stale:
        if not _TAG_RE and store.claim_message(wa_key, phone, chat.get("displayName") or "", "text"):
            store.finish_message(wa_key, outcome="skipped", detail="too old: " + stale)
        return
    msg["_late_min"] = int((got - sent).total_seconds() // 60) if sent and got else 0

    mtype = msg.get("type")
    kind = "voice" if mtype in ("voice", "audio") else ("text" if mtype == "text" else "other")
    if group:
        return _group_message(msg, wa_key, phone, kind, group)
    if kind == "other" and mtype in ("image", "document", "video") and not _TAG_RE:
        # A file for a later "attach it" (FMS raise / submit): remembered for
        # an active employee only, nothing sent to a model, nothing logged.
        _stash_media(msg, phone)
        if not (msg.get("text") or "").strip():
            return
        kind = "text"                        # a caption is a message too
    # The trigger. Everything without it is the owner's own chat: return
    # before anything is stored, logged or sent to a model.
    if _TAG_RE:
        if kind == "text":
            if not tag_present(msg.get("text")):
                return
        elif kind == "voice":
            if not _voice_window_open(phone):
                return
        else:
            return
    elif kind == "other":
        return
    invoked = bool(_TAG_RE)
    name = chat.get("displayName") or ""
    if not store.claim_message(wa_key, phone, name, kind):
        return                                   # already handled
    if kind == "text" and _TAG_RE:
        store.put("tag." + phone, time.time())   # opens the voice-note window

    with _lock_for(phone):
        try:
            _answer(msg, wa_key, phone, kind, invoked)
        except Exception as exc:  # noqa: BLE001 - logged; never crash the poller
            log.exception("message %s failed", wa_key)
            store.finish_message(wa_key, outcome="error", detail=str(exc)[:500])
    return



_bot_digits_cache = {"at": 0.0, "v": ""}


def _bot_digits():
    """The bot's own number (digits), for @mentions in groups."""
    if config.BOT_PHONE:
        return config.BOT_PHONE
    if time.time() - _bot_digits_cache["at"] < 3600:
        return _bot_digits_cache["v"]
    v = ""
    try:
        st = whatsapp.number_status() or {}
        v = re.sub(r"[^0-9]", "", str(st.get("phone") or st.get("number") or ""))
    except Exception:  # noqa: BLE001 - tags still work by word
        pass
    _bot_digits_cache.update(at=time.time(), v=v)
    return v


def _group_tag(text):
    """(tagged, text without the tag)."""
    t = text or ""
    low = t.lower()
    tagged = False
    digits = _bot_digits()
    if digits and re.search(r"@\+?" + re.escape(digits[-10:]) + r"\b|@\+?" + re.escape(digits) + r"\b", t):
        tagged = True
        t = re.sub(r"@\+?\d{10,15}\b", " ", t)
    for tag in config.GROUP_TAGS:
        if re.search(r"(?<![\w@])" + re.escape(tag) + r"\b", low):
            tagged = True
            t = re.sub(r"(?<![\w@])" + re.escape(tag) + r"\b", " ", t, flags=re.I)
    return tagged, re.sub(r"\s+", " ", t).strip()


def _group_message(msg, wa_key, phone, kind, group):
    """A group message: a file is remembered for its sender (so "@ea read this"
    can open it); anything else counts only when the bot is tagged."""
    if phone in config.IGNORE_PHONES:
        return
    if kind == "other" and msg.get("type") in ("image", "document", "video"):
        media = msg.get("media") or {}
        ext = {"image": "jpg", "video": "mp4"}.get(msg.get("type"), "pdf")
        store.put("media." + phone, {"msg": msg, "at": time.time(),
                                     "name": media.get("fileName") or f"whatsapp_{msg.get('type')}.{ext}"})
        kind = "text"                         # its caption may carry the tag
    if kind != "text":
        return                                # voice notes cannot carry a tag
    tagged, text = _group_tag(msg.get("text"))
    if not tagged:
        return                                # not for the bot: never logged, never sent to a model
    sent, got = _ts(msg.get("waTimestamp")), _ts(msg.get("receivedAt")) or _ts(msg.get("waTimestamp"))
    now_ = datetime.now(timezone.utc)
    if (got and (now_ - got).total_seconds() > MAX_AGE_S) or (sent and (now_ - sent).total_seconds() > MAX_LATE_S):
        return
    msg = dict(msg, text=text)
    sender = (msg.get("sender") or {}).get("displayName") or ""
    if not store.claim_message(wa_key, phone, f"{sender} @ {group['name']}"[:120], "text"):
        return
    with _lock_for(group["jid"] + "|" + phone):
        try:
            _answer(msg, wa_key, phone, "text", True, group=group)
        except Exception as exc:  # noqa: BLE001
            log.exception("group message %s failed", wa_key)
            store.finish_message(wa_key, outcome="error", detail=str(exc)[:500])


def _stash_media(msg, phone):
    try:
        who = tasks.identify(phone)
        if not who or who.get("ambiguous"):
            return
    except Exception:  # noqa: BLE001 - data unreachable: just don't stash
        return
    media = msg.get("media") or {}
    ext = {"image": "jpg", "video": "mp4"}.get(msg.get("type"), "pdf")
    store.put("media." + phone, {"msg": msg, "at": time.time(),
                                 "name": media.get("fileName") or f"whatsapp_{msg.get('type')}.{ext}"})


def _ts(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
    except ValueError:
        return None


def _late_note(msg):
    m = msg.get("_late_min") or 0
    if m < LATE_NOTE_MIN:
        return ""
    sent = _ts(msg.get("waTimestamp"))
    at = sent.astimezone(tasks.TZ).strftime("%H:%M") if sent else ""
    return f"_(Your message{' of ' + at if at else ''} reached me {m} min late; WhatsApp delivered it late.)_\n\n"


# "Please wait" while a long answer is being worked out (owner, 09-Dec-2026):
# once after WAIT_FIRST_S, then "still working" every WAIT_AGAIN_S.
WAIT_FIRST_S = 20
WAIT_AGAIN_S = 120
_WAIT_MSG = {
    "bn": ("⏳ দেখছি, একটু অপেক্ষা করুন…", "⏳ এখনও খুঁজছি, আর একটু সময় দিন…"),
    "hi": ("⏳ देख रहा हूँ, थोड़ा इंतज़ार कीजिए…", "⏳ अभी भी ढूँढ रहा हूँ, थोड़ा और समय दीजिए…"),
    "en": ("⏳ Checking, please wait a moment…\n_Dekh raha hoon, thoda wait karo… / Dekhchhi, ektu wait koro…_",
           "⏳ Still working on it, almost there…\n_Abhi bhi dekh raha hoon… / Ekhono dekhchhi…_"),
}


# "Bangla te bolo", "reply in Hindi", "English e bolo" ... (8-Dec-2026: an asker had to ask
# for Bengali again). Remembered per number until they ask for another language.
_LANG_ASK = [
    ("bn", re.compile(r"\b(bangla|bengali|bangali)\s*(te|e|me|mein|in)?\s*(bolo|bolun|likho|lekho|bol|reply|answer|do|dao|din)\b|\b(in|reply in|answer in)\s+(bangla|bengali)\b|বাংলায়", re.I)),
    ("hi", re.compile(r"\b(hindi)\s*(me|mein|te|e|in)?\s*(bolo|batao|likho|bol|reply|answer|do|dao)\b|\b(in|reply in|answer in)\s+hindi\b|हिंदी में", re.I)),
    ("en", re.compile(r"\b(english)\s*(me|mein|te|e|in)?\s*(bolo|batao|likho|bol|reply|answer|do|dao)\b|\b(in|reply in|answer in)\s+english\b", re.I)),
]


_PRIVATE_NOTE = {
    "en": "📩 {name}, I've sent you the details in a private chat.",
    "hinglish": "📩 {name}, details aapko private chat me bhej diye hain.",
    "benglish": "📩 {name}, details apnake private chat e pathiye diyechi.",
    "hi": "📩 {name}, जानकारी आपको निजी चैट में भेज दी है।",
    "bn": "📩 {name}, বিস্তারিত আপনাকে ব্যক্তিগত চ্যাটে পাঠিয়েছি।",
}


def _keep_last_pdf(phone, data, fname):
    """The last PDF sent to a number, kept next to the store for 'forward this
    to X' (features/forward.py reads it back)."""
    try:
        d = config.DB_PATH.parent / "last_pdf"
        d.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^0-9]", "", phone)[-12:] + ".pdf"
        (d / name).write_bytes(data)
        store.put("last_pdf." + phone, {"path": "last_pdf/" + name, "name": fname, "at": time.time()})
    except Exception:  # noqa: BLE001 - forwarding is a nicety; the reply already went
        log.warning("could not keep the last PDF", exc_info=True)


def is_owner(person, phone):
    codes = {person.get("emp_code", "")} | set(person.get("aliases") or [])
    return bool({c.upper() for c in codes if c} & config.OWNER_CODES) or \
        (phone or "").lstrip("+") in config.ADMIN_PHONES


def _asked_language(text):
    for code, rx in _LANG_ASK:
        if rx.search(text or ""):
            return code
    return None


def _wait_lang(text):
    if re.search(r"[\u0980-\u09FF]", text or ""):
        return "bn"
    if re.search(r"[\u0900-\u097F]", text or ""):
        return "hi"
    return "en"


def _waiting_notes(to, wa_key, text):
    """Sends "please wait" notes until the returned Event is set (the answer
    is ready). A note that fails to send is only logged."""
    first, again = _WAIT_MSG[_wait_lang(text)]
    stop = threading.Event()

    def run():
        delay, n = WAIT_FIRST_S, 0
        while n < 6 and not stop.wait(delay):      # at most 6 notes
            try:
                whatsapp.send_text(to, first if n == 0 else again, f"ea-wait{n}-{wa_key}", reply_to=wa_key, priority="high")
            except Exception as exc:  # noqa: BLE001
                log.warning("waiting note failed: %s", exc)
            delay, n = WAIT_AGAIN_S, n + 1

    threading.Thread(target=run, name=f"ea-wait-{wa_key[-6:]}", daemon=True).start()
    return stop


def _say(to, wa_key, text, detail):
    whatsapp.send_text(to, text, f"ea-{wa_key}", reply_to=wa_key, priority="high")
    store.finish_message(wa_key, outcome="replied", reply=text, detail=detail)


def _answer(msg, wa_key, phone, kind, invoked, group=None):
    """invoked: the asker addressed the bot with the trigger tag, so every
    outcome gets a reply. Without a tag (TRIGGER_TAG empty) the bot stays
    silent rather than answer someone's personal chat. group: {"jid", "name"}
    when the question came from a group (replies go there; nothing is saved
    from a group; personal detail goes to the asker's own chat)."""
    to = group["jid"] if group else phone
    hkey = f"g:{group['jid']}:{phone}" if group else phone      # a group's thread is its own history

    try:
        person = tasks.identify(phone)
    except mcp_client.NotConnected:
        if invoked:
            return _say(to, wa_key, NOT_CONNECTED_MSG, "MCP not connected")
        store.finish_message(wa_key, outcome="silent", detail="MCP not connected")
        return
    if not person:
        # Not an active employee (unknown number, or the person is INACTIVE):
        # ignored, even with the tag (owner, 03-Dec-2026).
        store.finish_message(wa_key, outcome="silent", detail="not an active employee")
        return
    if person.get("ambiguous"):
        if invoked:
            return _say(to, wa_key, AMBIGUOUS_MSG,
                        "number on several employees: " + ", ".join(person["candidates"]))
        store.finish_message(wa_key, outcome="silent",
                             detail="number on several employees: " + ", ".join(person["candidates"]))
        return
    store.finish_message(wa_key, emp_code=person["emp_code"])

    # Paused by the owner from WhatsApp: only owners are answered until it ends.
    if store.paused_until() and not is_owner(person, phone):
        store.finish_message(wa_key, outcome="silent", detail="bot paused by the owner")
        return

    # Loop guard: a bot answering our answers. Quiet for this number until the window passes.
    if config.LOOP_MAX_REPLIES and \
            store.replies_since(phone, config.LOOP_WINDOW_MIN * 60) >= config.LOOP_MAX_REPLIES:
        store.finish_message(wa_key, outcome="silent",
                             detail=f"loop guard: {config.LOOP_MAX_REPLIES}+ replies in {config.LOOP_WINDOW_MIN} min")
        return

    # The question as text.
    if kind == "voice":
        if not config.OPENAI_API_KEY:
            if not invoked:      # no tag: could be personal; leave it to the owner
                return store.finish_message(wa_key, outcome="silent", detail="voice note, no OPENAI_API_KEY")
            return _say(to, wa_key, NO_VOICE_MSG, "voice note, no OPENAI_API_KEY")
        audio, mime = whatsapp.download_media(msg)
        try:
            text = voice.transcribe(audio, mime)
        except Exception as exc:  # noqa: BLE001 - bad key, quota, unreadable audio
            log.warning("transcription failed: %s", exc)
            if not invoked:
                return store.finish_message(wa_key, outcome="silent",
                                            detail=f"transcription failed: {str(exc)[:150]}")
            return _say(to, wa_key, NO_VOICE_MSG, f"transcription failed: {str(exc)[:150]}")
    else:
        text = strip_tag(msg.get("text") or "")
    store.finish_message(wa_key, text_in=text)
    if not text:
        text = "(The asker sent only the tag, no question.)"
    quoted = (msg.get("quoted") or {}).get("text")
    if quoted:
        text = f"(Replying to: \"{quoted[:1000]}\")\n{text}"

    # A confirmation for a pending action is decided here, not by the model:
    # only a plain yes saves anything.
    pend = None if group else actions.pending(phone)
    if pend and actions.is_yes(text):
        result = actions.execute(phone) or "Nothing was pending."
        store.add_history(phone, "user", text)
        store.add_history(phone, "assistant", result)
        return _say(to, wa_key, result, f"confirmed {pend['action']}")
    if pend and actions.is_no(text):
        actions.clear(phone)
        store.add_history(phone, "user", text)
        store.add_history(phone, "assistant", "Cancelled. Nothing was saved.")
        return _say(to, wa_key, "Cancelled. Nothing was saved.", f"cancelled {pend['action']}")

    scope = tasks.scope_for(person, phone)
    lang = _asked_language(text)
    if lang:
        store.put("lang:" + phone, lang)
    history = store.get_history(hkey, config.HISTORY_TURNS, config.HISTORY_MAX_AGE_MIN)
    waiting = _waiting_notes(to, wa_key, text)
    try:
        ans = assistant.answer(scope, text, history, was_voice=(kind == "voice"), invoked=invoked,
                               phone=phone, pending=pend,
                               handovers=None if group else actions.handovers_for(phone),
                               has_file=bool(actions._media(phone)),
                               lang_pref=store.get("lang:" + phone), group=group,
                               hist_key=hkey, notes=chat_memory.notes(hkey))
    except mcp_client.NotConnected:
        return _say(to, wa_key, NOT_CONNECTED_MSG, "MCP not connected")
    finally:
        waiting.set()

    if ans.silent:
        store.finish_message(wa_key, outcome="silent", detail=ans.reason[:300])
        return

    detail = f"lang {ans.language}" + (f", arrived {msg['_late_min']} min late" if msg.get("_late_min") else "")
    if group:
        detail += f", group {group['name']}"
    if group and ans.private:
        # Personal detail asked in a group: the answer goes to the asker's own chat.
        whatsapp.send_text(to, _PRIVATE_NOTE.get(ans.language, _PRIVATE_NOTE["en"]).format(
            name=(person.get("name") or "").split(" ")[0]), f"ea-note-{wa_key}", reply_to=wa_key, priority="high")
        to = phone
        whatsapp.send_text(to, f"(From your question in {group['name']})\n" + ans.text, f"ea-{wa_key}", priority="high")
        detail += ", sent privately"
    else:
        whatsapp.send_text(to, _late_note(msg) + ans.text, f"ea-{wa_key}", reply_to=wa_key, priority="high")
    if ans.pdf:
        data, fname = ans.pdf
        try:
            whatsapp.send_document(to, data, fname, f"ea-pdf-{wa_key}", priority="high")
            detail += f", PDF {fname} sent"
            _keep_last_pdf(phone, data, fname)
        except Exception as exc:  # noqa: BLE001 - the text answer already went
            log.warning("PDF send failed: %s", exc)
            detail += f", PDF failed: {str(exc)[:120]}"
    for i, (data, fname, mime) in enumerate(ans.files):
        try:
            whatsapp.send_document(to, data, fname, f"ea-file{i}-{wa_key}", mime=mime, priority="high")
            detail += f", file {fname} sent"
        except Exception as exc:  # noqa: BLE001
            log.warning("attachment send failed: %s", exc)
            detail += f", file {fname} failed: {str(exc)[:80]}"
    if kind == "voice" and config.VOICE_REPLY:
        try:
            audio = voice.speak(ans.spoken_text or ans.text.replace("*", ""), ans.language)
            whatsapp.send_voice(to, audio, f"ea-voice-{wa_key}", priority="high")
            detail += ", voice reply sent"
        except Exception as exc:  # noqa: BLE001 - the text answer already went
            log.warning("voice reply failed: %s", exc)
            detail += f", voice reply failed: {str(exc)[:120]}"

    store.add_history(hkey, "user", text)
    store.add_history(hkey, "assistant", ans.text)
    store.finish_message(wa_key, outcome="replied", reply=ans.text, detail=detail)
    chat_memory.after_exchange(hkey, person.get("name") or "")


def simulate(phone, text):
    """Dashboard test box: run the whole pipeline for a typed question without
    sending anything on WhatsApp. Returns (person, Answer)."""
    if _TAG_RE and not tag_present(text):
        from assistant import Answer
        return {"name": "(not checked)", "emp_code": "-", "designation": ""}, Answer(
            silent=True, reason=f"no {config.TRIGGER_TAG} tag: the bot ignores this message completely")
    text = strip_tag(text) or "(The asker sent only the tag, no question.)"
    person = tasks.identify(phone)
    if not person or person.get("ambiguous"):
        return person, None
    sim = "sim-" + phone                      # Test page: its own pending slot, never writes
    pend = actions.pending(sim)
    if pend and (actions.is_yes(text) or actions.is_no(text)):
        from assistant import Answer
        out = actions.execute(sim, dry_run=True) if actions.is_yes(text) else (actions.clear(sim) or "Cancelled.")
        return person, Answer(text=out)
    scope = tasks.scope_for(person, phone)
    history = store.get_history(sim, config.HISTORY_TURNS, config.HISTORY_MAX_AGE_MIN)
    ans = assistant.answer(scope, text, history, invoked=bool(_TAG_RE), phone=sim, pending=pend,
                           handovers=actions.handovers_for(phone))
    if not ans.silent:
        store.add_history("sim-" + phone, "user", text)
        store.add_history("sim-" + phone, "assistant", ans.text)
    return person, ans
