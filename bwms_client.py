"""
BWMS (Billing Workflow & Monitoring System) -- live, read-only external API.

Owner, 22-Dec-2026: "connect with BWMS API". Base and key in .env
(BWMS_API_BASE, BWMS_API_KEY; the key is master.env.enc's
INTRASITE__BWMS_API_KEY, the one the portal's erp_bill_data_tasks.py sync
uses). The portal already copies BWMS bills into bill_erp_data.task_updates
every 5 minutes (get_tasks / tracker read that); this module answers from
BWMS itself: a bill's live step, holder, payment status, hold / release
amounts and full movement trail, and counts / sums across bills.

API (checked 22-Dec-2026): GET /bills (x-api-key; page, page_size <= 200,
project=<code>, status=InProcess|AtAccounts|Archived|Cancelled,
updated_since) and GET /bills/<token>. Nothing else is exposed, and nothing
here writes. Vendor contact / bank details are never passed on: only the
vendor's name.
"""

import threading
import time

import requests

import config

PAGE = 200
CACHE_S = 300
_cache = {"at": 0.0, "key": None, "bills": []}
_lock = threading.Lock()


class BWMSError(Exception):
    pass


def configured():
    return bool(config.BWMS_API_BASE and config.BWMS_API_KEY)


def _get(path, params=None):
    if not configured():
        raise BWMSError("BWMS is not configured (BWMS_API_KEY).")
    last = None
    for attempt in range(3):                       # the server drops some connects
        try:
            r = requests.get(config.BWMS_API_BASE.rstrip("/") + path, params=params or {},
                             headers={"x-api-key": config.BWMS_API_KEY}, timeout=(10, 60))
            if r.status_code == 404:
                return None
            if r.status_code in (401, 403):
                raise BWMSError("BWMS refused the API key.")
            r.raise_for_status()
            return r.json()
        except BWMSError:
            raise
        except Exception as exc:  # noqa: BLE001 - retried, then reported
            last = exc
            time.sleep(1 + attempt * 2)
    raise BWMSError(f"BWMS is not reachable just now ({type(last).__name__}).")


def _all(project=None, status=None):
    """Every bill (optionally one project code / status), cached 5 minutes."""
    key = (project or "", status or "")
    with _lock:
        if _cache["key"] == key and time.time() - _cache["at"] < CACHE_S:
            return _cache["bills"]
    params = {"page_size": PAGE}
    if project:
        params["project"] = project
    if status:
        params["status"] = status
    # Page 1 says how many pages there are; the rest are fetched together.
    first = _get("/bills", {**params, "page": 1}) or {}
    bills = list(first.get("data") or [])
    last = min(int(first.get("total_pages") or 1), 50)
    if last > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as pool:
            for body in pool.map(lambda n: _get("/bills", {**params, "page": n}) or {}, range(2, last + 1)):
                bills.extend(body.get("data") or [])
    with _lock:
        _cache.update(at=time.time(), key=key, bills=bills)
    return bills


def _name(x):
    return (x or {}).get("name") if isinstance(x, dict) else x


