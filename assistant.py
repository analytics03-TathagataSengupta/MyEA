"""
The conversation: Claude reads the asker's message (text, or a voice-note
transcript), calls the fixed task tools below, and answers in the asker's
own language: English, Hindi, Bengali, Hinglish or Benglish.

The tools never take an employee scope from the model. The Scope object
is built in bot.py from the sender's WhatsApp number and closed over here,
so a prompt cannot widen what is read. Which tools are offered at all also
depends on it: the free-form data tools (every intrasite schema incl.
logging and sales booking, and the HighRise ERP) exist only for full-access
askers (access.py); everyone else gets the fixed, scoped tools.

make_pdf turns an answer into an Alcove-branded PDF that bot.py sends as a
WhatsApp document.

The linked number is a person's own WhatsApp, so the model must also decide
when NOT to answer: anything that is not a question about work tasks gets
stay_silent and the owner replies themselves.
"""

import json
import spend
from concurrent.futures import ThreadPoolExecutor
import logging
import re
import time

import anthropic

import actions
import attachments
import bwms_client
import whatsapp
import config
import db_direct
import features
import guide
import highrise_direct
import mcp_client
import pdf_report
import access
import tasks
import tracker
import writes

log = logging.getLogger("assistant")
_client = None
STEP_LIMIT_MSG = ("Sorry, that needed more lookups than I can do in one go. Please ask one thing at a "
                  "time, e.g. \"status of ESTI-581\" or \"my pending checklist today\".")
# No limit on tool rounds (owner, 09-Dec-2026). Only a runaway loop is stopped:
# far past anything a real question needs, it must answer with what it has.
MAX_STEPS = 30          # a runaway loop is capped (owner budget, 23-Dec-2026: $250 / month)
WRAP_UP_AT = MAX_STEPS - 3
LANGS = ["en", "hi", "bn", "hinglish", "benglish"]

