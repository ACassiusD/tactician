import os
import unittest
from unittest.mock import patch

from tactician.db import (
    DatabaseConnection,
    POSTGRES_STATEMENTS,
    database_url,
    initialize,
    require_postgres_database_url,
)
from tactician.search import SearchFilters, search


class EmptyCursor:
    def fetchall(self):
        return []


class FakeRawConnection:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=()):
        self.calls.append((sql, tuple(params)))
        return EmptyCursor()


class DatabaseAbstractionTests(unittest.TestCase):
    def test_database_url_is_explicit_and_optional(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(database_url())
        with patch.dict(os.environ, {"TACTICIAN_DATABASE_URL": "postgresql://example/db"}, clear=True):
            self.assertEqual(database_url(), "postgresql://example/db")

    def test_production_guard_rejects_sqlite_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "refusing SQLite fallback"):
                require_postgres_database_url()
        with self.assertRaisesRegex(RuntimeError, "must be a postgres"):
            require_postgres_database_url("sqlite:///data/tactician.db")
        self.assertEqual(
            require_postgres_database_url("postgresql://example/db"),
            "postgresql://example/db",
        )

    def test_postgres_adapter_translates_placeholders(self):
        raw = FakeRawConnection()
        connection = DatabaseConnection(raw, "postgres")
        connection.execute("SELECT * FROM documents WHERE source_key = ?", ("source",))
        self.assertIn("source_key = %s", raw.calls[0][0])
        self.assertNotIn("?", raw.calls[0][0])
        self.assertEqual(raw.calls[0][1], ("source",))

    def test_postgres_schema_has_native_search_and_json(self):
        raw = FakeRawConnection()
        connection = DatabaseConnection(raw, "postgres")
        initialize(connection)
        schema = "\n".join(sql for sql, _ in raw.calls)
        self.assertEqual(len(raw.calls), len(POSTGRES_STATEMENTS))
        self.assertIn("JSONB", schema)
        self.assertIn("TSVECTOR", schema)
        self.assertIn("USING GIN", schema)
        self.assertIn("REFERENCES evidence_units(id)", schema)
        self.assertIn("ALTER TABLE documents ENABLE ROW LEVEL SECURITY", schema)
        self.assertIn("ALTER TABLE evidence_units ENABLE ROW LEVEL SECURITY", schema)
        self.assertIn("ALTER TABLE claims ENABLE ROW LEVEL SECURITY", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS personal_matches", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS personal_raw_events", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS personal_observations", schema)
        self.assertIn("ALTER TABLE personal_matches ENABLE ROW LEVEL SECURITY", schema)
        self.assertIn("ALTER TABLE personal_raw_events ENABLE ROW LEVEL SECURITY", schema)
        self.assertIn("ALTER TABLE personal_observations ENABLE ROW LEVEL SECURITY", schema)
        self.assertNotIn("CREATE POLICY", schema)

    def test_postgres_search_uses_native_fts_and_filters(self):
        raw = FakeRawConnection()
        connection = DatabaseConnection(raw, "postgres")
        results = search(
            connection,
            "Yunara reroll",
            filters=SearchFilters(
                patch="18.2b",
                source_type="reddit_thread",
                player="Example",
                region="NA",
                since="2026-09-01T00:00:00+00:00",
            ),
        )
        self.assertEqual(results, [])
        sql, params = raw.calls[0]
        self.assertIn("websearch_to_tsquery", sql)
        self.assertIn("search_vector", sql)
        self.assertNotIn("evidence_units_fts", sql)
        self.assertNotIn("?", sql)
        self.assertIn("d.patch = %s", sql)
        self.assertIn("d.source_type = %s", sql)
        self.assertIn("d.player = %s", sql)
        self.assertIn("d.region = %s", sql)
        self.assertIn("COALESCE", sql)
        self.assertEqual(params[:2], ("Yunara reroll", "Yunara reroll"))


if __name__ == "__main__":
    unittest.main()
