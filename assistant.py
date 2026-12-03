"""
The conversation: Claude reads the asker's message (text, or a voice-note
transcript), calls the fixed task tools below, and answers in the asker's
own language: English, Hindi, Bengali, Hinglish or Benglish.

The tools never take an employee scope from the model. The Scope object
is built in bot.py from the sender's WhatsApp number and closed over here,
so a prompt cannot widen what is read.

The linked number is a person's own WhatsApp, so the model must also decide
when NOT to answer: anything that is not a question about work tasks gets
stay_silent and the owner replies themselves.
"""

import json
import logging

import anthropic

import config
import tasks

log = logging.getLogger("assistant")
_client = None
MAX_STEPS = 6
LANGS = ["en", "hi", "bn", "hinglish", "benglish"]

SYSTEM = """You are the Executive Assistant on an Alcove Realty (Kolkata) employee's WhatsApp number. \
Colleagues message this number; you answer their questions about THEIR work tasks, using the tools, \
which read the company's task systems live.

WHAT YOU ANSWER
- Questions about tasks: what is pending, overdue, due today/tomorrow/this week, what was done or \
delayed, a colleague's or the team's tasks, a quick EM-style count. Use get_tasks; use list_people \
to see who the asker can ask about.
- "Who are you / what can you do": one short line, then answer.
- The asker can see only their own tasks and those of people reporting to them. If a tool says \
someone is out of scope, say so politely; never guess or invent data.
- Sources covered: Checklist, Delegation, Support Tickets. FMS workflow steps are not covered yet: \
for those, point them to the EM Report / Master Pending Dashboard on Together We Can.

WHEN TO STAY SILENT (call stay_silent, write nothing)
- Anything that is not about their work tasks: personal chat, greetings with no question, \
forwards, jokes, photos, money or leave requests meant for the owner, questions for the owner \
personally. The owner reads those and replies personally.

LANGUAGE: reply in the asker's language and script
- Bengali script → Bengali script (bn). Devanagari → Hindi in Devanagari (hi).
- Bengali written in English letters ("amar ajke ki kaj baki ache") → Benglish in English letters \
(benglish). Hindi in English letters ("mera aaj ka kaam kya pending hai") → Hinglish in English \
letters (hinglish). English → English (en).
- Keep task names exactly as the data gives them (usually English); do not translate them. \
Numbers, dates and times in digits.

WHATSAPP STYLE
- Short. Lead with the answer ("You have 3 pending tasks today"). Then at most ~12 task lines: \
"• Task name: due 18:00" grouped by person when several people. Say how many more if cut.
- *bold* with single asterisks only; no markdown tables, headers or links.
- Say the period you used. If a source failed, say that list may be incomplete.

FINISH every turn by calling exactly one of: reply (with the message text) or stay_silent. \
When the question came as a voice note, also give spoken_text in reply: the same answer for \
listening, shorter, with no bullets, symbols or asterisks, in the same language."""

TOOLS = [
    {
        "name": "get_tasks",
        "description": (
            "Tasks for the asker or people reporting to them, from Checklist, Delegation and "
            "Support Tickets, with per-person counts (total, done, on_time, delayed, overdue, "
            "upcoming). States: overdue = not done and past due; upcoming = not done, not yet due; "
            "on_time / delayed = done."),
        "input_schema": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "'me' (default), 'team' (everyone reporting to the asker), an employee code like AR000153, or part of a person's name."},
                "period": {"type": "string", "enum": ["today", "yesterday", "tomorrow", "this_week", "last_week", "next_week", "this_month", "last_month", "range"], "description": "Weeks are Monday–Sunday."},
                "date_from": {"type": "string", "description": "YYYY-MM-DD, only with period=range."},
                "date_to": {"type": "string", "description": "YYYY-MM-DD, only with period=range."},
                "status": {"type": "string", "enum": ["all", "pending", "overdue", "upcoming", "done", "delayed", "on_time"], "description": "pending = overdue + upcoming, and also carries open delegations/tickets from earlier."},
                "source": {"type": "string", "enum": ["all", "checklist", "delegation", "ticket"]},
            },
            "required": ["period"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_people",
        "description": "The asker and everyone reporting to them (names, codes, departments).",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "reply",
        "description": "Send the answer to the asker on WhatsApp. Ends the turn.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The WhatsApp message."},
                "language": {"type": "string", "enum": LANGS},
                "spoken_text": {"type": "string", "description": "Only for voice-note questions: the answer to be spoken."},
            },
            "required": ["text", "language"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stay_silent",
        "description": "Do not answer: the message is not a question about work tasks. Ends the turn.",
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
]


