"""The HTTP API behind the portal's "Similar companies" panel.

Run with `just serve`, then try http://localhost:8000/companies/SYN-001550/similar
or the interactive docs at http://localhost:8000/docs.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.db import database_url
from app.events import normalise_registration

DEFAULT_LIMIT = 4  # the panel in the mock shows four cards
MAX_LIMIT = 20
CANDIDATES_PER_RESULT = 5  # nearest neighbours fetched per card, then re-sorted with a tie-break
DB_TIMEOUT_SECONDS = 2  # the page is waiting: fail fast with a 503 rather than hang

# --- response shapes (camelCase in JSON, like the registry feed) ----------------------


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class Company(ApiModel):
    registration_number: str
    name: str | None
    industry: str | None
    state: str | None
    nature_of_business: str | None
    status: str


class SimilarCompany(ApiModel):
    """What the portal needs to draw one card, plus the registration number to link to."""

    registration_number: str
    name: str | None
    industry: str | None
    state: str | None
    similarity: float  # cosine similarity: 1 means the same description


class SimilarCompanies(ApiModel):
    company: Company
    similar: list[SimilarCompany]  # most similar first; empty if we know nothing to compare by


class ErrorDetail(ApiModel):
    code: str  # stable, for the portal to branch on
    message: str  # for humans and logs


class ErrorResponse(ApiModel):
    error: ErrorDetail


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status, self.code, self.message = status, code, message


def error_response(status: int, code: str, message: str) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message))
    return JSONResponse(status_code=status, content=body.model_dump(by_alias=True))


# --- queries --------------------------------------------------------------------------

COMPANY_SQL = """
SELECT registration_number, name, industry, state, nature_of_business, status,
       embedding IS NOT NULL AS has_embedding
FROM companies
WHERE registration_number = %(registration_number)s
"""

# The inner query is the shape pgvector's HNSW index can serve: ORDER BY distance to a fixed
# vector, LIMIT n. The outer query re-sorts with a tie-break, because many companies share
# the exact same description, and the portal should get the same cards on every load.
SIMILAR_SQL = """
SELECT registration_number, name, industry, state, 1 - distance AS similarity
FROM (
    SELECT registration_number, name, industry, state,
           embedding <=> (SELECT embedding FROM companies WHERE registration_number = %(registration_number)s)
               AS distance
    FROM companies
    WHERE status = 'active'
      AND embedding IS NOT NULL
      AND registration_number <> %(registration_number)s
    ORDER BY distance
    LIMIT %(candidates)s
) AS nearest
ORDER BY distance, registration_number
LIMIT %(limit)s
"""


# --- the app --------------------------------------------------------------------------


def create_app(db_url: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = ConnectionPool(
            db_url or database_url(),
            min_size=1,
            max_size=10,
            open=False,
            kwargs={"row_factory": dict_row},
            check=ConnectionPool.check_connection,
        )
        # wait=False: if Postgres is down at startup, serve 503s and recover when it's back,
        # instead of refusing to start.
        pool.open(wait=False)
        app.state.pool = pool
        yield
        pool.close()

    app = FastAPI(title="Similar companies", lifespan=lifespan)

    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def handle_bad_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        return error_response(422, "invalid_request", f"{where}: {first['msg']}")

    @app.exception_handler(psycopg.OperationalError)  # includes the pool's PoolTimeout
    async def handle_database_down(request: Request, exc: psycopg.OperationalError) -> JSONResponse:
        return error_response(503, "unavailable", "The recommendations database is unavailable. Try again shortly.")

    @app.exception_handler(psycopg.errors.UndefinedTable)
    async def handle_not_set_up(request: Request, exc:psycopg.errors.UndefinedTable) -> JSONResponse:
        return error_response(503, "not_ready", "No company data yet. Start the consumer first ('just consume').")

    @app.get("/", include_in_schema=False)
    def home() -> RedirectResponse:
        return RedirectResponse("/docs")

    @app.get("/healthz")
    def healthz(request: Request) -> dict[str, str]:
        with request.app.state.pool.connection(timeout=DB_TIMEOUT_SECONDS) as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.get(
        "/companies/{registration_number}/similar",
        response_model=SimilarCompanies,
        responses={404: {"model": ErrorResponse}, 422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
    )
    def similar_companies(
        request: Request,
        registration_number: str,
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> SimilarCompanies:
        """The companies most similar to this one, most similar first.

        Struck-off companies are never recommended. A struck-off company's own page still works.
        """
        reg = normalise_registration(registration_number)
        if reg is None:
            raise ApiError(422, "invalid_registration_number", f"{registration_number!r} is not like SYN-000123")

        with request.app.state.pool.connection(timeout=DB_TIMEOUT_SECONDS) as conn:
            company = conn.execute(COMPANY_SQL, {"registration_number": reg}).fetchone()
            if company is None:
                raise ApiError(404, "company_not_found", f"No company {reg}")
            rows = []
            if company["has_embedding"]:
                candidates = limit * CANDIDATES_PER_RESULT
                # The HNSW index returns at most hnsw.ef_search rows (default 40). Raise it for
                # this transaction only, or a large limit would silently get fewer results.
                conn.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(max(40, candidates)),))
                rows = conn.execute(
                    SIMILAR_SQL, {"registration_number": reg, "limit": limit, "candidates": candidates}
                ).fetchall()

        return SimilarCompanies(
            company=Company(**{k: v for k, v in company.items() if k != "has_embedding"}),
            similar=[SimilarCompany(**row | {"similarity": round(row["similarity"], 4)}) for row in rows],
        )

    return app


app = create_app()
