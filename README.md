# SatyaLens (सत्य, "truth")

An open, agentic AI system that checks Indian-language videos for misinformation: does the
**claim match the footage**, **where did the footage really come from**, is it a
**re-upload of a known fake**? It produces a verdict (True / False / Misleading /
Unverified) with cited evidence and a calibrated confidence, for a human fact-checker to
approve.

> Status: Phase 0 (foundations).

## Local setup (Windows / PowerShell)

Prerequisites: Python 3.11+, Git, Docker Desktop.

```powershell
# 1. Python environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e "backend[dev]"
pre-commit install

# 2. Secrets: copy the template, then edit the passwords
Copy-Item .env.example .env

# 3. Services: Postgres+pgvector, Redis, MinIO
docker compose -f infra/docker-compose.yml --env-file .env up -d
docker compose -f infra/docker-compose.yml --env-file .env ps

# 4. Checks
cd backend; pytest; ruff check .; mypy; cd ..
```

## Run the API

```powershell
cd backend
uvicorn app.main:create_app --factory --reload
```

- `GET http://localhost:8000/health` returns `{"status": "ok", ...}`: liveness only; it
  checks no database or other service.
- Interactive docs at `http://localhost:8000/docs` (disabled when `ENVIRONMENT=production`).
- Settings come from environment variables, then the repo-root `.env` (see `.env.example`).
- Logs are one JSON object per line on stdout; set `LOG_JSON=false` for readable text.
- Every response carries an `X-Request-ID` header. Errors always look like
  `{"error": {"code", "message", "request_id"}}` and never include stack traces or
  internal details; the full traceback is in the server log under that request id.

| Service | URL |
|---|---|
| API | `http://localhost:8000` |
| Postgres | `localhost:5432` |
| Redis | `localhost:6379` |
| MinIO API / console | `http://localhost:9000` / `http://localhost:9001` |

## Repository layout
```
backend/   FastAPI app, pipeline, agents, workers, tests
ml/        dataset scripts, training, evaluation, model cards
frontend/  Flutter web review dashboard
infra/     docker-compose (later k8s, terraform)
docs/      architecture, ADRs, evaluation reports
```
