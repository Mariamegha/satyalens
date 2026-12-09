# ADR 0002: Core data model for video verification

- **Status:** Accepted
- **Date:** 2026-12-09
- **Migration:** `backend/migrations/versions/2026_12_09-0002_core_verification_models.py`

## Context
F0.5 adds the first application tables: what was submitted, what it claims, each attempt
to verify it, what the agents did, what evidence they found, and what a human decided.
Later phases (upload, agents, retrieval, verdicts, review UI) will write to these tables,
so the conventions need to be settled now.

## Model
```
videos ─┬─< claims ─────────────┐
        └─< verification_runs ─┬┴< evidence_items   (claim_id nullable: video-level evidence)
                               ├─< agent_runs       (one row per agent attempt)
                               └─< review_decisions (append-only review history)
```

## Decisions
1. **UUID primary keys.** Generated in Python (`uuid4`), so objects have ids before
   flush, with `gen_random_uuid()` as a server default for raw SQL. Ids are safe to show
   in URLs and to merge across environments.
2. **`TIMESTAMPTZ` everywhere**, defaulting to the database clock (`now()`). Only
   `videos` has `updated_at`, because it is the only row whose state changes in place.
   Runs record `started_at` and `completed_at` instead.
3. **Status columns are `VARCHAR(32)` with named `CHECK` constraints**, not native
   PostgreSQL `ENUM` types. Adding a value later is a simple constraint change instead of
   an `ALTER TYPE`. Python side: `StrEnum` classes in `app/db/models/enums.py`.
4. **Re-verification:** a video has many `verification_runs`, ordered by `created_at`.
   The verdict and confidence belong to the run, not the video. They stay `NULL` until
   `status = 'completed'`, enforced by `ck_verification_runs_verdict_only_when_completed`.
   Confidence must be between 0 and 1. The `"unverified"` verdict is a first-class value.
5. **Deletion:** every foreign key is `ON DELETE CASCADE`. Deleting a video (for example
   for a privacy request) removes all derived data. The ORM mirrors this with
   `passive_deletes=True`, so the database does the work.
6. **Relationships use `lazy="raise"`.** Async sessions cannot lazy-load, so accidental
   lazy loads fail loudly. Callers load what they need explicitly (`selectinload`).
7. **JSONB only for flexible, non-relational data:** agent input and output summaries,
   and evidence metadata. Anything we filter or join on is a real column. JSONB defaults
   to `{}` and must never hold secrets, credentials or large payloads (those go to object
   storage).
8. **Agent attempts:** `(verification_run_id, agent_name, attempt)` is unique, so retries
   (Phase 7) are separate rows and keep their history. Errors are stored as a short,
   sanitised `error_type` and `error_message`, never tracebacks.
9. **No media bytes in PostgreSQL.** `videos.storage_key` (unique) points at the object in
   the media bucket.
10. **No embedding columns yet.** pgvector stays enabled by migration 0001. Vector
    columns arrive with the phases that produce embeddings (evidence retrieval, frame
    matching, variant memory), when dimensions and index types are known.
11. **`review_decisions.reviewer_id` is a nullable string** until authentication exists.
    Decisions are append-only; the latest one is the current decision.

## Consequences
- Integrity rules (verdict timing, confidence range, unique storage keys, agent attempts)
  hold even for writes that bypass the ORM.
- No database check ensures `evidence_items.claim_id` belongs to the same video as the
  run. The service layer that writes evidence must ensure that.
- `updated_at` is maintained by the ORM (`onupdate`). Raw SQL updates must set it
  themselves; a trigger can be added later if needed.
