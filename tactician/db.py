import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse


DEFAULT_DB_PATH = Path("data/tactician.db")


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY, source_key TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL, source_name TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL, url TEXT, local_path TEXT, player TEXT, region TEXT,
    patch TEXT, published_at TEXT, fetched_at TEXT, content_hash TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}', indexed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_source_type ON documents(source_type);
CREATE INDEX IF NOT EXISTS idx_documents_patch ON documents(patch);
CREATE INDEX IF NOT EXISTS idx_documents_player ON documents(player);
CREATE INDEX IF NOT EXISTS idx_documents_published_at ON documents(published_at);
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title, body, content='documents', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title, body)
    VALUES ('delete', old.id, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title, body)
    VALUES ('delete', old.id, old.title, old.body);
    INSERT INTO documents_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TABLE IF NOT EXISTS evidence_units (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    parent_id INTEGER REFERENCES evidence_units(id) ON DELETE CASCADE,
    unit_type TEXT NOT NULL, sequence INTEGER NOT NULL DEFAULT 0, author TEXT,
    text TEXT NOT NULL, direct_url TEXT, published_at TEXT, fetched_at TEXT,
    content_hash TEXT NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}',
    indexed_at TEXT NOT NULL, UNIQUE(document_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_evidence_units_document ON evidence_units(document_id, sequence);
CREATE INDEX IF NOT EXISTS idx_evidence_units_parent ON evidence_units(parent_id);
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_units_fts USING fts5(
    text, content='evidence_units', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS evidence_units_ai AFTER INSERT ON evidence_units BEGIN
    INSERT INTO evidence_units_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS evidence_units_ad AFTER DELETE ON evidence_units BEGIN
    INSERT INTO evidence_units_fts(evidence_units_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS evidence_units_au AFTER UPDATE ON evidence_units BEGIN
    INSERT INTO evidence_units_fts(evidence_units_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
    INSERT INTO evidence_units_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY,
    evidence_unit_id INTEGER REFERENCES evidence_units(id) ON DELETE CASCADE,
    claim_key TEXT NOT NULL UNIQUE, interpretation TEXT NOT NULL,
    generator TEXT NOT NULL, generator_version TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}', generated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coaching_exemplars (
    id INTEGER PRIMARY KEY,
    exemplar_key TEXT NOT NULL UNIQUE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    evidence_unit_id INTEGER NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
    creator TEXT NOT NULL, decision_family TEXT NOT NULL,
    temporal_class TEXT NOT NULL CHECK (
        temporal_class IN ('durable_reasoning', 'patch_sensitive_claim')
    ),
    stage TEXT, round_label TEXT, hp_band TEXT, economy_band TEXT,
    set_number TEXT, patch TEXT, published_at TEXT, ingested_at TEXT NOT NULL,
    start_seconds INTEGER NOT NULL, end_seconds INTEGER NOT NULL,
    direct_url TEXT NOT NULL, source_span_text TEXT NOT NULL,
    observed_state_json TEXT NOT NULL DEFAULT '{}',
    options_json TEXT NOT NULL DEFAULT '[]', chosen_action TEXT,
    rationale TEXT, revision_conditions_json TEXT NOT NULL DEFAULT '[]',
    objectives_json TEXT NOT NULL DEFAULT '[]', outcome TEXT,
    confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    ambiguity TEXT, disagreement_group TEXT,
    retrieval_tags_json TEXT NOT NULL DEFAULT '[]', extraction_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_coaching_exemplars_lookup
    ON coaching_exemplars(decision_family, stage, round_label, temporal_class, patch);
CREATE INDEX IF NOT EXISTS idx_coaching_exemplars_creator ON coaching_exemplars(creator);
CREATE TABLE IF NOT EXISTS reasoning_clusters (
    id INTEGER PRIMARY KEY, cluster_key TEXT NOT NULL UNIQUE,
    decision_principle TEXT NOT NULL, decision_family TEXT NOT NULL,
    temporal_class TEXT NOT NULL CHECK (
        temporal_class IN ('durable_reasoning', 'patch_sensitive_claim')
    ),
    set_number TEXT, compatible_patches_json TEXT NOT NULL DEFAULT '[]',
    material_differences TEXT NOT NULL, extraction_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reasoning_cluster_members (
    cluster_id INTEGER NOT NULL REFERENCES reasoning_clusters(id) ON DELETE CASCADE,
    exemplar_id INTEGER NOT NULL REFERENCES coaching_exemplars(id) ON DELETE CASCADE,
    stance TEXT NOT NULL CHECK (stance IN ('supports', 'contradicts', 'conditional', 'adjacent')),
    conditions TEXT, PRIMARY KEY(cluster_id, exemplar_id)
);
CREATE INDEX IF NOT EXISTS idx_reasoning_cluster_members_exemplar
    ON reasoning_cluster_members(exemplar_id);

CREATE TABLE IF NOT EXISTS personal_matches (
    ingest_id TEXT PRIMARY KEY, source_system TEXT NOT NULL,
    source_game_id TEXT NOT NULL, riot_match_id TEXT, player_puuid_hash TEXT,
    started_at TEXT, ended_at TEXT, game_version TEXT, set_number TEXT,
    final_placement INTEGER, queue_type TEXT, recording_saved_at TEXT,
    recording_file_path TEXT, adapter_version TEXT NOT NULL,
    source_app_version TEXT NOT NULL, source_schema_version TEXT,
    schema_fingerprint TEXT NOT NULL, provenance_json TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL, UNIQUE(source_system, source_game_id)
);
CREATE TABLE IF NOT EXISTS personal_raw_events (
    ingest_id TEXT PRIMARY KEY,
    match_ingest_id TEXT NOT NULL REFERENCES personal_matches(ingest_id) ON DELETE CASCADE,
    source_event_id TEXT NOT NULL, event_type TEXT, event_key TEXT,
    player_id TEXT, round_label TEXT, stage_type TEXT, source_timestamp TEXT,
    created_at TEXT, feature TEXT, category TEXT, raw_payload_text TEXT NOT NULL,
    raw_payload_json TEXT, parse_error TEXT, provenance_json TEXT NOT NULL DEFAULT '{}',
    sequence INTEGER NOT NULL, ingested_at TEXT NOT NULL,
    UNIQUE(match_ingest_id, source_event_id)
);
CREATE INDEX IF NOT EXISTS idx_personal_raw_timeline
    ON personal_raw_events(match_ingest_id, sequence);
CREATE TABLE IF NOT EXISTS personal_observations (
    ingest_id TEXT PRIMARY KEY,
    raw_event_ingest_id TEXT NOT NULL UNIQUE
        REFERENCES personal_raw_events(ingest_id) ON DELETE CASCADE,
    match_ingest_id TEXT NOT NULL REFERENCES personal_matches(ingest_id) ON DELETE CASCADE,
    family TEXT NOT NULL, observation_json TEXT NOT NULL,
    round_label TEXT, stage_type TEXT, source_timestamp TEXT,
    timestamp_precision TEXT NOT NULL, timestamp_confidence TEXT NOT NULL,
    provenance_json TEXT NOT NULL DEFAULT '{}', sequence INTEGER NOT NULL,
    generated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_personal_observation_timeline
    ON personal_observations(match_ingest_id, sequence);
CREATE INDEX IF NOT EXISTS idx_personal_observation_family
    ON personal_observations(family);
"""


POSTGRES_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS documents (
        id BIGSERIAL PRIMARY KEY, source_key TEXT NOT NULL UNIQUE,
        source_type TEXT NOT NULL, source_name TEXT NOT NULL, title TEXT NOT NULL,
        body TEXT NOT NULL, url TEXT, local_path TEXT, player TEXT, region TEXT,
        patch TEXT, published_at TEXT, fetched_at TEXT, content_hash TEXT NOT NULL,
        metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb, indexed_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_documents_source_type ON documents(source_type)",
    "CREATE INDEX IF NOT EXISTS idx_documents_patch ON documents(patch)",
    "CREATE INDEX IF NOT EXISTS idx_documents_player ON documents(player)",
    "CREATE INDEX IF NOT EXISTS idx_documents_published_at ON documents(published_at)",
    """CREATE TABLE IF NOT EXISTS evidence_units (
        id BIGSERIAL PRIMARY KEY,
        document_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        external_id TEXT NOT NULL,
        parent_id BIGINT REFERENCES evidence_units(id) ON DELETE CASCADE,
        unit_type TEXT NOT NULL, sequence INTEGER NOT NULL DEFAULT 0, author TEXT,
        text TEXT NOT NULL, direct_url TEXT, published_at TEXT, fetched_at TEXT,
        content_hash TEXT NOT NULL, metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        indexed_at TEXT NOT NULL,
        search_vector TSVECTOR GENERATED ALWAYS AS
            (to_tsvector('english', coalesce(text, ''))) STORED,
        UNIQUE(document_id, external_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_evidence_units_document ON evidence_units(document_id, sequence)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_units_parent ON evidence_units(parent_id)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_units_search ON evidence_units USING GIN(search_vector)",
    """CREATE TABLE IF NOT EXISTS claims (
        id BIGSERIAL PRIMARY KEY,
        evidence_unit_id BIGINT REFERENCES evidence_units(id) ON DELETE CASCADE,
        claim_key TEXT NOT NULL UNIQUE, interpretation TEXT NOT NULL,
        generator TEXT NOT NULL, generator_version TEXT,
        metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb, generated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS coaching_exemplars (
        id BIGSERIAL PRIMARY KEY, exemplar_key TEXT NOT NULL UNIQUE,
        document_id BIGINT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        evidence_unit_id BIGINT NOT NULL REFERENCES evidence_units(id) ON DELETE CASCADE,
        creator TEXT NOT NULL, decision_family TEXT NOT NULL,
        temporal_class TEXT NOT NULL CHECK (temporal_class IN ('durable_reasoning', 'patch_sensitive_claim')),
        stage TEXT, round_label TEXT, hp_band TEXT, economy_band TEXT,
        set_number TEXT, patch TEXT, published_at TEXT, ingested_at TEXT NOT NULL,
        start_seconds INTEGER NOT NULL, end_seconds INTEGER NOT NULL,
        direct_url TEXT NOT NULL, source_span_text TEXT NOT NULL,
        observed_state_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        options_json JSONB NOT NULL DEFAULT '[]'::jsonb, chosen_action TEXT,
        rationale TEXT, revision_conditions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        objectives_json JSONB NOT NULL DEFAULT '[]'::jsonb, outcome TEXT,
        confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
        ambiguity TEXT, disagreement_group TEXT,
        retrieval_tags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        extraction_version TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_coaching_exemplars_lookup ON coaching_exemplars(decision_family, stage, round_label, temporal_class, patch)",
    "CREATE INDEX IF NOT EXISTS idx_coaching_exemplars_creator ON coaching_exemplars(creator)",
    """CREATE TABLE IF NOT EXISTS reasoning_clusters (
        id BIGSERIAL PRIMARY KEY, cluster_key TEXT NOT NULL UNIQUE,
        decision_principle TEXT NOT NULL, decision_family TEXT NOT NULL,
        temporal_class TEXT NOT NULL CHECK (temporal_class IN ('durable_reasoning', 'patch_sensitive_claim')),
        set_number TEXT, compatible_patches_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        material_differences TEXT NOT NULL, extraction_version TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reasoning_cluster_members (
        cluster_id BIGINT NOT NULL REFERENCES reasoning_clusters(id) ON DELETE CASCADE,
        exemplar_id BIGINT NOT NULL REFERENCES coaching_exemplars(id) ON DELETE CASCADE,
        stance TEXT NOT NULL CHECK (stance IN ('supports', 'contradicts', 'conditional', 'adjacent')),
        conditions TEXT, PRIMARY KEY(cluster_id, exemplar_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_reasoning_cluster_members_exemplar ON reasoning_cluster_members(exemplar_id)",
    """CREATE TABLE IF NOT EXISTS personal_matches (
        ingest_id TEXT PRIMARY KEY, source_system TEXT NOT NULL,
        source_game_id TEXT NOT NULL, riot_match_id TEXT, player_puuid_hash TEXT,
        started_at TEXT, ended_at TEXT, game_version TEXT, set_number TEXT,
        final_placement INTEGER, queue_type TEXT, recording_saved_at TEXT,
        recording_file_path TEXT, adapter_version TEXT NOT NULL,
        source_app_version TEXT NOT NULL, source_schema_version TEXT,
        schema_fingerprint TEXT NOT NULL,
        provenance_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        ingested_at TEXT NOT NULL, UNIQUE(source_system, source_game_id)
    )""",
    """CREATE TABLE IF NOT EXISTS personal_raw_events (
        ingest_id TEXT PRIMARY KEY,
        match_ingest_id TEXT NOT NULL REFERENCES personal_matches(ingest_id) ON DELETE CASCADE,
        source_event_id TEXT NOT NULL, event_type TEXT, event_key TEXT,
        player_id TEXT, round_label TEXT, stage_type TEXT, source_timestamp TEXT,
        created_at TEXT, feature TEXT, category TEXT, raw_payload_text TEXT NOT NULL,
        raw_payload_json JSONB, parse_error TEXT,
        provenance_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        sequence INTEGER NOT NULL, ingested_at TEXT NOT NULL,
        UNIQUE(match_ingest_id, source_event_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_personal_raw_timeline ON personal_raw_events(match_ingest_id, sequence)",
    """CREATE TABLE IF NOT EXISTS personal_observations (
        ingest_id TEXT PRIMARY KEY,
        raw_event_ingest_id TEXT NOT NULL UNIQUE
            REFERENCES personal_raw_events(ingest_id) ON DELETE CASCADE,
        match_ingest_id TEXT NOT NULL REFERENCES personal_matches(ingest_id) ON DELETE CASCADE,
        family TEXT NOT NULL, observation_json JSONB NOT NULL,
        round_label TEXT, stage_type TEXT, source_timestamp TEXT,
        timestamp_precision TEXT NOT NULL, timestamp_confidence TEXT NOT NULL,
        provenance_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        sequence INTEGER NOT NULL, generated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_personal_observation_timeline ON personal_observations(match_ingest_id, sequence)",
    "CREATE INDEX IF NOT EXISTS idx_personal_observation_family ON personal_observations(family)",
    "ALTER TABLE personal_matches ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE personal_raw_events ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE personal_observations ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE documents ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE evidence_units ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE claims ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE coaching_exemplars ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE reasoning_clusters ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE reasoning_cluster_members ENABLE ROW LEVEL SECURITY",
)


def database_path() -> Path:
    return Path(os.getenv("TACTICIAN_DB_PATH", DEFAULT_DB_PATH))


def database_url() -> str | None:
    return os.getenv("TACTICIAN_DATABASE_URL") or None


def require_postgres_database_url(url: str | None = None) -> str:
    selected_url = url or database_url()
    if not selected_url:
        raise RuntimeError(
            "TACTICIAN_DATABASE_URL is required for production ingestion; refusing SQLite fallback"
        )
    if urlparse(selected_url).scheme not in {"postgres", "postgresql"}:
        raise RuntimeError("TACTICIAN_DATABASE_URL must be a postgres:// or postgresql:// URL")
    return selected_url


class DatabaseConnection:
    """Small DB-API adapter hiding placeholder and row-format differences."""

    def __init__(self, raw: Any, backend: str):
        self.raw = raw
        self.backend = backend

    @property
    def is_postgres(self) -> bool:
        return self.backend == "postgres"

    def execute(self, sql: str, params: Sequence[Any] = ()):
        if self.is_postgres:
            sql = sql.replace("?", "%s")
        return self.raw.execute(sql, params)

    def executemany(self, sql: str, params: Sequence[Sequence[Any]]):
        """Execute a parameterized statement as one DB-API batch.

        psycopg exposes ``executemany`` on cursors, not connections. Keep the
        adapter surface consistent while preserving SQLite's connection-level
        ``executemany`` behavior.
        """
        if self.is_postgres:
            sql = sql.replace("?", "%s")
            cursor = self.raw.cursor()
            cursor.executemany(sql, params)
            return cursor
        return self.raw.executemany(sql, params)

    def json_value(self, value: dict):
        if self.is_postgres:
            from psycopg.types.json import Jsonb

            return Jsonb(value)
        import json

        return json.dumps(value, sort_keys=True)

    def executescript(self, sql: str):
        if self.is_postgres:
            raise RuntimeError("Postgres schema must be applied as individual statements")
        return self.raw.executescript(sql)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


def wrap_sqlite(connection: sqlite3.Connection) -> DatabaseConnection:
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return DatabaseConnection(connection, "sqlite")


def _postgres_connection(url: str) -> DatabaseConnection:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as error:
        raise RuntimeError(
            "Postgres requires psycopg; install dependencies with pip install -r requirements.txt"
        ) from error
    return DatabaseConnection(
        psycopg.connect(url, row_factory=dict_row, prepare_threshold=None), "postgres"
    )


@contextmanager
def connect(
    path: Path | str | None = None, url: str | None = None
) -> Iterator[DatabaseConnection]:
    selected_url = url if url is not None else database_url()
    if selected_url:
        connection = _postgres_connection(selected_url)
    else:
        db_path = Path(path) if path is not None else database_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = wrap_sqlite(sqlite3.connect(db_path))
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize(connection: DatabaseConnection) -> None:
    if connection.is_postgres:
        for statement in POSTGRES_STATEMENTS:
            connection.execute(statement)
    else:
        connection.executescript(SQLITE_SCHEMA)
