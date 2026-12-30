# Design

A consumer reads the registry's `company-events` queue into Postgres, embeds each company's
business description with a multilingual model, and an API returns the most similar companies
for the portal's "Similar companies" panel, using pgvector.

The two decisions that mattered most:

- **Latest information wins, in one SQL statement.** Duplicates, redeliveries and events
  arriving out of order all give the same stored company. Replaying the feed in 200 random
  orders gives an identical database.
- **A multilingual embedding model instead of the suggested English one.** About 28% of
  descriptions are in Malay. Measured on this feed, the suggested `bge-small-en` rarely
  matched them to English descriptions of the same business; the multilingual model does.

How to run it is in the [README](README.md).

**Time:** 
- I created my copy of the template about 3 weeks before submitting, then couldn't start 
until my internship ended, so this is past the 7-day window; I'm submitting anyway, to try my luck.
- Building took about 6 hours over two days, plus about 45 minutes of environment setup (WSL needed
mirrored networking), which I didn't count.


## The feed, and what I assumed

I profiled all 2,518 messages before writing code. Everything below is handled and tested.

| What I found | How many | What I do |
|---|---|---|
| Exact duplicate messages | 68 | harmless: the upsert is idempotent |
| Truncated JSON | 5 | rejected, kept in `rejected_events` |
| Body is literally `null` | 6 (one distinct message) | rejected, kept |
| Missing registration number | 7 | rejected, kept |
| Malformed registration number (`999`, `99`...) | 3 | rejected, kept |
| Registration number padded or lowercase | 27 / 22 | normalised to `SYN-000123` |
| `updatedAt` as epoch milliseconds / `Z` / no offset / missing | 30 / 28 / 14 / 7 | all parsed to UTC (see assumptions) |
| `data` is a string, e.g. `"companyName=Foo; state=Perak"` | 4 | company kept, fields treated as unknown |
| `data` with only a name | 14 | partial update: other fields kept |
| State casing (`SELANGOR`, `kuala lumpur`) | many | title-cased |
| Empty description / no industry | 58 / 134 events | treated as unknown, never overwrite |
| Extra fields (`source`, `ingestedBy`) | 75 | ignored |
| `company-struck-off` events | 8 | status change |
| Descriptions in Malay | about 28% | why the model is multilingual |

The 21 unusable lines are 16 distinct messages; each is stored once in `rejected_events` with
the raw bytes and the reason, so nothing disappears silently and they can be replayed.

**Assumptions**, where the brief left something open:

- **A timestamp without an offset is Malaysia time (+08:00).** The rest of the feed is +08:00.
- **A bad or missing timestamp keeps the company,** but the event counts as older than any
  timed event: it can fill gaps, never overwrite. Losing a company over a bad timestamp is worse.
- **Only an unusable registration number rejects a message.** Without it we can't tell which
  company it is. With it, even junk `data` creates the company, so it isn't lost.
- **Struck-off companies are kept** with `status = 'struck_off'`. They never appear as a
  recommendation, but their own page still works. A newer upsert reactivates the company; an
  older one arriving late doesn't.
- **Two events with the same timestamp:** the one that arrives last wins.

## Decisions

### Latest information wins, per field

One `INSERT ... ON CONFLICT DO UPDATE` statement (`app/db.py`) applies every event:

- A **newer** event wins on each field it has; fields it lacks keep their stored value.
- An **older** event, arriving late, only fills fields that are still empty. It never overwrites.
- An event with **no timestamp** counts as the oldest.

Why it matters on this feed: 406 companies get more than one event, 66 of them out of time
order, and for 7 the newest event has no description although an older one does. A plain
"newest event wins" would blank those 7 descriptions.

Because it's one statement, it is safe to run twice (redelivery) and safe to run in any order.
`test_arrival_order_does_not_change_the_result` replays the whole feed shuffled; I also ran
200 random orders and got an identical database every time.

**Known limitation**, pinned as an `xfail` test: if the newest event lacks a field and two
older events then arrive oldest first, the first fills the gap and the second can't replace
it, although it is newer. Fixing it needs a timestamp per field. It never happens in this feed.

