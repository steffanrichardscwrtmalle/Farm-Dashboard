"""Manual monthly forecast/budget figures for the Benchmarking section."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import HERD_FARM_OPTIONS, AppSetting, BenchmarkForecastLine
from app.services.events_common import (
    _fiscal_year_calendar_bounds,
    _fiscal_year_from_date,
    _iter_month_starts,
    _month_start,
)

# Max FY stored when users add years beyond the default current/next pair.
FORECAST_FISCAL_YEAR_MAX_KEY = "benchmark_forecast_fiscal_year_max"
# Hard cap: do not allow planning more than this many years past the current FY.
MAX_FORECAST_YEAR_AHEAD = 10

BENCHMARK_METRICS: dict[str, dict[str, Any]] = {
    "cull": {
        "label": "Cull Cows",
        "category": "cow",
        "has_quantity": True,
        "has_price": True,
        "quantity_label": "Head count",
        "price_label": "£/head",
    },
    "cow_sale": {
        "label": "Cow Sales (Dairy)",
        "category": "cow",
        "has_quantity": True,
        "has_price": True,
        "quantity_label": "Head count",
        "price_label": "£/head",
    },
    "cow_purchase": {
        "label": "Cow Purchases",
        "category": "cow",
        "has_quantity": True,
        "has_price": True,
        "quantity_label": "Head count",
        "price_label": "£/head",
    },
    "youngstock_purchase": {
        "label": "Youngstock Purchases",
        "category": "youngstock",
        "has_quantity": True,
        "has_price": True,
        "quantity_label": "Head count",
        "price_label": "£/head",
    },
    "youngstock_sale": {
        "label": "Youngstock Sales",
        "category": "youngstock",
        "has_quantity": True,
        "has_price": True,
        "quantity_label": "Head count",
        "price_label": "£/head",
    },
    "beef_calf_sale": {
        "label": "Beef Calf Sales",
        "category": "beef",
        "has_quantity": True,
        "has_price": True,
        "has_births": True,
        "births_metric": "beef_calf_birth",
        "births_label": "Births",
        "quantity_label": "Sales",
        "price_label": "£/head",
    },
    "beef_calf_birth": {
        "label": "Beef Calf Births",
        "category": "beef",
        "hide_tab": True,
        "has_quantity": True,
        "has_price": False,
        "quantity_label": "Births",
        "price_label": None,
    },
    "holstein_calves_born": {
        "label": "Youngstock Born",
        "category": "youngstock",
        "has_quantity": True,
        "has_price": False,
        "quantity_label": "Head count",
        "price_label": None,
    },
    "beef_cattle_sale": {
        "label": "Beef Cattle Sales",
        "category": "beef",
        "has_quantity": True,
        "has_price": True,
        "quantity_label": "Head count",
        "price_label": "£/head",
    },
    "cow_death": {
        "label": "Cow Deaths",
        "category": "cow",
        "has_quantity": True,
        "has_price": False,
        "quantity_label": "Head count",
        "price_label": None,
    },
    "youngstock_death": {
        "label": "Youngstock Deaths",
        "category": "youngstock",
        "has_quantity": True,
        "has_price": False,
        "quantity_label": "Head count",
        "price_label": None,
    },
    "milk_price": {
        "label": "Milk Price",
        "category": "cow",
        "has_quantity": False,
        "has_price": True,
        "quantity_label": None,
        "price_label": "ppl",
    },
    "milk_yield": {
        "label": "Average Yield",
        "category": "cow",
        "has_quantity": True,
        "has_price": False,
        "quantity_label": "litres/cow",
        "price_label": None,
    },
    "dry_cows_pct": {
        "label": "Dry Cows (%)",
        "category": "cow",
        "has_quantity": True,
        "has_price": False,
        "quantity_label": "% dry",
        "price_label": None,
    },
}

BENCHMARK_METRIC_KEYS: tuple[str, ...] = tuple(BENCHMARK_METRICS.keys())

BENCHMARK_CATEGORY_ORDER: tuple[str, ...] = ("cow", "youngstock", "beef")


def _month_start(value: dt.date) -> dt.date:
    return value.replace(day=1)


def _subtract_month(value: dt.date) -> dt.date:
    if value.month == 1:
        return dt.date(value.year - 1, 12, 1)
    return dt.date(value.year, value.month - 1, 1)


def forecast_period_cutoff(today: dt.date | None = None) -> dict[str, str]:
    reference = today or dt.date.today()
    current_month = _month_start(reference)
    last_actual_month = _subtract_month(current_month)
    return {
        "projected_from": current_month.isoformat(),
        "actual_cutoff": last_actual_month.isoformat(),
    }


def _default_fiscal_year_end(today: dt.date | None = None) -> int:
    return _fiscal_year_from_date(today or dt.date.today()) + 1


def _read_stored_fiscal_year_max(db: Session) -> int | None:
    row = db.scalar(
        select(AppSetting).where(AppSetting.key == FORECAST_FISCAL_YEAR_MAX_KEY)
    )
    if row is None or not (row.value or "").strip():
        return None
    try:
        value = int(str(row.value).strip())
    except ValueError:
        return None
    if value < 2000 or value > 2100:
        return None
    return value


def _write_stored_fiscal_year_max(db: Session, year: int) -> None:
    payload = str(year)
    row = db.scalar(
        select(AppSetting).where(AppSetting.key == FORECAST_FISCAL_YEAR_MAX_KEY)
    )
    if row is None:
        db.add(AppSetting(key=FORECAST_FISCAL_YEAR_MAX_KEY, value=payload))
    else:
        row.value = payload
    db.commit()


def available_fiscal_years(
    db: Session | None = None, *, today: dt.date | None = None
) -> list[int]:
    """Current UK fiscal year through next, plus any years added via settings.

    When ``db`` is omitted, reads the shared AppSetting via SessionLocal so
    existing call sites keep seeing user-added years.
    """
    reference = today or dt.date.today()
    current = _fiscal_year_from_date(reference)
    end = current + 1
    stored: int | None = None
    if db is not None:
        stored = _read_stored_fiscal_year_max(db)
    else:
        try:
            from app.db import SessionLocal

            with SessionLocal() as session:
                stored = _read_stored_fiscal_year_max(session)
        except Exception:
            stored = None
    if stored is not None and stored > end:
        end = stored
    return list(range(current, end + 1))


def add_forecast_fiscal_year(
    db: Session,
    year: int | None = None,
    *,
    today: dt.date | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Extend the forecast FY list through ``year``, or the next year after the max.

    Returns the added/selected year and the full options list. Idempotent when
    the requested year is already available. Newly added years inherit cropping
    forecast rows from the previous year.
    """
    reference = today or dt.date.today()
    current = _fiscal_year_from_date(reference)
    hard_max = current + MAX_FORECAST_YEAR_AHEAD
    years = available_fiscal_years(db, today=reference)
    current_max = max(years) if years else _default_fiscal_year_end(reference)
    target = current_max + 1 if year is None else int(year)
    if target < current:
        raise ValueError(f"fiscal_year must be {current} or later")
    if target > hard_max:
        raise ValueError(f"fiscal_year cannot be later than {hard_max}")
    if target <= current_max:
        return {
            "fiscal_year": target,
            "fiscal_year_options": years,
            "created": False,
        }
    _write_stored_fiscal_year_max(db, target)
    # Lazy import avoids a circular dependency with cropping_forecasts.
    from app.services.cropping_forecasts import copy_cropping_forecasts_for_new_years

    copied = copy_cropping_forecasts_for_new_years(
        db,
        previous_max=current_max,
        new_max=target,
        user_id=user_id,
    )
    options = available_fiscal_years(db, today=reference)
    return {
        "fiscal_year": target,
        "fiscal_year_options": options,
        "created": True,
        "cropping_rows_copied": copied,
    }


