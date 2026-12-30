"""Metadata-only terminal logs scoped to a single Web analysis task."""
from contextlib import contextmanager
from contextvars import ContextVar
import logging


LOGGER_NAME = 'bugseed.task'
_logger = logging.getLogger(LOGGER_NAME)
_job_id: ContextVar[str | None] = ContextVar('bugseed_task_id', default=None)


@contextmanager
def scope(job_id: str):
    """Attach a shortened job tag to logs within this context."""
    # The full identifier can be used to fetch the job's data. Log only a short tag.
    token = _job_id.set(job_id[:12])
    try:
        yield
    finally:
        _job_id.reset(token)


def _emit(level, message, args):
    if job_id := _job_id.get():
        _logger.log(level, '[BugSeed %s] ' + message, job_id, *args)


def info(message, *args):
    """Emit an informational message for the current job."""
    _emit(logging.INFO, message, args)


def warning(message, *args):
    """Emit a warning for the current job."""
    _emit(logging.WARNING, message, args)
