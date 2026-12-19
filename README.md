# Executive Assistant: WhatsApp task bot

Colleagues message the linked WhatsApp number (Phone ID
`aca8b29d-5cce-4aaf-b84d-281dbafb0ff5`, product `emp-ar002251`) and ask about
their work tasks, by text or voice note. They can write in English, Hindi,
Bengali, Hinglish or Benglish. The bot reads the task systems live and answers
in the same language and script. A voice question also gets a voice answer.

Example questions:

* "what is pending for me today?"
* "aaj mera kya kya kaam baki hai?"
* "amar ei soptaher delayed kaj gulo bolo"
* "আমার টিমের overdue কাজ"
* "Sourav ka kal ka checklist"

## Which messages it answers

There's no trigger tag (owner's decision, 03-Dec-2026). Every private text
or voice message from an **active employee's** number reaches the bot, and
Claude decides:

* **About their work** (tasks, FMS, EM score, attachments, reports): it
  answers.
* **Anything else** (personal chat, greetings, forwards, requests meant for
  you): it stays silent, so you reply yourself.

Numbers not in Employee_Master, inactive employees and groups are ignored
before anything reaches a model.

To bring a tag back, set `TRIGGER_TAG` (e.g. `#Alcove`). Then only tagged
texts are considered, voice notes only for `VOICE_AFTER_TAG_MIN` minutes
after a tagged text, and every tagged message gets a reply.

## Who sees what

Access follows the EM Report (`access.py`, copied from `New Intrasite V2/APP.py`).

* **The asker is identified by their WhatsApp number only.** The bot matches
  the number to one employee in `Employee_Master` (`Whatsapp`, else
  `Contact_number`), or to an override set on the dashboard. Nothing the
  person writes can change who they are.
* **Numbers not in `Employee_Master`, and INACTIVE employees, are ignored**:
  no reply, even with the tag.
* **Groups are never answered**, even with the tag.

| Who | Sees | Tools |
|---|---|---|
| Full access: AR000623, AR000773, AR002251, AR002252, AR000979, AR002219, AR001982, AR002183 (Pamela Nath); `FULL_ACCESS_CODES`, `ADMIN_PHONES` | Every employee and every source | Everything below, plus read-only SQL over every intrasite schema (incl. **logging** and **Sales Booking**, Process Sheet, FMS flow and annexure, quality) and the **HighRise ERP**, through alcove_mcp_server; any portal attachment |
| EA (Heena Khan, Amrita Mohanty, Divya Iyer, Jhuma Saha) | Self, their director's codes and the director's doers | Scoped tools |
| Reporting doer | Self and their doers (`Reporting_DOER_id`) | Scoped tools |
| HOD | Self and their team (`HOD_ID`) | Scoped tools |
| Everyone else | Self | Scoped tools |

Scoped tools: tasks (Checklist, Delegation, Tickets), FMS pending steps, the
weekly EM (WND) score, attachments of those tasks, and PDF reports. Logging
and Sales Booking are reachable only through the full-access tools, which are
not even offered to anyone else.

## What it reads

| Source | Table | Rule |
|---|---|---|
| Checklist | `alcove_checklist.checklist_data` | `Action` is `On Time` or `Delayed`. Empty means not done. |
| Delegation | `alcovedb_2024.delegation_tasks` | Uses the latest row per `task_id`; `Cancel` rows are dropped. Planned date is the latest of the 1st, 2nd and 3rd target dates. A revised task counts as delayed. |
| Support tickets | `alcovedb_2024.support_tickets` | Counted against the solver. Late means late against the current agreed date. |
| FMS pending | `<each FMS schema>.tasks` | The Master Pending dashboard's rules: status Pending, not Completed / Estimation / STOP, `is_view = 1`, due from 1 Apr 2026. FMS schemas are found once an hour. |
| EM score | the three above, per finished Mon–Sun week | WND % = −(pending ÷ total), on-time % = −(delayed ÷ done); a score entered in `em_report_score` is shown too. The official EM Report also adds FMS, MOM, PMS and Group D. |

### Attachments and PDFs

