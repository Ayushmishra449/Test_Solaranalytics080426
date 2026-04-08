"""
backend/routers/analytics.py
==============================
Analytics Lab API — equipment list, timeseries data, availability.
"""

from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from typing import List, Optional
from datetime import date, timedelta

from database import get_db
from db_perf import choose_data_table
from models import User, PlantEquipment
from schemas import EquipmentListResponse, TimeseriesPoint, TimeseriesResponse
from auth.routes import get_current_user

router = APIRouter(prefix="/api/analytics", tags=["Analytics Lab"])
VALID_LEVELS = {"inverter", "scb", "string", "wms"}

# Inverter-level dc_current / dc_power can appear from three UNION branches (see SQL below):
#   precedence 1 = raw row on equipment_id (inverter tag in raw_data_generic)
#   precedence 2 = dc_hierarchy_derived
#   precedence 3 = SUM(SCB values) rolled up to inverter_id via plant_architecture
# Default dc_source=raw prefers (1) then (2) then (3) so the chart matches inverter telemetry.
# Use dc_source=scb_aggregate to prefer (3) when you explicitly want summed SCB currents.
_DC_INVERTER_DEDUPE_SIGNALS = frozenset({"dc_current", "dc_power"})
_NORMALIZE_MIN_IRR_W_M2 = 50.0


