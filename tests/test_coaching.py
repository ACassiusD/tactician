import json
from pathlib import Path
import tempfile
import unittest

from tactician.bundle import evidence_bundle
from tactician.coaching import (
    ExemplarFilters,
    ingest_exemplars,
    ingest_reasoning_clusters,
    retrieve_exemplars,
    retrieve_reasoning_clusters,
)
from tactician.db import connect, initialize
from tactician.ingest import ingest_creator_transcripts, ingest_transcripts


ROOT = Path(__file__).resolve().parents[1]


class CoachingExemplarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.connection_context = connect(Path(self.temp.name) / "test.db")
        self.connection = self.connection_context.__enter__()
        initialize(self.connection)
        ingest_transcripts(self.connection, ROOT, include_twitch=False)
        ingest_creator_transcripts(self.connection, ROOT)
        ingest_exemplars(self.connection, ROOT / "data" / "coaching_exemplars.json")
        ingest_reasoning_clusters(self.connection, ROOT / "data" / "reasoning_clusters.json")

    def tearDown(self):
        self.connection_context.__exit__(None, None, None)
        self.temp.cleanup()

    def test_every_exemplar_retains_canonical_timestamped_provenance(self):
        rows = retrieve_exemplars(self.connection, ExemplarFilters(), limit=100)
        self.assertEqual(len(rows), 60)
        for row in rows:
            document = self.connection.execute(
                "SELECT body FROM documents WHERE id = ?", (row["document_id"],)
            ).fetchone()
            self.assertIn(row["source_span_text"], document["body"])
            self.assertIn(f"t={row['start_seconds']}s", row["direct_url"])
            self.assertGreater(row["end_seconds"], row["start_seconds"])
            self.assertEqual(row["content_kind"], "source_derived_exemplar")

    def test_temporal_class_and_freshness_filters_are_explicit(self):
        durable = retrieve_exemplars(
            self.connection, ExemplarFilters(temporal_class="durable_reasoning"), limit=100
        )
        self.assertEqual(len(durable), 22)
        self.assertIn("demo-exemplar-001",
                      {row["exemplar_key"] for row in durable})
        patch = retrieve_exemplars(
            self.connection, ExemplarFilters(patch="18.2b"), limit=100
        )
        self.assertEqual(len(patch), 9)
        self.assertEqual({row["creator"] for row in patch}, {"Demo Coach F"})
        unknown_patch = self.connection.execute(
            "SELECT patch, set_number FROM coaching_exemplars WHERE exemplar_key = ?",
            ("demo-exemplar-002",),
        ).fetchone()
        self.assertIsNone(unknown_patch["patch"])
        self.assertEqual(unknown_patch["set_number"], "18")

    def test_synthetic_corpus_has_breadth_across_creators_and_decision_families(self):
        rows = retrieve_exemplars(self.connection, ExemplarFilters(), limit=100)
        creator_counts = {}
        for row in rows:
            creator_counts[row["creator"]] = creator_counts.get(row["creator"], 0) + 1
            self.assertTrue(row["ambiguity"])
            self.assertIn(row["temporal_class"],
                          {"durable_reasoning", "patch_sensitive_claim"})

        self.assertEqual(creator_counts, {
            "Demo Coach B": 16,
            "Demo Coach D": 12,
            "Demo Coach F": 9,
            "Demo Coach G": 5,
            "Demo Coach C": 6,
            "Demo Coach A": 5,
            "Demo Coach E": 7,
        })
        self.assertEqual(
            {row["decision_family"] for row in rows},
            {
                "augment_choice", "data_interpretation", "economy", "hp_management",
                "item_slam", "itemization", "late_game_cap", "learning_method",
                "leveling", "pivot_transition", "positioning", "rolldown",
                "scouting_contest", "strongest_board",
            },
        )

    def test_diversified_cohort_preserves_speaker_and_publisher_identity(self):
        rows = retrieve_exemplars(self.connection, ExemplarFilters(), limit=100)
        aesah = [row for row in rows if row["creator"] == "Demo Coach A"]

        self.assertEqual(len(aesah), 5)
        publisher_names = {
            self.connection.execute(
                "SELECT source_name FROM documents WHERE id = ?", (row["document_id"],)
            ).fetchone()["source_name"]
            for row in aesah
        }
        self.assertEqual(publisher_names, {"Demo Publisher"})
        self.assertNotIn("Demo Publisher", {row["creator"] for row in rows})
        self.assertEqual(
            {row["creator"] for row in rows if row["source_key"].endswith("demo0000011")},
            {"Demo Coach C"},
        )

    def test_synthetic_cohort_keeps_source_identities(self):
        rows = retrieve_exemplars(self.connection, ExemplarFilters(), limit=100)
        upsetmax = [row for row in rows if row["creator"] == "Demo Coach E"]

        self.assertEqual(len(upsetmax), 7)
        self.assertEqual(
            {row["source_key"] for row in upsetmax},
            {
                "youtube_guide:demo0000001",
                "youtube_guide:demo0000002",
                "youtube_guide:demo0000012",
            },
        )

    def test_retrieval_keeps_independent_disagreeing_voices(self):
        rows = retrieve_exemplars(
            self.connection,
            ExemplarFilters(decision_family="item_slam", tags=("items",)),
        )
        self.assertEqual({row["creator"] for row in rows}, {"Demo Coach D", "Demo Coach F"})
        self.assertEqual({row["disagreement_group"] for row in rows},
                         {"slam-versus-preserve-components"})
        self.assertNotEqual(rows[0]["chosen_action"], rows[1]["chosen_action"])

    def test_missing_or_noncanonical_source_fields_are_rejected(self):
        source = json.loads((ROOT / "data" / "coaching_exemplars.json").read_text())
        record = source["exemplars"][0]
        record["source_span_text"] = "invented state that is not in the transcript"
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"exemplars": [record]}, handle)
            path = Path(handle.name)
        try:
            with self.assertRaisesRegex(ValueError, "not verbatim"):
                ingest_exemplars(self.connection, path)
        finally:
            path.unlink()

    def test_round_and_state_filters_fail_closed_when_source_did_not_state_them(self):
        self.assertEqual(
            retrieve_exemplars(self.connection, ExemplarFilters(round_label="4-2")), []
        )
        self.assertEqual(
            retrieve_exemplars(self.connection, ExemplarFilters(hp_band="low")), []
        )

    def test_evidence_bundle_matches_structured_coaching_context_with_provenance(self):
        result = evidence_bundle(
            self.connection,
            "How should I manage economy and HP before a rolldown?",
            source_types=["coaching_exemplar"],
            per_source_limit=6,
        )
        self.assertEqual(result["source_coverage"], [
            {"source_type": "coaching_exemplar", "status": "matched"},
        ])
        group = result["groups"][0]
        self.assertEqual(group["evidence_class"], "source_derived_coaching")
        self.assertEqual({item["content_kind"] for item in group["items"]},
                         {"source_derived_exemplar"})
        self.assertIn("rolldown", {item["decision_family"] for item in group["items"]})
        for item in group["items"]:
            self.assertEqual(item["evidence_role"], "source_derived_coaching_exemplar")
            self.assertIn(item["source_span_text"], item["unit"]["text"])
            self.assertIn(f"t={item['start_seconds']}s", item["direct_url"])
            self.assertEqual(item["document"]["id"], item["document_id"])
            self.assertEqual(item["unit"]["id"], item["evidence_unit_id"])
            self.assertTrue(item["ambiguity"])

    def test_bundle_patch_scope_disagreement_empty_and_legacy_behavior(self):
        scoped = evidence_bundle(
            self.connection, "strongest board", patch="18.3",
            source_types=["coaching_exemplar"], per_source_limit=10,
        )
        items = scoped["groups"][0]["items"]
        self.assertTrue(items)
        self.assertTrue(all(
            item["temporal_class"] == "durable_reasoning" or item["patch"] == "18.3"
            for item in items
        ))
        self.assertNotIn("unknown", {item["freshness"]["patch_relation"] for item in items})

        disagreement = evidence_bundle(
            self.connection, "item slam components",
            source_types=["coaching_exemplar"], per_source_limit=10,
        )["groups"][0]["items"]
        voices = [item for item in disagreement
                  if item["disagreement_group"] == "slam-versus-preserve-components"]
        self.assertGreaterEqual(len({item["creator"] for item in voices}), 2)
        self.assertGreaterEqual(len({item["chosen_action"] for item in voices}), 2)

        empty = evidence_bundle(
            self.connection, "NotARealTrait", source_types=["coaching_exemplar"]
        )
        self.assertEqual(empty["groups"], [])
        self.assertEqual(empty["source_coverage"][0]["status"], "no_matches")

        legacy = evidence_bundle(
            self.connection, "tempo", source_types=["youtube_guide"]
        )
        self.assertEqual(legacy["source_coverage"][0]["source_type"], "youtube_guide")
        self.assertTrue(all(group["source_type"] != "coaching_exemplar"
                            for group in legacy["groups"]))

    def test_cluster_counts_independent_creators_not_clips(self):
        cluster_id = self.connection.execute(
            "SELECT id FROM reasoning_clusters WHERE cluster_key = ?",
            ("scout-before-committing-components-set18-18.2",),
        ).fetchone()["id"]
        extra = self.connection.execute(
            "SELECT id FROM coaching_exemplars WHERE exemplar_key = ?",
            ("demo-exemplar-006",),
        ).fetchone()["id"]
        self.connection.execute(
            "INSERT INTO reasoning_cluster_members "
            "(cluster_id, exemplar_id, stance, conditions) VALUES (?,?,?,?)",
            (cluster_id, extra, "adjacent", "A second clip from the same creator."),
        )

        clusters = retrieve_reasoning_clusters(self.connection, set_number="18", patch="18.2")
        self.assertEqual(len(clusters), 1)
        self.assertEqual(len(clusters[0]["exemplars"]), 3)
        self.assertEqual(clusters[0]["independent_creator_count"], 2)
        self.assertEqual({item["stance"] for item in clusters[0]["exemplars"]},
                         {"supports", "conditional", "adjacent"})
        self.assertTrue(all(item["source_span_text"] for item in clusters[0]["exemplars"]))

    def test_patch_incompatible_cluster_is_not_returned_as_current(self):
        self.assertEqual(
            retrieve_reasoning_clusters(self.connection, set_number="18", patch="18.3"), []
        )
        self.assertEqual(retrieve_reasoning_clusters(self.connection), [])

    def test_patch_sensitive_cluster_rejects_incompatible_member(self):
        source = json.loads((ROOT / "data" / "reasoning_clusters.json").read_text())
        source["clusters"][0]["members"].append({
            "exemplar_key": "demo-exemplar-024",
            "stance": "supports",
        })
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(source, handle)
            path = Path(handle.name)
        try:
            with self.assertRaisesRegex(ValueError, "Patch-incompatible"):
                ingest_reasoning_clusters(self.connection, path)
        finally:
            path.unlink()


if __name__ == "__main__":
    unittest.main()
