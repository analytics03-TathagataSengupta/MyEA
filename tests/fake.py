"""
Offline test helpers for feature plug-ins: no database, no WhatsApp.

    from tests.fake import FakeDB, scope, patch_all
    db = FakeDB({"FROM sign_desk": [{"id": 1, ...}], "employee_master": [...]})
    with patch_all(db) as sent:
        out = mod.run(scope("AR000143"), "919999999999", "tool_name", {...}, new_state())
    assert db.queries  # the SQL that ran
    assert sent["wa"]  # WhatsApp messages that would have gone out

FakeDB answers tasks._q(sql) with the rows of the FIRST pattern (a plain
substring, case-insensitive) found in the SQL, else []. writes.tx() yields a
FakeCursor that records every execute(sql, params) and returns rows the same
way, and rowcount 1 by default.

Run all tests:  python3 -m unittest discover -s tests -t .
"""

import contextlib
import re
from unittest import mock

import tasks


class FakeDB:
    def __init__(self, routes=None, rowcount=1):
        self.routes = dict(routes or {})
        self.queries = []          # every SQL text read
        self.writes = []           # (sql, params) of every execute on the write cursor
        self.rowcount = rowcount

    def rows_for(self, sql):
        low = " ".join(str(sql).split()).lower()
        for pat, rows in self.routes.items():
            if pat.lower() in low:
                return [dict(r) for r in (rows(sql) if callable(rows) else rows)]
        return []

    def q(self, sql, database="alcovedb_2024", limit=400):
        self.queries.append(" ".join(str(sql).split()))
        return self.rows_for(sql)[:limit]


class FakeCursor:
    def __init__(self, db):
        self.db, self._rows, self.rowcount, self.lastrowid = db, [], 0, 1

    def execute(self, sql, params=None):
        self.db.writes.append((" ".join(str(sql).split()), params))
        self._rows = self.db.rows_for(sql)
        self.rowcount = len(self._rows) if re.match(r"\s*select", str(sql), re.I) else self.db.rowcount
        return self.rowcount

    def executemany(self, sql, seq):
        n = 0
        for p in seq:
            n += self.execute(sql, p)
        return n

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


def scope(code="AR000143", name="Test Person", all_access=False, codes=None, **flags):
    me = {"emp_code": code, "name": name, "designation": "Engineer", "department": "Civil"}
    return tasks.Scope(me, set(codes or [code]), all_access=all_access, **flags)


def new_state(phone="919999999999"):
    return {"pdf": None, "files": [], "allowed_files": set(), "phone": phone}


@contextlib.contextmanager
def patch_all(db):
    """tasks._q, writes.tx, WhatsApp sends and the kv store, all faked.
    Yields {"wa": [(to, text)], "store": {...}}."""
    import actions
    import store
    import whatsapp
    import writes
    sent = {"wa": [], "docs": [], "store": {}}

    @contextlib.contextmanager
    def tx():
        yield FakeCursor(db)

    def put(k, v):
        sent["store"][k] = v

    with mock.patch.object(tasks, "_q", db.q), \
            mock.patch.object(writes, "tx", tx), \
            mock.patch.object(writes, "enabled", lambda: True), \
            mock.patch.object(whatsapp, "send_text", lambda to, text, key="", **k: sent["wa"].append((to, text))), \
            mock.patch.object(whatsapp, "send_document",
                              lambda to, data, fname, key="", **k: sent["docs"].append((to, fname))), \
            mock.patch.object(store, "put", put), \
            mock.patch.object(store, "get", lambda k: sent["store"].get(k)), \
            mock.patch.object(store, "delete", lambda k: sent["store"].pop(k, None)), \
            mock.patch.object(actions, "employee", lambda c: {
                "code": str(c).upper(), "name": f"Emp {c}", "designation": "", "department": "",
                "hod": "", "rdoer": "", "wa": "919000000000"}):
        yield sent
