"""
Executive Assistant: Flask front end for the WhatsApp task bot.

  /                 dashboard: connection status, recent messages, test box
  /login, /logout   one admin password (ADMIN_PASSWORD)
  /mcp/connect      sign the bot in to alcove_mcp_server (emailed code)
  /mcp/callback     OAuth return
  /mcp/disconnect
  /test             ask a question as any phone number; nothing is sent
  /overrides        phone → employee code corrections
  /wa/webhook       gateway webhook (WA_INBOUND_MODE=webhook)
  /healthz          200 when the app is up

Run locally:  python app.py         Production:  gunicorn -w 1 --threads 8 app:app
"""

import hmac
import json
import logging
import re
import threading
import time
from datetime import datetime
from functools import wraps

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request, session,
                   url_for)

import bot
import config
import db_direct
import mcp_client
import store
import tasks
import whatsapp
import worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = Flask(__name__)
app.secret_key = config.SECRET_KEY or "dev-only-not-secret"
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=config.COOKIE_SECURE)


@app.template_filter("ts")
def _ts(v):
    try:
        return datetime.fromtimestamp(float(v)).strftime("%d %b %H:%M:%S")
    except (TypeError, ValueError):
        return "—"


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not session.get("admin"):
            return redirect(url_for("login", next=request.path))
        return fn(*a, **kw)
    return wrapper


def _csrf_ok():
    return hmac.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x"))


@app.before_request
def _csrf_token():
    if "csrf" not in session:
        import secrets
        session["csrf"] = secrets.token_urlsafe(24)


# ── auth ────────────────────────────────────────────────────────────────────
_fails = {}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        recent = [t for t in _fails.get(ip, []) if t > time.time() - 900]
        if len(recent) >= 5:
            flash("Too many attempts. Try again in 15 minutes.", "error")
            return render_template("login.html"), 429
        if config.ADMIN_PASSWORD and hmac.compare_digest(request.form.get("password", ""),
                                                         config.ADMIN_PASSWORD):
            session.clear()
            session["admin"] = True
            nxt = request.args.get("next") or "/"
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
        _fails[ip] = recent + [time.time()]
        flash("Wrong password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ── dashboard ───────────────────────────────────────────────────────────────
def _wa_status():
    if not config.WA_TOKEN:
        return {"ok": False, "detail": "No API key yet (WA_TOKEN)."}
    try:
        n = whatsapp.number_status()
        ok = n.get("status") == "active" and n.get("connected", True)
        return {"ok": ok, "detail": f"{n.get('phone') or ''} · {n.get('status')}"
                                     f"{' · connected' if n.get('connected') else ' · not connected'}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": str(exc)[:200]}


@app.route("/")
@login_required
def dashboard():
    mysql_ok, mysql_detail = db_direct.ping() if db_direct.configured() else (False, "not configured")
    return render_template(
        "dashboard.html",
        problems=config.problems(),
        wa=_wa_status(),
        poller=worker.status(),
        mode=config.WA_INBOUND_MODE,
        mcp=mcp_client.connection(),
        mcp_expected=config.MCP_EXPECTED_EMAIL,
        mysql={"ok": mysql_ok, "detail": mysql_detail},
        source=tasks.data_source_label(),
        counts=store.counts_since(86400),
        messages=store.recent_messages(60),
        cfg=config,
    )


# ── MCP connection ──────────────────────────────────────────────────────────
@app.route("/mcp/connect", methods=["POST"])
@login_required
def mcp_connect():
    if not _csrf_ok():
        abort(400)
    try:
        url, flow = mcp_client.begin_connect()
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not reach the Alcove data server: {exc}", "error")
        return redirect(url_for("dashboard"))
    session["mcp_flow"] = flow
    return redirect(url)


@app.route("/mcp/callback")
@login_required
def mcp_callback():
    flow = session.pop("mcp_flow", None)
    if not flow or request.args.get("state") != flow.get("state"):
        flash("The sign-in expired or did not match. Please connect again.", "error")
        return redirect(url_for("dashboard"))
    if request.args.get("error"):
        flash(f"Sign-in was not completed: {request.args.get('error')}", "error")
        return redirect(url_for("dashboard"))
    try:
        email = mcp_client.finish_connect(flow, request.args.get("code", ""))
        flash(f"Connected to Alcove data as {email}.", "ok")
    except Exception as exc:  # noqa: BLE001
        flash(str(exc), "error")
    return redirect(url_for("dashboard"))


@app.route("/mcp/disconnect", methods=["POST"])
@login_required
def mcp_disconnect():
    if not _csrf_ok():
        abort(400)
    mcp_client.disconnect()
    flash("Disconnected from Alcove data.", "ok")
    return redirect(url_for("dashboard"))


# ── test console ────────────────────────────────────────────────────────────
@app.route("/test", methods=["GET", "POST"])
@login_required
def test():
    result = None
    phone = request.form.get("phone", "")
    question = request.form.get("question", "")
    if request.method == "POST":
        if not _csrf_ok():
            abort(400)
        digits = re.sub(r"\D", "", phone)
        if len(digits) == 10:
            digits = "91" + digits
        try:
            person, ans = bot.simulate(digits, question.strip())
            if person is None:
                result = {"error": "No active employee has this number in Employee_Master."}
            elif person.get("ambiguous"):
                result = {"error": "This number is on several employees: " + ", ".join(person["candidates"])}
            else:
                result = {"person": person, "silent": ans.silent, "reason": ans.reason,
                          "text": ans.text, "language": ans.language, "spoken": ans.spoken_text}
        except mcp_client.NotConnected:
            result = {"error": "Not connected to Alcove data: press Connect on the dashboard "
                               "(or configure direct MySQL)."}
        except Exception as exc:  # noqa: BLE001
            logging.exception("test failed")
            result = {"error": str(exc)[:500]}
    return render_template("test.html", result=result, phone=phone, question=question)


# ── phone overrides ─────────────────────────────────────────────────────────
@app.route("/overrides", methods=["GET", "POST"])
@login_required
def overrides():
    if request.method == "POST":
        if not _csrf_ok():
            abort(400)
        phone = re.sub(r"\D", "", request.form.get("phone", ""))
        if len(phone) == 10:
            phone = "91" + phone
        if request.form.get("action") == "remove":
            store.remove_override(phone)
            flash(f"Removed {phone}.", "ok")
        else:
            code = request.form.get("emp_code", "").strip().upper()
            if not re.fullmatch(r"[A-Z]{2}[0-9]{6}", code) or len(phone) < 11:
                flash("Give a full phone number and an employee code like AR000153.", "error")
            else:
                store.set_override(phone, code, request.form.get("note", "")[:200])
                flash(f"{phone} → {code} saved.", "ok")
        return redirect(url_for("overrides"))
    return render_template("overrides.html", rows=store.list_overrides())


# ── webhook ─────────────────────────────────────────────────────────────────
@app.route("/wa/webhook", methods=["POST"])
def wa_webhook():
    if config.WA_INBOUND_MODE != "webhook":
        abort(404)
    raw = request.get_data()
    if not whatsapp.verify_signature(raw, request.headers.get("X-Wa-Signature", "")):
        abort(401)
    try:
        event = json.loads(raw)
    except ValueError:
        abort(400)
    # Acknowledge at once (the gateway waits 15 s); answer in the background.
    threading.Thread(target=bot.handle_event, args=(event,), daemon=True).start()
    return jsonify(ok=True)


@app.route("/healthz")
def healthz():
    return jsonify(ok=True, poller=worker.status().get("running"))


# The poller starts with the app (once per machine; see worker.start).
worker.start()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=config.PORT, debug=False, threaded=True)
