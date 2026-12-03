"""
Portal attachments: the files people uploaded on the Alcove portals
(Intrasite task / FMS / ticket attachments, Milaap, Construction ERP,
Document Control, Executive Workspace), read straight from each portal's S3
bucket and sent back on WhatsApp as a document.

Each portal is configured with its own read credentials (config.PORTALS):
  ATTACH_PORTALS=intrasite,milaap,...
  <NAME>_S3_BUCKET, <NAME>_S3_PREFIX, <NAME>_AWS_REGION,
  <NAME>_AWS_ACCESS_KEY_ID, <NAME>_AWS_SECRET_ACCESS_KEY
HRMS and Alcove Chat are left out by default: KYC / pay documents and
private chats.

Who may fetch what (assistant.py enforces it):
  * full access: any file on any configured portal;
  * everyone else: only files that task_attachments() listed for a task
    inside their own scope, in the same conversation turn.

The database columns hold file names in several shapes ("x.pdf",
"fms_uploads/x.pdf", "static/fms_uploads/x.pdf", old absolute Windows paths),
so a name is tried under the folders the portals actually use, the way
APP.py's fms_attachment() trusts only the basename.
"""

import mimetypes
import posixpath
import re

import config
import tasks

MAX_BYTES = 15 * 1024 * 1024         # WhatsApp documents via the gateway: keep it modest
_FILE_RE = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_ATTACH_COL = re.compile(r"attach|file|upload|document|photo|image|proof|drawing|pdf", re.I)
_clients = {}


class AttachmentError(Exception):
    pass


def portals():
    return sorted(config.PORTALS)


def _client(portal):
    p = config.PORTALS.get(portal)
    if not p:
        raise AttachmentError(f"Portal '{portal}' is not set up for attachments. "
                              f"Available: {', '.join(portals()) or 'none'}.")
    if portal not in _clients:
        import boto3
        from botocore.config import Config
        region = p.get("region") or None
        _clients[portal] = boto3.client(
            "s3", region_name=region,
            endpoint_url=f"https://s3.{region}.amazonaws.com" if region else None,
            aws_access_key_id=p.get("key_id") or None, aws_secret_access_key=p.get("secret") or None,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"},
                          connect_timeout=10, read_timeout=60, retries={"max_attempts": 2}))
    return _clients[portal], p


def _clean(path):
    p = str(path or "").strip().replace("\\", "/")
    p = re.sub(r"^[A-Za-z]:/", "", p)                      # old Windows paths
    m = re.search(r"/(static|uploads)/", "/" + p)
    if m:
        p = p[m.start(1) - 1:]                              # drop an absolute app root
    parts = [s for s in p.split("/") if s not in ("", ".", "..")]
    return "/".join(parts)


def _candidates(path):
    rel = _clean(path)
    base = posixpath.basename(rel)
    out = [rel, f"static/{rel}", f"static/fms_uploads/{base}", f"uploads/{base}",
           f"static/uploads/{base}", base]
    seen, keep = set(), []
    for c in out:
        if c and c not in seen:
            seen.add(c)
            keep.append(c)
    return keep


def fetch(portal, path):
    """(bytes, file_name, mime) of one attachment."""
    if not path or str(path).lower().startswith(("http://", "https://")):
        raise AttachmentError("That attachment is a web link, not a stored file: share the link instead.")
    s3, p = _client(portal)
    prefix = (p.get("prefix") or "").strip("/")
    last = None
    for c in _candidates(path):
        key = f"{prefix}/{c}" if prefix else c
        try:
            head = s3.head_object(Bucket=p["bucket"], Key=key)
        except Exception as exc:  # noqa: BLE001 - not here, try the next folder
            last = exc
            continue
        if head.get("ContentLength", 0) > MAX_BYTES:
            raise AttachmentError(f"The file is {head['ContentLength'] // (1024 * 1024)} MB; "
                                  f"files over {MAX_BYTES // (1024 * 1024)} MB are not sent on WhatsApp.")
        body = s3.get_object(Bucket=p["bucket"], Key=key)["Body"].read()
        name = posixpath.basename(key)
        mime = head.get("ContentType") or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if mime in ("binary/octet-stream", "application/octet-stream"):
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return body, name, mime
    raise AttachmentError(f"File not found on {portal}: {posixpath.basename(_clean(path))}"
                          + (f" ({str(last)[:80]})" if last and "404" not in str(last) else ""))