def summary(b, trail=False):
    cur = b.get("current_step") or {}
    out = {
        "token": b.get("token"), "bill_no": b.get("bill_no"), "bill_date": b.get("bill_date"),
        "amount": b.get("bill_amount"), "vendor": _name(b.get("vendor")),
        "project": _name(b.get("project")), "project_code": (b.get("project") or {}).get("code"),
        "category": _name(b.get("category")), "po_wo_no": b.get("po_wo_no"),
        "status": b.get("status"), "payment_status": b.get("payment_status"), "due_date": b.get("due_date"),
        "hold_amount": b.get("hold_amount"), "released_amount": b.get("released_amount"),
        "waiting_for_vendor_documents": bool(b.get("is_doc_pending")) or None,
        "current_step": cur.get("name"), "with": cur.get("assigned_to"), "since": cur.get("since"),
        "cancel_reason": b.get("cancel_reason"), "created_at": b.get("created_at"),
    }
    if trail:
        out["trail"] = [{k: v for k, v in {"step": m.get("step_name"), "holder": m.get("assigned_to"),
                                           "in": m.get("in_at"), "out": m.get("out_at"),
                                           "by": m.get("acted_by"), "remark": m.get("remarks"),
                                           "sent_back": m.get("send_back_reason")}.items() if v not in (None, "")}
                        for m in (b.get("movements") or [])]
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def bills(ref=None, project=None, status=None, payment_status=None, holder=None, step=None,
          group_by=None, limit=50):
    """One bill by token (with its trail), or bills filtered on the rest; with
    group_by (status / payment_status / project / step / holder / vendor /
    category) counts and amount totals instead of rows."""
    ref = str(ref or "").strip()
    if ref.upper().startswith("BWMS-"):
        b = _get("/bills/" + ref.upper())
        return {"bills": [summary(b, trail=True)]} if b else {"bills": [], "note": f"No BWMS bill {ref}."}
    rows = _all(project=(project or "").strip().upper() or None, status=(status or "").strip() or None)
    low = lambda s: str(s or "").lower()  # noqa: E731
    if ref:
        rows = [b for b in rows if low(ref) in low(b.get("bill_no")) or low(ref) in low(_name(b.get("vendor")))
                or low(ref) in low(b.get("po_wo_no")) or low(ref) in low(b.get("token"))]
    if payment_status:
        rows = [b for b in rows if low(payment_status) in low(b.get("payment_status"))]
    if holder:
        rows = [b for b in rows if low(holder) in low((b.get("current_step") or {}).get("assigned_to"))
                or low(holder) in low((b.get("current_step") or {}).get("assigned_to_email"))]
    if step:
        rows = [b for b in rows if low(step) in low((b.get("current_step") or {}).get("name"))]
    if group_by:
        key = {"status": lambda b: b.get("status"), "payment_status": lambda b: b.get("payment_status"),
               "project": lambda b: _name(b.get("project")), "category": lambda b: _name(b.get("category")),
               "vendor": lambda b: _name(b.get("vendor")),
               "step": lambda b: (b.get("current_step") or {}).get("name"),
               "holder": lambda b: (b.get("current_step") or {}).get("assigned_to")}.get(group_by)
        if not key:
            raise BWMSError("group_by is one of status, payment_status, project, category, vendor, step, holder.")
        g = {}
        for b in rows:
            k = key(b) or "-"
            x = g.setdefault(k, {group_by: k, "bills": 0, "amount": 0.0, "hold": 0.0})
            x["bills"] += 1
            x["amount"] += _num(b.get("bill_amount"))
            x["hold"] += _num(b.get("hold_amount"))
        out = sorted(g.values(), key=lambda x: -x["bills"])
        return {"groups": [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in x.items()} for x in out],
                "bills": len(rows), "amount": round(sum(_num(b.get("bill_amount")) for b in rows), 2)}
    limit = max(1, min(int(limit or 50), 200))
    rows = sorted(rows, key=lambda b: str(b.get("updated_at") or ""), reverse=True)
    return {"count": len(rows), "bills": [summary(b, trail=len(rows) == 1) for b in rows[:limit]],
            "truncated": len(rows) > limit}


def attachments(ref):
    """Files of one bill, read from the BWMS database (alcove_bwms, read-only).
    Paths are sent with send_attachment(portal='bwms')."""
    import re as _re
    import db_direct
    ref = str(ref or "").strip()
    if not ref:
        raise BWMSError("Give a BWMS token (BWMS-...) or bill id.")
    if ref.isdigit():
        where = f"b.id = {int(ref)}"
    elif _re.fullmatch(r"[A-Za-z0-9/_-]{3,40}", ref):
        where = f"b.token = '{ref}'"
    else:
        raise BWMSError("That doesn't look like a BWMS token or bill id.")
    bills = db_direct.query(
        "SELECT b.id, b.token, b.bill_no, b.vendor_name, b.bill_doc_path, b.powo_doc_path "
        f"FROM alcove_bwms.bills b WHERE {where}", limit=1)
    if not bills:
        raise BWMSError(f"No BWMS bill {ref}.")
    b = bills[0]
    files = []
    if b.get("bill_doc_path"):
        files.append({"what": "Bill copy", "path": b["bill_doc_path"]})
    if b.get("powo_doc_path"):
        files.append({"what": "PO / WO copy", "path": b["powo_doc_path"]})
    rows = db_direct.query(
        "SELECT a.kind, a.action, a.original_name, a.file_path, a.mime_type, a.size_bytes, a.uploaded_at, "
        "CONCAT('Step ', s.sequence, ' ', COALESCE(uc.name, '')) AS step, u.name AS uploaded_by, c.name AS category "
        "FROM alcove_bwms.bill_attachments a "
        "LEFT JOIN alcove_bwms.bill_flow_steps s ON s.id = a.step_id "
        "LEFT JOIN alcove_bwms.user_categories uc ON uc.id = s.user_category_id "
        "LEFT JOIN alcove_bwms.users u ON u.id = a.uploaded_by "
        "LEFT JOIN alcove_bwms.document_categories c ON c.id = a.document_category_id "
        f"WHERE a.bill_id = {int(b['id'])} ORDER BY a.uploaded_at", limit=200)
    for r in rows:
        files.append({"what": r.get("category") or r.get("kind"), "step": r.get("step"), "action": r.get("action"),
                      "name": r.get("original_name"), "path": r.get("file_path"), "mime": r.get("mime_type"),
                      "size_kb": round((r.get("size_bytes") or 0) / 1024), "uploaded_by": r.get("uploaded_by"),
                      "uploaded_at": str(r.get("uploaded_at") or "")})
    return {"token": b.get("token"), "bill_no": b.get("bill_no"), "vendor": b.get("vendor_name"),
            "files": files, "send_with": "send_attachment(portal='bwms', path=...)"}
