import os
import unittest
import uuid

from tactician.db import connect, initialize
from tactician.ingest import Document, EvidenceUnit, upsert_document, upsert_evidence_unit
from tactician.search import search


POSTGRES_TEST_URL = os.getenv("TACTICIAN_TEST_POSTGRES_URL")


@unittest.skipUnless(
    POSTGRES_TEST_URL,
    "set TACTICIAN_TEST_POSTGRES_URL to a disposable Postgres database to run this test",
)
class PostgresIntegrationTests(unittest.TestCase):
    def test_ingestion_context_search_and_idempotency(self):
        source_key = f"test:postgres:{uuid.uuid4()}"
        with connect(url=POSTGRES_TEST_URL) as connection:
            initialize(connection)
            document = Document(
                source_key=source_key,
                source_type="integration_test",
                source_name="Postgres test",
                title="Postgres context test",
                body="Authoritative integration test source.",
                region="NA",
            )
            try:
                self.assertTrue(upsert_document(connection, document))
                self.assertFalse(upsert_document(connection, document))
                parent = EvidenceUnit(source_key, "parent", "Yunara reroll composition context")
                child = EvidenceUnit(
                    source_key,
                    "child",
                    "Several units need to reach three star",
                    parent_external_id="parent",
                    sequence=1,
                )
                self.assertTrue(upsert_evidence_unit(connection, parent))
                self.assertTrue(upsert_evidence_unit(connection, child))
                self.assertFalse(upsert_evidence_unit(connection, child))
                results = search(connection, "several units three star")
                result = next(item for item in results if item["document"]["source_key"] == source_key)
                self.assertEqual(result["context"]["parents"][0]["external_id"], "parent")
            finally:
                connection.execute("DELETE FROM documents WHERE source_key = ?", (source_key,))


if __name__ == "__main__":
    unittest.main()
