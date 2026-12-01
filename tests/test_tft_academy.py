import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from psycopg.types.json import Jsonb

from tactician.tft_academy import (
    IncompatibleTFTAcademySchema,
    ingest_tft_academy,
    open_source,
    validate_schema,
)
from tactician.db import DatabaseConnection, connect, initialize


DESTINATION_SCHEMA = """
CREATE TABLE personal_matches (
 ingest_id TEXT PRIMARY KEY, source_system TEXT, source_game_id TEXT,
 riot_match_id TEXT, player_puuid_hash TEXT, started_at TEXT, ended_at TEXT,
 game_version TEXT, set_number TEXT, final_placement INTEGER, queue_type TEXT,
 recording_saved_at TEXT, recording_file_path TEXT, adapter_version TEXT,
 source_app_version TEXT, source_schema_version TEXT, schema_fingerprint TEXT,
 provenance_json TEXT, ingested_at TEXT);
CREATE TABLE personal_raw_events (
 ingest_id TEXT PRIMARY KEY, match_ingest_id TEXT, source_event_id TEXT,
 event_type TEXT, event_key TEXT, player_id TEXT, round_label TEXT,
 stage_type TEXT, source_timestamp TEXT, created_at TEXT, feature TEXT,
 category TEXT, raw_payload_text TEXT, raw_payload_json TEXT, parse_error TEXT,
 provenance_json TEXT, sequence INTEGER, ingested_at TEXT);
CREATE TABLE personal_observations (
 ingest_id TEXT PRIMARY KEY, raw_event_ingest_id TEXT UNIQUE,
 match_ingest_id TEXT, family TEXT, observation_json TEXT, round_label TEXT,
 stage_type TEXT, source_timestamp TEXT, timestamp_precision TEXT,
 timestamp_confidence TEXT, provenance_json TEXT, sequence INTEGER,
 generated_at TEXT);
"""


class Destination:
    def __init__(self):
        self.raw = sqlite3.connect(":memory:")
        self.raw.row_factory = sqlite3.Row
        self.raw.executescript(DESTINATION_SCHEMA)
        self.execute_calls = 0
        self.executemany_calls = 0

    def execute(self, sql, params=()):
        self.execute_calls += 1
        return self.raw.execute(sql, params)

    def executemany(self, sql, params):
        self.executemany_calls += 1
        return self.raw.executemany(sql, params)

    def json_value(self, value):
        return json.dumps(value, sort_keys=True)


class PostgresShapedDestination(Destination):
    """Use psycopg write adapters and decoded JSONB reads without a server."""

    def execute(self, sql, params=()):
        result = super().execute(sql, params)
        if "FROM personal_matches WHERE source_system" not in sql:
            return result

        class DecodedJsonbResult:
            def fetchall(self_inner):
                return [
                    {**dict(row), "provenance_json": json.loads(row["provenance_json"])}
                    for row in result.fetchall()
                ]

        return DecodedJsonbResult()

    def executemany(self, sql, params):
        adapted = [
            tuple(
                json.dumps(value.obj, sort_keys=True)
                if isinstance(value, Jsonb) else value
                for value in row
            )
            for row in params
        ]
        return super().executemany(sql, adapted)

    def json_value(self, value):
        return Jsonb(value)