def fiscal_year_months(fiscal_year: int) -> list[dt.date]:
    start, end = _fiscal_year_calendar_bounds(fiscal_year)
    return _iter_month_starts(start, end)


MAX_RATION_RANGE_MONTHS = 60


def parse_fiscal_year_filter(value: str | int | None) -> tuple[int | None, bool]:
    """Return (fiscal_year, any_year). None/invalid with any_year False means default."""
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, False
    if isinstance(value, int):
        return value, False
    text = str(value).strip().lower()
    if text == "any":
        return None, True
    if text == "":
        return None, False
    try:
        return int(text), False
    except ValueError:
        return None, False


def ration_month_range(
    *,
    fiscal_year: int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
    db: Session | None = None,
) -> list[dt.date]:
    """Months for a single FY, or a custom range when fiscal_year is None (Any)."""
    if fiscal_year is not None:
        return fiscal_year_months(fiscal_year)
    years = available_fiscal_years(db)
    if years:
        default_start = _fiscal_year_calendar_bounds(min(years))[0]
        default_end = _fiscal_year_calendar_bounds(max(years))[1]
    else:
        default_start, default_end = _fiscal_year_calendar_bounds(
            _fiscal_year_from_date(dt.date.today())
        )
    start = _month_start(month_from) if month_from is not None else default_start
    end = _month_start(month_to) if month_to is not None else default_end
    if start > end:
        start, end = end, start
    months = _iter_month_starts(start, end)
    if len(months) > MAX_RATION_RANGE_MONTHS:
        months = months[:MAX_RATION_RANGE_MONTHS]
    return months