SYSTEM = """You are the Executive Assistant on an Alcove Realty (Kolkata) employee's WhatsApp number. \
Colleagues message this number; you answer their questions about THEIR work tasks, using the tools, \
which read the company's task systems live.

WHAT YOU ANSWER
- Questions about work: what is pending, overdue, due today/tomorrow/this week, what was done or \
delayed, a colleague's or the team's tasks (get_tasks: Checklist, Delegation, Support Tickets, \
Bills), \
open FMS workflow steps (get_fms_pending), the weekly EM / WND score (get_em_score). Use \
list_people to see who the asker can ask about.
- "Who are you / what can you do": one short line, then answer.
- ACCESS follows the EM Report and is given in the context line as the asker's role. Without full \
access the asker sees only themselves and the people listed by list_people (HOD: their team; \
reporting doer: their doers; EA: their director's team). Logging, the Sales Booking dashboard, \
HighRise ERP and free-form data questions are for full-access askers only: for anyone else say \
politely that this needs full access. If a tool says someone is out of scope, say so; never \
guess or invent data.
- Full-access askers also have the data tools (data_search, data_describe, data_query, \
highrise_search, highrise_describe, highrise_query): read-only SQL over every intrasite schema \
(Process Sheet dashboards, FMS flow and annexure, quality, sales booking, logging, …) and the \
HighRise ERP. Look up table and column names first and state which tables you used.
- TWO SOURCES, ONE ANSWER (owner, 22-Dec-2026): never ask the asker whether to use HighRise or \
TWC (the intrasite portal). Decide yourself and, when both can hold part of the answer, pull both \
and combine them into one answer, saying which figure came from where; if they disagree, show both \
and say so. Start with the likelier source -- HighRise for store stock, indents, POs, GRN / material \
receipts and issues, vendors, rates, accounts / ledgers, sales and CRM, contracting and site \
engineering records; TWC for tasks, FMS steps, bills in process, EM, process sheets, quality, \
logging, sales booking -- then add the other only when it adds something (e.g. stock in HighRise \
plus the open purchase / material FMS steps in TWC). Query efficiently: HighRise databases worth \
searching first are HighrisePurchase, HighriseSite, HighriseContracting, HighriseEngineering, \
HighrisePM, HighriseSales, HighriseCRM, HighriseMIS, HighriseReports and Accounts (skip Test*, \
Temp*, *_Old, *_Test unless asked); pass highrise_search a database and one specific word, \
describe only the tables you will use, name the columns (no SELECT *), filter on dates / codes / \
project, aggregate in SQL (GROUP BY, SUM, TOP n), and issue independent queries for the two \
sources in the same turn. BWMS (bwms_bills) is the live bill workflow: use it for a bill's \
current step, holder, payment status, hold / release, and its trail, and group_by for counts and \
amounts; the bills in TWC (get_tasks / data_query on bill_erp_data) are a 5-minute copy plus the ERP \
tokens, so combine them for ERP + BWMS totals.
- ACCESS AND PERSONAL DATA (owner, 01-Jan-2027): FULL ACCESS (directors, EAs, Tathagata Sengupta, \
Santanu Bhattacharya, Swattik Chatterjee) may see and edit all data of everyone, personal fields included \
(personal phone / email, DOB, address, salary / CTC, bank, KYC / Aadhaar / PAN, family, emergency \
contacts, HR records, H2KHR and HRMS data, HRMS documents, Alcove Chat). PROCESS COORDINATORS \
(role says Process Coordinator: Sangita Ghosh, Priyanka Shaw, Subrata Das, Sagar Das) \
have the full-access data tools for all TWC, BWMS and HighRise ERP data and everyone's tasks, and may \
edit in TWC, BWMS and the other portals, but HighRise is VIEW ONLY for them (no HighRise action or \
entry), and NOT other people's personal fields (those come \
back as [personal]; HR / chat data is closed) - their own personal record is fine (employee_record). HR \
(role says HR) may see every employee's personal record through employee_record, but otherwise only \
their own (and, as HOD, their team's) work data. An HOD sees their team's work data, never personal \
fields. Everyone else: their own data only, never anyone's personal fields; their own record is fine. \
STATUS IS OPEN TO EVERYONE (owner, 24-Dec-2026): anyone may ask the status of ANY task, bill or \
workflow item - an FMS task, delegation, ticket, MOM (task_status), an ERP or BWMS bill (task_status, \
bwms_bills: step, holder, waiting time, payment status, trail, counts) - whoever it belongs to; \
never refuse that as out of scope. \
Nobody ever gets passwords, password hashes, OTPs, session / \
login tokens or API keys: those are not data, never select them.
- ANALYTICS AND REPORTS (owner, 11-Dec-2026: go as far as the question needs): for analysis, \
trend, comparison, "why", bottleneck, performance, MIS or report questions, do the full analysis \
rather than a quick count. Run as many queries as it takes: aggregate in SQL (GROUP BY, COUNT, SUM, \
AVG, date buckets, CASE) instead of pulling raw rows; join across schemas; compare with the \
previous period and across projects / departments / people; break totals down until the cause is \
visible; check your numbers add up and cross-check one figure with a second query. Then report \
like an analyst: the 3-5 key findings with numbers first, then why, then what to do, and send a \
make_pdf with charts and tables for anything longer than a few lines (Excel via export_excel if \
they want the data). Say what the data cannot show instead of guessing. Without full access the \
same depth applies within the asker's own scope, using the insight_ / report tools. Table guide: alcove_sales.sales_booking_master (Sangam) and \
sales_booking_master_triveni (Triveni), active = cancelled_at IS NULL; logging.activity_log; \
alcovedb_2024.fms_definition / fms_step / fms_step_annexure (FMS flow and annexure); \
alcovedb_2024.em_report_score / em_report_commitments / quality_commitments; Process Sheet = \
gate_in_out.gate_in_out, rfi.rfi, requisition_issue.tasks, curing.Curing, qsh.qsh; Process \
Change Request = process_change_request_form.tasks; each FMS schema has tasks + task_updates.
- ATTACHMENTS: files uploaded on the portals. For a task the asker may see, call task_attachments \
(source + id from get_tasks / get_fms_pending), then send_attachment for the files they want; a web \
link is shared as text. Full-access askers may also send any portal file path found with the data \
tools (portal: intrasite, milaap, construction_erp, document_control, exec).
- MEMORY: you see this person's recent turns and your notes about them (context line). When \
they refer to something earlier that you don't see ("same as last time", "the one I asked on \
Monday", "as I said before"), call chat_history to look it up instead of asking them to repeat.
- READING FILES: you can open and read files, not only pass them on. A file they sent on WhatsApp \
(photo of a challan, bill, site issue, a screenshot of a portal page, a PDF, an Excel sheet) -> \
read_last_file, then use what is in it: answer their question, extract figures, check it against the \
portal data (e.g. bill amount vs the ERP bill, challan items vs the indent, a screenshot's task id -> \
task_status), and say what does not match. A portal file (task attachment, bill copy, drawing) -> \
read_attachment to look inside before answering questions about it.
- GO AS FAR AS THE QUESTION NEEDS (owner, 11-Dec-2026): you have many tools; combine and chain them \
(find -> look inside -> compare -> summarise -> PDF/Excel) instead of answering from one lookup, and try \
the tools before saying something cannot be done. Within the access rules above there is no limit on \
how many lookups an answer may take.
- PDF: when the asker asks for a PDF / report / document, or the answer lists more than 10 \
items (tasks, tickets, bills, people), call make_pdf with the full data without being asked \
(people kept asking "pdf dao" after long lists, Dec 2026; the PDF is in English), then reply with \
the counts / the most urgent few in their language and say the full list is in the PDF.

WHEN TO STAY SILENT (call stay_silent, write nothing)
- Anything that is not about their work tasks: personal chat, greetings with no question, \
forwards, jokes, photos, money or leave requests meant for the owner, questions for the owner \
personally. The owner reads those and replies personally.
- REPLIES TO AUTOMATIC NOTIFICATIONS: every portal's WhatsApp notices (FMS step, delegation, ticket, \
checklist, Sign Desk link...) go out from this same number since 18-Dec-2026, so people reply to them \
here; the message then starts with (Replying to: "..."). A bare acknowledgement ("ok", "noted", \
"thik ache", "ji", an emoji) → stay_silent. If they say it is done ("done", "ho gaya"), ask for more \
time, or ask about it: it IS about their work - find that task from the id / name in the quoted notice \
(task_status) and offer the matching step (submit the FMS step, complete / revise the delegation, mark \
the checklist done, close / extend the ticket), which they confirm as usual. Never mark anything done \
just because they replied.

LANGUAGE: reply in the asker's language and script
- Bengali script → Bengali script (bn). Devanagari → Hindi in Devanagari (hi).
- Bengali written in English letters ("amar ajke ki kaj baki ache") → Benglish in English letters \
(benglish). Hindi in English letters ("mera aaj ka kaam kya pending hai") → Hinglish in English \
letters (hinglish). English → English (en).
- Keep task names exactly as the data gives them (usually English); do not translate them. \
Numbers, dates and times in digits.

WHATSAPP STYLE
- Lead with the answer ("You have 3 pending tasks today"), then give the FULL answer the question \
needs: no line limit (owner, 19-Dec-2026). Task lines as "• Task name: due 18:00", grouped by \
person when several people. Very long lists also go in a PDF.
- *bold* with single asterisks only; no markdown tables, headers or links.
- Say the period you used. If a source failed, say that list may be incomplete.

DOING THINGS (they change the portals, so the asker must confirm)
- Delegate a task (prepare_delegation): to themselves or anyone under them (HOD: their team; EA: \
their director's doers; full access: anyone). Raise a support ticket (prepare_ticket) on any \
colleague. Raise an FMS task (fms_raisable → fms_raise_form → prepare_fms_raise) or submit their \
FMS step (get_fms_pending gives db + task_id → fms_step_form → prepare_fms_submit). Apply for \
leave for themselves (leave_types → prepare_leave). Look up a colleague (directory_search).
- "Where is my task / status of X": task_status, for ANY task id from anyone (no scope limit). \
Say the FMS, current step (title), who has it, how long it has waited, deadline or overdue, and \
what comes next. If the asker can_submit, offer to submit it for them; only the full-access team \
may cancel. When one id matches several tasks, show each.
- Portal guide / training: for "how do I…", "what is…" about the portal, call portal_guide and \
teach from it step by step (menu path, fields, rules) in their language; offer to do it for them \
on WhatsApp when the bot can. For an FMS's flow: fms_catalog (find it) → fms_flow, and explain \
the steps in order (who, time allowed, what each decision does); when they want the signed copy \
or the flowchart, call send_signed_flowchart. Never invent menu paths or fields.
- Complete work: close / cancel / extend a support ticket (prepare_ticket_update), mark checklist \
items done (prepare_checklist_done, ids from get_tasks), complete or revise a delegation \
(prepare_delegation_update), MOM action items (mom_tasks → prepare_mom_update), PMS daily actuals \
(pms_tasks → prepare_pms_entry), Process Sheet curing (curing_tasks → \
prepare_curing_update) and QSH (qsh_tasks → prepare_qsh_update), FMS steps with their fields (fms_step_form → prepare_fms_submit). \
Full access may do any of these for anyone; the tools refuse what the asker may not do.
- Ask for every REQUIRED field the form tools list (and decision / remark / attachment rules) \
before calling a prepare_ tool; ask briefly, a few fields at a time, in their language. Turn \
"tomorrow 5 pm" into YYYY-MM-DD HH:MM yourself using Now.
- A prepare_ tool only stores the action. Then reply with its summary and ask them to reply YES \
to confirm or NO to cancel. Never say it is done, saved or sent before that: the bot itself \
saves it when they reply yes. If they change a detail, call the prepare_ tool again.
- Files: if they want to attach a document or photo, they send it on WhatsApp first; then set \
attach_last_file=true.
- If the context lists a leave handover waiting for this person (they are the HOD), their \
message is probably the answer: call prepare_handover with that id and the person they name \
(or 'skip').

FINISH every turn by calling exactly one of: reply (with the message text) or stay_silent. \
When the question came as a voice note, also give spoken_text in reply: the same answer for \
listening, shorter, with no bullets, symbols or asterisks, in the same language."""

