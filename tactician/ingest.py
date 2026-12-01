import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from tactician.db import DatabaseConnection
from tactician.creator_knowledge import teaching_topics, temporal_scope


FIELD_PATTERN = re.compile(r"^- ([^:]+):\s*(.*)$")
TIMESTAMP_PATTERN = re.compile(
    r"^\[(?:(?P<hours>\d+):)?(?P<minutes>\d+):(?P<seconds>[0-5]\d)\]"
)
DATE_ONLY_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}\Z")


@dataclass(frozen=True)
class Document:
    source_key: str
    source_type: str
    source_name: str
    title: str
    body: str
    url: str | None = None
    local_path: str | None = None
    player: str | None = None
    region: str | None = None
    patch: str | None = None
    published_at: str | None = None
    fetched_at: str | None = None
    metadata: dict | None = None


@dataclass(frozen=True)
class EvidenceUnit:
    document_source_key: str
    external_id: str
    text: str
    unit_type: str = "segment"
    parent_external_id: str | None = None
    sequence: int = 0
    author: str | None = None
    direct_url: str | None = None
    published_at: str | None = None
    fetched_at: str | None = None
    metadata: dict | None = None


def parse_transcript(path: Path, root: Path) -> Document:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    title = lines[0].removeprefix("# ").strip() if lines else path.stem
    fields: dict[str, str] = {}
    body_start = 1

    for index, line in enumerate(lines[1:], start=1):
        match = FIELD_PATTERN.match(line.strip())
        if match:
            fields[match.group(1).strip().lower()] = match.group(2).strip().strip("`")
            body_start = index + 1
        elif line.strip() and fields:
            body_start = index
            break

    relative = path.relative_to(root).as_posix()
    is_twitch = "twitch_transcripts" in path.parts
    is_guide = "creator_transcripts" in path.parts
    source_type = "twitch_vod" if is_twitch else "youtube_guide" if is_guide else "youtube_vod"
    external_id = fields.get("twitch vod id") or fields.get("video id") or path.stem
    body = "\n".join(lines[body_start:]).strip()
    url = fields.get("url")
    if source_type in {"youtube_vod", "youtube_guide"} and not (
        fields.get("source") == "synthetic-fixture"
        or fields.get("transcript source") == "synthetic-fixture"
    ):
        url = f"https://www.youtube.com/watch?v={external_id}"

    if is_guide:
        scope = temporal_scope(title, explicit_patch=fields.get("patch"),
                               explicit_set=fields.get("set"),
                               verified_evergreen=fields.get("scope basis") == "human_reviewed_curator_override")
        if fields.get("teaching scope") != scope["teaching_scope"]:
            raise ValueError(f"Conflicting teaching scope in {relative}")
        if not fields.get("channel id") or not fields.get("channel"):
            raise ValueError(f"Missing creator provenance in {relative}")
        if not TIMESTAMP_PATTERN.search(body):
            raise ValueError(f"Guide transcript lacks timestamped evidence in {relative}")
        published_date = fields.get("published date")
        if published_date:
            if not DATE_ONLY_PATTERN.fullmatch(published_date):
                raise ValueError(f"Invalid date-only publication value in {relative}")
            date.fromisoformat(published_date)
        published_at = fields.get("published") or published_date
        publication_precision = (
            "timestamp" if fields.get("published") else "date" if published_date else "unavailable"
        )
        duration_seconds = None
        if fields.get("duration seconds"):
            try:
                duration_seconds = float(fields["duration seconds"])
            except ValueError as error:
                raise ValueError(f"Invalid creator video duration in {relative}") from error
            if not math.isfinite(duration_seconds) or duration_seconds < 0:
                raise ValueError(f"Invalid creator video duration in {relative}")
            if duration_seconds.is_integer():
                duration_seconds = int(duration_seconds)
        return Document(
            source_key=f"{source_type}:{external_id}", source_type=source_type,
            source_name=fields["channel"], title=title, body=body, url=url,
            local_path=relative, patch=scope["patch"],
            published_at=published_at, fetched_at=fields.get("fetched"),
            metadata={"external_id": external_id, "channel_id": fields["channel id"],
                      "channel_url": fields.get("channel url"),
                      "published_date": published_date,
                      "publication_precision": publication_precision,
                      "duration_seconds": duration_seconds,
                      "transcript_source": fields.get("transcript source"),
                      "teaching_scope": scope["teaching_scope"], "set": scope["set"],
                      "scope_basis": scope["scope_basis"],
                      "teaching_topics": teaching_topics(body)},
        )

    return Document(
        source_key=f"{source_type}:{external_id}",
        source_type=source_type,
        source_name=fields.get("channel", "WasianIverson"),
        title=title,
        body=body,
        url=url,
        local_path=relative,
        player=fields.get("channel", "WasianIverson"),
        region="NA",
        fetched_at=fields.get("fetched"),
        metadata={"external_id": external_id, "transcript_source": fields.get("source")},
    )


