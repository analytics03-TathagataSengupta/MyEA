"""Offline tests. Nothing here may reach a real database: tasks._q is
replaced by a stub that fails, so a test that forgets fake.patch_all()
fails loudly instead of querying the live MCP server (a feature's `who`
rule may read the DB when tool lists are built)."""
import tasks


def _offline(*_a, **_k):
    raise RuntimeError("tests are offline: use tests.fake.patch_all(FakeDB())")


tasks._q = _offline
