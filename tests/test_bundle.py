import json
import os
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from tactician.api import BundleRequest, app, bundle
from tactician.bundle import evidence_bundle
from tactician.db import DatabaseConnection, initialize, wrap_sqlite
from tactician.ingest import Document, EvidenceUnit, transcript_units, upsert_document, upsert_evidence_unit
from tactician.search import SearchFilters, search
from tactician.tftable import ingest_surface


ROOT = Path(__file__).parents[1]
STAMP = "2026-09-23T12:00:00+00:00"


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.connection = wrap_sqlite(sqlite3.connect(":memory:"))
        initialize(self.connection)
        self.addCleanup(self.connection.close)
        pages = json.loads((ROOT / "tests/fixtures/tftable_pages.json").read_text(encoding="utf-8"))
        ingest_surface(self.connection, "meta", pages["meta"], STAMP)
        ingest_surface(self.connection, "item-tierlist", pages["item-tierlist"], STAMP)

        vod = Document(
            source_key="youtube_vod:dragon", source_type="youtube_vod",
            source_name="Expert", title="Dragon board", body="[12:34] Dragon is an alternative.",
            url="https://www.youtube.com/watch?v=dragon", player="Expert",
            patch="18.2b", fetched_at=STAMP,
        )
        upsert_document(self.connection, vod)
        for unit in transcript_units(vod):
            upsert_evidence_unit(self.connection, unit)

        self._reddit("reddit:dragon-one", "Dragon discussion one", 8)
        self._reddit("reddit:dragon-two", "Dragon discussion two", 1)

    def _reddit(self, key, title, replies):
        doc = Document(
            source_key=key, source_type="reddit_thread", source_name="r/CompetitiveTFT",
            title=title, body="Dragon alternatives", url=f"https://reddit.com/{key}",
            published_at="2026-09-22T12:00:00+00:00", fetched_at=STAMP,
        )
        upsert_document(self.connection, doc)
        upsert_evidence_unit(self.connection, EvidenceUnit(
            key, "root", title, unit_type="thread", direct_url=doc.url,
            published_at=doc.published_at,
        ))
        for index in range(replies):
            upsert_evidence_unit(self.connection, EvidenceUnit(
                key, f"reply:{index}", "Dragon might work when contested.",
                unit_type="comment", parent_external_id="root", sequence=index + 1,
                direct_url=f"{doc.url}#reply-{index}", published_at=doc.published_at,
                metadata={"reddit_id": f"reply:{index}"},
            ))

    def test_one_bundle_has_three_classes_and_preserves_raw_details(self):
        result = evidence_bundle(self.connection, "Dragon alternatives", per_source_limit=4)
        groups = {group["source_type"]: group for group in result["groups"]}
        self.assertEqual(set(groups), {"reddit_thread", "youtube_vod", "tftable_stats"})
        self.assertEqual(groups["reddit_thread"]["evidence_class"], "community_discussion")
        self.assertEqual(groups["youtube_vod"]["evidence_class"], "expert_transcript")
        self.assertEqual(groups["tftable_stats"]["evidence_class"], "statistical_observation")

        reddit = next(item for item in groups["reddit_thread"]["items"]
                      if item["unit"]["unit_type"] == "comment")
        self.assertEqual(reddit["context"]["parents"][0]["external_id"], "root")
        self.assertIn("reddit.com", reddit["direct_url"])

        vod = groups["youtube_vod"]["items"][0]
        self.assertEqual(vod["unit"]["metadata"]["start_seconds"], 754)
        self.assertTrue(vod["direct_url"].endswith("&t=754s"))

        stat = groups["tftable_stats"]["items"][0]
        self.assertEqual(stat["unit"]["metadata"]["metric_name"], "Win Share")
        self.assertEqual(stat["unit"]["metadata"]["metric_value"], 25 / 100)
        self.assertEqual(stat["unit"]["metadata"]["observation_context"]["population_count"], 100)
        self.assertIn("raw_record", stat["unit"]["metadata"])
        self.assertEqual(stat["document"]["source_key"], "tftable:meta")
        self.assertEqual(stat["document"]["metadata"]["surface"], "meta")
        self.assertEqual(stat["direct_url"], "https://tftable.cc/meta")

    def test_source_and_document_caps_and_deterministic_order(self):
        first = evidence_bundle(self.connection, "Dragon", per_source_limit=3)
        second = evidence_bundle(self.connection, "Dragon", per_source_limit=3)
        self.assertEqual(first, second)
        groups = {group["source_type"]: group for group in first["groups"]}
        reddit = groups["reddit_thread"]["items"]
        self.assertEqual(len(reddit), 3)
        keys = [item["document"]["source_key"] for item in reddit]
        self.assertEqual(keys.count("reddit:dragon-one"), 2)
        self.assertIn("reddit:dragon-two", keys)
        self.assertLessEqual(first["total_items"], 3 * len(first["groups"]))

    def test_patch_and_recency_keep_unknown_distinct(self):
        result = evidence_bundle(self.connection, "Dragon", patch="18.3")
        groups = {group["source_type"]: group for group in result["groups"]}
        self.assertEqual(set(groups), {"reddit_thread", "tftable_stats"})
        self.assertEqual(groups["reddit_thread"]["items"][0]["freshness"]["patch_relation"], "unknown")
        self.assertIsNone(groups["reddit_thread"]["items"][0]["patch"])
        self.assertEqual(groups["tftable_stats"]["items"][0]["freshness"]["patch_relation"], "exact")
        self.assertEqual(groups["tftable_stats"]["items"][0]["patch"], "18.3")
        self.assertEqual(groups["reddit_thread"]["items"][0]["freshness"]["timestamp_kind"], "published")

        recent = evidence_bundle(self.connection, "Dragon", patch="18.3",
                                 since=datetime(2026, 9, 23, tzinfo=timezone.utc))
        self.assertEqual([group["source_type"] for group in recent["groups"]], ["tftable_stats"])
        aged = evidence_bundle(self.connection, "Dragon", max_age_days=1,
                               now=datetime(2026, 9, 25, tzinfo=timezone.utc))
        self.assertEqual(aged["groups"], [])

    def test_unknown_patch_statistic_stays_unknown(self):
        result = evidence_bundle(self.connection, "Dawncore", patch="18.3",
                                 source_types=["tftable_stats"])
        item = result["groups"][0]["items"][0]
        self.assertEqual(item["document"]["source_key"], "tftable:item-tierlist")
        self.assertIsNone(item["patch"])
        self.assertEqual(item["freshness"]["patch_relation"], "unknown")
        self.assertEqual(item["unit"]["metadata"]["metric_name"], "item_strength")

    def test_source_filters_and_existing_search_behavior(self):
        result = evidence_bundle(self.connection, "Dragon", source_types=["youtube_vod"],
                                 player="Expert", source_name="Expert")
        self.assertEqual([group["source_type"] for group in result["groups"]], ["youtube_vod"])
        self.assertEqual(result["total_items"], 1)
        self.assertEqual(evidence_bundle(self.connection, "Dragon", source_types=["youtube_vod"],
                                         player="Someone else")["total_items"], 0)
        self.assertEqual(search(self.connection, "Dragon", filters=SearchFilters(patch="18.3"))[0]["source_type"],
                         "tftable_stats")

    def test_requested_source_coverage_distinguishes_matches_from_store_availability(self):
        requested = ["reddit_thread", "youtube_vod", "tftable_stats", "discord", "reddit_thread"]
        result = evidence_bundle(self.connection, "Dragon", patch="18.3", source_types=requested)
        self.assertEqual(result["source_coverage"], [
            {"source_type": "reddit_thread", "status": "matched"},
            {"source_type": "youtube_vod", "status": "no_matches"},
            {"source_type": "tftable_stats", "status": "matched"},
            {"source_type": "discord", "status": "source_unavailable"},
        ])
        self.assertEqual([group["source_type"] for group in result["groups"]],
                         ["reddit_thread", "tftable_stats"])
        self.assertEqual(result["total_items"], sum(len(group["items"]) for group in result["groups"]))
        self.assertEqual(result["answer_status"], "evidence_ready")
        self.assertEqual(result["filters"]["source_types"], requested)

        absent = evidence_bundle(self.connection, "NotARealTrait", source_types=requested[:4])
        self.assertEqual(absent["groups"], [])
        self.assertEqual(absent["answer_status"], "insufficient_evidence")
        self.assertEqual([entry["status"] for entry in absent["source_coverage"]],
                         ["no_matches", "no_matches", "no_matches", "source_unavailable"])

        unfiltered = evidence_bundle(self.connection, "Dragon")
        self.assertEqual({entry["source_type"] for entry in unfiltered["source_coverage"]},
                         {"reddit_thread", "youtube_vod", "tftable_stats"})

    def test_long_form_rolldown_question_expands_facets_and_preserves_roles(self):
        vod = Document(
            source_key="youtube_vod:second", source_type="youtube_vod",
            source_name="Second Expert", title="Level eight game",
            body="[21:05] At 4-2 I roll down to stabilize my strongest board.",
            url="https://www.youtube.com/watch?v=second", player="Second Expert",
            patch="18.3", published_at="2026-09-24T12:00:00+00:00", fetched_at=STAMP,
        )
        guide = Document(
            source_key="youtube_guide:econ", source_type="youtube_guide",
            source_name="Teacher", title="Economy guide",
            body="Preserve economy and stop rolling once your board is stable.",
            url="https://www.youtube.com/watch?v=econ", patch="18.3",
            published_at="2026-09-24", fetched_at=STAMP,
        )
        for document in (vod, guide):
            upsert_document(self.connection, document)
            for unit in transcript_units(document):
                upsert_evidence_unit(self.connection, unit)

        question = (
            "Can you check TFT Reddit, Twitter/X and VOD transcriptions to see if "
            "people are generally rolling down to 0 on most level 8s or only a bit, "
            "and how they compete with others rolling earlier to hit their comps first?"
        )
        requested = ["reddit_thread", "x_post", "youtube_vod", "youtube_guide", "tftable_stats"]
        result = evidence_bundle(self.connection, question, patch="18.3",
                                 source_types=requested, per_source_limit=3)

        self.assertEqual(result["query_plan"]["kind"], "behavioral_decision_pattern")
        concepts = {search["concept"] for search in result["query_plan"]["searches"]}
        self.assertEqual(concepts, {
            "original_question", "level_8_stabilization", "roll_stop_threshold",
            "health_and_tempo", "contested_shops", "level_9_tradeoff",
        })
        coverage = {entry["source_type"]: entry["status"] for entry in result["source_coverage"]}
        self.assertEqual(coverage["x_post"], "source_unavailable")
        self.assertEqual(coverage["youtube_vod"], "matched")
        self.assertEqual(coverage["youtube_guide"], "matched")
        groups = {group["source_type"]: group for group in result["groups"]}
        vod_items = groups["youtube_vod"]["items"]
        self.assertEqual(vod_items[0]["evidence_role"], "observed_player_action")
        self.assertIn("t=1265s", vod_items[0]["direct_url"])
        self.assertEqual(groups["youtube_guide"]["items"][0]["evidence_role"],
                         "creator_or_player_heuristic")
        self.assertEqual(groups["reddit_thread"]["items"][0]["evidence_role"],
                         "community_claim")
        self.assertEqual(groups["tftable_stats"]["items"][0]["evidence_role"],
                         "statistical_observation")
        self.assertLessEqual(len({item["document"]["source_key"] for item in vod_items}),
                             len(vod_items))
        requirements = " ".join(result["synthesis_guidance"]["requirements"])
        self.assertIn("sample limitations", requirements)
        self.assertIn("Do not provide percentages", requirements)
        self.assertEqual(result["synthesis_guidance"]["model_inference_role"], "model_inference")

    def test_recency_compares_actual_instants_across_offsets(self):
        self.connection.execute(
            "UPDATE documents SET published_at = ? WHERE source_key = ?",
            ("2026-09-22T23:00:00-05:00", "reddit:dragon-two"),
        )
        result = evidence_bundle(self.connection, "Dragon", source_types=["reddit_thread"],
                                 since=datetime(2026, 9, 23, tzinfo=timezone.utc))
        self.assertEqual({item["document"]["source_key"] for item in result["groups"][0]["items"]},
                         {"reddit:dragon-two"})

    def test_recency_does_not_treat_index_time_as_source_freshness(self):
        unknown = Document("reddit:undated", "reddit_thread", "r/CompetitiveTFT",
                           "Undated Dragon", "Dragon", url="https://reddit.com/undated")
        upsert_document(self.connection, unknown)
        upsert_evidence_unit(self.connection, EvidenceUnit(unknown.source_key, "root", "Undated Dragon"))
        unfiltered = evidence_bundle(self.connection, "Undated", source_types=["reddit_thread"])
        self.assertEqual(unfiltered["groups"][0]["items"][0]["freshness"]["timestamp_kind"], "unknown")
        recent = evidence_bundle(self.connection, "Undated", source_types=["reddit_thread"],
                                 since=datetime(2026, 9, 1, tzinfo=timezone.utc))
        self.assertEqual(recent["total_items"], 0)

    def test_unit_publication_precedes_document_refetch_for_recency(self):
        doc = Document("reddit:refetched", "reddit_thread", "r/CompetitiveTFT",
                       "Refetched Dragon", "Dragon", url="https://reddit.com/refetched",
                       fetched_at=STAMP)
        upsert_document(self.connection, doc)
        upsert_evidence_unit(self.connection, EvidenceUnit(
            doc.source_key, "root", "Refetched Dragon", published_at="2026-08-01T00:00:00+00:00"
        ))
        result = evidence_bundle(self.connection, "Refetched", source_types=["reddit_thread"],
                                 since=datetime(2026, 9, 1, tzinfo=timezone.utc))
        self.assertEqual(result["total_items"], 0)

    def test_api_route_exposes_same_bundle_and_validates_since(self):
        self.assertIn("/evidence/bundle", {route.path for route in app.routes})

        @contextmanager
        def existing_connection():
            yield self.connection

        with patch("tactician.api.connect", existing_connection):
            result = bundle(BundleRequest(query="Dragon", per_source_limit=2))
            self.assertEqual(len(result["groups"]), 3)
            self.assertEqual(result["per_source_limit"], 2)
            coverage = bundle(BundleRequest(query="Dragon", patch="18.3", source_types=[
                "reddit_thread", "youtube_vod", "tftable_stats", "discord",
            ]))["source_coverage"]
            self.assertEqual([entry["status"] for entry in coverage],
                             ["matched", "no_matches", "matched", "source_unavailable"])
            with self.assertRaises(HTTPException) as error:
                bundle(BundleRequest(query="Dragon", since="2026-09-23T00:00:00"))
            self.assertEqual(error.exception.status_code, 422)

    def test_authenticated_http_bundle_preserves_source_context(self):
        request = {"query": "Dragon", "per_source_limit": 4}
        expected = evidence_bundle(self.connection, **request)
        self.connection.commit()
        test_connection = wrap_sqlite(sqlite3.connect(":memory:", check_same_thread=False))
        self.addCleanup(test_connection.close)
        self.connection.raw.backup(test_connection.raw)

        @contextmanager
        def existing_connection():
            yield test_connection

        with patch.dict(os.environ, {"TACTICIAN_API_TOKEN": "test-api-token", "TACTICIAN_ENV": "development"}), patch(
            "tactician.api.connect", existing_connection
        ):
            with TestClient(app) as client:
                response = client.post(
                    "/evidence/bundle",
                    json=request,
                    headers={"Authorization": "Bearer test-api-token"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), expected)
        groups = {group["source_type"]: group["items"] for group in response.json()["groups"]}
        reddit = next(item for item in groups["reddit_thread"] if item["unit"]["unit_type"] == "comment")
        self.assertEqual(reddit["context"]["parents"][0]["external_id"], "root")
        vod = groups["youtube_vod"][0]
        self.assertIn("t=754s", vod["direct_url"])
        stat = groups["tftable_stats"][0]
        self.assertIn("raw_record", stat["unit"]["metadata"])
        self.assertIn("freshness", stat)


class PostgresBundleQueryTests(unittest.TestCase):
    def test_match_any_patch_unknown_and_document_cap_use_native_search(self):
        class EmptyCursor:
            def fetchall(self):
                return []

        class Raw:
            def __init__(self):
                self.calls = []

            def execute(self, sql, params=()):
                self.calls.append((sql, params))
                return EmptyCursor()

        raw = Raw()
        search(DatabaseConnection(raw, "postgres"), "Dragon alternatives", 3,
               SearchFilters(patch="18.3", include_unknown_patch=True),
               per_document_limit=2, match_any=True)
        sql, params = raw.calls[0]
        self.assertIn("ROW_NUMBER() OVER (PARTITION BY id", sql)
        self.assertIn("d.patch = %s OR d.patch IS NULL", sql)
        self.assertIn("websearch_to_tsquery", sql)
        self.assertNotIn("julianday", sql)
        self.assertIn('"dragon" OR "alternatives"', params[0])
        self.assertEqual(params[-2:], [2, 3])


if __name__ == "__main__":
    unittest.main()
