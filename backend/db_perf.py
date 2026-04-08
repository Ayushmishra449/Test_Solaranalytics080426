"""
backend/db_perf.py
==================
Database performance objects — indexes, ANALYZE, and query routing helpers.

Exports:
  ensure_performance_objects(engine)          — lightweight indexes, called at startup
  ensure_performance_objects_bg(engine)       — heavy indexes + ANALYZE, called in bg thread
  choose_data_table(db, plant_id, from, to)   — selects best data source table for queries
  refresh_15m_cache(db, plant_id, min, max)   — invalidates stale cache after data upload
"""

import logging

logger = logging.getLogger(__name__)


# ── DDL statements ─────────────────────────────────────────────────────────────

# Lightweight indexes safe to run synchronously on startup
_FAST_INDEXES = [
    # fault_diagnostics composite — used by every DS query
    """
    CREATE INDEX IF NOT EXISTS idx_fd_plant_ts
        ON fault_diagnostics (plant_id, timestamp)
    """,
    # fault_diagnostics scb lookup
    """
    CREATE INDEX IF NOT EXISTS idx_fd_plant_scb
        ON fault_diagnostics (plant_id, scb_id)
    """,
    # fault_episodes composite (plant + status) — fault summary page
    """
    CREATE INDEX IF NOT EXISTS idx_fe_plant_status
        ON fault_episodes (plant_id, status)
    """,
    # fault_episode_days — timeline queries
    """
    CREATE INDEX IF NOT EXISTS idx_fed_episode_day
        ON fault_episode_days (episode_id, day)
    """,
]

# Heavier indexes + ANALYZE — run in background thread to avoid blocking startup
_BG_INDEXES = [
    # raw_data_generic — plant + equipment + timestamp (range scans in Analytics Lab)
    """
    CREATE INDEX IF NOT EXISTS idx_rdg_plant_equip_ts
        ON raw_data_generic (plant_id, equipment_id, timestamp)
    """,
    # raw_data_generic — plant + signal + equipment (used by dashboard aggregations)
    """
    CREATE INDEX IF NOT EXISTS idx_rdg_plant_signal_equip
        ON raw_data_generic (plant_id, signal, equipment_id)
    """,
    # dc_hierarchy_derived — same access pattern as raw_data_generic
    """
    CREATE INDEX IF NOT EXISTS idx_dchd_plant_equip_ts
        ON dc_hierarchy_derived (plant_id, equipment_id, timestamp)
    """,
    # plant_architecture — inverter + scb lookup
    """
    CREATE INDEX IF NOT EXISTS idx_pa_plant_inv_scb
        ON plant_architecture (plant_id, inverter_id, scb_id)
    """,
    # fault_runtime_snapshot — lookup by plant + kind
    """
    CREATE INDEX IF NOT EXISTS idx_frs_plant_kind
        ON fault_runtime_snapshot (plant_id, kind)
    """,
]

_ANALYZE_TABLES = [
    "raw_data_generic",
    "dc_hierarchy_derived",
    "fault_diagnostics",
    "fault_episodes",
    "fault_episode_days",
    "plant_architecture",
]


# ── Public API ─────────────────────────────────────────────────────────────────

def ensure_performance_objects(engine) -> None:
    """
    Synchronous (startup-safe) performance objects.
    Only lightweight operations that complete in milliseconds.
    Called immediately after Base.metadata.create_all() in main.py.
    """
    try:
        with engine.connect() as conn:
            for ddl in _FAST_INDEXES:
                try:
                    conn.execute(_text(ddl))
                except Exception as e:
                    # Table may not exist yet on a fresh DB — silently skip
                    logger.debug("db_perf fast index skipped: %s", e)
            _commit(conn)
        logger.info("db_perf: fast performance objects applied.")
    except Exception as e:
        logger.warning("db_perf.ensure_performance_objects failed (non-fatal): %s", e)


