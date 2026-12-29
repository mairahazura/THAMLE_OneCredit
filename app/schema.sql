--- Safe to run repeatedly, every statement is IF NOT EXISTS.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS companies (
    registration_number text PRIMARY KEY,    --- normalised, e.g. SYN-001777
    name text,
    nature_of_business text,
    industry text,
    state text,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'struck_off')),
    -- Newest source time seen for this company. NULL if no event so far had a usable time.
    source_updated_at timestamptz,
    embedding vector(384),       -- filled in by the embedding step soon
    embedding_text text,         -- the text 'embedding' was computed from
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Messages we could not use. Kept so nothing dissapears silently and they can be replayed.
CREATE TABLE IF NOT EXISTS rejected_events (
    id bigserial PRIMARY KEY,
    message_id text,
    body bytea NOT NULL,
    reason text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);

--- A message redelivered after it was rejected is stored once, not once per delivery.

CREATE UNIQUE INDEX IF NOT EXISTS rejected_events_message_id ON rejected_events (message_id);