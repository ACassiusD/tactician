"""Curated, provenance-preserving coaching exemplars and retrieval."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from tactician.db import DatabaseConnection


TEMPORAL_CLASSES = {"durable_reasoning", "patch_sensitive_claim"}
CLUSTER_STANCES = {"supports", "contradicts", "conditional", "adjacent"}

COACHING_QUERY_ALIASES = {
    "augment_choice": ("augment", "augment choice"),
    "economy": ("econ", "economy", "gold", "interest"),
    "hp_management": ("hp", "health", "life"),
    "item_slam": ("slam", "component"),
    "itemization": ("item", "itemization"),
    "late_game_cap": ("cap", "capping", "late game", "level 9"),
    "leveling": ("level", "leveling", "xp"),
    "pivot_transition": ("pivot", "transition"),
    "positioning": ("position", "positioning"),
    "rolldown": ("roll", "rolling", "rolldown", "roll down"),
    "scouting_contest": ("contest", "contested", "scout", "scouting"),
    "strongest_board": ("board", "board strength", "strongest board", "tempo"),
}
_QUERY_WORD = re.compile(r"[a-z0-9]+")
_QUERY_STOP_WORDS = {
    "a", "an", "and", "are", "before", "can", "do", "for", "from", "how",
    "i", "in", "is", "me", "my", "of", "on", "or", "should", "the", "to",
    "what", "when", "with",
}


@dataclass(frozen=True)
class ExemplarFilters:
    decision_family: str | None = None
    stage: str | None = None
    round_label: str | None = None
    hp_band: str | None = None
    economy_band: str | None = None
    set_number: str | None = None
    patch: str | None = None
    temporal_class: str | None = None
    tags: tuple[str, ...] = ()


def _deep_link(url: str, seconds: int) -> str:
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "t"]
    query.append(("t", f"{seconds}s"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def ingest_exemplars(connection: DatabaseConnection, path: Path) -> tuple[int, int]:
    """Validate curated extraction against canonical transcript text, then upsert it."""
    records = json.loads(path.read_text(encoding="utf-8"))["exemplars"]
    changed = 0
    for record in records:
        temporal_class = record["temporal_class"]
        if temporal_class not in TEMPORAL_CLASSES:
            raise ValueError(f"Invalid temporal_class for {record['exemplar_key']}")
        if temporal_class == "patch_sensitive_claim" and not (
            record.get("patch") or record.get("set_number")
        ):
            raise ValueError(f"Patch-sensitive exemplar lacks temporal scope: {record['exemplar_key']}")
        if record["end_seconds"] <= record["start_seconds"]:
            raise ValueError(f"Invalid source span: {record['exemplar_key']}")

        document = connection.execute(
            "SELECT * FROM documents WHERE source_key = ?", (record["document_source_key"],)
        ).fetchone()
        if not document:
            raise ValueError(f"Transcript not ingested: {record['document_source_key']}")
        source_span = record["source_span_text"]
        if source_span not in document["body"]:
            raise ValueError(f"Source span is not verbatim transcript text: {record['exemplar_key']}")
        unit = connection.execute(
            """
            SELECT * FROM evidence_units WHERE document_id = ?
              AND CAST(json_extract(metadata_json, '$.start_seconds') AS INTEGER) <= ?
              AND CAST(json_extract(metadata_json, '$.end_seconds') AS INTEGER) > ?
            ORDER BY sequence DESC
            LIMIT 1
            """ if not connection.is_postgres else """
            SELECT * FROM evidence_units WHERE document_id = ?
              AND (metadata_json->>'start_seconds')::integer <= ?
              AND (metadata_json->>'end_seconds')::integer > ?
            ORDER BY sequence DESC
            LIMIT 1
            """,
            (document["id"], record["start_seconds"], record["start_seconds"]),
        ).fetchone()
        if not unit or source_span.splitlines()[0] not in unit["text"]:
            raise ValueError(f"Source span does not begin in resolved evidence unit: {record['exemplar_key']}")

        payload = (
            record["exemplar_key"], document["id"], unit["id"], record["creator"],
            record["decision_family"], temporal_class, record.get("stage"),
            record.get("round_label"), record.get("hp_band"), record.get("economy_band"),
            record.get("set_number"), record.get("patch"), document["published_at"],
            datetime.now(timezone.utc).isoformat(), record["start_seconds"],
            record["end_seconds"], source_span,
            _deep_link(document["url"], record["start_seconds"]),
            connection.json_value(record.get("observed_state", {})),
            connection.json_value(record.get("options", [])), record.get("chosen_action"),
            record.get("rationale"),
            connection.json_value(record.get("revision_conditions", [])),
            connection.json_value(record.get("objectives", [])), record.get("outcome"),
            record["confidence"], record.get("ambiguity"), record.get("disagreement_group"),
            connection.json_value(record.get("retrieval_tags", [])), record["extraction_version"],
        )
        # Explicit column order keeps raw span and derived interpretation visibly separate.
        sql = """INSERT INTO coaching_exemplars (
            exemplar_key, document_id, evidence_unit_id, creator, decision_family,
            temporal_class, stage, round_label, hp_band, economy_band, set_number, patch,
            published_at, ingested_at, start_seconds, end_seconds, source_span_text, direct_url,
            observed_state_json, options_json, chosen_action, rationale,
            revision_conditions_json, objectives_json, outcome, confidence, ambiguity,
            disagreement_group, retrieval_tags_json, extraction_version
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(exemplar_key) DO UPDATE SET
            document_id=excluded.document_id, evidence_unit_id=excluded.evidence_unit_id,
            creator=excluded.creator, decision_family=excluded.decision_family,
            temporal_class=excluded.temporal_class, stage=excluded.stage,
            round_label=excluded.round_label, hp_band=excluded.hp_band,
            economy_band=excluded.economy_band, set_number=excluded.set_number,
            patch=excluded.patch, published_at=excluded.published_at,
            ingested_at=excluded.ingested_at, start_seconds=excluded.start_seconds,
            end_seconds=excluded.end_seconds, direct_url=excluded.direct_url,
            source_span_text=excluded.source_span_text,
            observed_state_json=excluded.observed_state_json,
            options_json=excluded.options_json, chosen_action=excluded.chosen_action,
            rationale=excluded.rationale,
            revision_conditions_json=excluded.revision_conditions_json,
            objectives_json=excluded.objectives_json, outcome=excluded.outcome,
            confidence=excluded.confidence, ambiguity=excluded.ambiguity,
            disagreement_group=excluded.disagreement_group,
            retrieval_tags_json=excluded.retrieval_tags_json,
            extraction_version=excluded.extraction_version"""
        connection.execute(sql, payload)
        changed += 1
    return len(records), changed


def ingest_reasoning_clusters(connection: DatabaseConnection, path: Path) -> tuple[int, int]:
    """Upsert disposable groupings that point back to canonical exemplars."""
    records = json.loads(path.read_text(encoding="utf-8"))["clusters"]
    memberships = 0
    for record in records:
        temporal_class = record["temporal_class"]
        patches = record.get("compatible_patches", [])
        if temporal_class not in TEMPORAL_CLASSES:
            raise ValueError(f"Invalid cluster temporal_class: {record['cluster_key']}")
        if temporal_class == "patch_sensitive_claim" and not (
            record.get("set_number") and patches
        ):
            raise ValueError(f"Patch-sensitive cluster lacks an explicit window: {record['cluster_key']}")
        connection.execute(
            """INSERT INTO reasoning_clusters (
                cluster_key, decision_principle, decision_family, temporal_class,
                set_number, compatible_patches_json, material_differences, extraction_version
            ) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(cluster_key) DO UPDATE SET
                decision_principle=excluded.decision_principle,
                decision_family=excluded.decision_family,
                temporal_class=excluded.temporal_class, set_number=excluded.set_number,
                compatible_patches_json=excluded.compatible_patches_json,
                material_differences=excluded.material_differences,
                extraction_version=excluded.extraction_version""",
            (record["cluster_key"], record["decision_principle"], record["decision_family"],
             temporal_class, record.get("set_number"), connection.json_value(patches),
             record["material_differences"], record["extraction_version"]),
        )
        cluster = connection.execute(
            "SELECT id FROM reasoning_clusters WHERE cluster_key = ?", (record["cluster_key"],)
        ).fetchone()
        connection.execute("DELETE FROM reasoning_cluster_members WHERE cluster_id = ?",
                           (cluster["id"],))
        for member in record["members"]:
            if member["stance"] not in CLUSTER_STANCES:
                raise ValueError(f"Invalid cluster stance: {member['stance']}")
            exemplar = connection.execute(
                "SELECT id, temporal_class, set_number, patch FROM coaching_exemplars "
                "WHERE exemplar_key = ?", (member["exemplar_key"],)
            ).fetchone()
            if not exemplar:
                raise ValueError(f"Cluster exemplar not ingested: {member['exemplar_key']}")
            if temporal_class == "patch_sensitive_claim" and (
                exemplar["temporal_class"] != temporal_class
                or exemplar["set_number"] != record["set_number"]
                or exemplar["patch"] not in patches
            ):
                raise ValueError(f"Patch-incompatible cluster member: {member['exemplar_key']}")
            connection.execute(
                "INSERT INTO reasoning_cluster_members "
                "(cluster_id, exemplar_id, stance, conditions) VALUES (?,?,?,?)",
                (cluster["id"], exemplar["id"], member["stance"], member.get("conditions")),
            )
            memberships += 1
    return len(records), memberships


def retrieve_reasoning_clusters(connection: DatabaseConnection, *, set_number: str | None = None,
                                patch: str | None = None) -> list[dict]:
    """Return compatible clusters plus their source-derived exemplars."""
    rows = connection.execute("SELECT * FROM reasoning_clusters ORDER BY cluster_key").fetchall()
    results = []
    for raw in rows:
        cluster = dict(raw)
        patches = _json(cluster.pop("compatible_patches_json"))
        if cluster["temporal_class"] == "patch_sensitive_claim":
            if set_number != cluster["set_number"] or patch not in patches:
                continue
        members = connection.execute(
            """SELECT m.stance, m.conditions, c.*, d.source_key, d.title
               FROM reasoning_cluster_members m
               JOIN coaching_exemplars c ON c.id=m.exemplar_id
               JOIN documents d ON d.id=c.document_id
               WHERE m.cluster_id=? ORDER BY c.creator, c.exemplar_key""", (cluster["id"],)
        ).fetchall()
        exemplars = []
        for raw_member in members:
            member = dict(raw_member)
            for field in ("observed_state_json", "options_json", "revision_conditions_json",
                          "objectives_json", "retrieval_tags_json"):
                member[field.removesuffix("_json")] = _json(member.pop(field))
            member["content_kind"] = "source_derived_exemplar"
            exemplars.append(member)
        cluster["compatible_patches"] = patches
        cluster["exemplars"] = exemplars
        cluster["independent_creator_count"] = len({item["creator"] for item in exemplars})
        cluster["source_document_count"] = len({item["document_id"] for item in exemplars})
        cluster["content_kind"] = "derived_reasoning_cluster"
        results.append(cluster)
    return results


def retrieve_exemplars(connection: DatabaseConnection, filters: ExemplarFilters,
                       limit: int = 10) -> list[dict]:
    if filters.temporal_class and filters.temporal_class not in TEMPORAL_CLASSES:
        raise ValueError("Unknown temporal_class")
    clauses, params = [], []
    for column in ("decision_family", "stage", "round_label", "hp_band", "economy_band",
                   "set_number", "patch", "temporal_class"):
        value = getattr(filters, column)
        if value is not None:
            clauses.append(f"c.{column} = ?")
            params.append(value)
    sql = """SELECT c.*, d.source_key, d.title, d.url AS document_url,
                    d.metadata_json AS document_metadata_json,
                    e.external_id AS unit_external_id, e.parent_id AS unit_parent_id,
                    e.unit_type, e.sequence AS unit_sequence, e.author AS unit_author,
                    e.text AS unit_text, e.direct_url AS unit_direct_url,
                    e.published_at AS unit_published_at,
                    e.fetched_at AS unit_fetched_at,
                    e.metadata_json AS unit_metadata_json
             FROM coaching_exemplars c
             JOIN documents d ON d.id=c.document_id
             JOIN evidence_units e ON e.id=c.evidence_unit_id"""
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY c.published_at DESC, c.id LIMIT ?"
    rows = connection.execute(sql, (*params, limit * 5)).fetchall()
    results = []
    for row in rows:
        item = dict(row)
        for field in ("observed_state_json", "options_json", "revision_conditions_json",
                      "objectives_json", "retrieval_tags_json", "document_metadata_json",
                      "unit_metadata_json"):
            item[field.removesuffix("_json")] = _json(item.pop(field))
        if filters.tags and not set(filters.tags).issubset(item["retrieval_tags"]):
            continue
        item["content_kind"] = "source_derived_exemplar"
        results.append(item)
        if len(results) == limit:
            break
    return results


def match_exemplars(connection: DatabaseConnection, query: str, *, patch: str | None = None,
                    creator: str | None = None, since: datetime | None = None,
                    limit: int = 10) -> list[dict]:
    """Match natural-language context against curated exemplar fields.

    This intentionally searches only the disposable exemplar interpretation,
    while every result continues to cite its canonical transcript span. A patch
    filter admits exact-patch claims and durable reasoning; patch-sensitive
    claims with another or unknown patch are never generalized to the request.
    """
    rows = retrieve_exemplars(connection, ExemplarFilters(), limit=10_000)
    normalized = " ".join(_QUERY_WORD.findall(query.lower()))
    query_words = {word for word in normalized.split() if word not in _QUERY_STOP_WORDS}
    requested_families = {
        family for family, aliases in COACHING_QUERY_ALIASES.items()
        if any(alias in normalized for alias in aliases)
    }
    scored = []
    for row in rows:
        if creator and row["creator"] != creator:
            continue
        if since is not None:
            if not row["published_at"]:
                continue
            published = datetime.fromisoformat(row["published_at"].replace("Z", "+00:00"))
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            if published.astimezone(timezone.utc) < since.astimezone(timezone.utc):
                continue
        if patch and row["temporal_class"] == "patch_sensitive_claim" and row["patch"] != patch:
            continue
        searchable_values = [
            row["decision_family"], row.get("stage"), row.get("round_label"),
            row.get("hp_band"), row.get("economy_band"), row.get("chosen_action"),
            row.get("rationale"), row.get("ambiguity"), row.get("outcome"),
            *row["retrieval_tags"], *row["options"], *row["revision_conditions"],
            *row["objectives"], *[str(value) for value in row["observed_state"].values()],
        ]
        searchable = " ".join(str(value).lower().replace("_", " ")
                              for value in searchable_values if value)
        matched_words = query_words.intersection(_QUERY_WORD.findall(searchable))
        family_match = row["decision_family"] in requested_families
        if not matched_words and not family_match:
            continue
        score = len(matched_words) + (4 if family_match else 0)
        scored.append((score, row["published_at"] or "", -row["id"], row))
    scored.sort(key=lambda item: item[:3], reverse=True)
    results, document_counts = [], {}
    for *_, row in scored:
        document_id = row["document_id"]
        if document_counts.get(document_id, 0) >= 2:
            continue
        document_counts[document_id] = document_counts.get(document_id, 0) + 1
        results.append(row)
        if len(results) == limit:
            break
    return results
