"""
Voice notes: speech-to-text for questions, text-to-speech for answers.

Claude reads text only, so voice goes through OpenAI's audio models:
  * transcribe(): gpt-4o-transcribe handles Bengali, Hindi and English,
    including speech that mixes them (Benglish / Hinglish). The prompt
    tells it to keep the speaker's own mix and to spell Alcove's terms the
    way the office writes them.
  * speak(): gpt-4o-mini-tts, returned as Ogg/Opus so WhatsApp shows it as
    a playable voice note.
"""

import config

_client = None

TRANSCRIBE_HINT = (
    "A staff member of Alcove Realty, Kolkata, asking a WhatsApp assistant about their work "
    "tasks. They may speak Bengali, Hindi, English, or mix them (Benglish, Hinglish). "
    "Transcribe exactly what is said, keeping their mix of languages. Common words: task, "
    "pending, delayed, checklist, delegation, ticket, FMS, EM, HOD, doer, aaj, kal, ajke, "
    "kalke, ei soptaho, is hafte, baki, kaaj, kaam."
)


class VoiceError(Exception):
    pass


def _openai():
    global _client
    if not config.OPENAI_API_KEY:
        raise VoiceError("OPENAI_API_KEY is not set.")
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(api_key=config.OPENAI_API_KEY, timeout=60, max_retries=2)
    return _client


def _ext(mime):
    m = (mime or "").lower()
    for key, ext in (("ogg", "ogg"), ("opus", "ogg"), ("mpeg", "mp3"), ("mp3", "mp3"),
                     ("mp4", "m4a"), ("m4a", "m4a"), ("aac", "m4a"), ("wav", "wav"), ("webm", "webm")):
        if key in m:
            return ext
    return "ogg"   # WhatsApp voice notes are Ogg/Opus


def transcribe(audio_bytes, mime="audio/ogg"):
    if not audio_bytes:
        raise VoiceError("Empty voice note.")
    mime_clean = (mime or "audio/ogg").split(";")[0].strip()
    result = _openai().audio.transcriptions.create(
        model=config.OPENAI_TRANSCRIBE_MODEL,
        file=(f"voice.{_ext(mime)}", audio_bytes, mime_clean),
        prompt=TRANSCRIBE_HINT,
    )
    text = (getattr(result, "text", None) or (result if isinstance(result, str) else "")).strip()
    if not text:
        raise VoiceError("Could not hear any words in the voice note.")
    return text


TTS_INSTRUCTIONS = {
    "bn": "Speak in natural Kolkata Bengali, warm and clear, at a relaxed office pace.",
    "hi": "Speak in natural Hindi, warm and clear, at a relaxed office pace.",
    "en": "Speak in clear Indian English, warm and professional.",
    "benglish": "Speak as a Kolkata office colleague mixing Bengali and English naturally.",
    "hinglish": "Speak as an Indian office colleague mixing Hindi and English naturally.",
}


def speak(text, lang="en"):
    """Ogg/Opus bytes of `text` spoken in the asker's language."""
    resp = _openai().audio.speech.create(
        model=config.OPENAI_TTS_MODEL,
        voice=config.OPENAI_TTS_VOICE,
        input=text[:3800],
        instructions=TTS_INSTRUCTIONS.get(lang, TTS_INSTRUCTIONS["en"]),
        response_format="opus",
    )
    return resp.read() if hasattr(resp, "read") else resp.content