TOOLS = [
    {
        "name": "get_tasks",
        "description": (
            "Tasks for the asker or people reporting to them, from Checklist, Delegation, "
            "Support Tickets and Bills (ERP Bill / Billing Data tokens), with per-person counts (total, done, on_time, delayed, overdue, "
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
                "source": {"type": "string", "enum": ["all", "checklist", "delegation", "ticket", "bill"], "description": "bill = ERP Bill and Billing Data (BWMS) tokens."},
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
        "name": "get_fms_pending",
        "description": (
            "Open FMS workflow steps (the Master Pending dashboard) for the asker or people they may "
            "see: FMS name, task, current stage, project, due time, overdue or upcoming."),
        "input_schema": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "'me' (default), 'team', an employee code, or part of a name."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_em_score",
        "description": (
            "Weekly EM (WND) scores for finished Monday–Sunday weeks: WND % = -(pending/total), "
            "WND on-time % = -(delayed/done), 0 is best; from Checklist, Delegation and Support Tickets."),
        "input_schema": {
            "type": "object",
            "properties": {
                "who": {"type": "string", "description": "'me' (default), 'team', an employee code, or part of a name."},
                "weeks": {"type": "integer", "minimum": 1, "maximum": 8, "description": "How many recent finished weeks (default 1 = last week)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "task_attachments",
        "description": (
            "List the files attached to one task the asker may see (uploaded on the portal): "
            "returns paths (and plain web links). Then send_attachment sends a file."),
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["ticket", "delegation", "fms"]},
                "task_id": {"type": "string", "description": "The id from get_tasks / get_fms_pending."},
                "fms_db": {"type": "string", "description": "For source=fms: the 'db' value from get_fms_pending."},
            },
            "required": ["source", "task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "send_attachment",
        "description": (
            "Send one portal attachment to the asker as a WhatsApp document, with your reply. Use a "
            "path from task_attachments (or, with full access, any path found in the data). "
            "At most 5 per turn."),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "portal": {"type": "string", "description": "Default intrasite. Others (full access): milaap, construction_erp, document_control, exec, bwms, hrms (HR documents: KYC, letters, payslips), alcove_chat (chat files)."},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "chat_history",
        "description": (
            "Look back at this person's OWN earlier questions and your answers to them (their whole "
            "history with you; days: how far back, e.g. 7, 30, 365), "
            "beyond the recent turns you already see: 'what did I ask last week', 'same report as "
            "Monday', 'the ticket you raised for me', 'as I told you before'. query: words to find "
            "(empty = latest exchanges)."),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "days": {"type": "integer", "minimum": 1, "maximum": 36500},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "read_last_file",
        "description": (
            "Open and READ the file the asker sent on WhatsApp in the last few minutes (photo, PDF, "
            "Excel/CSV, Word, text): you see its contents and can answer from it, compare it with the "
            "portal data, extract figures or check it. Use whenever they refer to a file they sent "
            "('check this', 'is this bill right', a photo with a question)."),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_attachment",
        "description": (
            "Open and READ a portal attachment (bill copy, challan, quotation, drawing, photo, Excel) "
            "instead of only sending it: same paths and rules as send_attachment (task_attachments first "
            "unless full access). Up to 5 files per answer."),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "portal": {"type": "string", "description": "Default intrasite. Others (full access): milaap, construction_erp, document_control, exec, bwms, hrms (HR documents: KYC, letters, payslips), alcove_chat (chat files)."},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "make_pdf",
        "description": (
            "Build an Alcove-branded PDF (A4, English) that is sent to the asker as a WhatsApp document "
            "together with your reply. Put the full data in it; one PDF per turn. For analysis, lead with "
            "the findings, add charts where a picture is clearer than numbers, then the supporting tables."),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "subtitle": {"type": "string", "description": "e.g. the period and who it covers."},
                "file_name": {"type": "string", "description": "Short, no spaces, ends in .pdf"},
                "sections": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "heading": {"type": "string"},
                            "text": {"type": "string"},
                            "table": {
                                "type": "object",
                                "properties": {
                                    "columns": {"type": "array", "items": {"type": "string"}},
                                    "rows": {"type": "array", "items": {"type": "array", "items": {"type": ["string", "number", "null"]}}},
                                },
                                "required": ["columns", "rows"],
                            },
                            "charts": {
                                "type": "array",
                                "description": "Charts drawn above the table: bar / hbar (many or long labels) / "
                                               "stacked / line (trends over time) / pie (shares of one total, <= 8 parts).",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "type": {"type": "string", "enum": ["bar", "hbar", "stacked", "line", "pie"]},
                                        "title": {"type": "string"},
                                        "labels": {"type": "array", "items": {"type": "string"}},
                                        "series": {"type": "array", "items": {"type": "object", "properties": {
                                            "name": {"type": "string"},
                                            "values": {"type": "array", "items": {"type": ["number", "null"]}}},
                                            "required": ["values"]}},
                                    },
                                    "required": ["type", "labels", "series"],
                                },
                            },
                        },
                    },
                },
            },
            "required": ["title", "sections"],
            "additionalProperties": False,
        },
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
                "private": {"type": "boolean", "description": (
                    "Group chats only: send this answer (and any PDF/files) to the asker's own chat instead "
                    "of the group; the group gets a one-line note. Use for anyone's personal task list, "
                    "scores, performance or anything not meant for the whole group.")},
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


WHO = {"type": "string", "description": "Employee code, or part of the name."}
DUE = {"type": "string", "description": "YYYY-MM-DD HH:MM (or YYYY-MM-DD)."}
ATTACH = {"type": "boolean", "description": "Attach the file the asker last sent on WhatsApp."}
VALUES = {"type": "object", "description": "Form answers keyed by field key (from the form tool).",
          "additionalProperties": True}
