from contextlib import asynccontextmanager
from datetime import datetime
import hmac
import logging
import os
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from tactician.db import connect, initialize, require_postgres_database_url
from tactician.bundle import evidence_bundle
from tactician.search import SearchFilters, search


logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False, scheme_name="BearerAuth")


def require_api_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)] = None,
) -> None:
    expected = os.getenv("TACTICIAN_API_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="API authentication is not configured")
    supplied = credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else ""
    if (
        not supplied
        or not hmac.compare_digest(supplied, expected)
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


class AskRequest(BaseModel):
    question: str = Field(min_length=2, max_length=1000)
    limit: int = Field(default=8, ge=1, le=25)
    patch: str | None = None
    source_type: str | None = None
    player: str | None = None
    region: str | None = None
    since: str | None = None


class BundleRequest(BaseModel):
    query: str = Field(min_length=2, max_length=1000)
    patch: str | None = None
    source_types: list[str] | None = Field(default=None, max_length=12)
    source_name: str | None = None
    player: str | None = None
    region: str | None = None
    since: datetime | None = None
    max_age_days: int | None = Field(default=None, ge=1, le=365)
    per_source_limit: int = Field(default=3, ge=1, le=10)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not os.getenv("TACTICIAN_API_TOKEN"):
        raise RuntimeError("TACTICIAN_API_TOKEN is required")
    if os.getenv("TACTICIAN_ENV", "development").lower() == "production":
        require_postgres_database_url()
    with connect() as connection:
        initialize(connection)
    production = os.getenv("TACTICIAN_ENV", "development").lower() == "production"
    logger.info("Tactician API started; production mode=%s", production)
    yield


def health():
    with connect() as connection:
        connection.execute("SELECT 1").fetchone()
    return {"status": "ok"}


def sources(
    source_type: Annotated[str | None, Query()] = None,
    _: None = Depends(require_api_token),
):
    with connect() as connection:
        initialize(connection)
        sql = "SELECT source_type, source_name, COUNT(*) AS documents FROM documents"
        params: tuple = ()
        if source_type:
            sql += " WHERE source_type = ?"
            params = (source_type,)
        sql += " GROUP BY source_type, source_name ORDER BY source_type, source_name"
        rows = connection.execute(sql, params).fetchall()
    return {"sources": [dict(row) for row in rows]}


def ask(request: AskRequest, _: None = Depends(require_api_token)):
    filters = SearchFilters(
        patch=request.patch,
        source_type=request.source_type,
        player=request.player,
        region=request.region,
        since=request.since,
    )
    with connect() as connection:
        initialize(connection)
        evidence = search(connection, request.question, request.limit, filters)
    return {
        "question": request.question,
        "answer_status": "evidence_ready" if evidence else "insufficient_evidence",
        "evidence": evidence,
        "note": "Evidence retrieval only; an answering layer should synthesize and cite these sources.",
    }


def bundle(request: BundleRequest, _: None = Depends(require_api_token)):
    if request.since is not None and request.since.utcoffset() is None:
        raise HTTPException(status_code=422, detail="since must include a timezone")
    with connect() as connection:
        initialize(connection)
        return evidence_bundle(
            connection, request.query, patch=request.patch,
            source_types=request.source_types, source_name=request.source_name,
            player=request.player, region=request.region, since=request.since,
            max_age_days=request.max_age_days,
            per_source_limit=request.per_source_limit,
        )


def create_app() -> FastAPI:
    production = os.getenv("TACTICIAN_ENV", "development").lower() == "production"
    application = FastAPI(
        title="Tactician API",
        version="0.11.0",
        description="Authenticated, source-aware TFT research retrieval.",
        lifespan=lifespan,
        docs_url=None if production else "/docs",
        redoc_url=None if production else "/redoc",
        openapi_url=None if production else "/openapi.json",
    )
    application.get("/health")(health)
    application.get("/sources")(sources)
    application.post("/ask")(ask)
    application.post("/evidence/bundle")(bundle)
    return application


app = create_app()
