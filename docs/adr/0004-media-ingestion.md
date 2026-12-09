# ADR 0004: Media ingestion and video metadata

- Status: accepted
- Date: 2026-12-09
- Phase: F1.1

## Context

After submission (F0.6) the worker (F0.7) must confirm that the *stored* object is a
readable video within the limits and record reliable technical metadata, which later
steps (audio, frames, ASR, OCR) depend on. Upload-time checks already run ffprobe on
the incoming file, but they are optional (`FFPROBE_REQUIRED=false`) and do not cover
what is actually in storage.

## Decision

- **One parser.** `app/media/metadata.py` parses ffprobe JSON for both upload-time and
  worker-time inspection. It requests explicit entries only (no container tags, which
  can hold titles, devices or GPS positions), ignores cover art (`attached_pic`),
  bounds dimensions and frame rates, sanitises codec names, and rejects output it
  cannot trust with `InvalidVideoError`.
- **One set of limits.** `app/media/limits.py` holds the size and duration checks;
  the submission service and the worker both call it.
- **Columns on `videos`, not a new table.** A video has exactly one set of technical
  metadata, so eight nullable columns (migration `0003`) plus the existing
  `duration_seconds` fit better than a 1:1 table. CHECKs keep values positive and
  require width, height and `has_audio` once `media_inspected_at` is set.
- **Execution log in `agent_runs`.** Each attempt of the step is its own row
  (`agent_name = media_inspection`), as ADR 0002 planned for retries; successful
  attempts store the metadata in `output_metadata`, failed ones a short code and safe
  message.
- **No new statuses.** Inspection moves the run to `running` and the video to
  `processing`. Success leaves them there for later steps; a rejection or give-up sets
  both to `failed`, with the reason in `verification_runs.summary`.
- **Idempotency.** The claim locks the run and video rows (`SELECT ... FOR UPDATE`);
  terminal runs and already-inspected videos are skipped; metadata is written by
  UPDATE. Redeliveries therefore never duplicate results.
- **Permanent vs transient.** Rejections (unreadable, no video stream, invalid
  dimensions, too long, too large, object missing, size mismatch) are recorded once and
  not retried. Storage, ffprobe and database outages are retried with backoff; a
  Celery `on_failure` hook closes the run when retries run out.
- **Local copy.** The object is downloaded into a private temp dir that is always
  removed; only ids pass through Redis.

## Consequences

- The worker needs ffprobe and object-storage credentials (Dockerfile and compose
  updated).
- `GET /api/v1/videos/{id}` gains `media` (null until inspected) and the run's
  `summary`; both are additive.
- The worker downloads the whole object. Fine at the current 200 MiB limit; streaming
  or range-based probing can come later if limits grow.
- A run whose worker dies between claim and record keeps a `running` attempt row
  until redelivery opens the next attempt; the abandoned row is closed only by the
  give-up hook.