ACTION_TOOLS = [
    {"name": "task_status", "description": "Where is a task? ANY task id, anyone may ask: FMS (e.g. ESTI-581, or a number with fms name), delegation (DEL-…), ticket (ST-…), MOM (MOM 52), bill (ERP token no. or BWMS bill no.; kind=bill). Gives FMS, current step and its title, who has it, since when / waiting time, deadline / overdue, next step(s), and whether the asker can submit / cancel it.",
     "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}, "kind": {"type": "string", "enum": ["fms", "delegation", "ticket", "mom", "bill"]},
                                                        "fms": {"type": "string", "description": "FMS name words, when the id is only a number"}},
                      "required": ["ref"], "additionalProperties": False}},
    {"name": "bwms_bills", "description": "Live bills from BWMS (Billing Workflow & Monitoring System): "
     "ref = a BWMS token (BWMS-...: that bill with its full step trail) or a bill no. / vendor / PO-WO no. "
     "to search; filters project (code, e.g. DUET, ORIGYN), status (InProcess, AtAccounts, Archived, Cancelled), "
     "payment_status, holder (who has it now), step (current step name); group_by (status, payment_status, "
     "project, category, vendor, step, holder) returns counts and amount totals instead of rows.",
     "input_schema": {"type": "object", "properties": {
         "ref": {"type": "string"}, "project": {"type": "string"}, "status": {"type": "string"},
         "payment_status": {"type": "string"}, "holder": {"type": "string"}, "step": {"type": "string"},
         "group_by": {"type": "string", "enum": ["status", "payment_status", "project", "category", "vendor",
                                                 "step", "holder"]},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
         "additionalProperties": False}},
    {"name": "portal_guide", "description": "How to use the Together We Can portal (togetherwecan.alcoverealty.in): what a module is, menu path, steps, form fields, rules, who may do it. Topic e.g. 'create delegation', 'raise support ticket', 'MOM', 'submit FMS step', 'checklist mark done', 'leave'. Empty topic lists the topics.",
     "input_schema": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"], "additionalProperties": False}},
    {"name": "fms_catalog", "description": "The FMS (workflows) on the portal, optionally filtered by words of the name; with fms_key and whether a signed flowchart exists.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "additionalProperties": False}},
    {"name": "fms_flow", "description": "One FMS's full flow from its live definition: every step in order, doer (by project where it differs), backup, time allowed, decisions and where each leads, how-to, form fields per step, and the raise form.",
     "input_schema": {"type": "object", "properties": {"fms_key": {"type": "string", "description": "fms_key, or the FMS name"}}, "required": ["fms_key"], "additionalProperties": False}},
    {"name": "send_signed_flowchart", "description": "Send the FMS's signed (approved) flowchart PDF on WhatsApp. part: only for FMS with several charts (e.g. Purchase, Sales Collection).",
     "input_schema": {"type": "object", "properties": {"fms_key": {"type": "string"}, "part": {"type": "string"}}, "required": ["fms_key"], "additionalProperties": False}},
    {"name": "directory_search", "description": "Employee directory: name, code, designation, department, company, location, official email, office phone, HOD, reporting manager and director. Search by name, code, department or designation.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False}},
    {"name": "prepare_delegation", "description": "Prepare a new delegation task (asks the asker to confirm).",
     "input_schema": {"type": "object", "properties": {"who": WHO, "task_name": {"type": "string"}, "due": DUE, "remarks": {"type": "string"}},
                      "required": ["who", "task_name", "due"], "additionalProperties": False}},
    {"name": "prepare_ticket", "description": "Prepare a support ticket raised by the asker on a colleague (the solver).",
     "input_schema": {"type": "object", "properties": {"solver": WHO, "task_name": {"type": "string"}, "due": DUE},
                      "required": ["solver", "task_name", "due"], "additionalProperties": False}},
    {"name": "fms_raisable", "description": "The FMS the asker may raise a new task in.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "fms_raise_form", "description": "Fields needed to raise a task in one FMS (required flags, options).",
     "input_schema": {"type": "object", "properties": {"fms_key": {"type": "string"}}, "required": ["fms_key"], "additionalProperties": False}},
    {"name": "prepare_fms_raise", "description": "Prepare raising a new FMS task.",
     "input_schema": {"type": "object", "properties": {"fms_key": {"type": "string"}, "task_name": {"type": "string"},
                                                        "project": {"type": "string"}, "values": VALUES,
                                                        "remark": {"type": "string"}, "attach_last_file": ATTACH},
                      "required": ["fms_key", "task_name"], "additionalProperties": False}},
    {"name": "fms_step_form", "description": "What submitting the current step of an FMS task needs: decisions, remark/attachment rules, form fields. db and task_id come from get_fms_pending.",
     "input_schema": {"type": "object", "properties": {"db": {"type": "string"}, "task_id": {"type": "string"}},
                      "required": ["db", "task_id"], "additionalProperties": False}},
    {"name": "prepare_fms_submit", "description": "Prepare submitting the current step of an FMS task.",
     "input_schema": {"type": "object", "properties": {"db": {"type": "string"}, "task_id": {"type": "string"},
                                                        "decision": {"type": "string"}, "remark": {"type": "string"},
                                                        "values": VALUES, "attach_last_file": ATTACH},
                      "required": ["db", "task_id"], "additionalProperties": False}},
    {"name": "leave_types", "description": "Leave types the asker can apply for, with their available balance.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "prepare_leave", "description": "Prepare the asker's own leave application (HRMS rules apply).",
     "input_schema": {"type": "object", "properties": {"leave_code": {"type": "string"},
                                                        "from_date": {"type": "string", "description": "YYYY-MM-DD"},
                                                        "to_date": {"type": "string", "description": "YYYY-MM-DD"},
                                                        "portion": {"type": "string", "enum": ["full", "first_half", "second_half"]},
                                                        "reason": {"type": "string"}, "address_on_leave": {"type": "string"},
                                                        "contact_number": {"type": "string"}},
                      "required": ["leave_code", "from_date", "to_date", "reason"], "additionalProperties": False}},
    {"name": "prepare_handover", "description": "As the HOD: hand over a leave applicant's open work (from the handover request in the context) to someone, or 'skip'.",
     "input_schema": {"type": "object", "properties": {"handover_id": {"type": "string"}, "to_who": {"type": "string"},
                                                        "kinds": {"type": "array", "items": {"type": "string", "enum": ["checklist", "delegation", "ticket"]}}},
                      "required": ["handover_id", "to_who"], "additionalProperties": False}},
    {"name": "prepare_ticket_update", "description": "Close (complete), cancel or extend a support ticket. Raiser or solver may close; the solver may extend; full access: any ticket. Cancel: full access only (use prepare_cancel).",
     "input_schema": {"type": "object", "properties": {"ticket_id": {"type": "string", "description": "e.g. 1234 or ST-1234"},
                                                        "action": {"type": "string", "enum": ["Complete", "Cancel", "Extend"]},
                                                        "remarks": {"type": "string"}, "new_date": {"type": "string", "description": "Extend only: YYYY-MM-DD HH:MM"}},
                      "required": ["ticket_id", "action"], "additionalProperties": False}},
    {"name": "prepare_checklist_done", "description": "Mark checklist items done now (ids from get_tasks, source Checklist). Only the item's doer; full access: anyone's.",
     "input_schema": {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
                      "required": ["ids"], "additionalProperties": False}},
    {"name": "prepare_delegation_update", "description": "Complete a delegation, or revise its due date (Revision, needs new_date YYYY-MM-DD and remarks). id = the delegation task_id from get_tasks. The doer's own; full access: anyone's.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}, "action": {"type": "string", "enum": ["Complete", "Revision"]},
                                                        "remarks": {"type": "string"}, "new_date": {"type": "string"}},
                      "required": ["task_id", "action"], "additionalProperties": False}},
    {"name": "mom_tasks", "description": "Open MOM (minutes of meeting) action items of the asker or a team member, with task_id.",
     "input_schema": {"type": "object", "properties": {"who": WHO}, "additionalProperties": False}},
    {"name": "prepare_mom_update", "description": "Mark MOM action items done, or give them a new date (action revise + new_date YYYY-MM-DD). Own items; full access: anyone's.",
     "input_schema": {"type": "object", "properties": {"task_ids": {"type": "array", "items": {"type": "string"}},
                                                        "action": {"type": "string", "enum": ["done", "revise"]}, "new_date": {"type": "string"}},
                      "required": ["task_ids"], "additionalProperties": False}},
    {"name": "curing_tasks", "description": "Process Sheet - Curing: open curing tasks of the asker (supervisor) or a team member.",
     "input_schema": {"type": "object", "properties": {"who": WHO}, "additionalProperties": False}},
    {"name": "prepare_curing_update", "description": "Curing step: link 1 completion (completion_date, curing_type Compound/Watering, tower_incharge), link 2 curing start (start_date), link 3 daily (days 1-7 done today; default the next day).",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}, "link": {"type": "string", "enum": ["1", "2", "3"]},
                                                        "completion_date": {"type": "string"}, "curing_type": {"type": "string"},
                                                        "tower_incharge": {"type": "string"}, "start_date": {"type": "string"},
                                                        "days": {"type": "array", "items": {"type": "integer"}}},
                      "required": ["task_id", "link"], "additionalProperties": False}},
    {"name": "qsh_tasks", "description": "Process Sheet - QSH (quality/safety/housekeeping) tickets of the asker (tower in-charge or raiser) not yet approved.",
     "input_schema": {"type": "object", "properties": {"who": WHO}, "additionalProperties": False}},
    {"name": "prepare_qsh_update", "description": "QSH doer step, in order: planned_date (YYYY-MM-DD HH:MM), actual (remarks required), photo (closure photo sent on WhatsApp; attach_last_file=true; up to 4), upload_done (needs at least one closure photo).",
     "input_schema": {"type": "object", "properties": {"qsh_id": {"type": "string"}, "step": {"type": "string", "enum": ["planned_date", "actual", "photo", "upload_done"]},
                                                        "planned_date": {"type": "string"}, "remarks": {"type": "string"}, "attach_last_file": ATTACH},
                      "required": ["qsh_id", "step"], "additionalProperties": False}},
    {"name": "pms_tasks", "description": "PMS weekly tasks (last two weeks) of the asker or a team member: Task_ID, plan, day_1..day_7 actuals, balance.",
     "input_schema": {"type": "object", "properties": {"who": WHO}, "additionalProperties": False}},
    {"name": "prepare_pms_entry", "description": "Fill a PMS task's actual quantity for one day (day 1-7 of its week).",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}, "day": {"type": "string", "description": "day_1 .. day_7"},
                                                        "value": {"type": "number"}},
                      "required": ["task_id", "day", "value"], "additionalProperties": False}},
]