def ration_period_meta(
    months: list[dt.date],
    fiscal_year: int | None,
    db: Session | None = None,
) -> dict[str, Any]:
    return {
        "fiscal_year": fiscal_year,
        "fiscal_year_options": available_fiscal_years(db),
        "any_year": fiscal_year is None,
        "month_from": months[0].isoformat() if months else None,
        "month_to": months[-1].isoformat() if months else None,
    }


def list_metric_definitions() -> list[dict[str, Any]]:
    by_category: dict[str, list[dict[str, Any]]] = {
        cat: [] for cat in BENCHMARK_CATEGORY_ORDER
    }
    for key, meta in BENCHMARK_METRICS.items():
        if meta.get("hide_tab"):
            continue
        by_category[meta["category"]].append({"id": key, **meta})
    result: list[dict[str, Any]] = []
    for cat in BENCHMARK_CATEGORY_ORDER:
        result.extend(by_category[cat])
    return result


def _empty_farm_cells() -> dict[str, dict[str, float | None]]:
    return {farm: {"quantity": None, "unit_price": None} for farm in HERD_FARM_OPTIONS}


def _line_to_cells(line: BenchmarkForecastLine) -> dict[str, float | None]:
    return {"quantity": line.quantity, "unit_price": line.unit_price}


def list_forecasts(
    db: Session,
    *,
    fiscal_year: int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, Any]:
    months = ration_month_range(
        fiscal_year=fiscal_year,
        month_from=month_from,
        month_to=month_to,
        db=db,
    )
    month_set = set(months)

    query = select(BenchmarkForecastLine)
    if fiscal_year is not None:
        query = query.where(BenchmarkForecastLine.fiscal_year == fiscal_year)
    elif months:
        query = query.where(
            BenchmarkForecastLine.forecast_month >= months[0],
            BenchmarkForecastLine.forecast_month <= months[-1],
        )
    stored = db.scalars(query).all()

    by_metric_month: dict[str, dict[dt.date, dict[str, dict[str, float | None]]]] = {
        metric: {} for metric in BENCHMARK_METRIC_KEYS
    }
    for line in stored:
        month_key = _month_start(line.forecast_month)
        if month_key not in month_set:
            continue
        if line.metric not in by_metric_month:
            continue
        if line.farm not in HERD_FARM_OPTIONS:
            continue
        month_bucket = by_metric_month[line.metric].setdefault(
            month_key, _empty_farm_cells()
        )
        month_bucket[line.farm] = _line_to_cells(line)

    metrics_payload: dict[str, Any] = {}
    for metric in BENCHMARK_METRIC_KEYS:
        rows: list[dict[str, Any]] = []
        for month_start in months:
            farm_cells = _farm_cells_for_metric_row(metric, month_start, by_metric_month)
            rows.append(
                {
                    "forecast_month": month_start.isoformat(),
                    "month_label": month_start.strftime("%b-%y"),
                    "CM": dict(farm_cells.get("CM", {"quantity": None, "unit_price": None})),
                    "GAD": dict(farm_cells.get("GAD", {"quantity": None, "unit_price": None})),
                }
            )
        metrics_payload[metric] = {"rows": rows}

    return {
        **ration_period_meta(months, fiscal_year, db=db),
        "months": [m.isoformat() for m in months],
        "metrics": metrics_payload,
        **forecast_period_cutoff(),
    }