# ── which files belong to a task the asker may see ─────────────────────────
def _files_in_row(row):
    out = []
    for col, val in (row or {}).items():
        if not _ATTACH_COL.search(col or "") or val in (None, "", "None"):
            continue
        for piece in re.split(r"[,;\n|]+", str(val)):
            piece = piece.strip().strip('"[]\'')
            if piece.lower().startswith(("http://", "https://")):
                out.append({"column": col, "link": piece})
            elif _FILE_RE.search(piece):
                out.append({"column": col, "path": piece})
    return out


_DB_RE = re.compile(r"^[A-Za-z0-9_]+$")


def task_attachments(scope, source, task_id, fms_db=None):
    """Files attached to one task, if the asker may see that task.
    source: ticket | delegation | fms (with fms_db, the FMS schema name)."""
    src = (source or "").lower()
    tid = str(task_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-/]{1,40}", tid):
        raise tasks.ScopeError("Give the task id exactly as the task list shows it.")
    lit = "'" + tid + "'"
    files = []
    if src == "ticket":
        rows = tasks._q(f"SELECT * FROM alcovedb_2024.support_tickets WHERE id = {lit}", limit=1)
        if not rows:
            raise tasks.ScopeError(f"No ticket {tid}.")
        people = {str(v).strip().upper() for k, v in rows[0].items() if k.lower().endswith("emp_code") and v}
        if not scope.all_access and not (people & scope.codes):
            raise tasks.ScopeError(f"Ticket {tid} is not yours or your team's.")
        files += _files_in_row(rows[0])
        for r in tasks._q(f"SELECT file_name, file_path FROM alcovedb_2024.ticket_attachments "
                          f"WHERE ticket_id = {lit}", limit=50):
            files.append({"column": "ticket_attachments", "path": r.get("file_path") or r.get("file_name"),
                          "name": r.get("file_name")})
    elif src == "delegation":
        rows = tasks._q(f"SELECT * FROM alcovedb_2024.delegation_tasks WHERE task_id = {lit} "
                        f"ORDER BY id DESC", limit=20)
        if not rows:
            raise tasks.ScopeError(f"No delegation {tid}.")
        people = {str(r.get(k)).strip().upper() for r in rows for k in r
                  if k.lower().endswith("emp_code") and r.get(k)}
        if not scope.all_access and not (people & scope.codes):
            raise tasks.ScopeError(f"Delegation {tid} is not yours or your team's.")
        for r in rows:
            files += _files_in_row(r)
    elif src == "fms":
        db = (fms_db or "").strip()
        if not _DB_RE.match(db):
            raise tasks.ScopeError("Give the FMS schema (the 'db' value from get_fms_pending).")
        rows = tasks._q(f"SELECT * FROM `{db}`.`tasks` WHERE task_id = {lit}", limit=5)
        if not rows:
            raise tasks.ScopeError(f"No task {tid} in {db}.")
        people = {str(v).strip().upper() for r in rows for k, v in r.items()
                  if v and re.search(r"emp_(code|id)$", k.lower())}
        people |= {c.strip().upper() for r in rows for c in str(r.get("emp_code") or "").split(",")}
        if not scope.all_access and not (people & scope.codes):
            raise tasks.ScopeError(f"Task {tid} in {db} is not yours or your team's.")
        for r in rows:
            files += _files_in_row(r)
        try:
            for r in tasks._q(f"SELECT * FROM `{db}`.`task_updates` WHERE task_id = {lit} "
                              f"ORDER BY 1 DESC", limit=40):
                files += [dict(f, stage=r.get("to_stage") or r.get("from_stage")) for f in _files_in_row(r)]
        except Exception:  # noqa: BLE001 - not every FMS has task_updates
            pass
    else:
        raise tasks.ScopeError("source must be ticket, delegation or fms.")
    seen, out = set(), []
    for f in files:
        k = f.get("path") or f.get("link")
        if k and k not in seen:
            seen.add(k)
            out.append(dict(f, portal="intrasite") if f.get("path") else f)
    return out
