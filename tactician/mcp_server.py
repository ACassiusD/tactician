"""Private MCP bridge to the authoritative Tactician evidence bundle."""

from contextlib import asynccontextmanager
from datetime import datetime
import os
import re
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from tactician.api import BundleRequest
from tactician.bundle import evidence_bundle
from tactician.db import connect, initialize, require_postgres_database_url
from tactician.personal_timeline import personal_game_timeline


_PERSONAL_GAME_QUERY = re.compile(r"personal-game[ \t]+(\S{1,256})")


def _personal_game_match_id(query: str) -> tuple[bool, str | None]:
    """Recognize the compatibility command without broadening normal searches."""
    match = _PERSONAL_GAME_QUERY.fullmatch(query)
    if match is None:
        return False, None
    match_id = match.group(1)
    return True, None if match_id == "latest" else match_id


@asynccontextmanager
async def lifespan(_: MCPServer):
    if os.getenv("TACTICIAN_ENV", "development").lower() == "production":
        require_postgres_database_url()
    with connect() as connection:
        initialize(connection)
        connection.execute("SELECT 1").fetchone()
    yield


mcp = MCPServer(
    "Tactician Evidence",
    version="0.14.0",
    instructions=(
        "Retrieve source evidence only. Keep original URLs, raw text, parent context, "
        "VOD timestamps, metric records, patch/freshness, and disagreements intact. "
        "Coaching exemplars are source-derived interpretations with canonical spans, "
        "not gameplay telemetry or model inference; keep their temporal scope explicit. "
        "Pass named source types in source_types. Use source_coverage to report "
        "requested-source availability; an omitted "
        "evidence group does not prove a source is absent. Distinguish evidence "
        "roles from your own labeled inference. For behavioral questions, use "
        "query_plan facets, preserve disagreements and sample limitations, and "
        "never invent consensus or percentages."
    ),
    lifespan=lifespan,
)


@mcp.tool(
    title="Get Tactician evidence bundle",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def get_evidence_bundle(
    query: Annotated[str, Field(min_length=2, max_length=1000, description="TFT question or search terms.")],
    patch: str | None = None,
    source_types: Annotated[list[str] | None, Field(max_length=12)] = None,
    source_name: str | None = None,
    player: str | None = None,
    region: str | None = None,
    since: datetime | None = None,
    max_age_days: Annotated[int | None, Field(ge=1, le=365)] = None,
    per_source_limit: Annotated[int, Field(ge=1, le=10)] = 3,
) -> dict[str, Any]:
    """Read live source evidence, not a synthesized answer. Preserve all source URLs,
    Reddit parent context, VOD deep links, TFTable raw metrics, patch/freshness,
    and contradictions. Pass named source types in source_types, then use
    source_coverage for each requested source type:
    matched, no_matches (source exists), or source_unavailable (not in store).
    Never infer source availability from omitted groups or treat model inferences
    as source claims. For decision-pattern questions, follow synthesis_guidance:
    distinguish observed actions, source-derived coaching exemplars, stated heuristics,
    community claims, statistical observations, and model inference; retain disagreement
    and sample caveats. Coaching exemplars preserve their canonical transcript span,
    timestamped URL, ambiguity, alternatives, rationale, revision conditions, and
    patch/set scope. Never generalize a patch-sensitive exemplar as durable advice.

    As a temporary compatibility bridge for clients whose registered tool list
    predates the dedicated personal-game tool, the exact query
    ``personal-game latest`` or ``personal-game <match-id>`` returns the same
    privacy-safe result as ``get_personal_game_timeline``. All other queries
    retain the evidence-bundle behavior described above.
    """
    is_personal_game_query, match_id = _personal_game_match_id(query)
    if is_personal_game_query:
        with connect() as connection:
            initialize(connection)
            return personal_game_timeline(connection, match_id=match_id)

    request = BundleRequest(
        query=query, patch=patch, source_types=source_types,
        source_name=source_name, player=player, region=region, since=since,
        max_age_days=max_age_days, per_source_limit=per_source_limit,
    )
    if request.since is not None and request.since.utcoffset() is None:
        raise ToolError("since must include a timezone")
    with connect() as connection:
        initialize(connection)
        return evidence_bundle(
            connection, request.query, patch=request.patch,
            source_types=request.source_types, source_name=request.source_name,
            player=request.player, region=request.region, since=request.since,
            max_age_days=request.max_age_days,
            per_source_limit=request.per_source_limit,
        )


@mcp.tool(
    title="Get personal game timeline",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def get_personal_game_timeline(
    match_id: Annotated[str | None, Field(max_length=256, description="Riot match ID, source game ID, or stable imported match ID. Omit for latest match.")] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
    offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
    round_label: Annotated[str | None, Field(max_length=64, description="Exact source round label, for example 4-2.")] = None,
    stage_type: Annotated[str | None, Field(max_length=64, description="Exact source stage type.")] = None,
    family: Annotated[str | None, Field(max_length=64, description="Exact normalized observation family.")] = None,
) -> dict[str, Any]:
    """Return a bounded, ordered normalized timeline for the latest or a named
    personal match. The safe projection excludes PUUID hashes, recording paths,
    credentials, and authoritative raw payloads while retaining source IDs,
    timestamps, timing quality, and normalization provenance.
    """
    with connect() as connection:
        initialize(connection)
        return personal_game_timeline(
            connection, match_id=match_id, limit=limit, offset=offset,
            round_label=round_label, stage_type=stage_type, family=family,
        )


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> Response:
    with connect() as connection:
        connection.execute("SELECT 1").fetchone()
    return JSONResponse({"status": "ok"})


app = mcp.streamable_http_app(stateless_http=True, json_response=True)