def upsert_document(connection: DatabaseConnection, document: Document) -> bool:
    content_hash = hashlib.sha256(document.body.encode("utf-8")).hexdigest()
    metadata = document.metadata or {}
    metadata_json = json.dumps(metadata, sort_keys=True)
    values = (
        document.source_type,
        document.source_name,
        document.title,
        document.body,
        document.url,
        document.local_path,
        document.player,
        document.region,
        document.patch,
        document.published_at,
        document.fetched_at,
        content_hash,
    )
    existing = connection.execute(
        """
        SELECT source_type, source_name, title, body, url, local_path, player,
               region, patch, published_at, fetched_at, content_hash, metadata_json
        FROM documents WHERE source_key = ?
        """,
        (document.source_key,),
    ).fetchone()
    if existing:
        existing_metadata = existing["metadata_json"]
        if not isinstance(existing_metadata, str):
            existing_metadata = json.dumps(existing_metadata, sort_keys=True)
        existing_values = tuple(
            existing[column]
            for column in (
                "source_type", "source_name", "title", "body", "url", "local_path",
                "player", "region", "patch", "published_at", "fetched_at", "content_hash",
            )
        )
        if existing_values == values and existing_metadata == metadata_json:
            return False

    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """
        INSERT INTO documents (
            source_key, source_type, source_name, title, body, url, local_path,
            player, region, patch, published_at, fetched_at, content_hash,
            metadata_json, indexed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_key) DO UPDATE SET
            source_type=excluded.source_type,
            source_name=excluded.source_name,
            title=excluded.title,
            body=excluded.body,
            url=excluded.url,
            local_path=excluded.local_path,
            player=excluded.player,
            region=excluded.region,
            patch=excluded.patch,
            published_at=excluded.published_at,
            fetched_at=excluded.fetched_at,
            content_hash=excluded.content_hash,
            metadata_json=excluded.metadata_json,
            indexed_at=excluded.indexed_at
        """,
        (
            document.source_key,
            *values,
            connection.json_value(metadata),
            now,
        ),
    )
    return True


