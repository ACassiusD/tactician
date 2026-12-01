"""Source-diverse retrieval over the existing authoritative evidence search."""

from datetime import datetime, timedelta, timezone

from tactician.coaching import match_exemplars
from tactician.db import DatabaseConnection
from tactician.search import SearchFilters, search


EVIDENCE_CLASSES = {
    "reddit_thread": "community_discussion",
    "youtube_vod": "expert_transcript",
    "youtube_guide": "creator_teaching",
    "twitch_vod": "expert_transcript",
    "tftable_stats": "statistical_observation",
    "coaching_exemplar": "source_derived_coaching",
}

EVIDENCE_ROLES = {
    "reddit_thread": "community_claim",
    "youtube_vod": "observed_player_action",
    "youtube_guide": "creator_or_player_heuristic",
    "twitch_vod": "observed_player_action",
    "tftable_stats": "statistical_observation",
    "coaching_exemplar": "source_derived_coaching_exemplar",
}

BEHAVIOR_TERMS = {
    "generally", "usually", "most players", "rolling", "roll down", "rolldown",
    "stabilize", "stabilization", "strongest board", "level 8", "level eight",
}


def behavioral_query_plan(query: str) -> dict:
    """Build disposable search facets for decision-pattern questions.

    The plan expands retrieval only. It is returned with the bundle so callers
    can audit the searches and must not be mistaken for source evidence.
    """
    normalized = " ".join(query.lower().split())
    behavioral = any(term in normalized for term in BEHAVIOR_TERMS)
    facets = []
    if behavioral:
        facets = [
            {"concept": "level_8_stabilization", "query": "level 8 rolldown stabilize board 4-2"},
            {"concept": "roll_stop_threshold", "query": "stop rolling preserve economy gold"},
            {"concept": "health_and_tempo", "query": "health tempo strongest board roll down"},
            {"concept": "contested_shops", "query": "contested shop roll early hit comp"},
            {"concept": "level_9_tradeoff", "query": "level 9 economy push versus rolling"},
        ]
    return {
        "kind": "behavioral_decision_pattern" if behavioral else "literal",
        "searches": [{"concept": "original_question", "query": query}, *facets],
    }


def _select_independent_items(items: list[dict], limit: int) -> list[dict]:
    """Prefer separate documents, then fill remaining slots with a two-unit cap."""
    selected = []
    selected_units = set()
    counts: dict[int, int] = {}
    for pass_number in (1, 2):
        for item in items:
            if item["unit"]["id"] in selected_units:
                continue
            document_id = item["document"]["id"]
            if counts.get(document_id, 0) >= pass_number:
                continue
            selected.append(item)
            selected_units.add(item["unit"]["id"])
            counts[document_id] = counts.get(document_id, 0) + 1
            if len(selected) == limit:
                return selected
    return selected