@router.get("/equipment", response_model=EquipmentListResponse)
def get_equipment(
    level: str     = Query(..., description="inverter | scb | string"),
    plant_id: str  = Query(...),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Return unique equipment IDs. Inverter/SCB/string: plant_equipment first, then
    plant_architecture. WMS: always unions plant_equipment with a raw_data_generic
    DISTINCT scan so weather rows are not hidden by stale materialized rows.
    """
    from dashboard_cache import get_any, set_any
    level = _validate_level(level)
    cache_key = f"equipment:v5:{plant_id}:{level}"

    # ── 1. In-memory cache ────────────────────────────────────────────────────
    cached = get_any(cache_key, 300)
    if cached is not None:
        if isinstance(cached, dict):
            return EquipmentListResponse(**cached)
        return cached

    # WMS / plant-level meteo: uploads may use equipment_level 'plant' OR 'wms'
    lookup_level = "plant" if level == "wms" else level

    # ── 2. WMS: always UNION plant_equipment + raw_data_generic ─────────────────
    #    Bug we fixed: non-empty but wrong/stale plant_equipment rows caused an early
    #    return that skipped raw_data, so Excel `wms` rows never appeared.
    if level == "wms":
        mat_rows = db.query(PlantEquipment.equipment_id).filter(
            PlantEquipment.plant_id == plant_id,
            func.lower(PlantEquipment.equipment_level).in_(("plant", "wms")),
        ).all()
        mat_ids = [r[0] for r in mat_rows if r and r[0]]
        raw_rows = db.execute(
            text(
                "SELECT DISTINCT equipment_id FROM raw_data_generic "
                "WHERE plant_id=:p AND LOWER(TRIM(equipment_level::text)) IN ('plant', 'wms') "
                "AND equipment_id IS NOT NULL LIMIT 200"
            ),
            {"p": plant_id},
        ).fetchall()
        raw_ids = [r[0] for r in raw_rows if r[0]]
        ids = sorted(set(mat_ids) | set(raw_ids), key=lambda x: str(x))
        if plant_id and str(plant_id).strip() and plant_id not in ids:
            ids = [plant_id] + ids
        out = {"equipment_ids": ids, "total": len(ids)}
        set_any(cache_key, out, 300)
        return EquipmentListResponse(**out)

    # ── 3. Other levels: materialized plant_equipment first ─────────────────────
    mat_rows = db.query(PlantEquipment.equipment_id).filter(
        PlantEquipment.plant_id == plant_id,
        PlantEquipment.equipment_level == lookup_level,
    ).order_by(PlantEquipment.equipment_id).all()

    if mat_rows:
        ids = [r[0] for r in mat_rows if r and r[0]]
        out = {"equipment_ids": ids, "total": len(ids)}
        set_any(cache_key, out, 300)
        return EquipmentListResponse(**out)

    # ── 4. Fast fallback: use plant_architecture (44K rows) not raw_data_generic ─
    #    plant_architecture is tiny; raw_data_generic is 16M+ rows (avoid it here)
    if level in ("inverter", "scb", "string"):
        arch_col = "inverter_id" if level == "inverter" else "scb_id" if level == "scb" else "string_id"
        arch_rows = db.execute(
            text(f"SELECT DISTINCT {arch_col} FROM plant_architecture "
                 f"WHERE plant_id=:p AND {arch_col} IS NOT NULL ORDER BY {arch_col}"),
            {"p": plant_id}
        ).fetchall()
        ids = [r[0] for r in arch_rows if r[0]]
    else:
        ids = []

    out = {"equipment_ids": ids, "total": len(ids)}
    set_any(cache_key, out, 300)
    return EquipmentListResponse(**out)


@router.get("/timeseries", response_model=TimeseriesResponse)
def get_timeseries(
    equipment_ids: str = Query(..., description="Comma-separated IDs"),
    signals: str       = Query(..., description="Comma-separated signal names"),
    plant_id: str      = Query(...),
    date_from: str     = Query(default=None),
    date_to: str       = Query(default=None),
    normalize: bool    = Query(default=False),
    dc_source: str     = Query(
        "raw",
        description="raw | scb_aggregate — for inverter dc_current/dc_power dedupe (see API docs).",
    ),
    level: str         = Query(default="inverter", description="equipment level: inverter | scb | string | wms"),
    db: Session        = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Fetch time-series for selected equipment and signals.
    Optionally normalize current by irradiance.

    **Inverter DC current/power:** The query unions raw inverter rows with a roll-up that
    **SUMs every SCB** under that inverter at each timestamp. Summed SCB currents are often
    tens–hundreds of kA and are *not* the same as a single inverter DC bus reading.
    By default ``dc_source=raw`` keeps the inverter-reported point when present.
    Set ``dc_source=scb_aggregate`` to prefer the summed-SCB series.
    """
    # Pre-load DC capacity per equipment_id from equipment_specs (for dc_power normalization)
    capacity_map: dict = {}  # equipment_id -> dc_capacity_kw
    if normalize:
        cap_rows = db.execute(
            text("""
                SELECT equipment_id, dc_capacity_kwp
                FROM equipment_specs
                WHERE plant_id = :p AND dc_capacity_kwp IS NOT NULL AND dc_capacity_kwp > 0
            """),
            {"p": plant_id}
        ).fetchall()
        for r in cap_rows:
            if r[0] and r[1]:
                capacity_map[r[0]] = float(r[1])
        if not capacity_map:
            arch_rows = db.execute(
                text("""
                    SELECT inverter_id, SUM(dc_capacity_kw)
                    FROM plant_architecture
                    WHERE plant_id = :p AND dc_capacity_kw IS NOT NULL
                    GROUP BY inverter_id
                """),
                {"p": plant_id}
            ).fetchall()
            for r in arch_rows:
                if r[0] and r[1] and float(r[1]) > 0:
                    capacity_map[r[0]] = float(r[1])

    ids  = [i.strip() for i in equipment_ids.split(",") if i.strip()]
    sigs = [s.strip() for s in signals.split(",") if s.strip()]

    _from, _to = _default_range(date_from, date_to)

    if not ids or not sigs:
        return TimeseriesResponse(data=[], availability_pct=0.0, date_range={"from": _from, "to": _to})

    table = choose_data_table(db, plant_id, _from, _to)
    requested_signals = list(dict.fromkeys(sigs))
    query_signals = []
    for sig in requested_signals:
        if sig == "gti":
            query_signals.extend(["gti", "irradiance"])
        else:
            query_signals.append(sig)
    query_signals = list(dict.fromkeys(query_signals))

    id_placeholders  = ",".join(f"'{i}'" for i in ids)
    sig_placeholders = ",".join(f"'{s}'" for s in query_signals)

    # The SCB roll-up UNION branch must ONLY run when the user selected INVERTER level.
    # When SCB/string level is selected the ids are already SCB/string IDs — running the
    # JOIN would incorrectly use them as inverter_ids and produce wrong data or errors.
    is_inverter_level = (level or "inverter").strip().lower() == "inverter"

    scb_rollup_union = ""
    if is_inverter_level:
        scb_rollup_union = f"""
        UNION ALL
        SELECT DATE_TRUNC('minute', CAST(r.timestamp AS TIMESTAMP)) AS timestamp,
               map.inverter_id AS equipment_id,
               r.signal,
               CASE WHEN r.signal LIKE '%voltage%' THEN AVG(r.value) ELSE SUM(r.value) END AS value,
               3 AS precedence
        FROM {table} r
        JOIN (
            SELECT DISTINCT plant_id, inverter_id, scb_id
            FROM plant_architecture
            WHERE plant_id = :plant_id
              AND inverter_id IN ({id_placeholders})
              AND scb_id IS NOT NULL
        ) map ON r.equipment_id = map.scb_id
        WHERE r.plant_id = :plant_id
          AND r.signal IN ({sig_placeholders})
          AND r.signal = 'dc_current'
          AND CAST(r.timestamp AS TIMESTAMP) BETWEEN :from_ts AND :to_ts
        GROUP BY 1, 2, 3"""

    sql = text(f"""
        SELECT DATE_TRUNC('minute', CAST(timestamp AS TIMESTAMP)) AS timestamp,
               equipment_id, signal, AVG(value) AS value, 1 AS precedence
        FROM {table}
        WHERE plant_id = :plant_id
          AND equipment_id IN ({id_placeholders})
          AND signal       IN ({sig_placeholders})
          AND CAST(timestamp AS TIMESTAMP) BETWEEN :from_ts AND :to_ts
        GROUP BY 1, 2, 3
        UNION ALL
        SELECT DATE_TRUNC('minute', CAST(timestamp AS TIMESTAMP)) AS timestamp,
               equipment_id, signal, AVG(value) AS value, 2 AS precedence
        FROM dc_hierarchy_derived
        WHERE equipment_id IN ({id_placeholders})
          AND signal       IN ({sig_placeholders})
          AND CAST(timestamp AS TIMESTAMP) BETWEEN :from_ts AND :to_ts
        GROUP BY 1, 2, 3
        {scb_rollup_union}
        ORDER BY timestamp, equipment_id, precedence
        LIMIT 100000
    """)
    rows = db.execute(sql, {"plant_id": plant_id, "from_ts": f"{_from} 00:00:00", "to_ts": f"{_to} 23:59:59"}).fetchall()

    def _canonical_signal(sig: str) -> str:
        return "gti" if sig == "irradiance" else sig

    # De-dupe (timestamp, equipment_id, signal): for dc_current/dc_power prefer higher SQL precedence
    # (3 = SUM/Aggregate from SCBs via plant_architecture, 2 = dc_hierarchy_derived, 1 = raw row).
    # Previously precedence-1 raw inverter current won and hid the correct SCB sum.
    def _row_prec(r) -> int:
        try:
            return int(r.precedence)
        except Exception:
            try:
                return int(r[4])
            except Exception:
                return 0

    prefer_scb_aggregate = (dc_source or "raw").strip().lower() == "scb_aggregate"

    def _dedupe_sort_prec(r, canon_sig: str):
        p = _row_prec(r)
        if canon_sig in _DC_INVERTER_DEDUPE_SIGNALS:
            if prefer_scb_aggregate:
                # Explicit SCB aggregate mode:
                # 3 (sum of mapped SCBs) -> 1 (raw inverter) -> 2 (derived)
                rank = {3: 0, 1: 1, 2: 2}.get(p, 99)
            else:
                # Default raw mode:
                # 1 (raw inverter) -> 3 (sum of mapped SCBs) -> 2 (derived)
                # This enforces: if inverter current not uploaded, fallback to mapped SCB sum.
                rank = {1: 0, 3: 1, 2: 2}.get(p, 99)
            return (rank, p)
        return (0, -p)

    rows = sorted(
        rows,
        key=lambda r: (
            r.timestamp,
            r.equipment_id,
            _canonical_signal(r.signal),
            _dedupe_sort_prec(r, _canonical_signal(r.signal)),
        ),
    )

    # Optionally normalize dc_current by irradiance (current / (GTI/1000) for ratio)
    # Use daylight-only irradiance to avoid extreme spikes near dawn/dusk.
    irr_map = {}
    if normalize:
        irr_sql = text("""
            SELECT timestamp, AVG(value) as irr
            FROM raw_data_generic
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) IN ('plant', 'wms')
              AND signal IN ('gti', 'irradiance', 'ghi')
              AND timestamp BETWEEN :f AND :t
            GROUP BY timestamp
        """)
        irr_rows = db.execute(irr_sql, {"plant_id": plant_id, "f": f"{_from} 00:00:00", "t": f"{_to} 23:59:59"}).fetchall()
        irr_map = {
            str(r.timestamp): float(r.irr)
            for r in irr_rows
            if r.irr is not None and float(r.irr) >= _NORMALIZE_MIN_IRR_W_M2
        }

    data = []
    seen = set()
    for r in rows:
        canonical_signal = _canonical_signal(r.signal)
        key = (r.timestamp, r.equipment_id, canonical_signal)
        if key in seen:
            continue
        seen.add(key)
        
        val = r.value
        if normalize and val is not None:
            if canonical_signal == "dc_current":
                # Normalize current by irradiance: current / (GTI/1000) → A per kW/m²
                ts_key = str(r.timestamp)
                irr = irr_map.get(ts_key)
                if irr and irr > 0:
                    val = round(val / (irr / 1000), 4)
                else:
                    # Do not mix raw-current points into a normalized-current series.
                    val = None
            elif canonical_signal == "dc_power":
                # Normalize power by DC rated capacity → % of rated
                cap = capacity_map.get(r.equipment_id)
                if cap and cap > 0:
                    val = round((val / cap) * 100, 2)

        data.append(TimeseriesPoint(
            timestamp    = r.timestamp.isoformat() if hasattr(r.timestamp, 'isoformat') else str(r.timestamp),
            equipment_id = r.equipment_id,
            signal       = canonical_signal,
            value        = round(val, 2) if val is not None else None,
        ))

    # Data availability
    avail = _calc_availability(rows, ids, requested_signals, _from, _to)

    return TimeseriesResponse(
        data              = data,
        availability_pct  = avail,
        date_range        = {"from": _from, "to": _to},
    )


@router.get("/signals")
def get_available_signals(
    level: str     = Query(...),
    plant_id: str  = Query(...),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return all signals present in the DB for the given equipment level and plant."""
    level = _validate_level(level)

    if level == "wms":
        # PostgreSQL: use raw_data_generic only (raw_data_15m was SQLite-only)
        sql = text("""
            SELECT DISTINCT signal FROM raw_data_generic
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) IN ('plant', 'wms')
            ORDER BY signal
        """)
        rows = db.execute(sql, {"plant_id": plant_id}).fetchall()
        signals = [r[0] for r in rows if r[0]]
        return {"signals": signals}

    if level == "inverter":
        sql = text("""
            SELECT DISTINCT signal
            FROM raw_data_generic
            WHERE plant_id = :plant_id
              AND equipment_level = 'inverter'
            UNION
            SELECT DISTINCT signal
            FROM raw_data_generic
            WHERE plant_id = :plant_id
              AND equipment_level = 'scb'
            UNION
            SELECT DISTINCT signal
            FROM dc_hierarchy_derived
            WHERE equipment_level = 'inverter'
            ORDER BY signal
        """)
        rows = db.execute(sql, {"plant_id": plant_id}).fetchall()
        return {"signals": [r[0] for r in rows]}

    # SCB / string: case-insensitive equipment_level (some plants use "String", "SCB", etc.).
    # For string, also UNION signals for rows keyed by plant_architecture.string_id — PDCL-style
    # uploads often tag per-string series as equipment_level scb (or other) while equipment_id is str01-01-22.
    if level == "scb":
        sql = text("""
            SELECT DISTINCT signal FROM raw_data_generic
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) = 'scb'
            UNION
            SELECT DISTINCT signal FROM dc_hierarchy_derived
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) = 'scb'
            ORDER BY signal
        """)
        rows = db.execute(sql, {"plant_id": plant_id}).fetchall()
        return {"signals": [r[0] for r in rows if r[0]]}

    if level == "string":
        sql = text("""
            SELECT DISTINCT signal FROM raw_data_generic
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) = 'string'
            UNION
            SELECT DISTINCT r.signal FROM raw_data_generic r
            WHERE r.plant_id = :plant_id
              AND r.equipment_id IN (
                SELECT DISTINCT string_id FROM plant_architecture
                WHERE plant_id = :plant_id AND string_id IS NOT NULL
              )
            UNION
            SELECT DISTINCT signal FROM dc_hierarchy_derived
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) = 'string'
            UNION
            SELECT DISTINCT d.signal FROM dc_hierarchy_derived d
            WHERE d.plant_id = :plant_id
              AND d.equipment_id IN (
                SELECT DISTINCT string_id FROM plant_architecture
                WHERE plant_id = :plant_id AND string_id IS NOT NULL
              )
            ORDER BY signal
        """)
        rows = db.execute(sql, {"plant_id": plant_id}).fetchall()
        return {"signals": [r[0] for r in rows if r[0]]}

    return {"signals": []}


# ── Helpers ───────────────────────────────────────────────────────────────────
def _default_range(date_from, date_to):
    if date_from and date_to:
        return date_from, date_to
    today = date.today()
    return str(today - timedelta(days=7)), str(today)


def _validate_level(level: str) -> str:
    level = (level or "").strip().lower()
    if level not in VALID_LEVELS:
        raise HTTPException(status_code=400, detail=f"Unsupported hierarchy level: {level}")
    return level


def _calc_availability(rows, ids, sigs, from_ts, to_ts) -> float:
    """Simple availability estimate based on record counts."""
    try:
        from datetime import datetime
        dt_from = datetime.fromisoformat(f"{from_ts} 00:00:00")
        dt_to   = datetime.fromisoformat(f"{to_ts} 23:59:59")
        minutes  = max((dt_to - dt_from).total_seconds() / 60, 1)
        expected = int(minutes / 15) * len(ids) * len(sigs)
        actual   = len(rows)
        return min(round((actual / expected) * 100, 1), 100.0) if expected > 0 else 0.0
    except Exception:
        return 0.0
