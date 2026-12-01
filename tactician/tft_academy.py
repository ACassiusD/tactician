from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ADAPTER_VERSION = "1"
SOURCE_SYSTEM = "tft_academy"
OBSERVED_APP_VERSION = "0.9.20"
BATCH_SIZE = 1000

REQUIRED_COLUMNS = {
    "games": {
        "id", "started_at", "ended_at", "game_version", "set_number",
        "player_puuid", "final_placement", "queue_type", "match_id",
        "recording_saved_at", "recording_file_path",
    },
    "events": {
        "id", "game_id", "timestamp", "event_type", "player_id", "round",
        "stage_type", "key", "data", "created_at", "feature", "category",
    },
}


class IncompatibleTFTAcademySchema(ValueError):
    pass


def _stable_id(*parts: object) -> str:
    value = "\x1f".join("" if part is None else str(part) for part in parts)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_source(path: Path | str) -> sqlite3.Connection:
    source = Path(path).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    uri = f"{source.as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def validate_schema(connection: sqlite3.Connection) -> dict[str, Any]:
    observed: dict[str, list[str]] = {}
    for table, required in REQUIRED_COLUMNS.items():
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
        missing = sorted(required.difference(columns))
        if missing:
            raise IncompatibleTFTAcademySchema(
                f"TFT Academy {OBSERVED_APP_VERSION} contract mismatch: "
                f"{table} is missing {', '.join(missing)}"
            )
        observed[table] = sorted(columns)
    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    canonical = json.dumps(observed, sort_keys=True, separators=(",", ":"))
    return {
        "app_version": OBSERVED_APP_VERSION,
        "sqlite_user_version": user_version,
        "schema_fingerprint": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "columns": observed,
    }


def _event_family(event_type: str | None, key: str | None) -> str:
    marker = f"{event_type or ''}/{key or ''}".lower()
    if "picked_augment" in marker:
        return "augment_selected"
    if "augment" in marker:
        return "augment_state"
    if "item_bench" in marker:
        return "item_bench"
    if "shop" in marker or "store" in marker:
        return "shop_snapshot"
    if "opponent_board" in marker:
        return "opponent_board_snapshot"
    if "board" in marker:
        return "board_snapshot"
    if "bench" in marker:
        return "bench_snapshot"
    if "gold" in marker:
        return "gold"
    if "xp" in marker or "experience" in marker:
        return "xp_level"
    if "health" in marker:
        return "health"
    if "carousel" in marker:
        return "carousel"
    if "picked_item" in marker or "item_select" in marker:
        return "item_selected"
    if "battle" in marker:
        if "start" in marker:
            return "battle_start"
        if "end" in marker or "outcome" in marker:
            return "battle_end"
        return "battle"
    if "round" in marker:
        if "start" in marker:
            return "round_start"
        if "end" in marker:
            return "round_end"
        return "round"
    if "roster" in marker or "opponent" in marker or "player_status" in marker:
        return "roster_opponents"
    return "unknown"


def _parse_payload(raw: Any) -> tuple[Any, str | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, str):
        raw = str(raw)
    try:
        return json.loads(raw), None
    except (TypeError, json.JSONDecodeError) as error:
        return None, f"{type(error).__name__}: {error}"


def _timestamp_metadata(row: sqlite3.Row) -> tuple[str | None, str, str]:
    if row["timestamp"] is not None:
        return str(row["timestamp"]), "source_timestamp", "exact"
    if row["created_at"]:
        return str(row["created_at"]), "created_at", "fallback"
    if row["round"]:
        return None, "round_only", "coarse"
    return None, "unavailable", "unknown"


def _row_value(row: Any, name: str) -> Any:
    """Read a column from sqlite.Row, psycopg dict rows, or test doubles."""
    return row[name]


def _json_comparable(value: Any) -> Any:
    # psycopg adapts outgoing JSON/JSONB values with a lightweight wrapper,
    # while returning those same columns as decoded Python objects.
    if type(value).__module__ == "psycopg.types.json" and hasattr(value, "obj"):
        value = value.obj
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _batches(values: list[tuple[Any, ...]]):
    for offset in range(0, len(values), BATCH_SIZE):
        yield values[offset:offset + BATCH_SIZE]


def _execute_batches(destination: Any, sql: str, values: list[tuple[Any, ...]]) -> int:
    count = 0
    for batch in _batches(values):
        destination.executemany(sql, batch)
        count += 1
    return count