def ensure_performance_objects_bg(engine) -> None:
    """
    Background (heavy) performance operations.
    Called from the _background_warmup thread in main.py (~5s after startup).
    Creates heavier composite indexes and runs ANALYZE on hot tables.
    """
    try:
        with engine.connect() as conn:
            # Heavy indexes
            for ddl in _BG_INDEXES:
                try:
                    conn.execute(_text(ddl))
                except Exception as e:
                    logger.debug("db_perf bg index skipped: %s", e)

            # ANALYZE hot tables so the query planner has current statistics
            for table in _ANALYZE_TABLES:
                try:
                    conn.execute(_text(f"ANALYZE {table}"))
                except Exception as e:
                    logger.debug("db_perf ANALYZE %s skipped: %s", table, e)

            _commit(conn)
        logger.info("db_perf: background performance objects applied.")
    except Exception as e:
        logger.warning("db_perf.ensure_performance_objects_bg failed (non-fatal): %s", e)


# ── Query routing ──────────────────────────────────────────────────────────────

def choose_data_table(db, plant_id: str, date_from: str, date_to: str) -> str:
    """
    Return the best table to query for a given plant + date range.

    Preference order:
      1. dc_hierarchy_derived  — if it has rows for this plant in this range
         (used by Analytics Lab normalised queries)
      2. raw_data_generic      — universal fallback (always present after upload)

    The check is a fast EXISTS on the indexed (plant_id, timestamp) columns and
    is cached in-process for 60 s per (plant_id, date_from, date_to) to avoid
    a DB round-trip on every dashboard endpoint call.
    """
    cache_key = f"_cdt:{plant_id}:{date_from}:{date_to}"
    try:
        from dashboard_cache import get_any, set_any
        cached = get_any(cache_key, 60)
        if cached is not None:
            return cached
    except Exception:
        pass

    table = "raw_data_generic"   # safe default
    try:
        from sqlalchemy import text as _t
        f_ts = f"{date_from} 00:00:00"
        t_ts = f"{date_to} 23:59:59"
        row = db.execute(
            _t(
                "SELECT 1 FROM dc_hierarchy_derived "
                "WHERE plant_id = :p AND timestamp BETWEEN :f AND :t "
                "LIMIT 1"
            ),
            {"p": plant_id, "f": f_ts, "t": t_ts},
        ).fetchone()
        if row:
            table = "dc_hierarchy_derived"
    except Exception:
        pass  # table may not exist yet on a fresh DB

    try:
        from dashboard_cache import set_any
        set_any(cache_key, table, 60)
    except Exception:
        pass

    return table


def refresh_15m_cache(db, plant_id: str, min_ts: str, max_ts: str) -> None:
    """
    Invalidate and optionally pre-warm caches after new raw data is uploaded.

    Called by metadata router after a successful ingest to ensure the dashboard
    and fault pages serve fresh data immediately instead of stale cached values.

    Steps:
      1. Invalidate choose_data_table cached decisions for this plant
         (data may have changed which table is preferred)
      2. Invalidate fault_cache rows for this plant's date range
      3. Invalidate dashboard bundle cache for this plant
    """
    try:
        from dashboard_cache import invalidate_plant
        invalidate_plant(plant_id)
    except Exception:
        pass

    # Purge fault_cache rows that overlap the newly uploaded range
    try:
        from sqlalchemy import text as _t
        db.execute(
            _t("DELETE FROM fault_cache WHERE cache_key LIKE :pat"),
            {"pat": f"%{plant_id}%"},
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass

    logger.info(
        "db_perf.refresh_15m_cache: cache invalidated for plant=%s range=%s→%s",
        plant_id, min_ts, max_ts,
    )


# ── Helpers ────────────────────────────────────────────────────────────────────

def _text(sql: str):
    """Wrap raw SQL — works with both SQLAlchemy 1.x and 2.x."""
    try:
        from sqlalchemy import text
        return text(sql.strip())
    except ImportError:
        return sql.strip()


def _commit(conn):
    """Commit if the connection supports it (SQLAlchemy 2.x autobegin)."""
    try:
        conn.commit()
    except Exception:
        pass
