import json
import re
from dataclasses import dataclass

from tactician.db import DatabaseConnection


TOKEN_PATTERN = re.compile(r"[\w'-]{2,}", re.UNICODE)
STOP_WORDS = {
    "about", "are", "best", "can", "for", "from", "how", "into", "of",
    "on", "the", "this", "to", "what", "when", "where", "which", "with",
}


@dataclass(frozen=True)
class SearchFilters:
    patch: str | None = None
    source_type: str | None = None
    player: str | None = None
    region: str | None = None
    since: str | None = None
    source_name: str | None = None
    include_unknown_patch: bool = False
    parse_since: bool = False


def fts_query(question: str) -> str:
    tokens = [token.lower() for token in TOKEN_PATTERN.findall(question)]
    useful = [token for token in tokens if token not in STOP_WORDS]
    return " OR ".join(f'"{token.replace(chr(34), chr(34) * 2)}"' for token in useful[:12])


def excerpt(body: str, terms: list[str], length: int = 700) -> str:
    lowered = body.lower()
    positions = [lowered.find(term.lower()) for term in terms]
    positions = [position for position in positions if position >= 0]
    start = max(0, (min(positions) if positions else 0) - 180)
    end = min(len(body), start + length)
    result = body[start:end].strip()
    if start:
        result = "…" + result
    if end < len(body):
        result += "…"
    return result


def _unit_payload(row) -> dict:
    metadata = row["unit_metadata_json"]
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    return {
        "id": row["unit_id"],
        "external_id": row["external_id"],
        "unit_type": row["unit_type"],
        "sequence": row["sequence"],
        "author": row["author"],
        "text": row["unit_text"],
        "direct_url": row["direct_url"],
        "published_at": row["unit_published_at"],
        "fetched_at": row["unit_fetched_at"],
        "metadata": metadata or {},
    }


def _context(connection: DatabaseConnection, row, window: int = 1) -> dict:
    parents = connection.execute(
        """
        WITH RECURSIVE ancestors(id, depth) AS (
            SELECT parent_id, 1 FROM evidence_units WHERE id = ? AND parent_id IS NOT NULL
            UNION ALL
            SELECT e.parent_id, ancestors.depth + 1
            FROM evidence_units e JOIN ancestors ON e.id = ancestors.id
            WHERE e.parent_id IS NOT NULL AND ancestors.depth < 8
        )
        SELECT e.id AS unit_id, e.external_id, e.unit_type, e.sequence,
               e.author, e.text AS unit_text, e.direct_url,
               e.published_at AS unit_published_at, e.fetched_at AS unit_fetched_at,
               e.metadata_json AS unit_metadata_json,
               ancestors.depth
        FROM ancestors JOIN evidence_units e ON e.id = ancestors.id
        ORDER BY ancestors.depth DESC
        """,
        (row["unit_id"],),
    ).fetchall()
    parent_clause = "e.parent_id IS NULL" if row["parent_id"] is None else "e.parent_id = ?"
    sibling_params = [row["document_id"]]
    if row["parent_id"] is not None:
        sibling_params.append(row["parent_id"])
    sibling_params.extend([row["sequence"] - window, row["sequence"] + window, row["unit_id"]])
    siblings = connection.execute(
        f"""
        SELECT e.id AS unit_id, e.external_id, e.unit_type, e.sequence,
               e.author, e.text AS unit_text, e.direct_url,
               e.published_at AS unit_published_at, e.fetched_at AS unit_fetched_at,
               e.metadata_json AS unit_metadata_json
        FROM evidence_units e
        WHERE e.document_id = ? AND {parent_clause}
          AND e.sequence BETWEEN ? AND ? AND e.id != ?
        ORDER BY e.sequence
        """,
        sibling_params,
    ).fetchall()
    return {
        "parents": [_unit_payload(parent) for parent in parents],
        "before": [_unit_payload(unit) for unit in siblings if unit["sequence"] < row["sequence"]],
        "after": [_unit_payload(unit) for unit in siblings if unit["sequence"] > row["sequence"]],
    }