def ingest_tft_academy(source_path: Path | str, destination: Any) -> dict[str, int | str]:
    source_path = Path(source_path).resolve()
    source = open_source(source_path)
    try:
        schema = validate_schema(source)
        games = source.execute("SELECT * FROM games ORDER BY started_at, id").fetchall()
        events = source.execute(
            """SELECT * FROM events
               ORDER BY game_id, COALESCE(timestamp, created_at), id"""
        ).fetchall()
    finally:
        source.close()

    ingested_at = _utc_now()
    existing_matches = {
        str(_row_value(row, "source_game_id")): row
        for row in destination.execute(
            """SELECT source_game_id, riot_match_id, player_puuid_hash, started_at,
                      ended_at, game_version, set_number, final_placement, queue_type,
                      recording_saved_at, recording_file_path, adapter_version,
                      source_app_version, source_schema_version, schema_fingerprint,
                      provenance_json
               FROM personal_matches WHERE source_system = ?""",
            (SOURCE_SYSTEM,),
        ).fetchall()
    }
    game_ids: dict[str, str] = {}
    match_values: list[tuple[Any, ...]] = []
    for game in games:
        source_game_id = str(game["id"])
        match_ingest_id = _stable_id(SOURCE_SYSTEM, source_game_id)
        game_ids[source_game_id] = match_ingest_id
        puuid_hash = (
            _stable_id("riot_puuid", game["player_puuid"])
            if game["player_puuid"] else None
        )
        provenance = {
            "source_system": SOURCE_SYSTEM,
            "source_database_name": source_path.name,
            "source_game_id": source_game_id,
            "adapter_version": ADAPTER_VERSION,
            "source_app_version": OBSERVED_APP_VERSION,
            "sqlite_user_version": schema["sqlite_user_version"],
            "schema_fingerprint": schema["schema_fingerprint"],
            "copy_safe_read_only": True,
        }
        values = (
            match_ingest_id, SOURCE_SYSTEM, source_game_id, game["match_id"],
            puuid_hash, game["started_at"], game["ended_at"], game["game_version"],
            game["set_number"], game["final_placement"], game["queue_type"],
            game["recording_saved_at"], game["recording_file_path"],
            ADAPTER_VERSION, OBSERVED_APP_VERSION, str(schema["sqlite_user_version"]),
            schema["schema_fingerprint"], destination.json_value(provenance), ingested_at,
        )
        existing = existing_matches.get(source_game_id)
        comparable = values[3:17] + (_json_comparable(values[17]),)
        if existing is not None:
            stored = tuple(_row_value(existing, name) for name in (
                "riot_match_id", "player_puuid_hash", "started_at", "ended_at",
                "game_version", "set_number", "final_placement", "queue_type",
                "recording_saved_at", "recording_file_path", "adapter_version",
                "source_app_version", "source_schema_version", "schema_fingerprint",
            )) + (_json_comparable(_row_value(existing, "provenance_json")),)
            if comparable == stored:
                continue
        match_values.append(values)

    match_sql = """INSERT INTO personal_matches (
                ingest_id, source_system, source_game_id, riot_match_id,
                player_puuid_hash, started_at, ended_at, game_version, set_number,
                final_placement, queue_type, recording_saved_at,
                recording_file_path, adapter_version, source_app_version,
                source_schema_version, schema_fingerprint, provenance_json, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ingest_id) DO UPDATE SET
                riot_match_id=excluded.riot_match_id,
                player_puuid_hash=excluded.player_puuid_hash,
                started_at=excluded.started_at,
                ended_at=excluded.ended_at,
                game_version=excluded.game_version,
                set_number=excluded.set_number,
                final_placement=excluded.final_placement,
                queue_type=excluded.queue_type,
                recording_saved_at=excluded.recording_saved_at,
                recording_file_path=excluded.recording_file_path,
                adapter_version=excluded.adapter_version,
                source_app_version=excluded.source_app_version,
                source_schema_version=excluded.source_schema_version,
                schema_fingerprint=excluded.schema_fingerprint,
                provenance_json=excluded.provenance_json,
                ingested_at=excluded.ingested_at"""
    batch_count = _execute_batches(destination, match_sql, match_values)

    existing_events = {
        (str(_row_value(row, "source_game_id")), str(_row_value(row, "source_event_id"))): row
        for row in destination.execute(
            """SELECT m.source_game_id, e.source_event_id, e.event_type, e.event_key,
                      e.player_id, e.round_label, e.stage_type, e.source_timestamp,
                      e.created_at, e.feature, e.category, e.raw_payload_text,
                      e.sequence
               FROM personal_raw_events e
               JOIN personal_matches m ON m.ingest_id = e.match_ingest_id
               WHERE m.source_system = ?""",
            (SOURCE_SYSTEM,),
        ).fetchall()
    }

    raw_values: list[tuple[Any, ...]] = []
    observation_values: list[tuple[Any, ...]] = []
    sequence_by_game: dict[str, int] = {}
    for event in events:
        source_game_id = str(event["game_id"])
        if source_game_id not in game_ids:
            raise IncompatibleTFTAcademySchema(
                f"event {event['id']} references missing game {source_game_id}"
            )
        match_ingest_id = game_ids[source_game_id]
        sequence = sequence_by_game.get(source_game_id, 0)
        sequence_by_game[source_game_id] = sequence + 1
        source_event_id = str(event["id"])
        raw_event_id = _stable_id(SOURCE_SYSTEM, source_game_id, source_event_id)
        raw_text = event["data"] if event["data"] is not None else ""
        parsed, parse_error = _parse_payload(raw_text)
        family = _event_family(event["event_type"], event["key"])
        source_timestamp, precision, confidence = _timestamp_metadata(event)
        provenance = {
            "source_system": SOURCE_SYSTEM,
            "source_game_id": source_game_id,
            "source_event_id": source_event_id,
            "adapter_version": ADAPTER_VERSION,
            "authoritative_raw_event": True,
        }
        raw_value = (
            raw_event_id, match_ingest_id, source_event_id, event["event_type"],
            event["key"], event["player_id"], event["round"], event["stage_type"],
            source_timestamp, event["created_at"], event["feature"], event["category"],
            raw_text, destination.json_value(parsed) if isinstance(parsed, dict) else
            destination.json_value({"value": parsed}) if parsed is not None else None,
            parse_error, destination.json_value(provenance), sequence, ingested_at,
        )
        existing = existing_events.get((source_game_id, source_event_id))
        incoming_signature = raw_value[3:13] + (sequence,)
        if existing is not None:
            stored_signature = tuple(_row_value(existing, name) for name in (
                "event_type", "event_key", "player_id", "round_label", "stage_type",
                "source_timestamp", "created_at", "feature", "category",
                "raw_payload_text", "sequence",
            ))
            if incoming_signature == stored_signature:
                continue
        raw_values.append(raw_value)
        observation = {
            "family": family,
            "event_type": event["event_type"],
            "key": event["key"],
            "value": parsed,
        }
        observation_id = _stable_id(raw_event_id, "normalization", ADAPTER_VERSION)
        observation_values.append((
            observation_id, raw_event_id, match_ingest_id, family,
            destination.json_value(observation), event["round"], event["stage_type"],
            source_timestamp, precision, confidence,
            destination.json_value({
                "adapter_version": ADAPTER_VERSION,
                "derived_from_raw_event": raw_event_id,
                "regeneratable": True,
            }), sequence, ingested_at,
        ))

    raw_sql = """INSERT INTO personal_raw_events (
                ingest_id, match_ingest_id, source_event_id, event_type, event_key,
                player_id, round_label, stage_type, source_timestamp, created_at,
                feature, category, raw_payload_text, raw_payload_json, parse_error,
                provenance_json, sequence, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ingest_id) DO UPDATE SET
                event_type=excluded.event_type,
                event_key=excluded.event_key,
                player_id=excluded.player_id,
                round_label=excluded.round_label,
                stage_type=excluded.stage_type,
                source_timestamp=excluded.source_timestamp,
                created_at=excluded.created_at,
                feature=excluded.feature,
                category=excluded.category,
                raw_payload_text=excluded.raw_payload_text,
                raw_payload_json=excluded.raw_payload_json,
                parse_error=excluded.parse_error,
                provenance_json=excluded.provenance_json,
                sequence=excluded.sequence,
                ingested_at=excluded.ingested_at"""
    batch_count += _execute_batches(destination, raw_sql, raw_values)
    observation_sql = """INSERT INTO personal_observations (
                ingest_id, raw_event_ingest_id, match_ingest_id, family,
                observation_json, round_label, stage_type, source_timestamp,
                timestamp_precision, timestamp_confidence, provenance_json,
                sequence, generated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ingest_id) DO UPDATE SET
                family=excluded.family,
                observation_json=excluded.observation_json,
                round_label=excluded.round_label,
                stage_type=excluded.stage_type,
                source_timestamp=excluded.source_timestamp,
                timestamp_precision=excluded.timestamp_precision,
                timestamp_confidence=excluded.timestamp_confidence,
                provenance_json=excluded.provenance_json,
                sequence=excluded.sequence,
                generated_at=excluded.generated_at"""
    batch_count += _execute_batches(destination, observation_sql, observation_values)

    return {
        "matches": len(games),
        "raw_events": len(events),
        "observations": len(events),
        "matches_written": len(match_values),
        "raw_events_written": len(raw_values),
        "observations_written": len(observation_values),
        "unchanged_events": len(events) - len(raw_values),
        "write_batches": batch_count,
        "schema_fingerprint": str(schema["schema_fingerprint"]),
    }

