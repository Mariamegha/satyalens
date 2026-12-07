-- Runs once when the Postgres volume is first created.
-- pgvector stores frame, audio and claim embeddings next to our relational data.
CREATE EXTENSION IF NOT EXISTS vector;
