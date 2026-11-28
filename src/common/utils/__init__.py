import functools
import os
import sys
import time
from datetime import datetime, timezone


def retry(max_attempts=3, delay=1.0, backoff=2.0, exceptions=(Exception,)):
    """Retry a function with exponential backoff. Re-raises on the last try."""

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            wait = delay
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions:
                    if attempt == max_attempts:
                        raise
                    time.sleep(wait)
                    wait *= backoff

        return wrapper

    return decorator


def now_iso():
    """Current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def exe_dir():
    """Dir holding the exe when frozen, else the current working dir."""
    is_frozen = getattr(sys, "frozen", False)
    if is_frozen:
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.getcwd()


def deep_merge(base, override):
    """Merge override into a copy of base: dicts merge recursively,
    lists and scalars replace."""
    merged = dict(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged
