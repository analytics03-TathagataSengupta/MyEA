"""
Anything the bot can't answer becomes a support ticket for the owner (owner,
19-Dec-2026: "Anything unknown will draft support ticket in my name").

When no tool covers a work question, the data isn't there, a tool keeps failing,
or the task a reply refers to can't be found, the model calls
prepare_unknown_ticket instead of only saying it can't help. That drafts a
support ticket RAISED BY THE ASKER on the owner (solver UNKNOWN_TICKET_SOLVER,
default AR002251), due the next day 18:00 (the portal moves it past Sundays /
holidays), through the same confirmed path as prepare_ticket
(actions.prepare_ticket -> /api/support_ticket/create). Nothing is raised until
the asker replies YES. The owner's own questions are not ticketed (a ticket
can't be raised on oneself).

Env: UNKNOWN_TICKET_SOLVER=AR002251   UNKNOWN_TICKET=0 turns the tool off.
"""

import os
import re
from datetime import timedelta

import actions
import tasks

NAME = "unknown_ticket"


def _solver():
    return (os.environ.get("UNKNOWN_TICKET_SOLVER") or "AR002251").strip().upper()


def _on():
    return (os.environ.get("UNKNOWN_TICKET", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


PROMPT = ("- When you CANNOT answer a work question (no tool covers it, the data isn't there, a tool keeps "
          "failing, or the task a reply / notice refers to can't be found): don't stop at \"I can't\". Say "
          "briefly what you couldn't do and call prepare_unknown_ticket with a one-line summary and the "
          "asker's own words, so the System team gets it as a support ticket; the asker confirms with YES. "
          "Not for chit-chat or things you stay silent on, and not when the asker is the System owner.")

TOOLS = [
    {"name": "prepare_unknown_ticket", "who": lambda scope: _on() and scope.me["emp_code"] != _solver(),
     "description": "Draft a support ticket to the System team for something the bot could not answer or do. "
                    "summary = one line (what is needed); question = the asker's words; reason = why the bot "
                    "could not do it. The asker must reply YES.",
     "input_schema": {"type": "object", "properties": {
         "summary": {"type": "string"}, "question": {"type": "string"}, "reason": {"type": "string"}},
         "required": ["summary"], "additionalProperties": False}},
]


def _clean(v, n):
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def run(scope, phone, name, args, state):
    if name != "prepare_unknown_ticket":
        raise tasks.ScopeError("Unknown tool.")
    if not _on():
        raise tasks.ScopeError("Drafting tickets for unanswered questions is turned off.")
    if scope.me["emp_code"] == _solver():
        raise tasks.ScopeError("You are the System owner: no ticket on yourself.")
    summary = _clean(args.get("summary"), 160)
    if len(summary) < 3:
        raise tasks.ScopeError("Say in one line what is needed.")
    text = f"[WhatsApp bot] {summary}"
    q, why = _clean(args.get("question"), 220), _clean(args.get("reason"), 100)
    if q:
        text += f" | Asked: {q}"
    if why:
        text += f" | Bot: {why}"
    due = (tasks.now() + timedelta(days=1)).strftime("%Y-%m-%d") + " 18:00"
    return actions.prepare_ticket(scope, phone, _solver(), text[:500], due)


ACTIONS = {}
JOBS = []