def make_source(path: Path, events=True):
    db = sqlite3.connect(path)
    db.executescript("""
    PRAGMA user_version = 920;
    CREATE TABLE games (
      id INTEGER PRIMARY KEY, started_at TEXT, ended_at TEXT, game_version TEXT,
      set_number TEXT, player_puuid TEXT, final_placement INTEGER,
      queue_type TEXT, match_id TEXT, recording_saved_at TEXT,
      recording_file_path TEXT);
    CREATE TABLE events (
      id INTEGER PRIMARY KEY, game_id INTEGER, timestamp TEXT, event_type TEXT,
      player_id TEXT, round TEXT, stage_type TEXT, key TEXT, data TEXT,
      created_at TEXT, feature TEXT, category TEXT);
    """)
    db.execute("INSERT INTO games VALUES (1,?,?,?,?,?,?,?,?,?,?)", (
        "2026-09-27T01:00:00Z", "2026-09-27T01:30:00Z", "15.20", "18",
        "secret-puuid", 4, "RANKED", "NA1_123", "2026-09-27T01:31:00Z",
        "C:/recordings/game.mp4"))
    if events:
        keys = [
            ("state", "gold", {"gold": 31}),
            ("state", "xp", {"level": 8, "current": 10, "max": 80}),
            ("state", "health", {"health": 42}),
            ("augment", "augment_state", {"slots": ["Augment_A", None, None]}),
            ("augment", "picked_augment", {"name": "Augment_A"}),
            ("store", "shop_pieces", {"units": [{"id": "TFT18_Test", "name": "Test"}]}),
            ("board", "board_pieces", {"units": [{"id": "TFT18_Board", "items": ["Item_A"]}]}),
            ("bench", "bench_pieces", {"units": [{"id": "TFT18_Bench", "star": 2}]}),
            ("bench", "item_bench", {"items": ["Item_B"]}),
            ("roster", "player_status", {"players": [{"id": "opponent"}]}),
            ("round", "round_start", {"round": "4-2"}),
            ("round", "round_end", {"round": "4-2"}),
            ("battle", "battle_start", {"opponent": "player-2"}),
            ("battle", "battle_end", {"outcome": "loss"}),
            ("carousel", "carousel_pieces", {"units": ["TFT18_Carousel"]}),
            ("item", "picked_item", {"item": "Item_C"}),
            ("mystery", "future_event", {"preserve": True}),
        ]
        for index, (event_type, key, payload) in enumerate(keys, 1):
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                index, 1, f"2026-09-27T01:{index:02d}:00Z", event_type, "player",
                "4-2", "planning", key, json.dumps(payload),
                f"2026-09-27T01:{index:02d}:01Z", "overlay", "game"))
        db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
            99, 1, None, "future", "player", "4-3", "planning", "broken",
            "{not-json", "2026-09-27T01:20:00Z", "overlay", "game"))
    db.commit()
    db.close()


