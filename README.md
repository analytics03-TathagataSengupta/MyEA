# Executive Assistant: WhatsApp task bot

Colleagues message the linked WhatsApp number (Phone ID
`55d6f772-8c4a-4cf5-9473-d796e662c0eb`, product `emp-ar002251`) and ask about
their work tasks, by text or voice note. They can write in English, Hindi,
Bengali, Hinglish or Benglish. The bot reads the task systems live and answers
in the same language and script. A voice question also gets a voice answer.

Example questions:

* "what is pending for me today?"
* "aaj mera kya kya kaam baki hai?"
* "amar ei soptaher delayed kaj gulo bolo"
* "আমার টিমের overdue কাজ"
* "Sourav ka kal ka checklist"

## The trigger: `#Alcove`

The bot only looks at text messages containing **`#Alcove`** (any case,
anywhere in the message), for example `#Alcove aaj mera kya pending hai?`.
Every other message on the number is your own chat. The bot doesn't answer
it, doesn't log it, and never sends it to an AI model. A voice note can't
carry a tag, so one is accepted only within `VOICE_AFTER_TAG_MIN` minutes
(default 5) after the same person sent a tagged text; set it to `0` to turn
voice notes off.

The asker addressed the bot directly, so a tagged message always gets a
reply:

* **Not about tasks:** a short note on what the bot can do.
* **Unknown number:** "not linked to an employee".
* **Data not connected:** "try later".

Change the tag with `TRIGGER_TAG`.

## Who sees what

* **The asker is identified by their WhatsApp number only.** The bot matches
  the number to one active employee in `Employee_Master` (`Whatsapp`, else
  `Contact_number`), or to an override set on the dashboard. Nothing the
  person writes can change who they are.
* **Each asker sees only themselves and the people reporting to them.**
  "Reporting to them" follows `HOD_ID` and `Reporting_DOER_id`, up to 5
  levels down. This is the same walk the MCP server uses
  (`alcove_mcp_server/db.py: visible_emp_codes`). Phones listed in
  `ADMIN_PHONES` can ask about anyone.
* **Groups are never answered**, even with the tag.

## What it reads

The three core sources of the EM Report, with the definitions used in
`New Intrasite V2/APP.py`:

| Source | Table | Done / late rule |
|---|---|---|
| Checklist | `alcove_checklist.checklist_data` | `Action` is `On Time` or `Delayed`. Empty means not done. |
| Delegation | `alcovedb_2024.delegation_tasks` | Uses the latest row per `task_id`; `Cancel` rows are dropped. Planned date is the latest of the 1st, 2nd and 3rd target dates. A revised task counts as delayed. |
| Support tickets | `alcovedb_2024.support_tickets` | Counted against the solver. Late means late against the current agreed date. |

FMS workflow steps aren't covered. Mirroring the EM Report's FMS discovery
would mean about 40 schema queries per question; the bot sends people to the
EM Report or the Master Pending Dashboard for those instead.

### Two data paths

| | When | How |
|---|---|---|
| Direct MySQL | `MYSQL_*` is set and the database accepts this machine | Every session is forced read-only, only one `SELECT` is allowed per call, and each statement has a 20 s limit. |
| alcove_mcp_server | Otherwise, or `DATA_SOURCE=mcp` | Signed in once as `MCP_EXPECTED_EMAIL` (executive role). Every query is audited on the MCP server. |

`DATA_SOURCE=auto` (the default) tries MySQL first and falls back to the MCP
server for a minute whenever MySQL can't be reached. The `twcapp` login is
only accepted from the app servers, so on a laptop the bot uses the MCP
server.

### AI models

* **Claude** (`claude-opus-5-5`, low effort) reads the question, calls the
  task tools and writes the answer. Server-side refusal fallback is on.
* **OpenAI** handles voice notes only:
  * speech-to-text with `gpt-4o-transcribe`, which handles code-mixed speech
  * the spoken reply, with `gpt-4o-mini-tts` as an Ogg/Opus voice note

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
   * The dashboard's **Test** page asks a question as any phone number
     without sending anything.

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
| `tasks.py` | Identity, scope and the task queries |
| `db_direct.py` | Read-only MySQL |
| `mcp_client.py` | alcove_mcp_server OAuth + MCP calls |
| `whatsapp.py` | Gateway v1 client |
| `voice.py` | Speech-to-text and text-to-speech |
| `store.py` | SQLite state (`state/assistant.db`): cursor, encrypted MCP token, log, history |
| `cli.py` | `check`, `schema`, `whois`, `ask` |
