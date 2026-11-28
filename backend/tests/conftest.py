"""Shared test fixtures.

Tests never talk to real Supabase / Gemini: dummy credentials are forced
before `app.config` is imported, and an in-memory FakeSupabase stands in
for the client.
"""

import os
import uuid
from datetime import datetime, timezone

# Force dummy settings (env vars take precedence over backend/.env).
os.environ["SUPABASE_URL"] = "http://localhost:54321"
os.environ["SUPABASE_ANON_KEY"] = "test-anon"
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = "test-service"
os.environ["SUPABASE_JWT_SECRET"] = "test-jwt-secret"
os.environ["GEMINI_API_KEY"] = "test-gemini"
os.environ["ENVIRONMENT"] = "development"
os.environ["CACHE_ENABLED"] = "true"
os.environ["CACHE_TTL_HOURS"] = "24"
os.environ["SCHEDULER_ENABLED"] = "false"

import pytest  # noqa: E402


class _Result:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    """Minimal PostgREST-style query builder over in-memory lists."""

    def __init__(self, db, table):
        self.db = db
        self.table = table
        self.op = "select"
        self.payload = None
        self.on_conflict = None
        self.filters = []
        self._order = None
        self._limit = None
        self._range = None

    # operations
    def select(self, *args, **kwargs):
        self.op = "select"
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def upsert(self, payload, on_conflict=None):
        self.op, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    # filters
    def _add(self, fn):
        self.filters.append(fn)
        return self

    def eq(self, col, val):
        return self._add(lambda r: str(r.get(col)) == str(val))

    def neq(self, col, val):
        return self._add(lambda r: str(r.get(col)) != str(val))

    def gt(self, col, val):
        return self._add(lambda r: r.get(col) is not None and str(r.get(col)) > str(val))

    def gte(self, col, val):
        return self._add(lambda r: r.get(col) is not None and str(r.get(col)) >= str(val))

    def lt(self, col, val):
        return self._add(lambda r: r.get(col) is not None and str(r.get(col)) < str(val))

    def lte(self, col, val):
        return self._add(lambda r: r.get(col) is not None and str(r.get(col)) <= str(val))

    def in_(self, col, vals):
        vals = {str(v) for v in vals}
        return self._add(lambda r: str(r.get(col)) in vals)

    def contains(self, col, vals):
        return self._add(lambda r: set(map(str, vals)) <= set(map(str, r.get(col) or [])))

    def overlaps(self, col, vals):
        return self._add(lambda r: bool(set(map(str, vals)) & set(map(str, r.get(col) or []))))

    def order(self, col, desc=False):
        self._order = (col, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    # execution
    def _match(self, row):
        return all(f(row) for f in self.filters)

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.op in ("insert", "upsert"):
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            out = []
            for item in items:
                item = dict(item)
                item.setdefault("id", str(uuid.uuid4()))
                item.setdefault("created_at", datetime.now(timezone.utc).isoformat())
                if self.op == "upsert" and self.on_conflict:
                    existing = [r for r in rows if r.get(self.on_conflict) == item.get(self.on_conflict)]
                    if existing:
                        existing[0].update(item)
                        out.append(dict(existing[0]))
                        continue
                rows.append(item)
                out.append(dict(item))
            return _Result(out)
        matched = [r for r in rows if self._match(r)]
        if self.op == "update":
            for r in matched:
                r.update(self.payload)
            return _Result([dict(r) for r in matched])
        if self.op == "delete":
            self.db.tables[self.table] = [r for r in rows if not self._match(r)]
            return _Result([dict(r) for r in matched])
        if self._order:
            col, desc = self._order
            matched = sorted(matched, key=lambda r: str(r.get(col) or ""), reverse=desc)
        if self._range:
            matched = matched[self._range[0]: self._range[1] + 1]
        if self._limit is not None:
            matched = matched[: self._limit]
        return _Result([dict(r) for r in matched])


class FakeSupabase:
    def __init__(self):
        self.tables = {}

    def table(self, name):
        return FakeQuery(self, name)


@pytest.fixture
def fake_db():
    return FakeSupabase()
