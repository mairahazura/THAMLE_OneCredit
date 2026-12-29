"""The consumer: one message at a time (needs Postgres), and end to end (needs RabbitMQ too).

Both need `just up`.
"""

import asyncio
import hashlib
import json
import uuid
from pathlib import Path

import aio_pika

import producer.publish
from app.consumer import Outcome, consume, default_amqp_url, handle_message

FEED = Path(__file__).parent.parent / "data" / "feed.jsonl"


def body(**overrides) -> bytes:
    message = {
        "type": "company-upserted",
        "registrationNumber": "SYN-000001",
        "updatedAt": "2026-08-14T09:00:00+08:00",
        "data": {"companyName": "Kopi Sdn. Bhd.", "natureOfBusiness": "Cafes", "state": "Selangor", "industry": "F&B"},
    }
    return json.dumps(message | overrides).encode()


def counts(conn) -> tuple[int, int]:
    companies = conn.execute("SELECT count(*) FROM companies").fetchone()[0]
    rejected = conn.execute("SELECT count(*) FROM rejected_events").fetchone()[0]
    return companies, rejected


# --- one message at a time ------------------------------------------------------------


def test_valid_message_is_stored(conn, embed):
    assert handle_message(conn, body(), "id-1", embed) is Outcome.STORED
    assert counts(conn) == (1, 0)


def test_unusable_message_is_kept_not_dropped(conn, embed):
    assert handle_message(conn, b"null", "id-1", embed) is Outcome.REJECTED
    message_id, reason = conn.execute("SELECT message_id, reason FROM rejected_events").fetchone()
    assert (message_id, reason) == ("id-1", "not a JSON object")
    assert counts(conn) == (0, 1)


def test_redelivered_rejected_message_is_stored_once(conn, embed):
    for _ in range(3):
        handle_message(conn, b"{broken", "id-1", embed)
    assert counts(conn) == (0, 1)


def test_data_postgres_refuses_is_rejected_and_the_consumer_carries_on(conn, embed):
    # Valid JSON, but Postgres text can't hold a NUL character.
    bad = body(data={"companyName": "Kopi\u0000 Sdn. Bhd.", "natureOfBusiness": "Cafes"})
    assert handle_message(conn, bad, "id-bad", embed) is Outcome.REJECTED
    assert handle_message(conn, body(), "id-good", embed) is Outcome.STORED  # connection still usable
    assert counts(conn) == (1, 1)


def test_whole_feed_through_the_handler(conn, embed):
    lines = FEED.read_text(encoding="utf-8").splitlines()
    for line in lines:
        handle_message(conn, line.encode(), hashlib.sha256(line.encode()).hexdigest(), embed)
    # 21 unusable lines, but only 16 distinct messages: the 6 "null" lines are identical.
    assert counts(conn) == (2000, 16)


# --- end to end through RabbitMQ ------------------------------------------------------


def test_end_to_end_with_rabbitmq(conn, test_database_url, monkeypatch, embed):
    """Publish the real feed with the registry team's producer, consume it, check the database."""
    queue = f"company-events-test-{uuid.uuid4().hex[:8]}"  # never touches the real queue
    monkeypatch.setattr(producer.publish, "QUEUE", queue)
    lines = FEED.read_text(encoding="utf-8").splitlines()
    amqp_url = default_amqp_url()

    async def run() -> int:
        try:
            await producer.publish.publish(lines, amqp_url)
            return await asyncio.wait_for(
                consume(amqp_url, test_database_url, queue_name=queue, stop_after=len(lines), embed=embed),
                timeout=120,
            )
        finally:
            connection = await aio_pika.connect_robust(amqp_url)
            async with connection:
                channel = await connection.channel()
                await channel.queue_delete(queue)

    assert asyncio.run(run()) == len(lines)
    assert counts(conn) == (2000, 16)
