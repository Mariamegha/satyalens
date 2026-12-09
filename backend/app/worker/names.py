"""Stable task and queue names: the contract between publishers and the worker.

Renaming one breaks messages already waiting in Redis, so treat these like an
API: add new names instead of changing existing ones.
"""

DEFAULT_QUEUE = "satyalens"
PROCESS_VIDEO_TASK = "satyalens.videos.process"


def process_video_task_id(verification_run_id: str) -> str:
    """One deterministic task id per verification run (easy to trace and inspect)."""
    return f"process-video-{verification_run_id}"