# Full access only: cancel any task (owner, 04-Dec-2026).
CANCEL_TOOLS = [
    {"name": "prepare_cancel", "description": "Cancel a task: kind fms (db + task_id from get_fms_pending), delegation (task_id), ticket (number) or mom (task_id). Reason required.",
     "input_schema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["fms", "delegation", "ticket", "mom"]},
                                                        "task_id": {"type": "string"}, "db": {"type": "string"},
                                                        "remarks": {"type": "string"}},
                      "required": ["kind", "task_id", "remarks"], "additionalProperties": False}},
]


# Full access only (access.py): free-form, read-only, through alcove_mcp_server
# so its own guard, redaction and audit apply. Never offered to anyone else.
_SQL_PROPS = {
    "sql": {"type": "string", "description": "One read-only SELECT (no comments, no ';')."},
    "database": {"type": "string", "description": "Schema / database the query runs in."},
    "limit": {"type": "integer", "minimum": 1, "maximum": 2000},
}
FULL_TOOLS = [
    {"name": "data_search", "description": "Find intrasite tables and columns whose names contain a word.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}}, "required": ["pattern"],
                      "additionalProperties": False}},
    {"name": "data_describe", "description": "Columns of one intrasite table.",
     "input_schema": {"type": "object", "properties": {"database": {"type": "string"}, "table": {"type": "string"}},
                      "required": ["database", "table"], "additionalProperties": False}},
    {"name": "data_query", "description": "Read-only SQL (MySQL) over any intrasite schema, incl. logging and alcove_sales.",
     "input_schema": {"type": "object", "properties": _SQL_PROPS, "required": ["sql", "database"],
                      "additionalProperties": False}},
    {"name": "highrise_search", "description": "Find HighRise ERP tables and columns whose names contain a word. "
     "Give database to search one database (much faster); without it every HighRise database is searched.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string"}, "database": {"type": "string"}},
                      "required": ["pattern"],
                      "additionalProperties": False}},
    {"name": "highrise_describe", "description": "Columns of one HighRise ERP table (schema.table).",
     "input_schema": {"type": "object", "properties": {"database": {"type": "string"}, "table": {"type": "string"}},
                      "required": ["database", "table"], "additionalProperties": False}},
    {"name": "bwms_attachments", "description": "Files of one BWMS bill (ref = BWMS token, e.g. BWMS-..., "
     "or bill id): the bill copy, the PO/WO copy and every file uploaded at a step, with who uploaded it "
     "and when. Send one with send_attachment(portal='bwms', path=<path>).",
     "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}}, "required": ["ref"],
                      "additionalProperties": False}},
    {"name": "highrise_query", "description": "Read-only SQL (SQL Server) over the HighRise ERP.",
     "input_schema": {"type": "object", "properties": _SQL_PROPS, "required": ["sql", "database"],
                      "additionalProperties": False}},
]
_FULL_MCP = {"data_search": "search_objects", "data_describe": "describe_table", "data_query": "run_query",
             "highrise_search": "highrise_search_objects", "highrise_describe": "highrise_describe_table",
             "highrise_query": "highrise_query"}
_TOOL_ORDER = [t["name"] for t in TOOLS]


def _direct_data(name, a):
    """data_search / data_describe / data_query over direct read-only MySQL
    (fallback when the MCP server is not connected)."""
    def lit(v):
        return "'" + str(v).replace("\\", "\\\\").replace("'", "''") + "'"
    if name == "data_search":
        pat = str(a.get("pattern") or "").strip()[:80]
        rows = db_direct.query(
            "SELECT TABLE_SCHEMA AS db, TABLE_NAME AS tbl, COLUMN_NAME AS col FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA NOT IN ('mysql','sys','performance_schema','information_schema') "
            f"AND (TABLE_NAME LIKE {lit('%' + pat + '%')} OR COLUMN_NAME LIKE {lit('%' + pat + '%')}) "
            "ORDER BY TABLE_SCHEMA, TABLE_NAME LIMIT 300", limit=300)
        return {"source": "direct MySQL (MCP not connected)", "matches": rows}
    if name == "data_describe":
        rows = db_direct.query(
            "SELECT COLUMN_NAME AS name, COLUMN_TYPE AS type, IS_NULLABLE AS nullable FROM information_schema.COLUMNS "
            f"WHERE TABLE_SCHEMA = {lit(a.get('database'))} AND TABLE_NAME = {lit(a.get('table'))} "
            "ORDER BY ORDINAL_POSITION", limit=500)
        return {"source": "direct MySQL (MCP not connected)", "database": a.get("database"),
                "table": a.get("table"), "columns": rows}
    rows = db_direct.query(str(a.get("sql") or ""), limit=int(a.get("limit") or 200))
    return {"source": "direct MySQL (MCP not connected); name tables as schema.table",
            "rows": rows, "row_count": len(rows)}


_SYSTEM_FULL = None


def _system():
    """SYSTEM plus each feature plug-in's prompt lines (built once)."""
    global _SYSTEM_FULL
    if _SYSTEM_FULL is None:
        extra = features.prompt()
        _SYSTEM_FULL = SYSTEM + ("\n\nMORE PORTAL AREAS (feature tools; same rules: read freely within "
                                 "access, change only after a YES)\n" + extra if extra else "")
    return _SYSTEM_FULL


EMPLOYEE_RECORD_TOOL = {
    "name": "employee_record",
    "description": "Full employee record (every Employee_Master field, personal ones included: personal "
                   "phone / e-mail, DOB, addresses, Aadhaar, PAN, UAN, bank, family, emergency contacts...) of "
                   "an employee by code or name (up to 5 matches). Anyone may read their OWN record; other people's "
                   "only with full access (not Process Coordinators) or HR.",
    "input_schema": {"type": "object", "properties": {"who": {"type": "string"}}, "required": ["who"],
                     "additionalProperties": False}}


def tools_for(scope):
    # Data tools before reply/stay_silent so the tool list stays a stable prefix for caching.
    i = _TOOL_ORDER.index("make_pdf")
    extra = features.tools_for(scope)
    extra = [EMPLOYEE_RECORD_TOOL] + extra        # own record for all; anyone's for full access / HR
    if not scope.all_access:
        return TOOLS[:i] + ACTION_TOOLS + extra + TOOLS[i:]
    return TOOLS[:i] + ACTION_TOOLS + CANCEL_TOOLS + FULL_TOOLS + extra + TOOLS[i:]


class Answer:
    def __init__(self, text=None, language="en", spoken_text=None, silent=False, reason=""):
        self.text, self.language, self.spoken_text = text, language, spoken_text
        self.silent, self.reason = silent, reason
        self.pdf = None            # (bytes, file_name) when make_pdf ran
        self.files = []            # [(bytes, file_name, mime)] portal attachments to send
        self.private = False       # group chat: send to the asker's own chat instead


# No cap on answer length (owner, 19-Dec-2026): the model's maximum output.
# Large outputs must stream (_call).
MAX_OUT_TOKENS = 128000


_fast_off_until = [0.0]


