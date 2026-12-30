set shell := ["bash", "-euo", "pipefail", "-c"]

default: setup

# Install the producer's dependencies.
setup:
    uv sync --locked

# Start Postgres (with pgvector) and RabbitMQ, and wait until both are healthy.
up:
    docker compose up -d --wait

# Stop everything and delete the volumes.
down:
    docker compose down -v

# Replay the registry feed onto the company-events queue.
publish:
    uv run python -m producer.publish

# Run the consumer: reads company-events into Postgres. Ctrl+C to stop
consume:
    uv run python -m app.consumer

# Run the tests (needs 'just up').
test:
    uv run pytest -q

# Run the API on https://localhost:8000 (docs at /docs). Ctrl+C to stop.
serve:
    uv run uvicorn app.api:app --port 8000

# For offline evaluations of recommendation quality (needs the feed loaded). Prints tables for DESIGN.md.
eval:
    uv run python -m eval.quality