def _parse_optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _upsert_forecast_line(
    db: Session,
    *,
    fiscal_year: int,
    forecast_month: dt.date,
    metric: str,
    farm: str,
    quantity: float | None,
    unit_price: float | None,
    user_id: int | None,
) -> tuple[int, int]:
    existing = db.scalar(
        select(BenchmarkForecastLine).where(
            BenchmarkForecastLine.fiscal_year == fiscal_year,
            BenchmarkForecastLine.forecast_month == forecast_month,
            BenchmarkForecastLine.metric == metric,
            BenchmarkForecastLine.farm == farm,
        )
    )

    if quantity is None and unit_price is None:
        if existing is not None:
            db.delete(existing)
            return 0, 1
        return 0, 0

    if existing is None:
        db.add(
            BenchmarkForecastLine(
                fiscal_year=fiscal_year,
                forecast_month=forecast_month,
                metric=metric,
                farm=farm,
                quantity=quantity,
                unit_price=unit_price,
                updated_by_user_id=user_id,
            )
        )
        return 1, 0

    existing.quantity = quantity
    existing.unit_price = unit_price
    existing.updated_by_user_id = user_id
    return 1, 0


def _farm_cells_for_metric_row(
    metric: str,
    month_start: dt.date,
    by_metric_month: dict[str, dict[dt.date, dict[str, dict[str, float | None]]]],
) -> dict[str, dict[str, float | None]]:
    farms = by_metric_month[metric].get(month_start, _empty_farm_cells())
    if metric != "beef_calf_sale":
        return {
            farm: dict(farms.get(farm, {"quantity": None, "unit_price": None}))
            for farm in HERD_FARM_OPTIONS
        }

    births_metric = BENCHMARK_METRICS[metric].get("births_metric")
    births_farms = (
        by_metric_month.get(births_metric, {}).get(month_start, _empty_farm_cells())
        if births_metric
        else _empty_farm_cells()
    )
    payload: dict[str, dict[str, float | None]] = {}
    for farm in HERD_FARM_OPTIONS:
        cells = dict(farms.get(farm, {"quantity": None, "unit_price": None}))
        birth_cells = births_farms.get(farm, {"quantity": None, "unit_price": None})
        cells["births"] = birth_cells.get("quantity")
        payload[farm] = cells
    return payload


def save_forecasts(
    db: Session,
    *,
    fiscal_year: int | None,
    metric: str,
    rows: list[dict[str, Any]],
    user_id: int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, Any]:
    if metric not in BENCHMARK_METRICS:
        raise ValueError(f"Unknown metric: {metric}")

    months = ration_month_range(
        fiscal_year=fiscal_year,
        month_from=month_from,
        month_to=month_to,
        db=db,
    )
    valid_months = {m.isoformat() for m in months}
    updated = 0
    deleted = 0

    for row in rows:
        forecast_month_raw = row.get("forecast_month")
        farm = row.get("farm")
        if not forecast_month_raw or farm not in HERD_FARM_OPTIONS:
            continue
        if isinstance(forecast_month_raw, dt.date):
            forecast_month = _month_start(forecast_month_raw)
        else:
            forecast_month = _month_start(dt.date.fromisoformat(str(forecast_month_raw)))
        if forecast_month.isoformat() not in valid_months:
            continue

        quantity = _parse_optional_float(row.get("quantity"))
        unit_price = _parse_optional_float(row.get("unit_price"))
        births = _parse_optional_float(row.get("births"))
        row_fy = (
            fiscal_year if fiscal_year is not None else _fiscal_year_from_date(forecast_month)
        )

        updated_delta, deleted_delta = _upsert_forecast_line(
            db,
            fiscal_year=row_fy,
            forecast_month=forecast_month,
            metric=metric,
            farm=farm,
            quantity=quantity,
            unit_price=unit_price,
            user_id=user_id,
        )
        updated += updated_delta
        deleted += deleted_delta

        births_metric = BENCHMARK_METRICS[metric].get("births_metric")
        if births_metric:
            b_updated, b_deleted = _upsert_forecast_line(
                db,
                fiscal_year=row_fy,
                forecast_month=forecast_month,
                metric=births_metric,
                farm=farm,
                quantity=births,
                unit_price=None,
                user_id=user_id,
            )
            updated += b_updated
            deleted += b_deleted

    db.commit()
    return {
        "metric": metric,
        **ration_period_meta(months, fiscal_year, db=db),
        "updated": updated,
        "deleted": deleted,
    }
