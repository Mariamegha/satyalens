"""Background jobs (Celery, with Redis as broker and result backend).

- `celery_app.py`: `create_celery_app(settings)`, shared by the API (to publish
  tasks) and the worker (to run them). Creating it opens no connection.
- `main.py`: the worker entry point (`celery -A app.worker.main worker`). Only the
  worker process imports it; FastAPI never does.
- `tasks.py`: task implementations. `names.py`: task names, so publishers do not
  need to import task code.
"""
