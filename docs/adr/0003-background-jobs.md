# ADR 0003: Background jobs with Celery and Redis

- Status: accepted
- Date: 2026-12-09
- Phase: F0.7

## Context

Verifying a video (audio extraction, ASR, OCR, retrieval, LLM reasoning) will take
minutes, far longer than an HTTP request should stay open. The upload API must
hand the work to a separate process and return immediately. Redis is already part
of the local stack (ADR 0001).

## Decision

- **Celery 5 with Redis** as broker (DB 0) and result backend (DB 1). URLs are built
  from `REDIS_*` settings; the password, if any, is a `SecretStr`.
- **JSON-only messages carrying ids.** Workers load data from PostgreSQL and object
  storage themselves; video bytes never pass through Redis, and pickle is refused.
- **The API publishes by task name** (`satyalens.videos.process`) through a small
  `TaskQueue` interface. It never imports or runs task code, and its Celery app has
  no result backend (a Redis result backend subscribes to every task's result at
  publish time, which makes a Redis outage hang the request for about a minute).
- **Publish after commit.** The worker must always find the rows it is given.
- **On a publish failure, undo the submission** (delete the rows, then the object)
  and answer `503 queue_unavailable`. Considered instead: keeping the rows and
  marking the run `failed`. Rejected because the client gets an error either way,
  and a retry would then create a second video; "error means nothing was stored"
  is the contract F0.6 already established.
- **Idempotent tasks with late acknowledgement.** `acks_late` plus
  `reject_on_worker_lost` gives at-least-once delivery, so every task must tolerate
  running twice. Tasks never create verification runs; the API creates exactly one
  per submission and passes its id.
- **Retry only transient errors** (database/network unavailable), with exponential
  backoff and jitter, at most 5 retries. Other errors fail immediately.
- **No new statuses.** The placeholder task changes nothing: the video stays
  `uploaded` and the run `pending` until real processing exists.

## Consequences

- Redis is now required for uploads; `/health/ready` checks it.
- Two gaps remain (documented in the README): a crash between commit and publish,
  or a failed row delete after a publish failure, leaves a `pending` run with no
  task. A transactional outbox (or a sweeper that re-queues stale pending runs)
  would close them and is planned with the real pipeline.
- On Windows the worker runs with `--pool=solo` (no prefork, no time limits). The
  Docker worker uses the default prefork pool.