def search(
    connection: DatabaseConnection,
    question: str,
    limit: int = 8,
    filters: SearchFilters | None = None,
    *,
    per_document_limit: int | None = None,
    match_any: bool = False,
) -> list[dict]:
    sqlite_query = fts_query(question)
    if not sqlite_query:
        return []
    filters = filters or SearchFilters()
    if connection.is_postgres:
        clauses = ["e.search_vector @@ websearch_to_tsquery('english', ?)"]
        query = fts_query(question) if match_any else question
        params: list[object] = [query]
    else:
        clauses = ["evidence_units_fts MATCH ?"]
        params = [sqlite_query]
    if filters.patch:
        clauses.append("(d.patch = ? OR d.patch IS NULL)" if filters.include_unknown_patch
                       else "d.patch = ?")
        params.append(filters.patch)
    for column, value in (
        ("source_type", filters.source_type),
        ("source_name", filters.source_name),
        ("player", filters.player),
        ("region", filters.region),
    ):
        if value:
            clauses.append(f"d.{column} = ?")
            params.append(value)
    if filters.since:
        effective_date = "COALESCE(d.published_at, d.fetched_at, d.indexed_at)"
        if filters.parse_since:
            effective_date = "COALESCE(d.published_at, e.published_at, d.fetched_at, e.fetched_at)"
            if connection.is_postgres:
                clauses.append(
                    f"({effective_date}::timestamptz >= ?::timestamptz OR "
                    "(d.source_type = 'youtube_guide' AND length(d.published_at) = 10 "
                    "AND d.published_at::date >= (?::timestamptz AT TIME ZONE 'UTC')::date))"
                )
            else:
                clauses.append(
                    f"(julianday({effective_date}) >= julianday(?) OR "
                    "(d.source_type = 'youtube_guide' AND length(d.published_at) = 10 "
                    "AND date(d.published_at) >= date(?)))"
                )
            params.append(filters.since)
        else:
            clauses.append(f"{effective_date} >= ?")
        params.append(filters.since)
    if connection.is_postgres:
        from_clause = "evidence_units e JOIN documents d ON d.id = e.document_id"
        rank_expression = "ts_rank(e.search_vector, websearch_to_tsquery('english', ?))"
        params.insert(0, query)
    else:
        from_clause = (
            "evidence_units_fts JOIN evidence_units e "
            "ON e.id = evidence_units_fts.rowid JOIN documents d ON d.id = e.document_id"
        )
        rank_expression = "-bm25(evidence_units_fts)"
    selection = f"""
        SELECT d.*, e.id AS unit_id, e.document_id, e.external_id, e.parent_id, e.unit_type,
               e.sequence, e.author, e.text AS unit_text, e.direct_url,
               e.published_at AS unit_published_at, e.fetched_at AS unit_fetched_at,
               e.metadata_json AS unit_metadata_json,
               {rank_expression} AS rank
        FROM {from_clause}
        WHERE {' AND '.join(clauses)}
        """
    order = "rank DESC, COALESCE(published_at, fetched_at, indexed_at) DESC, id, unit_id"
    if per_document_limit is None:
        sql = f"WITH matches AS ({selection}) SELECT * FROM matches ORDER BY {order} LIMIT ?"
    else:
        if per_document_limit < 1:
            raise ValueError("per_document_limit must be positive")
        sql = (f"WITH matches AS ({selection}), ranked AS ("
               "SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY "
               f"{order}) AS document_rank FROM matches) "
               f"SELECT * FROM ranked WHERE document_rank <= ? ORDER BY {order} LIMIT ?")
        params.append(per_document_limit)
    params.append(limit)
    rows = connection.execute(sql, params).fetchall()
    terms = [token for token in TOKEN_PATTERN.findall(question) if token.lower() not in STOP_WORDS]
    results = []
    for row in rows:
        unit = _unit_payload(row)
        document_metadata = row["metadata_json"]
        if isinstance(document_metadata, str):
            document_metadata = json.loads(document_metadata)
        results.append({
            "id": row["id"],
            "title": row["title"],
            "excerpt": excerpt(row["unit_text"], terms),
            "source_type": row["source_type"],
            "source_name": row["source_name"],
            "player": row["player"],
            "region": row["region"],
            "patch": row["patch"],
            "url": row["url"],
            "local_path": row["local_path"],
            "published_at": row["published_at"],
            "fetched_at": row["fetched_at"],
            "relevance": round(float(row["rank"]), 4),
            "unit": unit,
            "context": _context(connection, row),
            "document": {
                "id": row["id"],
                "source_key": row["source_key"],
                "title": row["title"],
                "url": row["url"],
                "local_path": row["local_path"],
                "metadata": document_metadata or {},
            },
        })
    return results
