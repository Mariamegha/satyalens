# Backend image: one image for the Celery worker now (and the API later).
# Build context is backend/. Configuration comes only from environment variables;
# no .env file or credentials are copied into the image.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ffprobe (from ffmpeg) inspects uploaded videos in the worker.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies first so code changes do not invalidate this layer.
COPY pyproject.toml ./
RUN mkdir app && touch app/__init__.py \
    && pip install . \
    && pip uninstall -y satyalens-backend \
    && rm -rf app

COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
RUN pip install --no-deps .

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 satyalens
USER satyalens

CMD ["celery", "-A", "app.worker.main", "worker", "--loglevel=INFO"]
