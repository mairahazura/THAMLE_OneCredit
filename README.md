# Similar companies service

A consumer that reads the registry's `company-events` queue into Postgres with pgvector, and
an API that returns the most similar companies for the portal's "Similar companies" panel.
Design decisions, assumption and what's left are in [DESIGN.md](DESIGN.md).

## Requirements

Docker, [uv](https://docs.astral.sh/uv/) and [just](https://github.com/casey/just), as in the original assessment. The first run downloads the embedding model (~230 MB) to `~/.cache/fastembed`.

## Run it

```bash
just setup # installing dependencies
just up # start Postgres (pgvector) and RabbitMQ
```

Then, in three separate terminals:

```bash
just consume # T1. the consumer: it creates the tables, then reads the queue. Leave it running.
just publish # T2. publish the feed (once the consumer logs (T1) appears "consuming company-events")
just serve # T3. the API on http://localhost:8000
```

Try http://localhost:8000/companies/SYN-001550/similar 
or, the interactive docs at http://localhost:8000/docs. Initially, this Swagger UI will appear.

`just down` stops everything and deletes the data. If ports 5432, 5672, or 15672 are taken, export
`POSTGRES_PORT`, `RABBITMQ_PORT` or `RABBITMQ_UI_PORT` first, as in the original setup.

## API

`GET /companies/{registrationNumber}/similar?limit=4` (`limit` 1-20, default 4)

```json
{
    "company": {"registrationNumber": "SYN-001550", "name": "Sinar Teguh Bakery Sdn. Bhd.",
                "industry": "Food & Beverage", "state": "Selangor",
                "natureOfBusiness": "Operating cafes and coffee shops in the Klang Valley",
                "status": "active"},
    "similar": [
      {"registrationNumber": "SYN-000539", "name": "Seri Sejahtera Food Sdn. Bhd.",
       "industry": "Food & Beverage", "state": "Johor", "similarity": 1.0}
    ]
}
```

| Status | `error.code` | When |
|---|---|---|
| 404 | `company_not_found` | no company with that registration number |
| 422 | `invalid_registration_number` | not like `SYN-000123` (case and spaces are forgiven) |
| 422 | `invalid_request` | bad `limit` |
| 503 | `unavailable` | the db is down (answers within about 2 s) |
| 503 | `not_ready` | the consumer hasn't created the tables yet |

Errors look like `{"error": {"code": "...", "message": "..."}}`. `GET /healthz` checks the db.

## Tests

```bash
just up
just test
just eval
```

The tests use their own `companies_test` db and a temporary queue, so they never touch the data.
They include a run of the whole feed through RabbitMQ, and a check of the example page on the real feed with the real model.

## Layout 

```
app/events.py         parse and clean one raw message (pure, no I/O)
app/db.py             schema setup and the latest-wins upsert
app/embeddings.py     the embedding model and what text we embed
app/consumer.py       the queue consumer
app/api.py            the HTTP API
app/schema.sql        tables and indexes
eval/quality.py       offline eval of recommendation quality (`just eval`)
tests/                one test file per module
```