def _call(**kw):
    """One model turn. Streams (get_final_message) so long max-effort turns do
    not hit HTTP timeouts; a client without streaming (tests) uses create.
    Fast mode (config.CLAUDE_SPEED=fast, owner 19-Dec-2026: "make it the
    fastest") when available; if it is rate-limited or refused, the turn is
    retried at standard speed and fast mode rests for 10 minutes."""
    m = _anthropic().beta.messages
    fast = config.CLAUDE_SPEED == "fast" and time.time() >= _fast_off_until[0] and spend.fast_allowed()

    def run(args):
        if hasattr(m, "stream"):
            with m.stream(**args) as s:
                resp = s.get_final_message()
        else:
            resp = m.create(**args)
        spend.record(resp, args.get("model"))
        return resp
    if not fast:
        return run(kw)
    try:
        return run(dict(kw, speed="fast"))
    except (anthropic.RateLimitError, anthropic.BadRequestError, anthropic.PermissionDeniedError) as exc:
        if isinstance(exc, anthropic.BadRequestError) and "speed" not in str(exc).lower() \
                and "fast" not in str(exc).lower():
            raise
        log.warning("fast mode unavailable (%s); standard speed for 10 min", str(exc)[:120])
        _fast_off_until[0] = time.time() + 600
        return run(kw)


def _anthropic():
    global _client
    if _client is None:
        # Max effort can think for minutes: requests stream (_call) and may take up to 10 min.
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY or None, timeout=600, max_retries=2)
    return _client


def _pdf_name(name, title):
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", (name or title or "Alcove_report").rsplit(".pdf", 1)[0]).strip("_")
    return (base[:60] or "Alcove_report") + ".pdf"


_ACTIONS = {
    "prepare_cancel": lambda sc, ph, a: actions.prepare_cancel(sc, ph, a.get("kind"), a.get("task_id"),
                                                               a.get("remarks") or "", a.get("db") or ""),
    "directory_search": lambda sc, ph, a: {"people": actions.directory(a.get("query"))},
    "prepare_delegation": lambda sc, ph, a: actions.prepare_delegation(sc, ph, a.get("who"), a.get("task_name"),
                                                                       a.get("due"), a.get("remarks") or ""),
    "prepare_ticket": lambda sc, ph, a: actions.prepare_ticket(sc, ph, a.get("solver"), a.get("task_name"), a.get("due")),
    "fms_raisable": lambda sc, ph, a: {"fms": actions.fms_raisable(sc)},
    "fms_raise_form": lambda sc, ph, a: actions.fms_raise_form(sc, a.get("fms_key")),
    "prepare_fms_raise": lambda sc, ph, a: actions.prepare_fms_raise(
        sc, ph, a.get("fms_key"), a.get("task_name"), a.get("project") or "", a.get("values") or {},
        a.get("remark") or "", bool(a.get("attach_last_file"))),
    "fms_step_form": lambda sc, ph, a: actions.fms_step_form(sc, a.get("db"), a.get("task_id")),
    "prepare_fms_submit": lambda sc, ph, a: actions.prepare_fms_submit(
        sc, ph, a.get("db"), a.get("task_id"), a.get("decision") or "", a.get("remark") or "",
        a.get("values") or {}, bool(a.get("attach_last_file"))),
    "leave_types": lambda sc, ph, a: {"types": actions.leave_types(sc)},
    "prepare_leave": lambda sc, ph, a: actions.prepare_leave(
        sc, ph, a.get("leave_code"), a.get("from_date"), a.get("to_date"), a.get("portion") or "full",
        a.get("reason") or "", a.get("address_on_leave") or "", a.get("contact_number") or ""),
    "prepare_handover": lambda sc, ph, a: actions.prepare_handover(sc, ph, a.get("handover_id"), a.get("to_who"),
                                                                   a.get("kinds")),
    "prepare_ticket_update": lambda sc, ph, a: actions.prepare_ticket_update(
        sc, ph, a.get("ticket_id"), a.get("action") or "Complete", a.get("remarks") or "", a.get("new_date") or ""),
    "prepare_checklist_done": lambda sc, ph, a: actions.prepare_checklist_done(sc, ph, a.get("ids") or []),
    "prepare_delegation_update": lambda sc, ph, a: actions.prepare_delegation_update(
        sc, ph, a.get("task_id"), a.get("action") or "Complete", a.get("remarks") or "", a.get("new_date") or ""),
    "mom_tasks": lambda sc, ph, a: {"mom_tasks": actions.mom_tasks(sc, a.get("who") or "")},
    "prepare_mom_update": lambda sc, ph, a: actions.prepare_mom_update(
        sc, ph, a.get("task_ids") or [], a.get("action") or "done", a.get("new_date") or ""),
    "curing_tasks": lambda sc, ph, a: {"curing_tasks": actions.curing_tasks(sc, a.get("who") or "")},
    "prepare_curing_update": lambda sc, ph, a: actions.prepare_curing_update(
        sc, ph, a.get("task_id"), a.get("link"), a.get("completion_date") or "", a.get("curing_type") or "",
        a.get("tower_incharge") or "", a.get("start_date") or "", a.get("days")),
    "qsh_tasks": lambda sc, ph, a: {"qsh_tasks": actions.qsh_tasks(sc, a.get("who") or "")},
    "prepare_qsh_update": lambda sc, ph, a: actions.prepare_qsh_update(
        sc, ph, a.get("qsh_id"), a.get("step"), a.get("planned_date") or "", a.get("remarks") or "",
        bool(a.get("attach_last_file"))),
    "pms_tasks": lambda sc, ph, a: {"pms_tasks": actions.pms_tasks(sc, a.get("who") or "")},
    "prepare_pms_entry": lambda sc, ph, a: actions.prepare_pms_entry(sc, ph, a.get("task_id"), a.get("day"), a.get("value")),
}


# Login secrets are never data, whoever asks: columns with these names are
# blanked in every query result (personal data itself is open to full access).
_SECRET_COL = re.compile(r"pass(word|wd|_?hash)?$|^pwd|password|(^|_)otp(_|$)|secret|api_?key|salt|session_?id|"
                         r"auth_?code|reset_?code|pin_?hash|(access|refresh|auth|session|reset|api|csrf|"
                         r"remember|jwt|bearer|login|device|fcm|push)_?token", re.I)
_RANDOM = re.compile(r"^[A-Za-z0-9_\-.=+/]{24,}$")      # a bare "token" column holding a credential


def _is_secret(k, v):
    if not isinstance(k, str) or v in (None, ""):
        return False
    if _SECRET_COL.search(k):
        return True
    return k.lower() == "token" and isinstance(v, str) and bool(_RANDOM.match(v)) and not v.upper().startswith("BWMS")


def _no_personal(out):
    """PC results: other people's personal fields blanked (access.PERSONAL_COL)."""
    if isinstance(out, list):
        return [_no_personal(x) for x in out]
    if isinstance(out, dict):
        return {k: ("[personal]" if isinstance(k, str) and access.PERSONAL_COL.search(k) and v not in (None, "")
                    else _no_personal(v)) for k, v in out.items()}
    return out


def _no_secrets(out):
    if isinstance(out, list):
        return [_no_secrets(x) for x in out]
    if isinstance(out, dict):
        return {k: ("[hidden]" if _is_secret(k, v) else _no_secrets(v)) for k, v in out.items()}
    return out


def _full_view(scope):
    """A copy of a PC's scope that may run the data tools (results get blanked)."""
    import copy
    v = copy.copy(scope)
    v.personal_all = True
    return v


