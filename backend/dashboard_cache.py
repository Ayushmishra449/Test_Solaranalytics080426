"""
In-memory TTL cache for dashboard API responses.
Reduces repeated DB hits when the same plant/date range is requested.
TTL: 3 minutes. Invalidated on raw data upload (optional).
"""

import time
import threading

_ttl_seconds = 180  # 3 min
_lock = threading.Lock()
_store = {}  # key -> (value, expiry_ts)


def _key(prefix: str, plant_id: str, date_from: str, date_to: str) -> str:
    return f"{prefix}:{plant_id}:{date_from or ''}:{date_to or ''}"


def get(prefix: str, plant_id: str, date_from: str, date_to: str):
    k = _key(prefix, plant_id, date_from, date_to)
    with _lock:
        if k not in _store:
            return None
        val, expiry = _store[k]
        if time.time() > expiry:
            del _store[k]
            return None
        return val


def set(prefix: str, plant_id: str, date_from: str, date_to: str, value):
    k = _key(prefix, plant_id, date_from, date_to)
    with _lock:
        _store[k] = (value, time.time() + _ttl_seconds)


def invalidate_plant(plant_id: str):
    """Remove all cached entries for this plant (call after raw data upload)."""
    with _lock:
        to_del = [k for k in _store if f":{plant_id}:" in k]
        for k in to_del:
            del _store[k]


def get_any(key: str, ttl_seconds: int = 120):
    """Get cached value by arbitrary key; None if missing or expired."""
    with _lock:
        if key not in _store:
            return None
        val, expiry = _store[key]
        if time.time() > expiry:
            del _store[key]
            return None
        return val


def set_any(key: str, value, ttl_seconds: int = 120):
    with _lock:
        _store[key] = (value, time.time() + ttl_seconds)