* **Portal attachments** are read straight from each portal's S3 bucket
  (`attachments.py`). The portals are Intrasite, Milaap, Construction ERP,
  Document Control and Exec, set by `ATTACH_PORTALS` and `<PORTAL>_S3_BUCKET` /
  `_S3_PREFIX` / `_AWS_REGION` / `_AWS_ACCESS_KEY_ID` / `_AWS_SECRET_ACCESS_KEY`.
* **Who can get which files:** scoped askers get only the files of a task
  they may see. Full access can get any file. Files over 15 MB are not sent.
* **Buckets left out by default:** HRMS (KYC and pay documents) and Alcove
  Chat (private chats).
* **PDF reports:** the bot can turn any answer into an Alcove-branded A4 PDF
  (`pdf_report.py`) and send it as a WhatsApp document. The PDF text is in
  English.

### Two data paths

| | When | How |
|---|---|---|
| Direct MySQL | `MYSQL_*` is set and the database accepts this machine | Every session is forced read-only, only one `SELECT` is allowed per call, and each statement has a 20 s limit. |
| alcove_mcp_server | Otherwise, or `DATA_SOURCE=mcp` | With `MCP_TOKEN` set: a static token for `MCP_EXPECTED_EMAIL` (principal `tathagata`), so there's no sign-in and an MCP restart doesn't disconnect the bot. Without it: signed in once as `MCP_EXPECTED_EMAIL` (OAuth). Every query is audited on the MCP server. |

`DATA_SOURCE=auto` (the default) tries MySQL first and falls back to the MCP
server for a minute whenever MySQL can't be reached. The `twcapp` login is
only accepted from the app servers, so on a laptop the bot uses the MCP
server.

### AI models

* **Claude** (`claude-opus-5-5`) reads the question, calls the task tools and
  writes the answer. Effort is `CLAUDE_EFFORT` for chat and `ANALYTICS_EFFORT`
  for analysis and reports (code defaults low / high; the deploy sets max).
  Turns stream with room for 64k output tokens, and answers have no length
  cap: long ones go out as numbered WhatsApp parts. Fast mode is on
  (`CLAUDE_SPEED=fast`) and falls back to standard speed by itself.
  Server-side refusal fallback is on.
* **OpenAI** handles voice notes only:
  * speech-to-text with `gpt-4o-transcribe`, which handles code-mixed speech
  * the spoken reply, with `gpt-4o-mini-tts` as an Ogg/Opus voice note

## Doing things (writes)

Besides answering, the bot can create records. Every write follows the same
two steps: the bot shows a summary of exactly what it will save, and only a
plain "yes" (haan / ha ji / hyan / ok / yes please…) saves it. "No" cancels.
The model never writes: it only prepares; `actions.execute` runs a fixed,
code-defined statement after the yes. A prepared action expires after
`CONFIRM_TTL_MIN` minutes (30).

| Feature | Who | What happens |
|---|---|---|
| Employee directory | everyone | Name, code, designation, department, office contact of any active employee. Personal fields (DOB, personal phone/email, address, salary, KYC, emergency contacts) are never shown. |
| Delegation | EAs / Reporting Director for their doers, HODs for their team, full access for anyone | Row in `delegation_tasks` (`DEL-YYYYMMDD-NNNN`), same as `/new_delegation`; the doer gets a WhatsApp. Due date must be a future working day. |
| Support ticket | everyone | Through Intrasite's `/api/support_ticket/create` (`ST_API_KEY`), to any active solver, due tomorrow or later. |
| FMS raise | anyone the FMS allows to raise | The bot asks for the FMS's own required fields, then runs the FMS Engine's `fms_raise`. Files sent on WhatsApp become attachments. The first doer is notified. |
| FMS submit | the step's doer; full access for any step | Lists the step's decisions and fields, then runs `fms_submit` (branches, next doer, deadlines, audit as on the portal). The next doer is notified. |
| Leave | everyone | Checked with HRMS People's own rules (`policy.py`), written to HRMS (`leave_request`, days, approval, encumbered balance, notification) and mirrored to Intrasite `leave_applications`. Goes to the reporting manager / HOD for approval. |
| Support ticket close / cancel / extend | close: raiser or solver; cancel / extend: solver or their HOD; full access: any | Same writes as the portal's `/close_ticket` and ticket API (status, times, `ticket_extension_history`); raiser and solver are told. |
| Checklist done | the item's doer (as on the portal); full access: anyone's | `checklist_data` actual date, On Time / Delayed and delay, `done_by`. Several at once. |
| Delegation complete / revise | own or team's; full access: anyone's | The portal's `/api/delegation_update` statements: complete, or revise into the 2nd/3rd slot in the same week, or shift to a new row, with `delegation_task_history`. |
| MOM | the action item's doer; full access: anyone's | `mom.tasks` status `done` + `actual_done_time`, or a new revision date. |
| PMS daily actual | the task's owner (`emp_id`); full access: anyone's | Fills day 1-7 of `PMS_PHE_2025_2026.First_Entry_From` and recomputes total and balance. A passed, never-filled day stays locked, except for the portal's PMS exception IDs. |
| Process Sheet: Curing | supervisor; full access and the curing all-data users: any | Link 1 completion (type, tower in-charge), link 2 curing start, link 3 daily days. |
| Process Sheet: QSH | tower in-charge or raiser; full access and QSH admins: any | Planned date → actual remarks → closure photos sent on WhatsApp (stored under `static/uploads/qsh/`) → Upload Done. Final approval stays on the portal. |
| Process Change raise | everyone | FMS-type request with the WhatsApp file as the supporting document and the **Project** (required, from the form's own list: ALL PROJECTS or an FMS project), same INSERT as the portal. |
| Exit transfer | full access | The portal's `transfer_employee_tasks.plan()`: every open task in every database, including open checklist rows and the recurring checklist items, and the login. The leaver's team (people whose HOD / Reporting Doer they are) is always listed; with `move_reportees` the receiver takes them over. |
| Leave handover | HOD of the applicant | After a leave is applied, the HOD gets a WhatsApp listing the applicant's open checklist items in the leave window, open delegations due before the leave ends and open tickets they solve. The HOD replies with who takes over (or "skip"); after their yes the items move and both people are told. FMS steps are not moved. |

Writes need the deployed bot (MySQL reachable with `MYSQL_*`); on a laptop the
bot says creating records is not available. `WRITES_ENABLED=0` turns all
writes off. The FMS Engine and HRMS policy run in-process from `vendor/`;
refresh them with `tools/sync_vendor.sh` after those portals change
(`vendor/SOURCE_COMMIT` records the source commit).

## Following up on people's work

* **Process Change progress.** "Where is my process change 1065" gives the
  stage timeline: the director's decision with remark, being changed in the FMS
  (the `[PC-<id>]` delegation), FMS version published, signed flowchart &
  annexure attached (`fms_signed_copy.pc_task_id`), completed (the delegation is
  done). With `PC_STATUS_WA=1` (default off) the job `pc_status_wa` checks every
  10 minutes and sends the requester one short WhatsApp per new stage (requests
  from 1-Dec-2026; nothing for history on the first run; at most 40 a run).
* **Replies to notices.** When someone replies to a portal notice (FMS step,
  delegation, ticket, Sign Desk, Process Change, MOM, the morning checklist),
  `notice_reply_lookup` reads the task reference out of the quoted text in code,
  finds the task and names the matching step: "done" completes / submits, "more
  time" revises / extends, "ok" / "noted" gets no reply. Nothing changes until
  the person replies YES.
* **Questions the bot can't answer** become a support ticket (owner,
  19-Dec-2026): `prepare_unknown_ticket` drafts a ticket raised by the asker on
  `UNKNOWN_TICKET_SOLVER` (default AR002251), due the next day 18:00, with the
  asker's words and why the bot couldn't help; YES raises it. Not offered to the
  owner. `UNKNOWN_TICKET=0` turns it off.

## Scheduled messages (opt-in)

Each is off until its flag is set to `1`. They go out with normal priority
(after the bot's answers), once per person per day, and only read data: a
reply goes through the same summary + YES as any other change.

**My Day** (`features/my_day.py`), Mon–Sat from 09:15 IST. One WhatsApp per
person with everything pending today: checklist items due today, open
delegations due today or overdue, tickets they solve that are due or overdue,
FMS / MOM steps due today or overdue (the Master Pending list), and Sign Desk
files waiting for them. Overdue first, then by time, numbered
(`3. 15:00 PO approval (FMS Purchase)`). A reply like "done 1 3" or "need more
time on 2 till 22 Dec" is mapped to the numbers by `my_day_reply`, which
stages the existing change (checklist done, delegation complete / revise,
ticket close / extend, FMS step submit, MOM done / revise); only one change
waits for YES at a time, so the rest follow after it. "DONE ALL" still marks
today's checklist.
With `CHECKLIST_NUDGE` also on, My Day replaces the 09:30 checklist nudge for
everyone it reaches (the nudge waits until My Day has run and skips those
numbers); people outside My Day's audience still get the nudge.

| Env | Meaning |
|---|---|
| `MY_DAY=1` | turn it on |
| `MY_DAY_CODES` | pilot allow-list of employee codes (comma-separated) |
| `MY_DAY_AUDIENCE` | `users` (default: messaged the bot in the last 30 days) or `all` |
| `MY_DAY_MAX` | at most this many messages a day (default 300) |

**Sign Desk morning list with links** (`features/sign_desk.py`, job
`signdesk_reminder`), Mon–Sat 10:00 IST. With `SIGNDESK_MORNING_LINKS=1`:

* each signer (Reporting Doer) gets every file waiting for his signature, each
  with a fresh private "view & sign" link: a `sign_desk_wa_link` row on his
  number, 72 hours, only the token's hash stored, as the portal's
  `_whatsapp_signer` creates it;
* his EA gets a copy with **her own** link rows (`detail` "EA copy to …"),
  plus the files waiting for her review. The EA is the request's reviewing EA,
  else the first EA mapped to the signer, and only an EA mapped to that signer
  (the links sign as the director). No one else ever gets a link.

Links need write access (the deployed bot); without it the plain list goes.
`SIGNDESK_REMINDER=1` alone keeps the old plain list (references + portal link).

**Mid-week EM preview** (`features/em_weekly.py`, job `em_midweek_wa`),
Wednesday 17:00 IST: "Your EM score so far this week: X% (WND) / Y% on-time",
from tasks due Monday to today with the same approximation as the Saturday EM
message (Checklist, Delegation, Support Tickets; a (-)Score entered by
management replaces it), and the tasks still due before Sunday. People with
nothing this week get no message.

| Env | Meaning |
|---|---|
| `EM_MIDWEEK=1` | turn it on |
| `EM_MIDWEEK_CODES` | pilot allow-list |
| `EM_MIDWEEK_AUDIENCE` | `users` (default) or `all` |
| `EM_MIDWEEK_MAX` | at most this many messages (default 300) |

## Setup

1. **WhatsApp API key.** In the gateway portal
   (`https://togetherwecan.alcoverealty.in/whatsapp`), go to **API keys**
   and create a new key for this phone. Give it `messages:read`,
   `messages:send` and `media:read`. Put it in `.env` as `WA_TOKEN`.
2. **Keys.** `.env` already has the Phone ID, Product ID, the Claude key
   and `SECRET_KEY`/`ADMIN_PASSWORD`. Set `OPENAI_API_KEY` to a working key
   if you want voice notes.
3. **Install and run:**

   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   .venv/bin/python app.py          # http://localhost:8095
   ```

4. **Connect the data.** Open the dashboard, sign in with `ADMIN_PASSWORD`,
   and press **Connect**. Sign in as `analytics3@alcoverealty.in` with the
   emailed code. You can skip this step if direct MySQL works from the
   machine the bot runs on.
5. **Check:**
   * `python cli.py check` checks the settings and both data sources.
   * `python cli.py schema` confirms every column the bot reads still exists.
   * `python cli.py vendor` says whether `vendor/` is behind the portal code
     (also part of `check`); then run `tools/sync_vendor.sh`.
   * The dashboard's **Test** page asks a question as any phone number
     without sending anything.

**One number for everything.** Since 18-Dec-2026 every portal's WhatsApp
notices (FMS steps, delegations, tickets, Sign Desk links...) also go out from
this number. So:

* the bot's answers and owner alerts are sent with `"priority": "high"`, which
  the gateway (`sql/003_outbox_priority.sql`) sends before queued notices;
* the send-queue alert fires only above `BOT_HEALTH_QUEUE_MAX` (200) waiting or
  `BOT_HEALTH_QUEUE_AGE_MIN` (15) minutes;
* replies to a notice reach the bot: a bare "ok" gets no answer, "done" / "need
  more time" gets the matching step offered, still confirmed with a yes.

Inbound messages are **polled** by default (`WA_INBOUND_MODE=poll`), so no
public URL is needed. For webhooks:

* set `WA_INBOUND_MODE=webhook`
* register `PUBLIC_BASE_URL/wa/webhook` with
  `POST /v1/webhooks` (`eventTypes: ["message.received"]`)
* put the returned `secret` in `WA_WEBHOOK_SECRET`

Production: `gunicorn -w 1 --threads 8 -b 127.0.0.1:8095 app:app` behind
Caddy with `COOKIE_SECURE=1`.

### On the Employee Deploy Platform (`/p/systemsea`)

The app is served at `https://employees.alcoverealty.in/p/systemsea/`.

**How the app handles the prefix.** Caddy strips `/p/systemsea` before the
request reaches the app. It sends `X-Forwarded-Prefix` and adds the prefix
back onto every redirect. The platform also sets `SCRIPT_NAME`, which made
gunicorn reject requests ("Request path '/' does not start with SCRIPT_NAME").
The app now handles all of this itself (`config.BASE_PATH`,
`app.PrefixMiddleware`):

* it removes `SCRIPT_NAME` from the environment
* page links carry the prefix
* redirects leave the app without it, so Caddy adds it once

**Platform project settings:**

* **Environment variables.** `.env` is not in git, so add every key from
  `.env` to the project's settings, with `COOKIE_SECURE=1`. The MCP sign-in
  returns to `https://employees.alcoverealty.in/p/systemsea/mcp/callback`,
  built from the request, so `PUBLIC_BASE_URL` isn't needed.
* **Persistent storage.** Turn it on, so `DATA_DIR` keeps the MCP sign-in,
  the WhatsApp cursor and the message log across redeploys. Without it, every
  deploy needs **Connect** again.
* **Single poller.** The platform starts gunicorn with 2 workers; a file lock
  makes sure only one of them polls WhatsApp.

## Files

| File | Job |
|---|---|
| `app.py` | Flask dashboard, MCP connect, test console, phone overrides, webhook |
| `worker.py` | Gateway event poller (cursor stored; one per machine) |
| `bot.py` | One message → identify → transcribe → answer → send |
| `assistant.py` | Claude tool loop, language and silence rules |
| `tasks.py` | Identity, scope, task / FMS / EM queries |
| `access.py` | Access tiers: full-access list, directors and EAs |
| `actions.py` | Directory, delegation, ticket, FMS raise/submit, leave, handover: prepare → confirm → execute |
| `writes.py` | The only writable MySQL connection; loads the vendored FMS Engine and HRMS policy |
| `vendor/`, `tools/sync_vendor.sh` | Copies of the portals' FMS Engine and HRMS leave rules |
| `attachments.py` | Portal files from S3, with the task-scope check |
| `pdf_report.py` | Branded PDF reports (fonts in `fonts/`) |
| `db_direct.py` | Read-only MySQL |
| `mcp_client.py` | alcove_mcp_server OAuth + MCP calls |
| `whatsapp.py` | Gateway v1 client |
| `voice.py` | Speech-to-text and text-to-speech |
| `store.py` | SQLite state (`state/assistant.db`): cursor, encrypted MCP token, log, history |
| `cli.py` | `check`, `schema`, `whois`, `ask` |
