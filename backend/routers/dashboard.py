"""
backend/routers/dashboard.py
=============================
Dashboard API endpoints — station details, energy, weather, KPIs,
inverter performance table, active power vs GTI, and loss waterfall.

All queries run against raw_data_generic and plant tables.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import text
from typing import Any, Dict, List, Optional
from datetime import datetime, date
import math

from database import get_db
from db_perf import choose_data_table
from models import Plant, User, EquipmentSpec
from schemas import (
    StationDetails, EnergyDataPoint, WeatherDataPoint,
    KPIData, WMSKPIData, InverterRow, PowerVsGTIPoint,
    LossWaterfallInput, LossWaterfallPoint,
)
from auth.routes import get_current_user
from dashboard_cache import get as cache_get, set as cache_set
from fault_cache import (
    get_cached as fault_cache_get,
    set_cached as fault_cache_set,
    cache_key_loss_gen_snapshot,
    TTL_LOSS_GEN_SNAPSHOT_MIN,
)
from ac_power_energy_sql import (
    sql_plant_ac_totals,
    sql_plant_ac_daily_energy,
    sql_inverter_performance_with_energy,
)
from dashboard_helpers import (
    gti_insolation_kwh_m2_from_sums,
    resolve_dashboard_date_range,
    WMS_INSOLATION_SUM_DIVISOR,
)

router = APIRouter(prefix="/api/dashboard", tags=["Dashboard"])

# WMS insolation from summed irradiance (W/m²): assumes **1-minute** samples.
# kWh/m² = Σ P_W/m² × (1/60 h) / 1000 = Σ P / 60000
def _wms_float(x) -> Optional[float]:
    if x is None:
        return None
    try:
        f = float(x)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _wms_kpis_payload(db: Session, table: str, plant_id: str, f_ts: str, t_ts: str) -> dict:
    """
    WMS KPIs (1‑minute samples for insolation divisor 60000):
    - Insolation GHI (kWh/m²) = SUM(GHI W/m²) / 60000
    - Insolation GTI (kWh/m²) = SUM(GTI W/m²) / 60000; if no `gti` rows, uses SUM(`irradiance`) (legacy ingest)
    - Irradiance horizontal (W/m²) = AVG(all GHI samples)
    - Irradiance tilt (W/m²) = AVG(all GTI samples); if none, AVG(`irradiance`)
    """
    wms_where = (
        "r.plant_id = :plant_id "
        "AND LOWER(TRIM(r.equipment_level::text)) IN ('plant', 'wms') "
        "AND r.timestamp BETWEEN :f AND :t"
    )
    agg_sql = text(f"""
        SELECT
            (
                SELECT COALESCE(SUM(r.value), 0)::double precision
                FROM {table} r
                WHERE {wms_where}
                  AND LOWER(TRIM(r.signal::text)) IN ('ghi')
            ) AS ghi_sum,
            (
                SELECT COALESCE(SUM(r.value), 0)::double precision
                FROM {table} r
                WHERE {wms_where}
                  AND LOWER(TRIM(r.signal::text)) IN ('gti')
            ) AS gti_sum,
            (
                SELECT AVG(r.value)
                FROM {table} r
                WHERE {wms_where}
                  AND LOWER(TRIM(r.signal::text)) IN ('ghi')
                  AND r.value IS NOT NULL
            ) AS ghi_avg,
            (
                SELECT AVG(r.value)
                FROM {table} r
                WHERE {wms_where}
                  AND LOWER(TRIM(r.signal::text)) IN ('gti')
                  AND r.value IS NOT NULL
            ) AS gti_avg,
            (
                SELECT AVG(r.value)
                FROM {table} r
                WHERE {wms_where}
                  AND LOWER(TRIM(r.signal::text)) IN ('irradiance')
                  AND r.value IS NOT NULL
            ) AS irr_avg
    """)
    agg = db.execute(agg_sql, {"plant_id": plant_id, "f": f_ts, "t": t_ts}).fetchone()

    wms_sql = text(f"""
        SELECT signal,
               AVG(value) as avg_val,
               SUM(value) as total_val
        FROM {table}
        WHERE plant_id = :plant_id
          AND LOWER(TRIM(equipment_level::text)) IN ('plant', 'wms')
          AND timestamp BETWEEN :f AND :t
        GROUP BY signal
    """)
    res = db.execute(wms_sql, {"plant_id": plant_id, "f": f_ts, "t": t_ts}).fetchall()
    avgs_ci: Dict[str, Any] = {}
    for r in res:
        if r.signal is None:
            continue
        key = str(r.signal).strip().lower()
        # last wins; include 0.0 averages (valid temperature / wind)
        avgs_ci[key] = r.avg_val

    def _wms_pick_avg(*names: str) -> Optional[float]:
        for n in names:
            v = avgs_ci.get(n.lower())
            if v is not None:
                return _wms_float(v)
        return None

    ghi_sum = _wms_float(agg.ghi_sum) or 0.0 if agg else 0.0
    gti_sum = _wms_float(agg.gti_sum) or 0.0 if agg else 0.0
    # Legacy: many files store tilt as `irradiance` only — add to GTI insolation if `gti` sum is zero
    irr_sum_row = db.execute(
        text(
            f"""
            SELECT COALESCE(SUM(r.value), 0)::double precision AS s
            FROM {table} r
            WHERE r.plant_id = :plant_id
              AND LOWER(TRIM(r.equipment_level::text)) IN ('plant', 'wms')
              AND r.timestamp BETWEEN :f AND :t
              AND LOWER(TRIM(r.signal::text)) = 'irradiance'
            """
        ),
        {"plant_id": plant_id, "f": f_ts, "t": t_ts},
    ).fetchone()
    irr_sum = _wms_float(irr_sum_row.s) or 0.0 if irr_sum_row else 0.0
    if gti_sum == 0.0 and irr_sum > 0.0:
        gti_sum = irr_sum

    ghi_avg = _wms_float(agg.ghi_avg) if agg else None
    gti_avg = _wms_float(agg.gti_avg) if agg else None
    irr_avg = _wms_float(agg.irr_avg) if agg else None
    # Tilt average: strict GTI; fallback to `irradiance` when no gti rows (same as insolation fallback)
    tilt_avg = gti_avg if gti_avg is not None else irr_avg

    return {
        "ghi": round(ghi_sum / WMS_INSOLATION_SUM_DIVISOR, 2) if ghi_sum else 0.0,
        "gti": round(gti_sum / WMS_INSOLATION_SUM_DIVISOR, 2) if gti_sum else 0.0,
        "irradiance_horizontal": round(ghi_avg, 2) if ghi_avg is not None else 0.0,
        "irradiance_tilt": round(tilt_avg, 2) if tilt_avg is not None else 0.0,
        "ambient_temp": round(x, 1)
        if (x := _wms_pick_avg(
            "ambient_temp",
            "temperature",
            "amb_temp",
            "ambienttemperature",
            "air_temp",
            "temp_ambient",
            "oat",
        ))
        is not None
        else 0.0,
        "module_temp": round(x, 1)
        if (x := _wms_pick_avg("module_temp", "mod_temp", "moduletemperature", "cell_temp", "backsheet_temp"))
        is not None
        else (round(y, 1) if (y := _wms_pick_avg("ambient_temp", "temperature", "amb_temp")) is not None else 0.0),
        "wind_speed": round(x, 1)
        if (x := _wms_pick_avg("wind_speed", "windspeed", "wind", "wind_speed_ms", "ws"))
        is not None
        else 0.0,
        "rainfall_mm": round(
            _wms_float(rain_row.s) or 0.0,
            2,
        )
        if (
            rain_row := db.execute(
                text(
                    f"""
                    SELECT COALESCE(SUM(r.value), 0)::double precision AS s
                    FROM {table} r
                    WHERE r.plant_id = :plant_id
                      AND LOWER(TRIM(r.equipment_level::text)) IN ('plant', 'wms')
                      AND r.timestamp BETWEEN :f AND :t
                      AND LOWER(TRIM(r.signal::text)) IN (
                        'rainfall', 'rain', 'precipitation', 'rain_mm', 'precipitation_mm',
                        'rain_gauge', 'rainfall_mm', 'rainfall_accum', 'precip', 'prcp'
                      )
                    """
                ),
                {"plant_id": plant_id, "f": f_ts, "t": t_ts},
            ).fetchone()
        )
        is not None
        else 0.0,
    }


def _wms_gti_irradiance_sums(
    db: Session, table: str, plant_id: str, f_ts: str, t_ts: str
) -> tuple[float, float]:
    """Case-insensitive sums of GTI and legacy irradiance (WMS / plant level) for insolation math."""
    row = db.execute(
        text(
            f"""
            SELECT
                COALESCE(SUM(CASE WHEN LOWER(TRIM(r.signal::text)) IN ('gti') THEN r.value ELSE 0 END), 0)::double precision AS gti_sum,
                COALESCE(SUM(CASE WHEN LOWER(TRIM(r.signal::text)) IN ('irradiance') THEN r.value ELSE 0 END), 0)::double precision AS irr_sum
            FROM {table} r
            WHERE r.plant_id = :plant_id
              AND LOWER(TRIM(r.equipment_level::text)) IN ('plant', 'wms')
              AND r.timestamp BETWEEN :f AND :t
            """
        ),
        {"plant_id": plant_id, "f": f_ts, "t": t_ts},
    ).fetchone()
    if not row:
        return 0.0, 0.0
    return float(row.gti_sum or 0), float(row.irr_sum or 0)


def _range_days_inclusive(date_from: str, date_to: str) -> int:
    try:
        d0 = datetime.strptime(date_from[:10], "%Y-%m-%d").date()
        d1 = datetime.strptime(date_to[:10], "%Y-%m-%d").date()
        return max(1, (d1 - d0).days + 1)
    except Exception:
        return 1


def _inverter_performance_table(
    db: Session,
    table: str,
    plant_id: str,
    f_ts: str,
    t_ts: str,
    date_from: str,
    date_to: str,
) -> List[Dict[str, Any]]:
    """
    Per-inverter yield, PR, PLF. PR uses same plant GTI insolation reference as before.
    PLF = inverter energy / (dc_kWp × 12 h × days) × 100 (same sun-hours model as plant PLF).
    PR uses plant tilt insolation (GTI + legacy irradiance fallback), ΣW/m²/60000 (1‑minute sampling model).
    """
    days = _range_days_inclusive(date_from, date_to)
    gti_sum, irr_sum = _wms_gti_irradiance_sums(db, table, plant_id, f_ts, t_ts)
    insolation_kwh_m2 = gti_insolation_kwh_m2_from_sums(gti_sum, irr_sum)

    sql = text(sql_inverter_performance_with_energy(table))
    rows = db.execute(sql, {"plant_id": plant_id, "f": f_ts, "t": t_ts}).fetchall()

    inv_specs = db.query(EquipmentSpec).filter(
        EquipmentSpec.plant_id == plant_id,
        EquipmentSpec.equipment_type == "inverter",
    ).all()
    spec_dc_cap = {s.equipment_id: s.dc_capacity_kwp for s in inv_specs if s.dc_capacity_kwp is not None}

    out: List[Dict[str, Any]] = []
    for r in rows:
        eff = None
        if r.dc_power and r.ac_power and r.dc_power > 0:
            eff = round((float(r.ac_power) / float(r.dc_power)) * 100, 1)

        dc_cap = spec_dc_cap.get(r.equipment_id) or r.dc_cap_kw
        yld, pr_pct, plf_pct = None, None, None
        if r.energy_kwh and dc_cap and float(dc_cap) > 0:
            e = float(r.energy_kwh)
            c = float(dc_cap)
            yld = round(e / c, 2)
            if insolation_kwh_m2 and insolation_kwh_m2 > 0:
                pr_pct = round((yld / insolation_kwh_m2) * 100, 1)
            denom = c * 24 * days
            if denom > 0:
                plf_pct = round((e / denom) * 100, 1)

        out.append(
            {
                "inverter_id": r.equipment_id,
                "dc_power_kw": round(float(r.dc_power), 2) if r.dc_power is not None else None,
                "ac_power_kw": round(float(r.ac_power), 2) if r.ac_power is not None else None,
                "efficiency_pct": eff,
                "yield_kwh_kwp": yld,
                "pr_pct": pr_pct,
                "plf_pct": plf_pct,
            }
        )
    return out


def _average_pr_from_inverter_table(inv: List[Dict[str, Any]]) -> Optional[float]:
    vals = [r["pr_pct"] for r in inv if r.get("pr_pct") is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 1)


# ── Station Details ───────────────────────────────────────────────────────────
@router.get("/station-details", response_model=StationDetails)
def station_details(
    plant_id: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return static plant metadata for the Station Details card."""
    cached = cache_get("station_v1", plant_id, "", "")
    if cached is not None:
        return StationDetails(**cached)

    plant = db.query(Plant).filter(Plant.plant_id == plant_id).first()
    if not plant:
        payload = {
            "plant_id": plant_id,
            "name": plant_id,
            "technology": "Solar PV",
            "status": "Unknown",
            "capacity_mwp": None,
            "cod_date": None,
            "ppa_tariff": None,
            "plant_age_years": None,
            "location": None,
        }
        cache_set("station_v1", plant_id, "", "", payload)
        return StationDetails(**payload)

    age = None
    if plant.cod_date:
        try:
            cod = datetime.strptime(plant.cod_date[:10], "%Y-%m-%d").date()
            age = round((date.today() - cod).days / 365.25, 1)
        except Exception:
            pass

    payload = {
        "plant_id": plant.plant_id,
        "name": plant.name,
        "technology": plant.technology or "Solar PV",
        "status": plant.status or "Active",
        "capacity_mwp": plant.capacity_mwp,
        "cod_date": plant.cod_date,
        "ppa_tariff": plant.ppa_tariff,
        "plant_age_years": age,
        "location": plant.location,
    }
    cache_set("station_v1", plant_id, "", "", payload)
    return StationDetails(**payload)


