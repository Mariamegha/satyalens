# ADR 0001: Foundational stack choices

- **Status:** Accepted
- **Date:** 2026-12-07

## Context
SatyaLens is built by one developer on a Windows 11 laptop with no NVIDIA GPU. It must
stay reproducible for reviewers and cheap to run, while still training its own models.

## Decisions
1. **CPU-first locally; GPU training on Colab/Kaggle.** Local code paths must run on CPU
   (small models, batch jobs). Fine-tuning scripts live in `ml/training/` and are written
   to run unchanged on a free cloud GPU.
2. **Gemini as the first LLM provider**, behind a provider interface (`app/llm/`) so
   Claude or a local model (Ollama/vLLM) can be swapped in by config.
3. **Flutter web for the review dashboard**, because the developer already knows Flutter,
   bloc and go_router; effort goes into the AI, not a new UI stack.
4. **docker-compose for local services**: Postgres 17 + pgvector, Redis, and S3-compatible
   object storage. The official `minio/minio` / `minio/mc` images stopped being
   anonymously pullable (Dec 2026), so object storage runs **pgsty/silo**, a maintained
   MinIO fork, pinned to `RELEASE.2026-11-12T00-00-00Z`. It keeps the MinIO S3 API,
   `MINIO_*` env vars, `/minio/*` health routes and ports 9000/9001; its bundled `mcli`
   client creates the bucket. The app only uses the S3 API, so any S3 store can replace it.
5. **Tooling:** venv + pip with `pyproject.toml`, ruff (lint + format), pytest, mypy
   (strict), pre-commit.

## Consequences
- Heavy models (IndicWhisper, wav2vec2 deepfake detector) are trained in the cloud and
  only run for inference locally, so local runs will be slow but workable.
- Using one Postgres for relational data *and* vectors keeps ops simple; if vector
  search outgrows it we revisit (e.g. Qdrant).