class TFTAcademyTests(unittest.TestCase):
    def test_schema_validation_rejects_missing_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.db"
            sqlite3.connect(path).execute("CREATE TABLE games (id INTEGER)").connection.close()
            source = open_source(path)
            try:
                with self.assertRaises(IncompatibleTFTAcademySchema):
                    validate_schema(source)
            finally:
                source.close()

    def test_ingestion_is_idempotent_lossless_and_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tft-events.db"
            make_source(path)
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            destination = Destination()
            first = ingest_tft_academy(path, destination)
            second = ingest_tft_academy(path, destination)
            after = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertEqual(first["matches"], 1)
            self.assertEqual(first["raw_events"], 18)
            self.assertEqual(second["observations"], 18)
            self.assertEqual(first["raw_events_written"], 18)
            self.assertEqual(first["write_batches"], 3)
            self.assertEqual(second["matches_written"], 0)
            self.assertEqual(second["raw_events_written"], 0)
            self.assertEqual(second["write_batches"], 0)
            self.assertEqual(destination.raw.execute("SELECT count(*) FROM personal_matches").fetchone()[0], 1)
            self.assertEqual(destination.raw.execute("SELECT count(*) FROM personal_raw_events").fetchone()[0], 18)
            self.assertEqual(destination.raw.execute("SELECT count(*) FROM personal_observations").fetchone()[0], 18)
            match = destination.raw.execute("SELECT * FROM personal_matches").fetchone()
            self.assertEqual(match["riot_match_id"], "NA1_123")
            self.assertEqual(match["recording_file_path"], "C:/recordings/game.mp4")
            self.assertNotIn("secret-puuid", match["player_puuid_hash"])
            families = {row[0] for row in destination.raw.execute("SELECT family FROM personal_observations")}
            self.assertTrue({
                "gold", "xp_level", "health", "augment_state", "augment_selected",
                "shop_snapshot", "board_snapshot", "bench_snapshot", "item_bench",
                "roster_opponents", "round_start", "round_end", "battle_start",
                "battle_end", "carousel", "item_selected", "unknown",
            }.issubset(families))
            shop = destination.raw.execute("SELECT observation_json FROM personal_observations WHERE family='shop_snapshot'").fetchone()[0]
            self.assertIn("TFT18_Test", shop)
            broken = destination.raw.execute("SELECT raw_payload_text, parse_error FROM personal_raw_events WHERE source_event_id='99'").fetchone()
            self.assertEqual(broken["raw_payload_text"], "{not-json")
            self.assertIn("JSONDecodeError", broken["parse_error"])

    def test_timeline_order_is_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tft-events.db"
            make_source(path)
            destination = Destination()
            ingest_tft_academy(path, destination)
            rows = destination.raw.execute(
                "SELECT source_event_id, source_timestamp, sequence "
                "FROM personal_raw_events ORDER BY sequence"
            ).fetchall()
            self.assertEqual([row["sequence"] for row in rows], list(range(18)))
            # Event 99 has no source timestamp and falls back to created_at=01:20,
            # so it must sort after the exact 01:17 event instead of before all
            # timestamped events merely because SQLite sorts NULL first.
            self.assertEqual(rows[-1]["source_event_id"], "99")
            self.assertEqual(rows[-1]["source_timestamp"], "2026-09-27T01:20:00Z")

    def test_incremental_import_writes_only_new_game_and_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tft-events.db"
            make_source(path)
            destination = Destination()
            ingest_tft_academy(path, destination)
            source = sqlite3.connect(path)
            source.execute("INSERT INTO games VALUES (2,?,?,?,?,?,?,?,?,?,?)", (
                "2026-09-28T01:00:00Z", None, "15.20", "18", "other-puuid",
                None, "RANKED", None, None, None,
            ))
            source.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                100, 2, "2026-09-28T01:01:00Z", "state", "player", "1-1",
                "planning", "gold", '{"gold": 2}', "2026-09-28T01:01:01Z",
                "overlay", "game",
            ))
            source.commit()
            source.close()

            result = ingest_tft_academy(path, destination)

            self.assertEqual(result["matches"], 2)
            self.assertEqual(result["matches_written"], 1)
            self.assertEqual(result["raw_events_written"], 1)
            self.assertEqual(result["unchanged_events"], 18)
            self.assertEqual(result["write_batches"], 3)

    def test_earlier_game_does_not_renumber_existing_game_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tft-events.db"
            make_source(path)
            destination = Destination()
            ingest_tft_academy(path, destination)
            source = sqlite3.connect(path)
            source.execute("INSERT INTO games VALUES (0,?,?,?,?,?,?,?,?,?,?)", (
                "2026-09-26T01:00:00Z", None, "15.20", "18", "earlier-puuid",
                None, "RANKED", None, None, None,
            ))
            source.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                100, 0, "2026-09-26T01:01:00Z", "state", "player", "1-1",
                "planning", "gold", '{"gold": 2}', "2026-09-26T01:01:01Z",
                "overlay", "game",
            ))
            source.commit()
            source.close()

            result = ingest_tft_academy(path, destination)

            self.assertEqual(result["raw_events_written"], 1)
            self.assertEqual(result["unchanged_events"], 18)
            sequences = destination.raw.execute(
                "SELECT sequence FROM personal_raw_events "
                "WHERE match_ingest_id=(SELECT ingest_id FROM personal_matches "
                "WHERE source_game_id='1') ORDER BY sequence"
            ).fetchall()
            self.assertEqual([row[0] for row in sequences], list(range(18)))

    def test_postgres_jsonb_shapes_do_not_rewrite_identical_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tft-events.db"
            make_source(path)
            destination = PostgresShapedDestination()

            first = ingest_tft_academy(path, destination)
            second = ingest_tft_academy(path, destination)

            self.assertEqual(first["matches_written"], 1)
            self.assertEqual(second["matches_written"], 0)
            self.assertEqual(second["write_batches"], 0)

    def test_existing_game_and_event_updates_are_not_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tft-events.db"
            make_source(path)
            destination = Destination()
            ingest_tft_academy(path, destination)
            source = sqlite3.connect(path)
            source.execute(
                "UPDATE games SET final_placement=2, ended_at=? WHERE id=1",
                ("2026-09-27T01:32:00Z",),
            )
            source.execute(
                "UPDATE events SET data=?, event_type=? WHERE id=1",
                ('{"gold": 99}', "updated_state"),
            )
            source.commit()
            source.close()

            result = ingest_tft_academy(path, destination)

            self.assertEqual(result["matches_written"], 1)
            self.assertEqual(result["raw_events_written"], 1)
            match = destination.raw.execute(
                "SELECT final_placement, ended_at FROM personal_matches"
            ).fetchone()
            self.assertEqual((match[0], match[1]), (2, "2026-09-27T01:32:00Z"))
            event = destination.raw.execute(
                "SELECT event_type, raw_payload_text FROM personal_raw_events "
                "WHERE source_event_id='1'"
            ).fetchone()
            self.assertEqual((event[0], event[1]), ("updated_state", '{"gold": 99}'))
            observation = destination.raw.execute(
                "SELECT observation_json FROM personal_observations "
                "WHERE raw_event_ingest_id=(SELECT ingest_id FROM personal_raw_events "
                "WHERE source_event_id='1')"
            ).fetchone()[0]
            self.assertEqual(json.loads(observation)["value"]["gold"], 99)

    def test_importer_uses_batched_write_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_path = Path(tmp) / "tft-events.db"
            destination_path = Path(tmp) / "destination.db"
            make_source(source_path)
            with connect(path=destination_path) as destination:
                initialize(destination)
                calls = []
                raw = destination.raw
                original = raw.executemany

                class RecordingRaw:
                    def __getattr__(self, name):
                        return getattr(raw, name)

                    def executemany(self, sql, params):
                        values = list(params)
                        calls.append((sql, len(values)))
                        return original(sql, values)

                destination.raw = RecordingRaw()
                result = ingest_tft_academy(source_path, destination)

            self.assertEqual([count for _, count in calls], [1, 18, 18])
            self.assertEqual(result["write_batches"], 3)

    def test_postgres_adapter_batches_and_converts_placeholders_without_credentials(self):
        class FakePostgresCursor:
            def __init__(self):
                self.calls = []

            def executemany(self, sql, params):
                self.calls.append((sql, list(params)))

        class FakePostgresConnection:
            def __init__(self):
                self.cursor_instance = FakePostgresCursor()
                self.cursor_calls = 0

            def cursor(self):
                self.cursor_calls += 1
                return self.cursor_instance

        raw = FakePostgresConnection()
        destination = DatabaseConnection(raw, "postgres")

        result = destination.executemany(
            "INSERT INTO example (one, two) VALUES (?, ?)",
            [(1, 2), (3, 4)],
        )

        self.assertIs(result, raw.cursor_instance)
        self.assertEqual(raw.cursor_calls, 1)
        self.assertEqual(
            raw.cursor_instance.calls,
            [("INSERT INTO example (one, two) VALUES (%s, %s)", [(1, 2), (3, 4)])],
        )

    def test_failure_rolls_back_all_batched_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source_path = Path(tmp) / "tft-events.db"
            destination_path = Path(tmp) / "destination.db"
            make_source(source_path, events=False)
            source = sqlite3.connect(source_path)
            source.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                1, 999, None, "state", "player", "1-1", "planning", "gold",
                '{"gold": 2}', None, "overlay", "game",
            ))
            source.commit()
            source.close()

            with self.assertRaises(IncompatibleTFTAcademySchema):
                with connect(path=destination_path) as destination:
                    initialize(destination)
                    ingest_tft_academy(source_path, destination)

            with connect(path=destination_path) as destination:
                self.assertEqual(
                    destination.execute("SELECT count(*) FROM personal_matches").fetchone()[0],
                    0,
                )


if __name__ == "__main__":
    unittest.main()

