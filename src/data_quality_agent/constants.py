"""Shared workspace paths and execution limits."""

from datetime import timedelta
from pathlib import Path

DEFAULT_DATABASE = Path("runs") / "pipelines.sqlite3"
WAREHOUSE_FILENAME = "warehouse.sqlite3"
DEFAULT_WAREHOUSE = DEFAULT_DATABASE.parent / WAREHOUSE_FILENAME
CONTROL_DATABASE_FILENAME = "control.sqlite3"
EVALUATIONS_DIRECTORY = "evaluations"
MAX_ACTIONS_PER_SESSION = 3
ACTION_WORKER_COUNT = 2
STALE_SESSION_AGE = timedelta(minutes=10)
MAX_MEMORY_CONTENT_LENGTH = 500
DEFAULT_MEMORY_VALID_DAYS = 30