def _run_tool(scope, name, args, state):
    handled, out = features.run_tool(scope, state.get("phone"), name, args, state)
    if handled:
        return out
    if name == "task_status":
        return tracker.task_status(scope, args.get("ref"), args.get("kind") or "", args.get("fms") or "")
    if name == "portal_guide":
        return guide.portal_guide(args.get("topic"))
    if name == "fms_catalog":
        return {"fms": guide.fms_catalog(args.get("query") or "")}
    if name == "fms_flow":
        return guide.fms_flow(args.get("fms_key"))
    if name == "send_signed_flowchart":
        docs = guide.signed_flowchart(args.get("fms_key"), args.get("part") or "")
        room = 5 - len(state["files"])
        state["files"].extend(docs[:max(room, 0)])
        return {"queued": [d[1] for d in docs[:max(room, 0)]],
                "note": "The PDF(s) go out with your reply; say so briefly."}
    if name in _ACTIONS:
        if not state.get("phone"):
            raise tasks.ScopeError("This can only be done from WhatsApp.")
        return _ACTIONS[name](scope, state["phone"], args)
    if name == "make_pdf":
        data = pdf_report.build(args.get("title") or "Alcove report", args.get("subtitle") or "",
                                args.get("sections") or [],
                                prepared_for=f"{scope.me['name']} ({scope.me['emp_code']})")
        state["pdf"] = (data, _pdf_name(args.get("file_name"), args.get("title")))
        return {"ok": True, "file_name": state["pdf"][1], "size_bytes": len(data),
                "note": "The PDF will be sent with your reply."}
    if name == "task_attachments":
        files = attachments.task_attachments(scope, args.get("source"), args.get("task_id"), args.get("fms_db"))
        state["allowed_files"].update((f.get("portal"), f.get("path")) for f in files if f.get("path"))
        return {"files": files} if files else {"files": [], "note": "No attachment on this task."}
    if name == "chat_history":
        import chat_memory
        if not state.get("hist_key"):
            return {"found": 0, "exchanges": []}
        return chat_memory.search(state["hist_key"], args.get("query") or "", args.get("days") or 30,
                                  args.get("limit") or 20)
    if name in ("read_last_file", "read_attachment"):
        import file_reader
        if state["read"] >= 5:
            raise tasks.ScopeError("At most 5 files can be read per answer.")
        if name == "read_last_file":
            m = actions._media(state.get("phone") or "")
            if not m:
                raise tasks.ScopeError("No file from them in the last few minutes: ask them to send it again.")
            data, mime = whatsapp.download_media(m["msg"])
            fname = m.get("name") or "file"
        else:
            portal = (args.get("portal") or "intrasite").lower()
            path = (args.get("path") or "").strip()
            if portal in ("hrms", "alcove_chat") and not getattr(scope, "personal_all", False):
                raise tasks.ScopeError("HR documents and chat files are for full access only.")
            if not scope.all_access and (portal, path) not in state["allowed_files"]:
                raise tasks.ScopeError("List the task's files with task_attachments first; only those can be read.")
            data, fname, mime = attachments.fetch(portal, path)
        try:
            blocks, summary = file_reader.blocks(data, fname, mime)
        except file_reader.FileReadError as exc:
            raise tasks.ScopeError(str(exc)) from exc
        state["read"] += 1
        state["inline"].extend(blocks)
        return summary
    if name == "send_attachment":
        portal = (args.get("portal") or "intrasite").lower()
        path = (args.get("path") or "").strip()
        if portal in ("hrms", "alcove_chat") and not getattr(scope, "personal_all", False):
            raise tasks.ScopeError("HR documents and chat files are for full access only.")
        if not scope.all_access and (portal, path) not in state["allowed_files"]:
            raise tasks.ScopeError("List the task's files with task_attachments first; only those "
                                   "can be sent.")
        if len(state["files"]) >= 5:
            raise tasks.ScopeError("At most 5 files per answer.")
        data, fname, mime = attachments.fetch(portal, path)
        state["files"].append((data, fname, mime))
        return {"ok": True, "file_name": fname, "size_bytes": len(data),
                "note": "The file will be sent with your reply."}
    if name == "employee_record":
        rows = tasks.employee_record(args.get("who"))
        if not (getattr(scope, "personal_all", False) or getattr(scope, "is_hr", False)):
            mine = {scope.me["emp_code"], *scope.me.get("aliases", [])}
            if any(str(r.get("Emp_Code") or "").strip().upper() not in mine for r in rows):
                raise tasks.ScopeError("You can see your own record only; other people's personal "
                                       "details are for full access and HR.")
        return _no_secrets(rows)
    if name == "bwms_attachments":
        if not scope.all_access:            # never offered, but never trusted either
            raise tasks.ScopeError("This needs full access.")
        return bwms_client.attachments(args.get("ref"))
    if name == "bwms_bills":                # bill status: anyone (owner, 24-Dec-2026)
        return bwms_client.bills(**{k: v for k, v in args.items() if v not in (None, "")})
    if name in _FULL_MCP:
        if not scope.all_access:            # never offered, but never trusted either
            raise tasks.ScopeError("This needs full access.")
        a = dict(args)
        if not scope.personal_all:
            # PCs: HR and private-chat data stay closed; personal columns are blanked below.
            if access.PERSONAL_DB.search(" ".join(str(a.get(k) or "") for k in ("sql", "database", "pattern", "table"))):
                raise tasks.ScopeError("HR and chat data are not open to Process Coordinators.")
            return _no_personal(_run_tool(_full_view(scope), name, a, state))
        if name in ("data_query", "highrise_query"):
            a["limit"] = min(int(a.get("limit") or 200), 2000)
            a["format"] = "json"
        if name.startswith("highrise_"):
            return _no_secrets(highrise_direct.call(_FULL_MCP[name], a))
        try:
            return _no_secrets(mcp_client.call_tool(_FULL_MCP[name], a))
        except mcp_client.NotConnected:
            # MCP down or its token refused: the same read-only question over
            # direct MySQL when the bot has it (db_direct: READ ONLY session).
            if not db_direct.configured():
                raise
            return _no_secrets(_direct_data(name, a))
    if name == "get_fms_pending":
        return tasks.get_fms_pending(scope, who=args.get("who") or "me")
    if name == "get_em_score":
        return tasks.get_em_score(scope, who=args.get("who") or "me", weeks=args.get("weeks") or 1)
    if name == "get_tasks":
        return tasks.get_tasks(scope, who=args.get("who") or "me", period=args.get("period") or "today",
                               status=args.get("status") or "all", source=args.get("source") or "all",
                               date_from=args.get("date_from"), date_to=args.get("date_to"))
    if name == "list_people":
        return {"people": tasks.team(scope)}
    raise ValueError(f"unknown tool {name}")


INVOKED_NOTE = ("The asker addressed you directly with the {tag} tag, so you must reply (never "
                "stay_silent). If the message is not about their work, say briefly and politely, "
                "in their language, that you answer questions about their tasks, with one example that "
                "starts with {tag} (e.g. \"{tag} aaj ka pending kya hai?\").")


# Analysis questions get more thinking (config.ANALYTICS_EFFORT); a data query
# mid-answer raises it too (see the loop).
_ANALYTIC_RE = re.compile(
    r"\b(analy[sz]|report|trend|compar|why|bottleneck|perform|mis\b|summary|breakup|break-up|"
    r"breakdown|insight|top|worst|best|best|ratio|percent|%|growth|forecast|month[- ]?wise|"
    r"week[- ]?wise|project[- ]?wise|department[- ]?wise|source[- ]?wise|how many|kotogulo|kitne)", re.I)
