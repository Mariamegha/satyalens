"""Version 1 of the public API, mounted at /api/v1."""

from fastapi import APIRouter

from app.api.v1 import videos

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(videos.router)
