"""Read the company-events queue and store every company in Postgres.

Run with `just consume` (or `uv run python -m app.consumer`). Stop with Ctrl+C: messages
not yet acknowledged go back to the queue and are delivered again next time.
"""

import argparse
import asyncio
import logging
import os
from enum import Enum

import aio_pika
import psycopg
from psycopg_pool import ConnectionPool

from app.db import StoredCompany, apply_schema, database_url, save_rejected, store_embedding, upsert_event
from app.embeddings import Embed, Embedder, embedding_text
from app.events import Rejected, parse_event

QUEUE = "company-events"
PREFETCH = 50  # messages RabbitMQ may hand us before we acknowledge any
RETRY_DELAY_SECONDS = 5
PROGRESS_EVERY = 500

# The database is unreachable or the connection broke. Nothing is wrong with the message.
TRANSIENT_ERRORS = (psycopg.OperationalError, psycopg.InterfaceError)

log = logging.getLogger("consumer")


class Outcome(Enum):
    STORED = "stored"
    REJECTED = "rejected"


def handle_message(conn: psycopg.Connection, body: bytes, message_id: str | None, embed: Embed) -> Outcome:
    """Store one message (and refresh the company's vector), then commit, so the caller can ack.

    A message we can't use is kept in rejected_events, never dropped. Raises one of
    TRANSIENT_ERRORS if the database itself is unavailable: the caller should requeue.
    """
    result = parse_event(body)
    if isinstance(result, Rejected):
        return _reject(conn, body, result.reason, message_id)
    try:
        stored = upsert_event(conn, result)
        _refresh_embedding(conn, result.registration_number, stored, embed)
        conn.commit()
        return Outcome.STORED
    except TRANSIENT_ERRORS:
        raise
    except psycopg.Error as exc:  # Postgres refused this data, e.g. a NUL character in a text field
        conn.rollback()
        return _reject(conn, body, f"database refused it: {exc}", message_id)


def _refresh_embedding(conn: psycopg.Connection, registration_number: str, stored: StoredCompany, embed: Embed) -> None:
    """Embed only when the text changed: duplicates and name-only updates cost nothing."""
    text = embedding_text(stored.name, stored.nature_of_business, stored.industry)
    if text is not None and text != stored.embedded_text:
        store_embedding(conn, registration_number, text, embed(text))


def _reject(conn: psycopg.Connection, body: bytes, reason: str, message_id: str | None) -> Outcome:
    save_rejected(conn, body, reason, message_id)
    conn.commit()
    log.warning("rejected message %s: %s", message_id, reason)
    return Outcome.REJECTED


def _handle_with_pool(pool: ConnectionPool, body: bytes, message_id: str | None, embed: Embed) -> Outcome:
    with pool.connection() as conn:
        return handle_message(conn, body, message_id, embed)


async def consume(
    amqp_url: str,
    db_url: str,
    queue_name: str = QUEUE,
    stop_after: int | None = None,
    embed: Embed | None = None,
) -> int:
    """Consume until cancelled, or until `stop_after` messages are done (used by tests).

    Returns how many messages were acknowledged. `embed` defaults to the real model.
    """
    if embed is None:
        log.info("loading embedding model (downloads on first run)")
        embed = Embedder()
    # check= tests each connection before handing it out, so a Postgres restart heals itself.
    with ConnectionPool(db_url, min_size=1, max_size=2, check=ConnectionPool.check_connection) as pool:
        with pool.connection() as conn:
            apply_schema(conn)

        connection = await aio_pika.connect_robust(amqp_url)  # reconnects to RabbitMQ by itself
        async with connection:
            channel = await connection.channel()
            await channel.set_qos(prefetch_count=PREFETCH)
            # Declared exactly as the registry team does (durable, no arguments), or RabbitMQ refuses.
            queue = await channel.declare_queue(queue_name, durable=True)
            log.info("consuming %s", queue_name)

            done = 0
            async with queue.iterator() as messages:
                async for message in messages:
                    try:
                        # psycopg here is blocking, so run it off the event loop.
                        await asyncio.to_thread(_handle_with_pool, pool, message.body, message.message_id, embed)
                    except TRANSIENT_ERRORS:
                        log.exception("database unavailable; requeueing, retry in %ss", RETRY_DELAY_SECONDS)
                        await message.nack(requeue=True)
                        await asyncio.sleep(RETRY_DELAY_SECONDS)
                        continue
                    # Acknowledge only after the commit. If we crash in between, RabbitMQ
                    # redelivers, and the upsert makes the second delivery harmless.
                    await message.ack()
                    done += 1
                    if done % PROGRESS_EVERY == 0:
                        log.info("%d messages handled", done)
                    if stop_after is not None and done >= stop_after:
                        break
            return done


def default_amqp_url() -> str:
    port = os.environ.get("RABBITMQ_PORT", "5672")
    return os.environ.get("RABBITMQ_URL", f"amqp://guest:guest@localhost:{port}/")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--amqp-url", default=default_amqp_url())
    parser.add_argument("--database-url", default=database_url())
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(consume(args.amqp_url, args.database_url))
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    main()