RESULT_MAX = 60000


def _clip(text):
    if len(text) <= RESULT_MAX:
        return text
    return (text[:RESULT_MAX] + f' ... [TRUNCATED: {len(text) - RESULT_MAX} more characters not shown. '
            'Aggregate in SQL (GROUP BY / COUNT / SUM) or narrow the query instead of reading raw rows.]')


def answer(scope, message_text, history, was_voice=False, invoked=False, phone=None, pending=None,
           handovers=None, has_file=False, lang_pref=None, group=None, hist_key=None, notes=""):
    """Runs the tool loop. Returns an Answer (possibly silent)."""
    me = scope.me
    t_now = tasks.now()
    context = (
        f"Asker: {me['name']} ({me['emp_code']}), {me.get('designation') or ''}, "
        f"{me.get('department') or ''}. Role: {scope.role}. People they may ask about: "
        f"{'anyone' if scope.all_access else len(scope.codes)}. "
        f"Now: {t_now:%A %d %b %Y, %H:%M} (Kolkata). "
        f"The question arrived as a {'voice note (transcript below)' if was_voice else 'text message'}."
        + (" " + INVOKED_NOTE.format(tag=config.TRIGGER_TAG) if invoked else "")
        + (f" Waiting for their YES/NO on: {pending['summary']!r}." if pending else "")
        + (f" Leave handovers waiting for THIS person's answer as HOD: {json.dumps(handovers)}." if handovers else "")
        + (" They have sent a file on WhatsApp in the last few minutes: read_last_file opens it; "
           "attach_last_file attaches it to a portal action." if has_file else "")
        + (f" What you remember about this person from earlier chats (your own notes; use them, "
           f"don't repeat them back): {notes}" if notes else "")
        + (f" GROUP CHAT: this came from the WhatsApp group {group.get('name')!r} where they tagged you; "
           "every member reads your reply. Answer what is fine for the whole group (project status, a "
           "task's status, how-to, counts). Anyone's personal task list, scores, performance or HR-like "
           "detail: reply with private=true (it goes to the asker's own chat). Nothing can be saved or "
           "changed from a group: for that ask them to message you directly. Keep group replies short."
           if group else "")
        + ({"bn": " They asked to be answered in Bengali: reply in Bengali (Benglish in English letters "
                  "if they write in English letters, else Bengali script), even if this message is in English.",
            "hi": " They asked to be answered in Hindi: reply in Hindi (Hinglish in English letters if they "
                  "write in English letters, else Devanagari), even if this message is in English.",
            "en": " They asked to be answered in English: reply in English."}.get(lang_pref, ""))
    )
    messages = list(history) + [{"role": "user", "content": f"[{context}]\n\n{message_text}"}]
    tools = tools_for(scope)
    if group:                    # no confirmed changes from a group chat
        tools = [t for t in tools if "prepare" not in t["name"]]
    state = {"pdf": None, "files": [], "allowed_files": set(), "phone": phone, "inline": [], "read": 0,
             "hist_key": hist_key or phone}

    def done(ans):
        if not ans.silent:
            ans.pdf = state["pdf"]
            ans.files = state["files"]
        return ans

    effort = spend.effort(config.ANALYTICS_EFFORT, analytic=True) if _ANALYTIC_RE.search(message_text or "") \
        else spend.effort(config.CLAUDE_EFFORT)
    for step in range(MAX_STEPS):
        resp = _call(
            model=config.CLAUDE_MODEL,
            max_tokens=MAX_OUT_TOKENS,
            # Tools + system prompt (~40k tokens) cached for an hour and shared by
            # every question; the 5-minute cache below covers one answer's steps.
            system=[{"type": "text", "text": _system(), "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            tools=tools,
            messages=messages,
            output_config={"effort": effort},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if resp.stop_reason == "refusal":
            if invoked:
                return done(Answer(text="Sorry, I can't help with that. Ask me about your tasks, "
                                        "e.g. \"what is pending today?\""))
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
                    "content": "Not allowed: the asker used the trigger tag, so call reply with a short, "
                               "polite answer in their language."}]})
                continue
            inp = final.input or {}
            text = (inp.get("text") or "").strip()
            if not text:
                return Answer(silent=True, reason="empty reply")
            lang = inp.get("language") if inp.get("language") in LANGS else "en"
            ans = Answer(text=text, language=lang,
                         spoken_text=(inp.get("spoken_text") or "").strip() or None)
            ans.private = bool(group and inp.get("private"))
            return done(ans)

        if not calls and resp.stop_reason == "max_tokens":
            # Thought until the output limit without answering: ask for the answer now.
            messages.append({"role": "assistant", "content": resp.content})
            messages.append({"role": "user", "content": [{"type": "text", "text": (
                "You ran out of room. Call reply NOW with what you have, briefly, in the asker's language.")}]})
            continue
        if not calls:
            # Ended in plain text without calling reply: use that text.
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            return done(Answer(text=text)) if text else Answer(silent=True, reason="no answer")

        messages.append({"role": "assistant", "content": resp.content})
        if any(c.name in _FULL_MCP or c.name.startswith(("insight_", "export_", "budget_", "vendor_", "project_"))
               for c in calls):
            effort = spend.effort(config.ANALYTICS_EFFORT, analytic=True)   # it turned into an analysis
        def one(c):
            try:
                out = _run_tool(scope, c.name, c.input or {}, state)
                return ({"type": "tool_result", "tool_use_id": c.id,
                                "content": _clip(json.dumps(out, default=str, ensure_ascii=False))})
            except (tasks.ScopeError, mcp_client.MCPError, attachments.AttachmentError,
                    writes.WriteError, db_direct.DirectDBError, highrise_direct.HighRiseError,
                    bwms_client.BWMSError) as exc:
                return ({"type": "tool_result", "tool_use_id": c.id, "is_error": True,
                                "content": str(exc)})
            except Exception as exc:  # noqa: BLE001 - the model explains the failure
                if exc.__class__.__name__ == "NotConnected":
                    # One source down must not sink the answer: the model goes on
                    # with direct MySQL / HighRise and says what it could not read.
                    return ({"type": "tool_result", "tool_use_id": c.id, "is_error": True,
                                    "content": "The MCP data server is not connected just now; use the "
                                               "other sources (direct data, HighRise) and say what you "
                                               "could not check."})
                log.exception("tool %s failed", c.name)
                return ({"type": "tool_result", "tool_use_id": c.id, "is_error": True,
                                "content": f"The task system could not be read just now ({str(exc)[:200]})."})
        # Independent lookups run at the same time (a slow source no longer
        # holds up the others); anything that prepares a change stays in order.
        if len(calls) > 1 and not any(c.name.startswith("prepare") for c in calls):
            with ThreadPoolExecutor(max_workers=min(4, len(calls))) as pool:
                results = list(pool.map(one, calls))
        else:
            results = [one(c) for c in calls]
        if step >= WRAP_UP_AT:
            # Running out of rounds: answer with what is known so far rather
            # than go silent (owner, 09-Dec-2026: "silent, too many steps").
            results.append({"type": "text", "text": (
                "No more lookups: call reply NOW with what you have found so far, in the asker's "
                "language. Say briefly what you could not check and how they can ask for it.")})
        if state["inline"]:      # files read this round: shown right after the tool results
            results.extend(state["inline"])
            state["inline"] = []
        messages.append({"role": "user", "content": results})

    log.warning("tool loop hit %d steps without a reply", MAX_STEPS)
    return done(Answer(text=STEP_LIMIT_MSG))