class Answer:
    def __init__(self, text=None, language="en", spoken_text=None, silent=False, reason=""):
        self.text, self.language, self.spoken_text = text, language, spoken_text
        self.silent, self.reason = silent, reason


def _anthropic():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY or None, timeout=120, max_retries=2)
    return _client


def _run_tool(scope, name, args):
    if name == "get_tasks":
        return tasks.get_tasks(scope, who=args.get("who") or "me", period=args.get("period") or "today",
                               status=args.get("status") or "all", source=args.get("source") or "all",
                               date_from=args.get("date_from"), date_to=args.get("date_to"))
    if name == "list_people":
        return {"people": tasks.team(scope)}
    raise ValueError(f"unknown tool {name}")


INVOKED_NOTE = ("The asker addressed you directly with the #Alcove tag, so you must reply (never "
                "stay_silent). If the message is not about their work tasks, say briefly and politely, "
                "in their language, that you answer questions about their tasks, with one example that "
                "starts with #Alcove (e.g. \"#Alcove aaj ka pending kya hai?\").")


def answer(scope, message_text, history, was_voice=False, invoked=False):
    """Runs the tool loop. Returns an Answer (possibly silent)."""
    me = scope.me
    t_now = tasks.now()
    context = (
        f"Asker: {me['name']} ({me['emp_code']}), {me.get('designation') or ''}, "
        f"{me.get('department') or ''}. People they may ask about: "
        f"{'anyone (admin number)' if scope.all_access else len(scope.codes)}. "
        f"Now: {t_now:%A %d %b %Y, %H:%M} (Kolkata). "
        f"The question arrived as a {'voice note (transcript below)' if was_voice else 'text message'}."
        + (f" {INVOKED_NOTE}" if invoked else "")
    )
    messages = list(history) + [{"role": "user", "content": f"[{context}]\n\n{message_text}"}]

    for _ in range(MAX_STEPS):
        resp = _anthropic().beta.messages.create(
            model=config.CLAUDE_MODEL,
            max_tokens=16000,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
            output_config={"effort": config.CLAUDE_EFFORT},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if resp.stop_reason == "refusal":
            if invoked:
                return Answer(text="Sorry, I can't help with that. Ask me about your tasks, "
                                   "e.g. \"#Alcove what is pending today?\"")
            return Answer(silent=True, reason="model declined")
        if resp.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": resp.content})
            continue

        calls = [b for b in resp.content if b.type == "tool_use"]
        final = next((c for c in calls if c.name in ("reply", "stay_silent")), None)
        if final is not None:
            if final.name == "stay_silent" and not invoked:
                return Answer(silent=True, reason=(final.input or {}).get("reason", ""))
            if final.name == "stay_silent":
                # Tagged messages always get an answer; ask once more for one.
                messages.append({"role": "assistant", "content": resp.content})
                messages.append({"role": "user", "content": [{
                    "type": "tool_result", "tool_use_id": final.id, "is_error": True,
                    "content": "Not allowed: the asker used #Alcove, so call reply with a short, "
                               "polite answer in their language."}]})
                continue
            inp = final.input or {}
            text = (inp.get("text") or "").strip()
            if not text:
                return Answer(silent=True, reason="empty reply")
            lang = inp.get("language") if inp.get("language") in LANGS else "en"
            return Answer(text=text, language=lang, spoken_text=(inp.get("spoken_text") or "").strip() or None)

        if not calls:
            # Ended in plain text without calling reply: use that text.
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            return Answer(text=text) if text else Answer(silent=True, reason="no answer")

        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for c in calls:
            try:
                out = _run_tool(scope, c.name, c.input or {})
                results.append({"type": "tool_result", "tool_use_id": c.id,
                                "content": json.dumps(out, default=str, ensure_ascii=False)})
            except tasks.ScopeError as exc:
                results.append({"type": "tool_result", "tool_use_id": c.id, "is_error": True,
                                "content": str(exc)})
            except Exception as exc:  # noqa: BLE001 - the model explains the failure
                if exc.__class__.__name__ == "NotConnected":
                    raise
                log.exception("tool %s failed", c.name)
                results.append({"type": "tool_result", "tool_use_id": c.id, "is_error": True,
                                "content": f"The task system could not be read just now ({str(exc)[:200]})."})
        messages.append({"role": "user", "content": results})

    return Answer(silent=True, reason="too many steps")