### Never losing a message

- **Ack after commit.** If the consumer dies between the two, RabbitMQ redelivers, and the
  idempotent upsert makes that harmless (at-least-once delivery).
- **An unusable message is stored, then acked.** Requeueing it would loop forever, since a
  broken message never gets better. I can't add a dead-letter queue, because the registry team
  owns the queue (durable, no arguments), so `rejected_events` plays that role.
- **Data Postgres refuses** (e.g. a NUL character in a name) is rolled back and rejected the
  same way, and the consumer carries on.
- **Database unreachable:** the message is `nack`ed and requeued, never acked, and the consumer
  retries after 5 s.

### Embeddings

- **Model:** `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` through fastembed:
  open source, CPU, 384 dimensions (the same as the suggested model). The comparison is in the
  deep dive below.
- **What I embed:** the description. With none, the industry and name, so the company still
  gets recommendations. With no text at all (none in this feed), it is stored without a vector.
- **Re-embed only when the text changes.** `embedded_text` records what each vector came from,
  so duplicates and name-only updates cost nothing.

### The API

`GET /companies/{registrationNumber}/similar?limit=4` returns the company and its cards, most
similar first: name, industry, state, registration number (for the link) and similarity.

- **Same answer on every load.** Only 174 distinct descriptions cover 2,000 companies, so exact
  ties are common. Results are re-sorted with the registration number as a tie-break.
- **The HNSW index and a gotcha.** The index (`vector_cosine_ops`) returns at most
  `hnsw.ef_search` rows, 40 by default, so the API raises it per query; otherwise a large
  `limit` would silently get fewer cards.
- **Errors the portal can branch on:** `{"error": {"code", "message"}}` with `404
  company_not_found`, `422 invalid_registration_number` / `invalid_request`, and `503
  unavailable` within about 2 s if Postgres is down, so the page doesn't hang. `503 not_ready`
  if the API is started before the consumer has created the tables.
- A company with no vector gets an empty panel (`200`), not an error.

## How I tested it

`just test` runs everything against the real services from `docker compose`. The tests use a
separate `companies_test` database and a temporary queue, so they never touch real data.

| File | What it checks |
|---|---|
| `test_parse_event.py` | one test per feed anomaly, plus the whole feed: never raises, exactly 2,000 companies |
| `test_upsert.py` | ordering, duplicates, partial updates, missing timestamps, struck-off; whole feed replayed twice and shuffled |
| `test_consumer.py` | rejected messages stored once, Postgres refusing data, and **end to end**: the registry's own producer publishes the real feed to RabbitMQ, the consumer reads it, 2,000 companies and 16 rejected |
| `test_embeddings.py` | what text is embedded and when it's re-embedded (fake model), and the real model matching English and Malay |
| `test_api.py` | ranking, limits, tie-breaks, struck-off, every error, database down; and on the real feed with the real model, the brief's example page and the response time |

> 99 passed, 1x failed (known limitation, see above)

I also ran the whole system by hand, as a reviewer would:

| Check | Result |
|---|---|
| Publish the feed twice | identical: 2,000 companies (all with vectors), 16 rejected, queue empty |
| Stop Postgres while the API runs | `503 unavailable` in about 2 s; `200` again when Postgres returns, without restarting the API |
| Stop the consumer halfway through the feed | nothing lost: 2,000 / 16 after restarting it |
| Stop Postgres while consuming | messages requeued, drained once Postgres was back (slowly, see "What's left") |

**Latency**: On my laptop,`/companies/SYN-001550/similar` took about ~20ms (5 reqs with curl, model already loaded).

## Deep dive: how good are the recommendations?

**Question.** Which embedding model gives better cards, and does the fast index lose any?

**Method** (`just eval`, `eval/quality.py`). There's no click data yet, so a card in the
**same industry** as the page counts as relevant. Each model embeds the 1,855 active companies
that have both a description and an industry, and I look at each company's 4 nearest
neighbours (the panel shows 4) by exact cosine similarity. Because so many companies share
identical descriptions, which are trivially similar, I also score while ignoring neighbours
with the exact same text. That is the honest comparison.