def evidence_bundle(
    connection: DatabaseConnection,
    query: str,
    *,
    patch: str | None = None,
    source_types: list[str] | None = None,
    source_name: str | None = None,
    player: str | None = None,
    region: str | None = None,
    since: datetime | None = None,
    max_age_days: int | None = None,
    per_source_limit: int = 3,
    now: datetime | None = None,
) -> dict:
    """Return matching evidence per source type, capped at two hits per document."""
    if not 1 <= per_source_limit <= 10:
        raise ValueError("per_source_limit must be between 1 and 10")
    if since is not None and since.utcoffset() is None:
        raise ValueError("since must include a timezone")
    if max_age_days is not None:
        if not 1 <= max_age_days <= 365:
            raise ValueError("max_age_days must be between 1 and 365")
        clock = now or datetime.now(timezone.utc)
        recent_since = clock - timedelta(days=max_age_days)
        since = max(since, recent_since) if since else recent_since
    since_text = since.astimezone(timezone.utc).isoformat() if since else None

    available = {row["source_type"] for row in connection.execute(
        "SELECT DISTINCT source_type FROM documents ORDER BY source_type"
    ).fetchall()}
    coaching_available = connection.execute(
        "SELECT 1 FROM coaching_exemplars LIMIT 1"
    ).fetchone() is not None
    if coaching_available:
        available.add("coaching_exemplar")
    requested_types = list(dict.fromkeys(source_types)) if source_types is not None else sorted(available)
    selected = sorted(available.intersection(requested_types))
    query_plan = behavioral_query_plan(query)
    groups = []
    for source_type in selected:
        if source_type == "coaching_exemplar":
            # Player and region are document filters with no truthful analogue
            # in the coaching corpus, so fail closed when either is requested.
            rows = [] if player or region else match_exemplars(
                connection, query, patch=patch, creator=source_name, since=since,
                limit=per_source_limit,
            )
            items = []
            for row in rows:
                relation = ("not_requested" if patch is None else
                            "exact" if row["patch"] == patch else
                            "durable_reasoning")
                items.append({
                    **row,
                    "source_type": "coaching_exemplar",
                    "source_name": row["creator"],
                    "patch": row["patch"],
                    "excerpt": row["source_span_text"],
                    "evidence_role": EVIDENCE_ROLES["coaching_exemplar"],
                    "freshness": {
                        "patch_relation": relation,
                        "timestamp": row["published_at"],
                        "timestamp_kind": "published" if row["published_at"] else "unknown",
                        "timestamp_precision": "timestamp" if row["published_at"] else "unavailable",
                    },
                    "document": {
                        "id": row["document_id"], "source_key": row["source_key"],
                        "title": row["title"], "url": row["document_url"],
                        "metadata": row["document_metadata"],
                    },
                    "unit": {
                        "id": row["evidence_unit_id"],
                        "external_id": row["unit_external_id"],
                        "parent_id": row["unit_parent_id"],
                        "unit_type": row["unit_type"], "sequence": row["unit_sequence"],
                        "author": row["unit_author"], "text": row["unit_text"],
                        "direct_url": row["unit_direct_url"],
                        "published_at": row["unit_published_at"],
                        "fetched_at": row["unit_fetched_at"],
                        "metadata": row["unit_metadata"],
                    },
                    "retrieval": {"matched_concept": "coaching_context", "search_query": query},
                })
            if items:
                groups.append({
                    "evidence_class": EVIDENCE_CLASSES[source_type],
                    "source_type": source_type,
                    "items": items,
                })
            continue
        filters = SearchFilters(
            patch=patch, source_type=source_type, source_name=source_name,
            player=player, region=region, since=since_text,
            include_unknown_patch=bool(patch), parse_since=True,
        )
        candidates = []
        seen_units = set()
        for planned_search in query_plan["searches"]:
            search_limit = (per_source_limit * 2 if query_plan["kind"] ==
                            "behavioral_decision_pattern" else per_source_limit)
            matches = search(connection, planned_search["query"], search_limit, filters,
                             per_document_limit=2, match_any=True)
            for item in matches:
                unit_id = item["unit"]["id"]
                if unit_id in seen_units:
                    continue
                seen_units.add(unit_id)
                item["retrieval"] = {
                    "matched_concept": planned_search["concept"],
                    "search_query": planned_search["query"],
                }
                candidates.append(item)
        matches = (_select_independent_items(candidates, per_source_limit)
                   if query_plan["kind"] == "behavioral_decision_pattern" else candidates)
        if not matches:
            continue
        for item in matches:
            if patch is None:
                relation = "not_requested"
            elif item["patch"] == patch:
                relation = "exact"
            else:
                relation = "unknown"
            published = item["published_at"] or item["unit"]["published_at"]
            fetched = item["fetched_at"] or item["unit"]["fetched_at"]
            item["freshness"] = {
                "patch_relation": relation,
                "timestamp": published or fetched,
                "timestamp_kind": "published" if published else "fetched" if fetched else "unknown",
                "timestamp_precision": (
                    item["document"]["metadata"].get("publication_precision", "timestamp")
                    if published else "timestamp" if fetched else "unavailable"
                ),
            }
            item["direct_url"] = item["unit"]["direct_url"] or item["url"]
            item["evidence_role"] = EVIDENCE_ROLES.get(source_type, "other_source_evidence")
        groups.append({
            "evidence_class": EVIDENCE_CLASSES.get(source_type, "other"),
            "source_type": source_type,
            "items": matches,
        })
    matched_types = {group["source_type"] for group in groups}
    source_coverage = [
        {
            "source_type": source_type,
            "status": (
                "source_unavailable" if source_type not in available else
                "matched" if source_type in matched_types else "no_matches"
            ),
        }
        for source_type in requested_types
    ]
    return {
        "query": query,
        "query_plan": query_plan,
        "answer_status": "evidence_ready" if groups else "insufficient_evidence",
        "filters": {"patch": patch, "source_types": source_types, "source_name": source_name,
                    "player": player, "region": region, "since": since_text},
        "per_source_limit": per_source_limit,
        "per_document_limit": 2,
        "total_items": sum(len(group["items"]) for group in groups),
        "groups": groups,
        "source_coverage": source_coverage,
        "synthesis_guidance": {
            "model_inference_role": "model_inference",
            "requirements": [
                "Separate retrieved evidence from model inference.",
                "Preserve disagreements and identify sample limitations.",
                "Do not claim consensus from a few anecdotes.",
                "Do not provide percentages unless a structured measurement supports them.",
            ],
        },
        "note": "Evidence only; source disagreements are retained for the caller to assess.",
    }
