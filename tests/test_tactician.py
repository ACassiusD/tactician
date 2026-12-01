import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import requests

from tactician.db import initialize, wrap_sqlite
from tactician.ingest import (
    Document,
    EvidenceUnit,
    ingest_transcripts,
    parse_transcript,
    transcript_units,
    upsert_document,
    upsert_evidence_unit,
)
from tactician.search import SearchFilters, search
from tactician.reddit import collect_subreddits, ingest_thread, normalize_thread_id, parse_thread


def memory_db():
    connection = wrap_sqlite(sqlite3.connect(":memory:"))
    initialize(connection)
    return connection


class TacticianTests(unittest.TestCase):
    def db(self):
        connection = memory_db()
        self.addCleanup(connection.close)
        return connection

    def test_upsert_is_idempotent_and_searchable(self):
        connection = self.db()
        document = Document(
            source_key="youtube_vod:example",
            source_type="youtube_vod",
            source_name="WasianIverson",
            title="Flexible AD boards",
            body="Aphelios can use an alternative frontline when the premium tank is contested.",
            player="WasianIverson",
            region="NA",
        )

        self.assertTrue(upsert_document(connection, document))
        self.assertFalse(upsert_document(connection, document))
        unit = EvidenceUnit(
            document_source_key=document.source_key,
            external_id="segment:000000",
            text=document.body,
            author=document.player,
        )
        self.assertTrue(upsert_evidence_unit(connection, unit))
        self.assertFalse(upsert_evidence_unit(connection, unit))
        results = search(connection, "contested AD frontline", filters=SearchFilters(region="NA"))

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Flexible AD boards")
        self.assertEqual(results[0]["source_type"], "youtube_vod")

    def test_parse_youtube_transcript(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transcript_dir = root / "data" / "transcripts"
            transcript_dir.mkdir(parents=True)
            path = transcript_dir / "abcdefghijk.md"
            path.write_text(
                "# Test VOD\n\n- Video ID: `abcdefghijk`\n- URL: https://youtu.be/abcdefghijk\n"
                "- Source: YouTube captions\n- Fetched: 2026-09-22T12:00:00+00:00\n\n"
                "This is the actual transcript body.\n",
                encoding="utf-8",
            )

            document = parse_transcript(path, root)

            self.assertEqual(document.source_key, "youtube_vod:abcdefghijk")
            self.assertEqual(document.title, "Test VOD")
            self.assertEqual(document.url, "https://www.youtube.com/watch?v=abcdefghijk")
            self.assertEqual(document.body, "This is the actual transcript body.")
            self.assertEqual(document.metadata["transcript_source"], "YouTube captions")

            found, changed = ingest_transcripts(self.db(), root)
            self.assertEqual(found, 1)
            self.assertEqual(changed, 2)

    def test_timestamped_transcript_units_preserve_time_and_deep_links(self):
        document = Document(
            source_key="youtube_vod:timestamped",
            source_type="youtube_vod",
            source_name="WasianIverson",
            title="Timestamped expert VOD",
            body=(
                "[12:34] Roll after checking the contested lines.\n"
                "[12:40] Hold this upgraded frontline.\n"
                "[1:02:03] Reassess before the final fight."
            ),
            url="https://www.youtube.com/watch?v=timestamped",
            player="WasianIverson",
        )

        units = transcript_units(document, max_chars=55)

        self.assertGreaterEqual(len(units), 2)
        self.assertTrue(units[0].text.startswith("[12:34]"))
        self.assertEqual(units[0].metadata["start_seconds"], 754)
        self.assertEqual(units[0].metadata["end_seconds"], units[1].metadata["start_seconds"])
        self.assertEqual(units[0].metadata["timestamp_precision"], "source_line")
        self.assertEqual(
            units[0].direct_url, "https://www.youtube.com/watch?v=timestamped&t=754s"
        )
        self.assertTrue(units[0].external_id.startswith("segment:t000000754:"))
        self.assertEqual(units[-1].metadata["start_seconds"], 3723)

    def test_untimestamped_transcript_fallback_does_not_invent_time(self):
        document = Document(
            source_key="youtube_vod:untimestamped",
            source_type="youtube_vod",
            source_name="WasianIverson",
            title="Untimestamped expert VOD",
            body="This source has words but no temporal markers.",
            url="https://www.youtube.com/watch?v=untimestamped",
            player="WasianIverson",
        )

        unit = transcript_units(document)[0]

        self.assertEqual(unit.external_id, "segment:000000")
        self.assertEqual(unit.direct_url, document.url)
        self.assertEqual(unit.metadata["timestamp_precision"], "unavailable")
        self.assertNotIn("start_seconds", unit.metadata)
        self.assertNotIn("end_seconds", unit.metadata)

    def test_timestamped_transcript_ingestion_is_idempotent_and_searchable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transcript_dir = root / "data" / "transcripts"
            transcript_dir.mkdir(parents=True)
            (transcript_dir / "vod12345678.md").write_text(
                "# Expert leveling line\n\n"
                "- Video ID: `vod12345678`\n"
                "- URL: https://youtu.be/vod12345678\n"
                "- Source: FreeTranscriptAPI\n"
                "- Fetched: 2026-09-23T12:00:00+00:00\n\n"
                "[12:34] Stabilize with the upgraded frontline before leveling.\n",
                encoding="utf-8",
            )
            connection = self.db()

            self.assertEqual(ingest_transcripts(connection, root), (1, 2))
            self.assertEqual(ingest_transcripts(connection, root), (1, 0))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 1)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM evidence_units").fetchone()[0], 1
            )

            result = search(
                connection,
                "upgraded frontline",
                filters=SearchFilters(source_type="youtube_vod", player="WasianIverson"),
            )[0]
            self.assertEqual(result["document"]["source_key"], "youtube_vod:vod12345678")
            self.assertEqual(result["player"], "WasianIverson")
            self.assertIn("[12:34]", result["excerpt"])
            self.assertEqual(result["unit"]["metadata"]["start_seconds"], 754)
            self.assertEqual(
                result["unit"]["direct_url"],
                "https://www.youtube.com/watch?v=vod12345678&t=754s",
            )

    def test_contextual_retrieval_preserves_yunara_parent_chain(self):
        fixture_path = Path(__file__).parent / "fixtures" / "yunara_thread.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        connection = self.db()
        document = Document(**fixture["document"])
        upsert_document(connection, document)

        for raw_unit in fixture["units"]:
            unit = EvidenceUnit(document_source_key=document.source_key, **raw_unit)
            self.assertTrue(upsert_evidence_unit(connection, unit))
            self.assertFalse(upsert_evidence_unit(connection, unit))

        reply = connection.execute(
            "SELECT parent_id FROM evidence_units WHERE external_id = 'comment:reply'"
        ).fetchone()
        parent = connection.execute(
            "SELECT external_id FROM evidence_units WHERE id = ?", (reply["parent_id"],)
        ).fetchone()
        self.assertEqual(parent["external_id"], "comment:parent")

        results = search(connection, "not a typical 2-cost reroll")
        result = next(
            item for item in results if item["unit"]["external_id"] == "comment:reply"
        )
        parent_text = " ".join(unit["text"] for unit in result["context"]["parents"])
        self.assertIn("Yunara reroll composition", parent_text)
        self.assertIn("several 3-star units", result["unit"]["text"])

    def test_reddit_fixture_is_idempotent_and_preserves_deep_context(self):
        fixture_path = Path(__file__).parent / "fixtures" / "competitive_tft_thread.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        fetched_at = "2026-09-23T12:00:00+00:00"
        connection = self.db()

        self.assertEqual(ingest_thread(connection, fixture, fetched_at), (True, 5))
        self.assertEqual(ingest_thread(connection, fixture, fetched_at), (False, 0))
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 1)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM evidence_units").fetchone()[0], 5)

        document, units = parse_thread(fixture, fetched_at)
        self.assertEqual(document.patch, "18.2b")
        deleted = next(unit for unit in units if unit.external_id == "t1_c2")
        self.assertTrue(deleted.metadata["deleted"])

        results = search(connection, "tempo differs ordinary reroll lines")
        result = next(item for item in results if item["unit"]["external_id"] == "t1_c4")
        self.assertEqual(
            [unit["external_id"] for unit in result["context"]["parents"]],
            ["t3_abc123", "t1_c1", "t1_c2", "t1_c3"],
        )
        self.assertIn("Yunara reroll composition", result["context"]["parents"][1]["text"])

    def test_reddit_missing_parent_falls_back_without_losing_original_id(self):
        fixture_path = Path(__file__).parent / "fixtures" / "competitive_tft_thread.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        deep_comment = fixture[1]["data"]["children"][0]["data"]["replies"]["data"]["children"][0]
        fixture[1]["data"]["children"] = [deep_comment]
        _, units = parse_thread(fixture, "2026-09-23T12:00:00+00:00")

        comment = next(unit for unit in units if unit.external_id == "t1_c2")
        self.assertEqual(comment.parent_external_id, "t3_abc123")
        self.assertEqual(comment.metadata["reddit_parent_id"], "t1_c1")
        self.assertTrue(comment.metadata["parent_missing"])

    def test_reddit_thread_id_normalization(self):
        self.assertEqual(normalize_thread_id("t3_abc123"), "abc123")
        self.assertEqual(
            normalize_thread_id("https://www.reddit.com/r/CompetitiveTFT/comments/abc123/title/"),
            "abc123",
        )

    def test_reddit_title_only_term_is_searchable(self):
        fixture_path = Path(__file__).parent / "fixtures" / "competitive_tft_thread.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        post = fixture[0]["data"]["children"][0]["data"]
        post["title"] = "Prismatic Pipeline Discovery"
        post["selftext"] = "The body discusses a strategy without repeating the heading."
        connection = self.db()
        ingest_thread(connection, fixture, "2026-09-23T12:00:00+00:00")

        results = search(connection, "Prismatic Pipeline")
        root = next(item for item in results if item["unit"]["external_id"] == "t3_abc123")
        self.assertIn("Prismatic Pipeline Discovery", root["unit"]["text"])
        document, units = parse_thread(fixture, "2026-09-23T12:00:00+00:00")
        self.assertEqual(document.body, post["selftext"])
        self.assertEqual(units[0].metadata["title"], post["title"])
        self.assertEqual(units[0].metadata["selftext"], post["selftext"])

    def test_reddit_link_post_with_empty_selftext_is_searchable_by_title(self):
        fixture_path = Path(__file__).parent / "fixtures" / "competitive_tft_thread.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        post = fixture[0]["data"]["children"][0]["data"]
        post["title"] = "Unusual Artifact Interaction Demonstration"
        post["selftext"] = ""
        post["url"] = "https://example.com/tft-artifact-demo"
        connection = self.db()
        ingest_thread(connection, fixture, "2026-09-23T12:00:00+00:00")

        results = search(connection, "Artifact Interaction")
        root = next(item for item in results if item["unit"]["external_id"] == "t3_abc123")
        self.assertEqual(root["unit"]["text"], post["title"])
        self.assertEqual(root["document"]["title"], post["title"])

    def test_combined_reddit_collection_preserves_identity_and_is_idempotent(self):
        fixture_path = Path(__file__).parent / "fixtures" / "competitive_tft_thread.json"
        competitive = json.loads(fixture_path.read_text(encoding="utf-8"))
        general = json.loads(fixture_path.read_text(encoding="utf-8"))
        general_post = general[0]["data"]["children"][0]["data"]
        general_post.update(
            {
                "id": "general456",
                "name": "t3_general456",
                "subreddit": "TeamfightTactics",
                "title": "A broader community discovery",
                "permalink": "/r/TeamfightTactics/comments/general456/a_broader_community_discovery/",
            }
        )

        class FixtureClient:
            payloads = {"competitive": competitive, "general": general}

            def recent_thread_ids(self, subreddit, limit):
                return ["competitive" if subreddit == "CompetitiveTFT" else "general"][:limit]

            def thread(self, thread_id, comment_limit, depth):
                return self.payloads[thread_id]

        connection = self.db()
        first = collect_subreddits(
            connection, FixtureClient(), ["CompetitiveTFT", "TeamfightTactics"]
        )
        second = collect_subreddits(
            connection, FixtureClient(), ["CompetitiveTFT", "TeamfightTactics"]
        )

        self.assertEqual(set(first["subreddits"]), {"CompetitiveTFT", "TeamfightTactics"})
        self.assertEqual(first["errors"], [])
        self.assertEqual(second["errors"], [])
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0], 2)
        sources = {
            row["source_name"]
            for row in connection.execute("SELECT source_name FROM documents").fetchall()
        }
        self.assertEqual(sources, {"r/CompetitiveTFT", "r/TeamfightTactics"})
        metadata = [
            json.loads(row["metadata_json"])["subreddit"]
            for row in connection.execute("SELECT metadata_json FROM evidence_units").fetchall()
        ]
        self.assertIn("CompetitiveTFT", metadata)
        self.assertIn("TeamfightTactics", metadata)

    def test_combined_reddit_collection_surfaces_each_subreddit_error(self):
        class FailingClient:
            def recent_thread_ids(self, subreddit, limit):
                if subreddit == "TeamfightTactics":
                    raise requests.RequestException("listing unavailable")
                return []

        result = collect_subreddits(
            self.db(), FailingClient(), ["CompetitiveTFT", "TeamfightTactics"]
        )

        self.assertEqual(result["subreddits"]["CompetitiveTFT"]["errors"], [])
        self.assertEqual(result["errors"][0]["subreddit"], "TeamfightTactics")
        self.assertEqual(result["errors"][0]["scope"], "listing")


if __name__ == "__main__":
    unittest.main()
