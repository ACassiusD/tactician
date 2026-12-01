"""Safe, bounded reads over normalized personal-game observations."""

from __future__ import annotations

import json
import re
from typing import Any

from tactician.db import DatabaseConnection


DEFAULT_LIMIT = 50
MAX_LIMIT = 100
MAX_OFFSET = 100_000

_SENSITIVE_OBSERVATION_KEYS = {
    "accesstoken",
    "apikey",
    "apitoken",
    "authorization",
    "clientsecret",
    "cookie",
    "cookies",
    "credentials",
    "databaseurl",
    "databasepassword",
    "dbpassword",
    "password",
    "secret",
    "recordingfilepath",
    "recordingpath",
    "refreshtoken",
    "secrettoken",
    "token",
}


def _safe_observation(value: Any) -> Any:
    """Recursively project normalized JSON without known private fields."""
    if isinstance(value, str):
        value = json.loads(value)

    return _sanitize_observation_value(value)


def _sanitize_observation_value(value: Any) -> Any:
    """Sanitize an already-decoded observation value, including containers."""
    if isinstance(value, dict):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            canonical_key = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if "puuid" in canonical_key or canonical_key in _SENSITIVE_OBSERVATION_KEYS:
                continue
            safe[key] = _sanitize_observation_value(item)
        return safe
    if isinstance(value, list):
        return [_sanitize_observation_value(item) for item in value]
    return value


def personal_game_timeline(
    connection: DatabaseConnection,
    *,
    match_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    round_label: str | None = None,
    stage_type: str | None = None,
    family: str | None = None,
) -> dict[str, Any]:
    """Read one match's normalized timeline through a privacy-safe projection.

    ``match_id`` accepts the stored Riot match ID, source game ID, or stable
    ingest ID. Omitting it selects the most recently started imported match.
    Raw-event payloads and sensitive match columns are deliberately never read.
    """
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if not 0 <= offset <= MAX_OFFSET:
        raise ValueError(f"offset must be between 0 and {MAX_OFFSET}")

    available = connection.execute("SELECT COUNT(*) AS count FROM personal_matches").fetchone()["count"]
    if available == 0:
        return {
            "status": "no_personal_matches",
            "message": "No personal matches have been imported.",
            "match": None,
            "observations": [],
            "pagination": {"limit": limit, "offset": offset, "returned": 0, "has_more": False},
        }

    if match_id is None:
        match = connection.execute(
            """SELECT ingest_id, source_system, source_game_id, riot_match_id,
                      started_at, ended_at, game_version, set_number,
                      final_placement, queue_type, adapter_version, source_app_version
               FROM personal_matches
               ORDER BY CASE WHEN started_at IS NULL THEN 1 ELSE 0 END,
                        started_at DESC, ingest_id DESC
               LIMIT 1"""
        ).fetchone()
        selection = "latest"
    else:
        match = connection.execute(
            """SELECT ingest_id, source_system, source_game_id, riot_match_id,
                      started_at, ended_at, game_version, set_number,
                      final_placement, queue_type, adapter_version, source_app_version
               FROM personal_matches
               WHERE ingest_id = ? OR source_game_id = ? OR riot_match_id = ?
               ORDER BY ingest_id LIMIT 1""",
            (match_id, match_id, match_id),
        ).fetchone()
        selection = "specific"

    if match is None:
        return {
            "status": "requested_match_not_found",
            "message": "The requested personal match was not found.",
            "requested_match_id": match_id,
            "match": None,
            "observations": [],
            "pagination": {"limit": limit, "offset": offset, "returned": 0, "has_more": False},
        }

    clauses = ["o.match_ingest_id = ?"]
    parameters: list[Any] = [match["ingest_id"]]
    for column, value in (("round_label", round_label), ("stage_type", stage_type), ("family", family)):
        if value is not None:
            clauses.append(f"o.{column} = ?")
            parameters.append(value)
    where = " AND ".join(clauses)
    rows = connection.execute(
        f"""SELECT o.family, o.observation_json, o.round_label, o.stage_type,
                   o.source_timestamp, o.timestamp_precision,
                   o.timestamp_confidence, o.sequence, r.source_event_id
            FROM personal_observations o
            JOIN personal_raw_events r ON r.ingest_id = o.raw_event_ingest_id
            WHERE {where}
            ORDER BY o.sequence, o.ingest_id
            LIMIT ? OFFSET ?""",
        (*parameters, limit + 1, offset),
    ).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    observations = [
        {
            "sequence": row["sequence"],
            "family": row["family"],
            "round": row["round_label"],
            "stage": row["stage_type"],
            "source_timestamp": row["source_timestamp"],
            "timestamp_precision": row["timestamp_precision"],
            "timestamp_confidence": row["timestamp_confidence"],
            "observation": _safe_observation(row["observation_json"]),
            "provenance": {
                "source_system": match["source_system"],
                "source_game_id": match["source_game_id"],
                "source_event_id": row["source_event_id"],
                "adapter_version": match["adapter_version"],
                "normalized_from_authoritative_raw_event": True,
            },
        }
        for row in rows
    ]
    return {
        "status": "timeline_ready",
        "selection": selection,
        "match": {
            "source_system": match["source_system"],
            "source_game_id": match["source_game_id"],
            "riot_match_id": match["riot_match_id"],
            "started_at": match["started_at"],
            "ended_at": match["ended_at"],
            "game_version": match["game_version"],
            "set_number": match["set_number"],
            "final_placement": match["final_placement"],
            "queue_type": match["queue_type"],
            "source_app_version": match["source_app_version"],
        },
        "filters": {"round": round_label, "stage": stage_type, "family": family},
        "observations": observations,
        "pagination": {
            "limit": limit,
            "offset": offset,
            "returned": len(observations),
            "has_more": has_more,
            "next_offset": offset + len(observations) if has_more else None,
        },
    }
