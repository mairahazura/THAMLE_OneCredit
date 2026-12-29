"""Postgres access: schema setup and the "latest information wins" upsert."""

import os
from dataclasses import dataclass
from pathlib import Path

import psycopg

from app.events import Event

SCHEMA = Path(__file__).with_name("schema.sql")

MERGED_FIELDS = ("name", "nature_of_business", "industry", "state")


def database_url() -> str:
    port = os.environ.get("POSTGRES_PORT", "5432")
    return os.environ.get("DATABASE_URL", f"postgresql://postgres:postgres@localhost:{port}/companies")


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA.read_text())
    conn.commit()


# True when the incoming event is at least as new as what we have stored. An event with no
# time (NULL) is never newer than a timed one; NULL >= x is NULL, which CASE treats as false.
IS_NEWER = "(c.source_updated_at IS NULL OR EXCLUDED.source_updated_at >= c.source_updated_at)"


def _merge(column: str) -> str:
    """SQL for one field when an event hits an existing company.

    Newer (or equal-time) event: its value wins, unless it doesn't have one.
    Older event, arriving late: it only fills a gap, never overwrites.
    """
    return f"""{column} = CASE
            WHEN {IS_NEWER}
            THEN COALESCE(EXCLUDED.{column}, c.{column})
            ELSE COALESCE(c.{column}, EXCLUDED.{column})
        END"""


MERGE_SQL = ",\n    ".join(_merge(field) for field in MERGED_FIELDS)

UPSERT_SQL = f"""
INSERT INTO companies AS c
    (registration_number, name, nature_of_business, industry, state, status, source_updated_at)
VALUES
    (%(registration_number)s, %(name)s, %(nature_of_business)s, %(industry)s, %(state)s,
     %(status)s, %(source_updated_at)s)
ON CONFLICT (registration_number) DO UPDATE SET
    {MERGE_SQL},
    status = CASE
        WHEN {IS_NEWER} THEN EXCLUDED.status
        ELSE c.status
    END,
    source_updated_at = GREATEST(EXCLUDED.source_updated_at, c.source_updated_at),  -- ignores NULLs
    updated_at = now()
RETURNING name, nature_of_business, industry, embedded_text
"""


@dataclass(frozen=True)
class StoredCompany:
    """The company as stored after an upsert: what the embedding step needs to know."""

    name: str | None
    nature_of_business: str | None
    industry: str | None
    embedded_text: str | None


def upsert_event(conn: psycopg.Connection, event: Event) -> StoredCompany:
    """Apply one event and return the merged result. Idempotent, safe out of order. Does not commit."""
    row = conn.execute(
        UPSERT_SQL,
        {
            "registration_number": event.registration_number,
            "name": event.name,
            "nature_of_business": event.nature_of_business,
            "industry": event.industry,
            "state": event.state,
            "status": "struck_off" if event.kind == "struck_off" else "active",
            "source_updated_at": event.updated_at,
        },
    ).fetchone()
    return StoredCompany(*row)


def store_embedding(conn: psycopg.Connection, registration_number: str, text: str, vector: list[float]) -> None:
    """Save a company's vector and the text it came from. Does not commit."""
    conn.execute(
        "UPDATE companies SET embedding = %s::vector, embedded_text = %s WHERE registration_number = %s",
        (to_vector_literal(vector), text, registration_number),
    )


def to_vector_literal(vector: list[float]) -> str:
    """pgvector's text format: [0.1,0.2,...]"""
    return "[" + ",".join(str(x) for x in vector) + "]"


def save_rejected(conn: psycopg.Connection, body: bytes, reason: str, message_id: str | None) -> None:
    """Keep an unusable message for inspection or replay. Does not commit.

    Stored once per message_id, so redeliveries don't pile up copies.
    """
    conn.execute(
        "INSERT INTO rejected_events (message_id, body, reason) VALUES (%s, %s, %s)"
        " ON CONFLICT (message_id) DO NOTHING",
        (message_id, body, reason),
    )