def upsert_evidence_unit(connection: DatabaseConnection, unit: EvidenceUnit) -> bool:
    document = connection.execute(
        "SELECT id FROM documents WHERE source_key = ?", (unit.document_source_key,)
    ).fetchone()
    if not document:
        raise ValueError(f"Unknown document source key: {unit.document_source_key}")
    document_id = document["id"]
    parent_id = None
    if unit.parent_external_id:
        parent = connection.execute(
            "SELECT id FROM evidence_units WHERE document_id = ? AND external_id = ?",
            (document_id, unit.parent_external_id),
        ).fetchone()
        if not parent:
            raise ValueError(
                f"Parent {unit.parent_external_id!r} must be ingested before {unit.external_id!r}"
            )
        parent_id = parent["id"]

    content_hash = hashlib.sha256(unit.text.encode("utf-8")).hexdigest()
    metadata = unit.metadata or {}
    metadata_json = json.dumps(metadata, sort_keys=True)
    values = (
        parent_id,
        unit.unit_type,
        unit.sequence,
        unit.author,
        unit.text,
        unit.direct_url,
        unit.published_at,
        unit.fetched_at,
        content_hash,
    )
    existing = connection.execute(
        """
        SELECT parent_id, unit_type, sequence, author, text, direct_url,
               published_at, fetched_at, content_hash, metadata_json
        FROM evidence_units WHERE document_id = ? AND external_id = ?
        """,
        (document_id, unit.external_id),
    ).fetchone()
    if existing:
        existing_metadata = existing["metadata_json"]
        if not isinstance(existing_metadata, str):
            existing_metadata = json.dumps(existing_metadata, sort_keys=True)
        existing_values = tuple(
            existing[column]
            for column in (
                "parent_id", "unit_type", "sequence", "author", "text", "direct_url",
                "published_at", "fetched_at", "content_hash",
            )
        )
        if existing_values == values and existing_metadata == metadata_json:
            return False

    connection.execute(
        """
        INSERT INTO evidence_units (
            document_id, external_id, parent_id, unit_type, sequence, author,
            text, direct_url, published_at, fetched_at, content_hash,
            metadata_json, indexed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(document_id, external_id) DO UPDATE SET
            parent_id=excluded.parent_id,
            unit_type=excluded.unit_type,
            sequence=excluded.sequence,
            author=excluded.author,
            text=excluded.text,
            direct_url=excluded.direct_url,
            published_at=excluded.published_at,
            fetched_at=excluded.fetched_at,
            content_hash=excluded.content_hash,
            metadata_json=excluded.metadata_json,
            indexed_at=excluded.indexed_at
        """,
        (
            document_id,
            unit.external_id,
            *values,
            connection.json_value(metadata),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return True


def transcript_timestamp_seconds(line: str) -> int | None:
    match = TIMESTAMP_PATTERN.match(line.strip())
    if not match:
        return None
    hours = int(match.group("hours") or 0)
    return hours * 3600 + int(match.group("minutes")) * 60 + int(match.group("seconds"))


def youtube_deep_link(url: str | None, start_seconds: int | None) -> str | None:
    if not url or start_seconds is None:
        return url
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "t"]
    query.append(("t", f"{start_seconds}s"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def transcript_units(document: Document, max_chars: int = 1500) -> list[EvidenceUnit]:
    chunks: list[dict] = []
    current: list[str] = []
    current_length = 0
    current_start: int | None = None
    for raw_line in document.body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line_start = transcript_timestamp_seconds(line)
        starts_timestamped_source = current and current_start is None and line_start is not None
        exceeds_chunk_limit = current and current_length + len(line) + 1 > max_chars
        if starts_timestamped_source or exceeds_chunk_limit:
            chunks.append({"text": "\n".join(current), "start_seconds": current_start})
            current = []
            current_length = 0
            current_start = None
        if not current:
            current_start = line_start
        current.append(line)
        current_length += len(line) + 1
    if current:
        chunks.append({"text": "\n".join(current), "start_seconds": current_start})

    units = []
    for index, chunk in enumerate(chunks):
        start_seconds = chunk["start_seconds"]
        metadata = {
            "generated_from": "transcript",
            "timestamp_precision": "source_line" if start_seconds is not None else "unavailable",
        }
        if document.source_type == "youtube_guide":
            metadata["teaching_scope"] = (document.metadata or {}).get("teaching_scope")
            metadata["teaching_topics"] = teaching_topics(chunk["text"])
            metadata["derived_tags_only"] = True
        if start_seconds is not None:
            metadata["start_seconds"] = start_seconds
            next_start = next(
                (
                    candidate["start_seconds"]
                    for candidate in chunks[index + 1 :]
                    if candidate["start_seconds"] is not None
                    and candidate["start_seconds"] > start_seconds
                ),
                None,
            )
            if next_start is not None:
                metadata["end_seconds"] = next_start
            fingerprint = hashlib.sha256(chunk["text"].encode("utf-8")).hexdigest()[:12]
            external_id = f"segment:t{start_seconds:09d}:{fingerprint}"
        else:
            external_id = f"segment:{index:06d}"
        units.append(
            EvidenceUnit(
                document_source_key=document.source_key,
                external_id=external_id,
                text=chunk["text"],
                sequence=index,
                author=document.player,
                direct_url=youtube_deep_link(document.url, start_seconds),
                published_at=document.published_at,
                fetched_at=document.fetched_at,
                metadata=metadata,
            )
        )
    return units


def sync_evidence_units(
    connection: DatabaseConnection, document_source_key: str, units: list[EvidenceUnit]
) -> int:
    changed = sum(int(upsert_evidence_unit(connection, unit)) for unit in units)
    document_id = connection.execute(
        "SELECT id FROM documents WHERE source_key = ?", (document_source_key,)
    ).fetchone()["id"]
    external_ids = [unit.external_id for unit in units]
    if external_ids:
        placeholders = ",".join("?" for _ in external_ids)
        connection.execute(
            f"DELETE FROM evidence_units WHERE document_id = ? AND external_id NOT IN ({placeholders})",
            (document_id, *external_ids),
        )
    else:
        connection.execute("DELETE FROM evidence_units WHERE document_id = ?", (document_id,))
    return changed


def ingest_transcripts(
    connection: DatabaseConnection, root: Path, include_twitch: bool = True
) -> tuple[int, int]:
    paths = sorted((root / "data" / "transcripts").glob("*.md"))
    if include_twitch:
        paths += sorted((root / "data" / "twitch_transcripts").glob("*.md"))
    changed = 0
    for path in paths:
        document = parse_transcript(path, root)
        changed += int(upsert_document(connection, document))
        changed += sync_evidence_units(connection, document.source_key, transcript_units(document))
    return len(paths), changed


def ingest_creator_transcripts(connection: DatabaseConnection, root: Path) -> tuple[int, int]:
    paths = sorted((root / "data" / "creator_transcripts").glob("*.md"))
    changed = 0
    for path in paths:
        document = parse_transcript(path, root)
        changed += int(upsert_document(connection, document))
        changed += sync_evidence_units(connection, document.source_key, transcript_units(document))
    return len(paths), changed
