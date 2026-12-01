import copy
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from scripts import fetch_tftable

from tactician.db import initialize, wrap_sqlite
from tactician.ingest import Document, EvidenceUnit, upsert_document, upsert_evidence_unit
from tactician.search import SearchFilters, search
from tactician.tftable import (
    BASE_URL, SURFACES, SourceFormatError, TFTableClient, collect, ingest_surface, normalize, page_props,
)

ROOT = Path(__file__).parents[1]
FETCHED = "2026-09-23T17:00:00+00:00"


class TFTableTests(unittest.TestCase):
    def setUp(self):
        self.pages = json.loads((ROOT / "tests/fixtures/tftable_pages.json").read_text(encoding="utf-8"))
        self.connection = wrap_sqlite(sqlite3.connect(":memory:"))
        initialize(self.connection)
        self.addCleanup(self.connection.close)

    def test_public_page_json_extraction_and_wrong_page_failure(self):
        payload = {"page": "/meta", "props": {"pageProps": self.pages["meta"]}}
        html = '<html><script type="application/json" id="__NEXT_DATA__">' + json.dumps(payload) + '</script></html>'
        self.assertEqual(page_props(html, "meta"), self.pages["meta"])
        for invalid in ("<html>Access denied</html>", html + html,
                        html.replace('"/meta"', '"/login"'), html.replace('"props":', '"missing":')):
            with self.subTest(html=invalid[:50]), self.assertRaises(SourceFormatError):
                page_props(invalid, "meta")

    def test_all_surfaces_retain_raw_source_and_exact_metric_semantics(self):
        parsed = {}
        for surface in SURFACES:
            document, units = normalize(surface, self.pages[surface], FETCHED)
            self.assertEqual(json.loads(document.body), self.pages[surface])
            self.assertEqual(document.url, BASE_URL + "/" + surface)
            self.assertEqual(document.fetched_at, FETCHED)
            self.assertTrue(units)
            for unit in units:
                self.assertEqual(unit.direct_url, document.url)
                self.assertEqual(unit.fetched_at, FETCHED)
                self.assertIn("raw_record", unit.metadata)
                self.assertIn("caveats", unit.metadata)
            parsed[surface] = (document, units)

        document, units = parsed["meta"]
        self.assertEqual(document.patch, "18.3")
        win_share = next(u for u in units if u.metadata["metric_name"] == "Win Share")
        self.assertEqual(win_share.metadata["metric_value"], 25 / 100)
        self.assertEqual(win_share.metadata["observation_context"]["population_count"], 100)
        self.assertEqual(win_share.metadata["observation_context"]["derivation"], "wins / sample_size")

        document, units = parsed["item-tierlist"]
        self.assertIsNone(document.patch)  # Do not borrow meta's current patch for another surface.
        artifact = next(u for u in units if u.metadata["item_type"] == "Artifact")
        self.assertEqual(artifact.metadata["metric_name"], "item_strength")
        self.assertEqual(artifact.metadata["metric_value"], -1.25)
        self.assertEqual(artifact.metadata["comp"], "veigar_reroll")
        self.assertEqual(artifact.metadata["unit"], "DA_18_Veigar")
        self.assertEqual(artifact.metadata["observation_context"]["display_value"], 1.25)
        self.assertIsNone(artifact.metadata["observation_context"]["sample_size"])
        self.assertIn("Emblem", {u.metadata["item_type"] for u in units})

        _, units = parsed["units"]
        self.assertEqual({u.metadata["metric_value"] for u in units}, {0, 0.07, -0.1})
        self.assertEqual({u.metadata["metric_name"] for u in units}, {"Necessity"})

    def test_idempotency_order_independence_and_changed_values_keep_identity(self):
        for surface in SURFACES:
            first = ingest_surface(self.connection, surface, self.pages[surface], FETCHED)
            second = ingest_surface(self.connection, surface, self.pages[surface], FETCHED)
            self.assertGreater(first["rows_changed"], 0)
            self.assertEqual(second["rows_changed"], 0)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 4)
        before = normalize("units", self.pages["units"], FETCHED)[1]
        changed = copy.deepcopy(self.pages["units"])
        buckets = changed["view"]["priorityMatrixRows"][0]["buckets"]
        buckets["Core"][0]["necessity"] = 0.08
        changed["view"]["priorityMatrixRows"][0]["buckets"] = dict(reversed(list(buckets.items())))
        after = normalize("units", changed, FETCHED)[1]
        self.assertEqual([u.external_id for u in before], [u.external_id for u in after])
        self.assertNotEqual([u.metadata["metric_value"] for u in before],
                            [u.metadata["metric_value"] for u in after])

    def test_existing_search_returns_comp_trend_and_conditional_evidence(self):
        for surface in SURFACES:
            ingest_surface(self.connection, surface, self.pages[surface], FETCHED)
        filters = SearchFilters(source_type="tftable_stats")
        cases = [("dark ritual", "trends", "comp", "dark_ritual"),
                 ("Dawncore", "item-tierlist", "item_type", "Artifact"),
                 ("Emblem Executioner", "item-tierlist", "item_type", "Emblem"),
                 ("Akali Necessity", "units", "metric_name", "Necessity")]
        for query, surface, key, expected in cases:
            results = search(self.connection, query, filters=filters)
            matching = [r for r in results if r["unit"]["metadata"]["surface"] == surface
                        and r["unit"]["metadata"].get(key) == expected]
            self.assertTrue(matching, query)
            self.assertEqual(matching[0]["source_name"], "TFTable")
            self.assertEqual(matching[0]["unit"]["direct_url"], BASE_URL + "/" + surface)

    def test_missing_and_malformed_metrics_do_not_invent_values_or_replace_snapshot(self):
        original = self.pages["item-tierlist"]
        ingest_surface(self.connection, "item-tierlist", original, FETCHED)
        before = self.connection.execute("SELECT body FROM documents").fetchone()[0]
        for bad in ("not-a-number", True, float("nan"), float("inf")):
            malformed = copy.deepcopy(original)
            malformed["dataset"]["tabs"]["artifacts"]["rows"][0]["comps"][0]["item_strength"] = bad
            with self.subTest(value=bad), self.assertRaises(SourceFormatError):
                ingest_surface(self.connection, "item-tierlist", malformed, FETCHED)
            self.assertEqual(self.connection.execute("SELECT body FROM documents").fetchone()[0], before)
        malformed = copy.deepcopy(original)
        del malformed["dataset"]["tabs"]["emblems"]["rows"][0]["comps"][0]["item_strength"]
        with self.assertRaises(SourceFormatError):
            ingest_surface(self.connection, "item-tierlist", malformed, FETCHED)
        units = normalize("trends", self.pages["trends"], FETCHED)[1]
        self.assertFalse(any(u.metadata["metric_value"] is None for u in units))
        self.assertFalse(any(u.metadata["source_field"] == "avgPlacementDelta" and
                             u.metadata["observation_context"]["source_group"] == "compositionRows"
                             for u in units))

    def test_partial_source_failure_is_visible_and_other_surfaces_still_run(self):
        visited = []
        def fetch(surface):
            visited.append(surface)
            if surface == "trends":
                raise requests.HTTPError("HTTP 429")
            return self.pages[surface]
        result = collect(self.connection, fetch)
        self.assertEqual(visited, list(SURFACES))
        self.assertEqual(result["errors"], [{"surface": "trends", "error": "HTTP 429"}])
        self.assertEqual(result["surfaces"]["units"]["status"], "success")

    def test_sync_only_removes_stale_units_from_the_same_surface(self):
        other = Document("reddit:test", "reddit_thread", "r/CompetitiveTFT", "Unrelated", "untouched")
        upsert_document(self.connection, other)
        upsert_evidence_unit(self.connection, EvidenceUnit(other.source_key, "root", "untouched"))
        ingest_surface(self.connection, "units", self.pages["units"], FETCHED)
        fewer = copy.deepcopy(self.pages["units"])
        fewer["view"]["priorityMatrixRows"][0]["buckets"]["Optional"] = []
        ingest_surface(self.connection, "units", fewer, FETCHED)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM evidence_units").fetchone()[0], 3)
        self.assertEqual(self.connection.execute("SELECT text FROM evidence_units WHERE external_id='root'").fetchone()[0], "untouched")

    def test_database_failure_rolls_back_the_whole_surface(self):
        ingest_surface(self.connection, "units", self.pages["units"], FETCHED)
        before = self.connection.execute("SELECT body FROM documents").fetchone()[0]
        changed = copy.deepcopy(self.pages["units"])
        changed["locale"] = "test"
        with patch("tactician.tftable.sync_evidence_units", side_effect=RuntimeError("write failure")):
            with self.assertRaises(RuntimeError):
                ingest_surface(self.connection, "units", changed, FETCHED)
        self.assertEqual(self.connection.execute("SELECT body FROM documents").fetchone()[0], before)

    def test_cli_refuses_production_sqlite_and_requires_source_permission(self):
        with tempfile.TemporaryDirectory() as directory:
            env = os.environ.copy()
            env.pop("TACTICIAN_DATABASE_URL", None)
            env.pop("TFTABLE_PERMISSION_GRANTED", None)
            db_path = Path(directory) / "must-not-exist.db"
            env["TACTICIAN_DB_PATH"] = str(db_path)
            for flags, message in ((["--require-postgres"], "refusing SQLite fallback"),
                                   ([], "permission for automated extraction")):
                result = subprocess.run([sys.executable, str(ROOT / "scripts/fetch_tftable.py"), *flags],
                                        env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(db_path.exists())

    def test_client_is_bounded_and_does_not_retry_rate_limits(self):
        with self.assertRaises(RuntimeError):
            TFTableClient()
        client = TFTableClient(permission_granted=True)
        self.addCleanup(client.close)
        with patch.object(client.session, "get") as get, patch("tactician.tftable.time.sleep"):
            response = get.return_value.__enter__.return_value
            response.raise_for_status.side_effect = requests.HTTPError("HTTP 429")
            for surface in SURFACES:
                with self.assertRaises(requests.HTTPError):
                    client.fetch(surface)
            with self.assertRaises(ValueError):
                client.fetch("meta")
            self.assertEqual(get.call_count, 4)
            self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_empty_and_duplicate_snapshots_preserve_existing_evidence(self):
        ingest_surface(self.connection, "units", self.pages["units"], FETCHED)
        before = self.connection.execute("SELECT body FROM documents").fetchone()[0]
        empty = copy.deepcopy(self.pages["units"])
        empty["view"]["priorityMatrixRows"] = []
        duplicate = copy.deepcopy(self.pages["units"])
        duplicate["view"]["priorityMatrixRows"] *= 2
        for props in (empty, duplicate):
            with self.assertRaises(SourceFormatError):
                ingest_surface(self.connection, "units", props, FETCHED)
            self.assertEqual(self.connection.execute("SELECT body FROM documents").fetchone()[0], before)

    def test_cli_reports_partial_failure_after_committing_successful_surfaces(self):
        result = {"surfaces": {"meta": {"status": "success"}},
                  "errors": [{"surface": "trends", "error": "HTTP 429"}]}
        with patch.object(sys, "argv", ["fetch_tftable.py"]), \
                patch.object(fetch_tftable, "TFTableClient") as client, \
                patch.object(fetch_tftable, "connect") as connect, \
                patch.object(fetch_tftable, "initialize"), \
                patch.object(fetch_tftable, "collect", return_value=result), \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaises(SystemExit) as error:
                fetch_tftable.main()
            self.assertEqual(error.exception.code, 1)
            self.assertEqual(json.loads(output.getvalue()), result)
            connect.return_value.__exit__.assert_called_once_with(None, None, None)
            client.return_value.close.assert_called_once()

    def test_client_rejects_invalid_encoding_and_oversized_responses(self):
        client = TFTableClient(permission_granted=True)
        self.addCleanup(client.close)
        with patch.object(client.session, "get") as get, \
                patch("tactician.tftable.time.sleep"), \
                patch("tactician.tftable.MAX_RESPONSE_BYTES", 8):
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.headers = {"Content-Type": "text/html"}
            for chunks in ([b"\xff"], [b"012345678"]):
                response.iter_content.return_value = chunks
                with self.assertRaises(SourceFormatError):
                    client.fetch("meta")


if __name__ == "__main__":
    unittest.main()