# ── Energy Generation (Bar Chart) ────────────────────────────────────────────
@router.get("/energy", response_model=List[EnergyDataPoint])
def energy_generation(
    plant_id: str = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Daily actual energy generation compared to a simple capacity-based target."""
    _from, _to = _default_range(date_from, date_to)
    f_ts, t_ts = f"{_from} 00:00:00", f"{_to} 23:59:59"
    table = choose_data_table(db, plant_id, _from, _to)
    sql = text(sql_plant_ac_daily_energy(table))
    rows = db.execute(sql, {"plant_id": plant_id, "from_ts": f_ts, "to_ts": t_ts}).fetchall()

    plant = db.query(Plant).filter(Plant.plant_id == plant_id).first()
    cap   = (plant.capacity_mwp * 1000) if (plant and plant.capacity_mwp) else None

    result = []
    for r in rows:
        target_kwh = round(cap * 4.5, 1) if cap else None   # simple CUF-based target per day (kWh)
        actual_kwh = round(float(r.actual_kwh), 1) if r.actual_kwh is not None else None
        result.append(EnergyDataPoint(
            date       = _as_json_str(r.day),
            actual_kwh = actual_kwh,
            target_kwh = target_kwh,
            actual_mwh = round(actual_kwh / 1000, 3) if actual_kwh is not None else None,
            target_mwh = round(target_kwh / 1000, 3) if target_kwh is not None else None,
        ))
    return result


# ── Weather Data ──────────────────────────────────────────────────────────────
@router.get("/weather", response_model=List[WeatherDataPoint])
def weather_data(
    plant_id: str  = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return WMS weather time-series for the selected plant."""
    _from, _to = _default_range(date_from, date_to)
    table = choose_data_table(db, plant_id, _from, _to)

    sql = text(f"""
        SELECT timestamp,
               MAX(CASE WHEN LOWER(TRIM(signal::text)) = 'ghi'          THEN value END) as ghi,
               MAX(CASE WHEN LOWER(TRIM(signal::text)) = 'gti'          THEN value END) as gti,
               MAX(CASE WHEN LOWER(TRIM(signal::text)) = 'irradiance'   THEN value END) as irradiance,
               MAX(CASE WHEN LOWER(TRIM(signal::text)) = 'ambient_temp' THEN value END) as ambient_temp,
               MAX(CASE WHEN LOWER(TRIM(signal::text)) = 'module_temp'  THEN value END) as module_temp,
               MAX(CASE WHEN LOWER(TRIM(signal::text)) = 'wind_speed'   THEN value END) as wind_speed
        FROM {table}
        WHERE plant_id = :plant_id
          AND LOWER(TRIM(equipment_level::text)) IN ('plant', 'wms')
          AND timestamp BETWEEN :f AND :t
        GROUP BY timestamp
        ORDER BY timestamp
        LIMIT 500
    """)
    rows = db.execute(sql, {"plant_id": plant_id, "f": f"{_from} 00:00:00", "t": f"{_to} 23:59:59"}).fetchall()
    return [
        WeatherDataPoint(
            timestamp    = _as_json_str(r.timestamp),
            ghi          = r.ghi,
            gti          = r.gti if r.gti is not None else getattr(r, "irradiance", None),
            ambient_temp = r.ambient_temp,
            module_temp  = r.module_temp,
            wind_speed   = r.wind_speed,
        )
        for r in rows
    ]


# ── KPIs ──────────────────────────────────────────────────────────────────────
@router.get("/kpis", response_model=KPIData)
def kpis(
    plant_id: str  = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return aggregate KPI values for the selected date range."""
    _from, _to  = _default_range(date_from, date_to)
    f_ts, t_ts = f"{_from} 00:00:00", f"{_to} 23:59:59"
    table = choose_data_table(db, plant_id, _from, _to)

    ac_sql = text(sql_plant_ac_totals(table))
    ac = db.execute(ac_sql, {"plant_id": plant_id, "f": f_ts, "t": t_ts}).fetchone()

    plant   = db.query(Plant).filter(Plant.plant_id == plant_id).first()
    cap_kw  = (plant.capacity_mwp * 1000) if (plant and plant.capacity_mwp) else None

    total_kwh = round(ac.total_kwh, 1) if ac and ac.total_kwh else None
    peak_kw   = round(ac.peak_kw, 1)  if ac and ac.peak_kw  else None
    avg_kw    = round(ac.avg_kw, 2)   if ac and ac.avg_kw   else None

    days = max(1, (datetime.strptime(_to[:10], "%Y-%m-%d") - datetime.strptime(_from[:10], "%Y-%m-%d")).days + 1)

    # Insolation (GTI) kWh/m² — same model as WMS + inverter PR (Σ W/m² / 60000, irradiance fallback)
    gsum, irsum = _wms_gti_irradiance_sums(db, table, plant_id, f_ts, t_ts)
    _ins_raw = gti_insolation_kwh_m2_from_sums(gsum, irsum)
    insolation_kwh_m2 = round(_ins_raw, 2) if _ins_raw > 0 else None

    # PR on dashboard = simple average of per-inverter PR (matches Inverter Performance table)
    inv_for_pr = _inverter_performance_table(db, table, plant_id, f_ts, t_ts, _from, _to)
    pr = _average_pr_from_inverter_table(inv_for_pr)

    # PLF = Generation / (Capacity × 24 hours × days) × 100  [standard formula]
    plf = None
    if total_kwh and cap_kw and days and (cap_kw * 24 * days) > 0:
        plf = round((total_kwh / (cap_kw * 24 * days)) * 100, 1)

    total_mwh = round(total_kwh / 1000, 2) if total_kwh else None

    return KPIData(
        energy_export_kwh              = total_kwh,
        net_generation_kwh             = total_kwh,
        energy_export_mwh               = total_mwh,
        net_generation_mwh             = total_mwh,
        total_inverter_generation_mwh  = total_mwh,
        active_power_kw                = avg_kw,
        peak_power_kw                  = peak_kw,
        performance_ratio              = pr,
        plant_load_factor              = plf,
        total_inverter_generation_kwh  = total_kwh,
        insolation_kwh_m2              = insolation_kwh_m2,
    )


# ── WMS KPIs ──────────────────────────────────────────────────────────────────
@router.get("/wms-kpis", response_model=WMSKPIData)
def wms_kpis(
    plant_id: str  = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """WMS KPIs: insolation kWh/m² (Σ W/m² / 60000 for 1-min data), mean irradiance W/m², temps, wind."""
    _from, _to = _default_range(date_from, date_to)
    table = choose_data_table(db, plant_id, _from, _to)
    f_ts, t_ts = f"{_from} 00:00:00", f"{_to} 23:59:59"
    payload = _wms_kpis_payload(db, table, plant_id, f_ts, t_ts)
    return WMSKPIData(**payload)


# ── Inverter Performance Table ────────────────────────────────────────────────
@router.get("/inverter-performance", response_model=List[InverterRow])
def inverter_performance(
    plant_id: str  = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return average DC/AC power per inverter for the date range (+ PLF)."""
    _from, _to = _default_range(date_from, date_to)
    table = choose_data_table(db, plant_id, _from, _to)
    f_ts, t_ts = f"{_from} 00:00:00", f"{_to} 23:59:59"
    rows = _inverter_performance_table(db, table, plant_id, f_ts, t_ts, _from, _to)
    return [
        InverterRow(
            inverter_id=r["inverter_id"],
            dc_power_kw=r.get("dc_power_kw"),
            ac_power_kw=r.get("ac_power_kw"),
            efficiency_pct=r.get("efficiency_pct"),
            yield_kwh_kwp=r.get("yield_kwh_kwp"),
            pr_pct=r.get("pr_pct"),
            plf_pct=r.get("plf_pct"),
        )
        for r in rows
    ]


# ── Active Power vs GTI ───────────────────────────────────────────────────────
@router.get("/power-vs-gti", response_model=List[PowerVsGTIPoint])
def power_vs_gti(
    plant_id: str  = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return time-series of total active power and GTI for charting (full selected date span)."""
    _from, _to = _default_range(date_from, date_to)
    table = choose_data_table(db, plant_id, _from, _to)
    lim = _power_vs_gti_row_limit(_from, _to)
    sql = text(_sql_power_vs_gti(table, lim))
    rows = db.execute(sql, {"plant_id": plant_id, "f": f"{_from} 00:00:00", "t": f"{_to} 23:59:59"}).fetchall()
    return [
        PowerVsGTIPoint(
            timestamp      = _as_json_str(r.timestamp),
            active_power_kw= round(float(r.active_power), 2) if r.active_power is not None else None,
            gti            = round(float(r.gti), 1) if r.gti is not None else None,
        )
        for r in rows
    ]


# ── Loss Waterfall Builder ─────────────────────────────────────────────────────
@router.post("/loss-waterfall", response_model=List[LossWaterfallPoint])
def loss_waterfall(
    payload: LossWaterfallInput,
    current_user: User = Depends(get_current_user),
):
    """Calculate a loss waterfall chart given user-entered loss percentages."""
    cap    = payload.plant_capacity_kwp
    steps  = [
        ("Nameplate Capacity",  cap),
        ("Irradiance Loss",     -cap * payload.irradiance_loss_pct / 100),
        ("Soiling Loss",        -cap * payload.soiling_loss_pct / 100),
        ("Inverter Loss",       -cap * payload.inverter_loss_pct / 100),
        ("Curtailment",         -cap * payload.curtailment_pct / 100),
        ("Grid Loss",           -cap * payload.grid_loss_pct / 100),
    ]

    result    = []
    cumulative = 0.0
    for label, val in steps:
        cumulative += val
        result.append(LossWaterfallPoint(
            category   = label,
            value      = round(val, 2),
            cumulative = round(cumulative, 2),
        ))
    result.append(LossWaterfallPoint(
        category   = "Net Generation",
        value      = round(cumulative, 2),
        cumulative = round(cumulative, 2),
    ))
    return result


# ── Bundle (single request + cache) ───────────────────────────────────────────
@router.get("/bundle")
def dashboard_bundle(
    plant_id: str  = Query(...),
    date_from: str = Query(default=None),
    date_to: str   = Query(default=None),
    db: Session    = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Return station, kpis, wms, energy, inverter_performance, power_vs_gti in one response.
    Cached 3 min per (plant_id, date range) for much faster repeat loads.
    """
    _from, _to = _default_range(date_from, date_to)
    cached = cache_get("bundle_v7", plant_id, _from, _to)
    if cached is not None:
        return cached

    f_ts, t_ts = f"{_from} 00:00:00", f"{_to} 23:59:59"
    table = choose_data_table(db, plant_id, _from, _to)
    plant = db.query(Plant).filter(Plant.plant_id == plant_id).first()
    cap_kw = (plant.capacity_mwp * 1000) if (plant and plant.capacity_mwp) else None

    # Station
    age = None
    if plant and plant.cod_date:
        try:
            cod = datetime.strptime(plant.cod_date[:10], "%Y-%m-%d").date()
            age = round((date.today() - cod).days / 365.25, 1)
        except Exception:
            pass
    station = {
        "plant_id": plant_id, "name": plant.name if plant else plant_id, "technology": (plant.technology or "Solar PV") if plant else "Solar PV",
        "status": (plant.status or "Active") if plant else "Unknown", "capacity_mwp": plant.capacity_mwp if plant else None,
        "cod_date": plant.cod_date if plant else None, "ppa_tariff": plant.ppa_tariff if plant else None,
        "plant_age_years": age, "location": plant.location if plant else None,
    }

    # Inverter performance first (used for KPI PR = average of inverter PRs)
    inv_table = _inverter_performance_table(db, table, plant_id, f_ts, t_ts, _from, _to)
    avg_pr = _average_pr_from_inverter_table(inv_table)

    # KPIs + insolation
    ac_sql = text(sql_plant_ac_totals(table))
    ac = db.execute(ac_sql, {"plant_id": plant_id, "f": f_ts, "t": t_ts}).fetchone()
    gsum_b, irsum_b = _wms_gti_irradiance_sums(db, table, plant_id, f_ts, t_ts)
    _ins_b = gti_insolation_kwh_m2_from_sums(gsum_b, irsum_b)
    insolation_kwh_m2 = round(_ins_b, 2) if _ins_b > 0 else None
    days = max(1, (datetime.strptime(_to[:10], "%Y-%m-%d") - datetime.strptime(_from[:10], "%Y-%m-%d")).days + 1)
    total_kwh = round(ac.total_kwh, 1) if ac and ac.total_kwh else None
    total_mwh = round(total_kwh / 1000, 2) if total_kwh else None
    plf = round((total_kwh / (cap_kw * 24 * days)) * 100, 1) if (total_kwh and cap_kw and days and (cap_kw * 24 * days) > 0) else None
    kpis = {
        "energy_export_kwh": total_kwh, "net_generation_kwh": total_kwh,
        "energy_export_mwh": total_mwh, "net_generation_mwh": total_mwh, "total_inverter_generation_mwh": total_mwh,
        "active_power_kw": round(ac.avg_kw, 2) if ac and ac.avg_kw else None,
        "peak_power_kw": round(ac.peak_kw, 1) if ac and ac.peak_kw else None,
        "performance_ratio": avg_pr, "plant_load_factor": plf, "total_inverter_generation_kwh": total_kwh,
        "insolation_kwh_m2": insolation_kwh_m2,
    }

    # WMS (same logic as /wms-kpis)
    wms = _wms_kpis_payload(db, table, plant_id, f_ts, t_ts)

    # Expected vs actual (MWh) — lightweight plant snapshot; persisted in fault_cache like other analytics
    lg_key = cache_key_loss_gen_snapshot(plant_id, _from, _to)
    target_generation = fault_cache_get(db, lg_key, TTL_LOSS_GEN_SNAPSHOT_MIN)
    if target_generation is None:
        from routers.loss_analysis import compute_plant_expected_actual_mwh_for_range

        target_generation = compute_plant_expected_actual_mwh_for_range(db, plant_id, _from, _to)
        fault_cache_set(db, lg_key, target_generation)

    # Energy (daily) — integrate kW using actual timestamp spacing
    en_sql = text(sql_plant_ac_daily_energy(table))
    en_rows = db.execute(en_sql, {"plant_id": plant_id, "from_ts": f_ts, "to_ts": t_ts}).fetchall()
    target_kwh = round(cap_kw * 4.5, 1) if cap_kw else None
    energy = [
        {
            "date": _as_json_str(r.day),
            "actual_kwh": round(float(r.actual_kwh), 1) if r.actual_kwh is not None else None,
            "target_kwh": target_kwh,
            "actual_mwh": round(float(r.actual_kwh) / 1000, 3) if r.actual_kwh is not None else None,
            "target_mwh": round(target_kwh / 1000, 3) if target_kwh is not None else None,
        }
        for r in en_rows
    ]

    # Power vs GTI (enough rows for whole range; not truncated to 2000)
    pvg_lim = _power_vs_gti_row_limit(_from, _to)
    pvg_sql = text(_sql_power_vs_gti(table, pvg_lim))
    pvg_rows = db.execute(pvg_sql, {"plant_id": plant_id, "f": f_ts, "t": t_ts}).fetchall()
    power_gti = [
        {
            "timestamp": _as_json_str(r.timestamp),
            "active_power_kw": round(float(r.active_power), 2) if r.active_power is not None else None,
            "gti": round(float(r.gti), 1) if r.gti is not None else None,
        }
        for r in pvg_rows
    ]

    out = {
        "station": station,
        "kpis": kpis,
        "wms": wms,
        "energy": energy,
        "inverter_performance": inv_table,
        "power_vs_gti": power_gti,
        "target_generation": target_generation,
    }
    cache_set("bundle_v7", plant_id, _from, _to, out)
    return out


# ── Helper ────────────────────────────────────────────────────────────────────
def _default_range(date_from: Optional[str], date_to: Optional[str]):
    """Delegates to dashboard_helpers.resolve_dashboard_date_range (unit-tested)."""
    return resolve_dashboard_date_range(date_from, date_to)


def _power_vs_gti_row_limit(date_from: str, date_to: str) -> int:
    """Row budget tuned for chart responsiveness and query speed."""
    try:
        d0 = datetime.strptime(date_from[:10], "%Y-%m-%d").date()
        d1 = datetime.strptime(date_to[:10], "%Y-%m-%d").date()
        days = max(1, (d1 - d0).days + 1)
    except Exception:
        days = 7
    # ~1-min data with moderate headroom, but avoid very large payloads on short ranges.
    return min(120_000, max(2_000, days * 1_700))


def _as_json_str(v: Any) -> Optional[str]:
    """Normalize date/datetime-like DB values into JSON-safe strings."""
    if v is None:
        return None
    try:
        return v.isoformat()
    except Exception:
        return str(v)


def _sql_power_vs_gti(table: str, limit: int) -> str:
    """Plant AC power (kW) vs tilt irradiance; GTI falls back to `irradiance` signal."""
    return f"""
        WITH inverter_power AS (
            SELECT timestamp, SUM(value) AS active_power
            FROM {table}
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) = 'inverter'
              AND LOWER(TRIM(signal::text)) = 'ac_power'
              AND timestamp BETWEEN :f AND :t
            GROUP BY timestamp
        ),
        plant_gti AS (
            SELECT timestamp, MAX(value) AS gti
            FROM {table}
            WHERE plant_id = :plant_id
              AND LOWER(TRIM(equipment_level::text)) IN ('plant', 'wms')
              AND LOWER(TRIM(signal::text)) IN ('gti', 'irradiance')
              AND timestamp BETWEEN :f AND :t
            GROUP BY timestamp
        )
        SELECT ip.timestamp, ip.active_power, pg.gti
        FROM inverter_power ip
        LEFT JOIN plant_gti pg ON pg.timestamp = ip.timestamp
        ORDER BY ip.timestamp
        LIMIT {int(limit)}
    """
