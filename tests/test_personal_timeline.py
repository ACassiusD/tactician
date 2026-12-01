import json
import sqlite3
import unittest

from tactician.db import initialize, wrap_sqlite
from tactician.personal_timeline import personal_game_timeline


def add_match(connection, *, ingest_id="match-1", source_game_id="game-1",
              riot_match_id="NA1_1", started_at="2026-09-27T01:00:00Z"):
    connection.execute(
        """INSERT INTO personal_matches (
            ingest_id, source_system, source_game_id, riot_match_id,
            player_puuid_hash, started_at, ended_at, game_version, set_number,
            final_placement, queue_type, recording_saved_at, recording_file_path,
            adapter_version, source_app_version, source_schema_version,
            schema_fingerprint, provenance_json, ingested_at
        ) VALUES (?, 'tft_academy', ?, ?, 'private-puuid-hash', ?, NULL,
                  '15.20', '18', 4, 'RANKED', NULL, 'C:/private/game.mp4',
                  '1', '0.9.20', '920', 'fingerprint', ?, '2026-09-27T02:00:00Z')""",
        (ingest_id, source_game_id, riot_match_id, started_at,
         json.dumps({"database_url": "postgresql://user:password@private/db"})),
    )


def add_observation(connection, sequence, *, match_id="match-1", family="gold",
                    round_label="4-2", stage_type="planning", observation=None):
    raw_id = f"raw-{match_id}-{sequence}"
    connection.execute(
        """INSERT INTO personal_raw_events (
            ingest_id, match_ingest_id, source_event_id, raw_payload_text,
            provenance_json, sequence, ingested_at
        ) VALUES (?, ?, ?, 'unbounded authoritative raw payload', '{}', ?, 'now')""",
        (raw_id, match_id, f"event-{sequence}", sequence),
    )
    connection.execute(
        """INSERT INTO personal_observations (
            ingest_id, raw_event_ingest_id, match_ingest_id, family,
            observation_json, round_label, stage_type, source_timestamp,
            timestamp_precision, timestamp_confidence, provenance_json,
            sequence, generated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'source_timestamp', 'exact', '{}', ?, 'now')""",
        (f"observation-{match_id}-{sequence}", raw_id, match_id, family,
         json.dumps(observation or {"family": family, "value": {"amount": sequence}}),
         round_label, stage_type, f"2026-09-27T01:{sequence:02d}:00Z", sequence),
    )


class PersonalTimelineTests(unittest.TestCase):
    def setUp(self):
        self.connection = wrap_sqlite(sqlite3.connect(":memory:"))
        initialize(self.connection)
        self.addCleanup(self.connection.close)

    def test_empty_and_requested_match_not_found_are_explicit(self):
        empty = personal_game_timeline(self.connection)
        self.assertEqual(empty["status"], "no_personal_matches")
        add_match(self.connection)
        missing = personal_game_timeline(self.connection, match_id="NA1_missing")
        self.assertEqual(missing["status"], "requested_match_not_found")
        self.assertEqual(missing["requested_match_id"], "NA1_missing")

    def test_latest_and_specific_match_selection(self):
        add_match(self.connection)
        add_match(self.connection, ingest_id="match-2", source_game_id="game-2",
                  riot_match_id="NA1_2", started_at="2026-09-28T01:00:00Z")
        add_observation(self.connection, 1)
        add_observation(self.connection, 7, match_id="match-2")
        latest = personal_game_timeline(self.connection)
        specific = personal_game_timeline(self.connection, match_id="NA1_1")
        self.assertEqual(latest["match"]["riot_match_id"], "NA1_2")
        self.assertEqual(latest["selection"], "latest")
        self.assertEqual(specific["match"]["source_game_id"], "game-1")
        self.assertEqual(specific["selection"], "specific")

    def test_order_pagination_filters_timestamp_quality_and_provenance(self):
        add_match(self.connection)
        add_observation(self.connection, 3, family="health", round_label="4-3")
        add_observation(self.connection, 1)
        add_observation(self.connection, 2)
        add_observation(self.connection, 4)
        page = personal_game_timeline(self.connection, limit=1, offset=1,
                                      round_label="4-2", stage_type="planning",
                                      family="gold")
        self.assertEqual([item["sequence"] for item in page["observations"]], [2])
        self.assertTrue(page["pagination"]["has_more"])
        self.assertEqual(page["pagination"]["next_offset"], 2)
        item = page["observations"][0]
        self.assertEqual(item["source_timestamp"], "2026-09-27T01:02:00Z")
        self.assertEqual(item["timestamp_precision"], "source_timestamp")
        self.assertEqual(item["timestamp_confidence"], "exact")
        self.assertEqual(item["provenance"]["source_event_id"], "event-2")
        self.assertTrue(item["provenance"]["normalized_from_authoritative_raw_event"])

    def test_response_is_a_safe_projection(self):
        add_match(self.connection)
        add_observation(self.connection, 1, observation={
            "family": "gold",
            "value": {
                "amount": 12,
                "player_puuid": "nested-private-puuid",
                "details": [{
                    "Recording_File_Path": "C:/nested/private.mp4",
                    "DATABASE_URL": "postgresql://nested-private/db",
                    "accessToken": "nested-private-token",
                    "board": "ordinary-gameplay-value",
                }],
            },
        })
        result = personal_game_timeline(self.connection)
        serialized = json.dumps(result)
        self.assertNotIn("private-puuid-hash", serialized)
        self.assertNotIn("C:/private/game.mp4", serialized)
        self.assertNotIn("postgresql://", serialized)
        self.assertNotIn("unbounded authoritative raw payload", serialized)
        self.assertNotIn("nested-private-puuid", serialized)
        self.assertNotIn("nested-private-token", serialized)
        self.assertEqual(
            result["observations"][0]["observation"]["value"]["details"][0]["board"],
            "ordinary-gameplay-value",
        )

    def test_query_bounds_are_enforced(self):
        for arguments in ({"limit": 0}, {"limit": 101}, {"offset": -1}, {"offset": 100_001}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                personal_game_timeline(self.connection, **arguments)


if __name__ == "__main__":
    unittest.main()