| Model | Same industry @4 | ...different text | ...Malay, different text | Malay finds an English match @4 |
|---|---|---|---|---|
| `BAAI/bge-small-en-v1.5` (suggested) | 99.5% | 53.9% | 35.0% | 12.7% |
| `paraphrase-multilingual-MiniLM-L12-v2` (chosen) | 100.0% | **86.9%** | **94.1%** | **89.0%** |


The last column is the share of Malay-description companies with at least one same-industry
*English* company in their top 4. With the English model, Malay companies mostly only find
each other.

**The brief's example.** For SYN-001550 (cafes and coffee shops in the Klang Valley), the
mock panel in the brief, made with `bge-small-en`, shows three food companies and *Pacific
Everbright Logistik*, a logistics company. With the multilingual model the first three cards
are the same food companies, and the fourth is another coffee-shop operator instead of the
logistics company. Two of the cards are Malay descriptions of the same business ("Mengusahakan
kedai kopi dan kafe..."), scored 0.95.

**The index.** For 200 random companies, the API's own query (through the HNSW index) returned
cards as close as an exact search every time: **100% recall@4**. At this size the approximate
index loses nothing.

**What it changed.** I switched to the multilingual model. Same dimensions, so no schema change.

**Limits.** Industry is a weak label: it's missing for some companies, and two businesses
can be useful to compare across industries. The Malay detector is a word list. The data is
synthetic, with templated descriptions, so absolute numbers won't carry over to real data;
the comparison between models is what I rely on.

**Next.** Log which cards users click and use click-through as the real measure; build a
small hand-labelled set of "is this similar?" pairs; A/B test any model change.

## 10x the volume

- **Consumer:** embed and commit in batches instead of one message at a time (the model is
  much faster on batches); run several consumers in parallel. The upsert is already safe for
  that, since order doesn't matter. Move embedding to its own worker if it becomes the
  bottleneck.
- **API:** cache each company's cards, which only change when a company does; read replicas
  for Postgres. If filters grow (e.g. by state), use pgvector 0.8's iterative index scans so a
  filtered query still fills the panel.
- **Index:** HNSW handles millions of 384-dimension vectors; tune `m` / `ef_construction`
  and watch the recall check from the deep dive as the data grows.

## What's left

- **Schema changes need migrations.** `CREATE ... IF NOT EXISTS` can create the schema but not
  change it; I hit this myself after fixing a misspelled column name. Fine here, since everything can be
  rebuilt from the feed; in production I'd use versioned migrations.
- **Slow recovery during a database outage.** The consumer's pool waits up to 30 s per message
  before giving up, so 50 prefetched messages recover slowly. Nothing is lost; it's just slow.
  A shorter pool timeout, or pausing consumption when the database is down, would fix it.
- **If the model itself fails,** the consumer stops, and the message is redelivered on
  restart. A crash-looping message would need a retry limit.
- **The per-field timestamp limitation** above.
- **No authentication, metrics or structured logs** on the API yet. For production, I'd add
  request latency and error-rate metrics, and alert on the rejected-message rate and the queue
  backlog.
- **Recommendations use the description only.** Industry, state or size could be blended in,
  once there is click data to show whether they help.

## Use of AI tools

I used **Claude Opus 5.5 and Sonnet 5.5, mostly Opus** (Anthropic) in VS Code:

- **Analysis and design:** it profiled the feed for anomalies and ordering cases, and proposed
  the merge rule, the ack/reject policy and the API shape. It ran the model comparison that
  led me to the multilingual model.
- **Code and tests:** it wrote most of the draft code and tests in `app/`, `tests/` and `eval/`. I
  practised the first piece (`parse_event`) in a separate copy first, writing parts myself
  with hints, before doing the real attempt.
- **What I did:** set up and debugged the environment (WSL networking, a Windows Postgres
  already using port 5432, Docker); ran and debugged the code on my machine, fixing
  my own typos the tests caught; ran the end-to-end and failure checks; and decided what to
  keep. I've read every module and can explain the choices above.
- **Documentation**: Claude drafted my README.md.

