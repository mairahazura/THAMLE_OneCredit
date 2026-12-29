"""Database fixtures. Tests use their own db, companies_test, so they never touch real data.

Needs Postgres running ('just up').
"""

import hashlib
import os
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from app.db import apply_schema

PORT =os.environ.get("POSTGRES_PORT", "5432")
ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL", f"postgresql://postgres:postgres@localhost:{PORT}/postgres")
TEST_DB = "companies_test"

@pytest.fixture(scope="session")
def test_database_url() -> str:
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,)).fetchone()
        if not exists:
            admin.execute(f'CREATE DATABASE "{TEST_DB}"')
    url = make_conninfo(ADMIN_URL, dbname=TEST_DB) # same server, other db
    with psycopg.connect(url) as conn:
        apply_schema(conn)
    return url

@pytest.fixture
def conn(test_database_url):
    """A connection to an empty companies_test db."""
    with psycopg.connect(test_database_url) as conn:
        conn.execute("TRUNCATE companies, rejected_events")
        conn.commit()
        yield conn

class FakeEmbedder:
    """Deterministic stand-in for the model: fast, and records what it was asked to embed."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, text: str) -> list[float]:
        self.calls.append(text)
        seed = hashlib.sha256(text.encode()).digest()
        return [(seed[i % len(seed)] - 128) / 128 for i in range(384)]

@pytest.fixture
def embed() -> FakeEmbedder:
    return FakeEmbedder()



