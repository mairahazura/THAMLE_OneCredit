"""The upsert must give the right company row whatever order, and however often, events arrive.

Needs Postgres running (`just up`).
"""

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.db import save_rejected, upsert_event
from app.events import Event, parse_event

FEED = Path(__file__).parent.parent / "data" / "feed.jsonl"
T0 = datetime(2026, 8, 14, 1, 0, tzinfo=UTC)
REG = "SYN-000001"


def event(minutes: int | None = 0, kind="upsert", **fields) -> Event:
    defaults = {
        "name": "Kopi Sdn. Bhd.",
        "nature_of_business": "Cafes in Klang Valley",
        "industry": "Food & Beverage",
        "state": "Selangor",
    }
    if kind == "struck_off":
        defaults = {}
    updated_at = None if minutes is None else T0 + timedelta(minutes=minutes)
    return Event(kind, REG, updated_at, **(defaults | fields))


def apply(conn, *events: Event) -> None:
    for e in events:
        upsert_event(conn, e)
    conn.commit()


def row(conn, reg=REG) -> dict | None:
    cur = conn.execute(
        "SELECT name, nature_of_business, industry, state, status, source_updated_at"
        " FROM companies WHERE registration_number = %s",
        (reg,),
    )
    values = cur.fetchone()
    return None if values is None else dict(zip([c.name for c in cur.description], values))


def count(conn) -> int:
    return conn.execute("SELECT count(*) FROM companies").fetchone()[0]


# --- basics ---------------------------------------------------------------------------


def test_new_company_is_inserted(conn):
    apply(conn, event())
    r = row(conn)
    assert r["name"] == "Kopi Sdn. Bhd."
    assert r["status"] == "active"
    assert r["source_updated_at"] == T0


def test_duplicate_event_changes_nothing(conn):
    apply(conn, event(), event(), event())
    assert count(conn) == 1
    assert row(conn)["nature_of_business"] == "Cafes in Klang Valley"


# --- ordering -------------------------------------------------------------------------


def test_newer_event_wins(conn):
    apply(conn, event(0), event(10, nature_of_business="Bakery in Shah Alam"))
    assert row(conn)["nature_of_business"] == "Bakery in Shah Alam"
    assert row(conn)["source_updated_at"] == T0 + timedelta(minutes=10)


def test_older_event_arriving_late_does_not_overwrite(conn):
    apply(conn, event(10, nature_of_business="Bakery in Shah Alam"), event(0))
    assert row(conn)["nature_of_business"] == "Bakery in Shah Alam"
    assert row(conn)["source_updated_at"] == T0 + timedelta(minutes=10)


def test_newer_partial_event_keeps_fields_it_does_not_have(conn):
    apply(conn, event(0), event(10, name="Kopi Baru Sdn. Bhd.", nature_of_business=None, industry=None, state=None))
    r = row(conn)
    assert r["name"] == "Kopi Baru Sdn. Bhd."
    assert r["nature_of_business"] == "Cafes in Klang Valley"


def test_older_event_arriving_late_fills_gaps(conn):
    # The newest event only had a name. The older one, arriving later, still supplies the rest.
    apply(conn, event(10, name="Kopi Baru Sdn. Bhd.", nature_of_business=None, industry=None, state=None), event(0))
    r = row(conn)
    assert r["name"] == "Kopi Baru Sdn. Bhd."  # newer value kept
    assert r["nature_of_business"] == "Cafes in Klang Valley"  # gap filled


@pytest.mark.xfail(strict=True, reason="known limitation, see DESIGN.md: no per-field timestamps")
def test_known_limitation_two_late_events_filling_the_same_gap(conn):
    # Newest event (t=20) has no description. Two older ones arrive after it, oldest first.
    # Ideal answer: the t=10 description, the newest one that has a value. We keep t=0's,
    # because once a gap is filled, a later "older" event can't tell it is newer than the filler.
    apply(
        conn,
        event(20, nature_of_business=None),
        event(0, nature_of_business="Old description"),
        event(10, nature_of_business="Newer description"),
    )
    assert row(conn)["nature_of_business"] == "Newer description"


# --- missing timestamps ---------------------------------------------------------------


def test_event_without_timestamp_still_creates_the_company(conn):
    apply(conn, event(None))
    assert row(conn)["name"] == "Kopi Sdn. Bhd."
    assert row(conn)["source_updated_at"] is None


def test_event_without_timestamp_never_overwrites_timestamped_data(conn):
    apply(conn, event(0), event(None, nature_of_business="Untrusted"))
    assert row(conn)["nature_of_business"] == "Cafes in Klang Valley"


def test_timestamped_event_overwrites_untimestamped_data(conn):
    apply(conn, event(None, nature_of_business="Untrusted"), event(0))
    assert row(conn)["nature_of_business"] == "Cafes in Klang Valley"


# --- struck off -----------------------------------------------------------------------


def test_struck_off_marks_status_and_keeps_details(conn):
    apply(conn, event(0), event(10, kind="struck_off"))
    r = row(conn)
    assert r["status"] == "struck_off"
    assert r["name"] == "Kopi Sdn. Bhd."  # kept, so the page can still show who it was


def test_older_upsert_arriving_after_struck_off_does_not_revive(conn):
    apply(conn, event(10, kind="struck_off"), event(0))
    r = row(conn)
    assert r["status"] == "struck_off"
    assert r["name"] == "Kopi Sdn. Bhd."  # details filled in, status unchanged


def test_newer_upsert_after_struck_off_reactivates(conn):
    apply(conn, event(0), event(10, kind="struck_off"), event(20))
    assert row(conn)["status"] == "active"


# --- rejected messages ----------------------------------------------------------------


def test_rejected_message_is_kept(conn):
    save_rejected(conn, b"\xff not json", "not valid JSON", "abc123")
    conn.commit()
    body, reason = conn.execute("SELECT body, reason FROM rejected_events").fetchone()
    assert bytes(body) == b"\xff not json"
    assert reason == "not valid JSON"


# --- the real feed --------------------------------------------------------------------


def feed_events() -> list[Event]:
    lines = FEED.read_text(encoding="utf-8").splitlines()
    return [e for e in map(parse_event, (line.encode() for line in lines)) if isinstance(e, Event)]


def snapshot(conn) -> list[tuple]:
    return conn.execute(
        "SELECT registration_number, name, nature_of_business, industry, state, status, source_updated_at"
        " FROM companies ORDER BY registration_number"
    ).fetchall()


def test_whole_feed_gives_2000_companies_and_replay_changes_nothing(conn):
    events = feed_events()
    apply(conn, *events)
    assert count(conn) == 2000
    first = snapshot(conn)
    apply(conn, *events)  # at-least-once delivery: everything arrives again
    assert snapshot(conn) == first


def test_arrival_order_does_not_change_the_result(conn):
    events = feed_events()
    apply(conn, *events)
    in_feed_order = snapshot(conn)

    shuffled = events[:]
    random.Random(42).shuffle(shuffled)
    conn.execute("TRUNCATE companies")
    apply(conn, *shuffled)
    assert snapshot(conn) == in_feed_order