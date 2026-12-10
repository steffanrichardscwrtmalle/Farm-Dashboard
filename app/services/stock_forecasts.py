"""Stock forecasts: actual accruals through last complete month plus projected movements.

Actual months are served from stock accrual snapshots when available (rebuilt on
herd import). Projected months always read live manual forecast lines so edits on
the Manual Forecasts page apply immediately without a snapshot rebuild.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    STOCK_GROUP_BEEF,
    STOCK_GROUP_COWS,
    STOCK_GROUP_YOUNGSTOCK,
    BenchmarkForecastLine,
)
from app.services.benchmarking import available_fiscal_years, ration_month_range
from app.services.events_common import (
    SALES_TABLE_REASON_ORDER,
    _fiscal_year_calendar_bounds,
    _fiscal_year_from_date,
    _iter_month_starts,
    normalize_farms,
)
from app.services.heifers_due import get_heifers_due_report
from app.services.stock_accruals import (
    _fetch_event_count_by_month,
    _last_day_of_month,
    _month_key,
    _month_start,
    build_stock_accruals_report,
)
from app.services.stock_purchases import normalize_stock_group
from app.services.stock_group import VALUATION_CATEGORY_BY_STOCK_GROUP

_ZERO_SALES = {reason: 0 for reason in SALES_TABLE_REASON_ORDER}

STOCK_FORECAST_GROUPS: tuple[str, ...] = (
    STOCK_GROUP_COWS,
    STOCK_GROUP_YOUNGSTOCK,
    STOCK_GROUP_BEEF,
)

_FORECAST_METRICS_BY_GROUP: dict[str, tuple[str, ...]] = {
    STOCK_GROUP_COWS: ("cull", "cow_sale", "cow_death", "cow_purchase"),
    STOCK_GROUP_YOUNGSTOCK: (
        "youngstock_sale",
        "youngstock_death",
        "youngstock_purchase",
        "holstein_calves_born",
    ),
    STOCK_GROUP_BEEF: ("beef_calf_sale", "beef_cattle_sale", "beef_calf_birth"),
}


def _subtract_month(value: dt.date) -> dt.date:
    if value.month == 1:
        return dt.date(value.year - 1, 12, 1)
    return dt.date(value.year, value.month - 1, 1)


def _forecast_quantity(value: float | None) -> int:
    if value is None:
        return 0
    return int(value)


def _metrics_for_stock_groups(stock_groups: tuple[str, ...]) -> tuple[str, ...]:
    metrics: list[str] = []
    seen: set[str] = set()
    for group in stock_groups:
        for metric in _FORECAST_METRICS_BY_GROUP.get(group, ()):
            if metric not in seen:
                seen.add(metric)
                metrics.append(metric)
    return tuple(metrics)


def _load_forecast_index(
    db: Session,
    *,
    farms: list[str],
    month_starts: list[dt.date],
    metrics: tuple[str, ...] | None = None,
) -> dict[tuple[str, str, dt.date], int]:
    if not month_starts:
        return {}

    fiscal_years = {_fiscal_year_from_date(month) for month in month_starts}
    month_set = set(month_starts)
    farm_set = set(farms)
    index: dict[tuple[str, str, dt.date], int] = {}

    stmt = select(
        BenchmarkForecastLine.metric,
        BenchmarkForecastLine.farm,
        BenchmarkForecastLine.forecast_month,
        BenchmarkForecastLine.quantity,
    ).where(BenchmarkForecastLine.fiscal_year.in_(fiscal_years))
    if metrics:
        stmt = stmt.where(BenchmarkForecastLine.metric.in_(metrics))
    for metric, farm, forecast_month, quantity in db.execute(stmt):
        if farm not in farm_set:
            continue
        if forecast_month not in month_set:
            continue
        index[(metric, farm, forecast_month)] = _forecast_quantity(quantity)
    return index


def _sum_forecast_qty(
    index: dict[tuple[str, str, dt.date], int],
    metric: str,
    farms: list[str],
    month_start: dt.date,
) -> int:
    return sum(index.get((metric, farm, month_start), 0) for farm in farms)


def _heifers_due_count(
    db: Session,
    *,
    farms: list[str],
    month_start: dt.date,
    heifers_due_index: dict[tuple[str, dt.date], int] | None = None,
) -> int:
    if heifers_due_index is not None:
        return sum(
            heifers_due_index.get((farm, month_start), 0) for farm in farms
        )
    month_label = month_start.strftime("%b-%y")
    report = get_heifers_due_report(
        db,
        farms=farms,
        due_from=month_start,
        due_to=_last_day_of_month(month_start),
    )
    for row in report.get("rows", []):
        if row.get("expected_month") == month_label:
            return sum(int(row.get(farm, 0) or 0) for farm in farms)
    return 0


def _build_heifers_due_index(
    db: Session,
    *,
    farms: list[str],
    month_starts: list[dt.date],
) -> dict[tuple[str, dt.date], int]:
    if not month_starts:
        return {}
    due_from = min(month_starts)
    due_to = _last_day_of_month(max(month_starts))
    report = get_heifers_due_report(
        db,
        farms=farms,
        due_from=due_from,
        due_to=due_to,
    )
    label_to_month = {month.strftime("%b-%y"): month for month in month_starts}
    index: dict[tuple[str, dt.date], int] = {}
    for row in report.get("rows", []):
        month_start = label_to_month.get(row.get("expected_month"))
        if month_start is None:
            continue
        for farm in farms:
            index[(farm, month_start)] = int(row.get(farm, 0) or 0)
    return index


def _already_calved_mtd(
    db: Session,
    *,
    farms: list[str],
    month_start: dt.date,
    through_date: dt.date,
) -> int:
    total = 0
    for farm in farms:
        counts = _fetch_event_count_by_month(
            db,
            farm=farm,
            stock_group=STOCK_GROUP_COWS,
            event_type="FRESH",
            month_from=month_start,
            month_to=through_date,
            lact_filter="fresh_cows",
        )
        total += counts.get(_month_key(month_start), 0)
    return total


def _projected_heifer_calvings(
    db: Session,
    *,
    farms: list[str],
    month_start: dt.date,
    current_month: dt.date,
    today: dt.date,
    heifers_due_index: dict[tuple[str, dt.date], int] | None = None,
) -> int:
    if month_start < current_month:
        return 0
    if month_start > current_month:
        return _heifers_due_count(
            db,
            farms=farms,
            month_start=month_start,
            heifers_due_index=heifers_due_index,
        )
    already = _already_calved_mtd(
        db,
        farms=farms,
        month_start=month_start,
        through_date=today,
    )
    due = _heifers_due_count(
        db,
        farms=farms,
        month_start=month_start,
        heifers_due_index=heifers_due_index,
    )
    return already + due


def _build_projected_row(
    db: Session,
    *,
    farms: list[str],
    stock_group: str,
    month_start: dt.date,
    opening: int,
    current_month: dt.date,
    today: dt.date,
    forecast_index: dict[tuple[str, str, dt.date], int],
    heifers_due_index: dict[tuple[str, dt.date], int] | None = None,
) -> dict[str, Any]:
    sales = dict(_ZERO_SALES)
    deaths = 0
    births = 0
    calvings = 0
    purchases = 0

    heifer_calvings = _projected_heifer_calvings(
        db,
        farms=farms,
        month_start=month_start,
        current_month=current_month,
        today=today,
        heifers_due_index=heifers_due_index,
    )

    if stock_group == STOCK_GROUP_COWS:
        sales["CULL"] = _sum_forecast_qty(forecast_index, "cull", farms, month_start)
        sales["Dairy"] = _sum_forecast_qty(forecast_index, "cow_sale", farms, month_start)
        deaths = _sum_forecast_qty(forecast_index, "cow_death", farms, month_start)
        purchases = _sum_forecast_qty(forecast_index, "cow_purchase", farms, month_start)
        calvings = heifer_calvings
    elif stock_group == STOCK_GROUP_YOUNGSTOCK:
        sales["Dairy"] = _sum_forecast_qty(
            forecast_index, "youngstock_sale", farms, month_start
        )
        deaths = _sum_forecast_qty(forecast_index, "youngstock_death", farms, month_start)
        purchases = _sum_forecast_qty(
            forecast_index, "youngstock_purchase", farms, month_start
        )
        births = _sum_forecast_qty(
            forecast_index, "holstein_calves_born", farms, month_start
        )
        calvings = -heifer_calvings
    elif stock_group == STOCK_GROUP_BEEF:
        sales["Beef"] = _sum_forecast_qty(
            forecast_index, "beef_calf_sale", farms, month_start
        ) + _sum_forecast_qty(forecast_index, "beef_cattle_sale", farms, month_start)
        births = _sum_forecast_qty(forecast_index, "beef_calf_birth", farms, month_start)

    sales_total = sum(sales.values())
    closing = opening - sales_total - deaths + births + calvings + purchases

    return {
        "month_start": month_start.isoformat(),
        "event_month": month_start.strftime("%b-%y"),
        "opening": opening,
        "sales": sales,
        "sales_total": sales_total,
        "deaths": deaths,
        "births": births,
        "calvings": calvings,
        "purchases": purchases,
        "closing": closing,
        "warning": closing < 0 or opening < 0,
        "source": "projected",
    }


def _closing_for_month(
    rows: list[dict[str, Any]],
    month_start: dt.date,
) -> int | None:
    target = month_start.isoformat()
    for row in rows:
        if row["month_start"] == target:
            return int(row["closing"])
    return None


def _closing_through_month(
    rows: list[dict[str, Any]],
    month_start: dt.date,
) -> int | None:
    target = month_start.isoformat()
    closing: int | None = None
    for row in rows:
        if row["month_start"] <= target:
            closing = row["closing"]
    return closing


def _fiscal_year_month_range(fiscal_year: int) -> tuple[dt.date, dt.date]:
    fy_start, fy_end = _fiscal_year_calendar_bounds(fiscal_year)
    return _month_start(fy_start), _month_start(fy_end)


def resolve_stock_forecast_window(
    *,
    fiscal_year: int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> tuple[dt.date, dt.date, dt.date, dt.date]:
    """Selected month range plus slider bounds (this FY through next)."""
    years = available_fiscal_years()
    if years:
        slider_min = _month_start(_fiscal_year_calendar_bounds(min(years))[0])
        slider_max = _month_start(_fiscal_year_calendar_bounds(max(years))[1])
    else:
        slider_min, slider_max = _fiscal_year_month_range(
            _fiscal_year_from_date(dt.date.today())
        )
    months = ration_month_range(
        fiscal_year=fiscal_year,
        month_from=month_from,
        month_to=month_to,
    )
    if not months:
        months = list(_iter_month_starts(slider_min, slider_max))
    range_start, range_end = months[0], months[-1]
    if fiscal_year is None:
        range_start = max(range_start, slider_min)
        range_end = min(range_end, slider_max)
        if range_start > range_end:
            range_start, range_end = slider_min, slider_max
    return range_start, range_end, slider_min, slider_max


def _period_payload(
    *,
    year_options: list[int],
    fiscal_year: int | None,
    range_start: dt.date,
    range_end: dt.date,
    slider_min: dt.date,
    slider_max: dt.date,
    last_actual_month: dt.date,
    current_month: dt.date,
) -> dict[str, Any]:
    return {
        "fiscal_year_options": year_options,
        "selected_fiscal_year": fiscal_year,
        "any_year": fiscal_year is None,
        "month_from": range_start.isoformat(),
        "month_to": range_end.isoformat(),
        "date_bounds": {
            "min": slider_min.isoformat(),
            "max": _last_day_of_month(slider_max).isoformat(),
        },
        "actual_cutoff": last_actual_month.isoformat(),
        "projected_from": current_month.isoformat(),
    }


@dataclass
class _ForecastSharedContext:
    current_month: dt.date
    last_actual_month: dt.date
    range_start_month: dt.date
    range_end_month: dt.date
    slider_min_month: dt.date
    slider_max_month: dt.date
    projected_month_starts: list[dt.date]
    bridge_month_starts: list[dt.date]
    forecast_index: dict[tuple[str, str, dt.date], int]
    heifers_due_index: dict[tuple[str, dt.date], int]
    today: dt.date
    fiscal_year: int | None = None
    accrual_seed_cache: dict[tuple[str, str], dict[str, Any]] = field(
        default_factory=dict
    )


def _accrual_cache_key(farms: list[str], stock_group: str) -> tuple[str, str]:
    return (",".join(sorted(farms)), stock_group)


def _load_accrual_seed_report(
    db: Session,
    *,
    farms: list[str],
    stock_group: str,
    shared: _ForecastSharedContext,
) -> dict[str, Any]:
    key = _accrual_cache_key(farms, stock_group)
    cached = shared.accrual_seed_cache.get(key)
    if cached is not None:
        return cached
    report = build_stock_accruals_report(
        db,
        farms=farms,
        stock_group=stock_group,
        month_to=_last_day_of_month(shared.last_actual_month),
    )
    shared.accrual_seed_cache[key] = report
    return report


def _build_forecast_shared_context(
    db: Session,
    *,
    farms: list[str],
    fiscal_year: int | None,
    today: dt.date,
    stock_groups: tuple[str, ...] | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> _ForecastSharedContext:
    groups = stock_groups or STOCK_FORECAST_GROUPS
    current_month = _month_start(today)
    last_actual_month = _subtract_month(current_month)
    range_start, range_end, slider_min, slider_max = resolve_stock_forecast_window(
        fiscal_year=fiscal_year,
        month_from=month_from,
        month_to=month_to,
    )
    projected_from = max(current_month, range_start)
    projected_month_starts = [
        month
        for month in _iter_month_starts(projected_from, range_end)
        if month >= current_month
    ]
    bridge_month_starts: list[dt.date] = []
    if range_start > current_month:
        bridge_end = _subtract_month(range_start)
        if current_month <= bridge_end:
            bridge_month_starts = _iter_month_starts(current_month, bridge_end)
    forecast_months = bridge_month_starts + projected_month_starts
    needs_heifers = STOCK_GROUP_COWS in groups or STOCK_GROUP_YOUNGSTOCK in groups
    return _ForecastSharedContext(
        current_month=current_month,
        last_actual_month=last_actual_month,
        range_start_month=range_start,
        range_end_month=range_end,
        slider_min_month=slider_min,
        slider_max_month=slider_max,
        projected_month_starts=projected_month_starts,
        bridge_month_starts=bridge_month_starts,
        forecast_index=_load_forecast_index(
            db,
            farms=farms,
            month_starts=forecast_months,
            metrics=_metrics_for_stock_groups(groups),
        ),
        heifers_due_index=(
            _build_heifers_due_index(
                db, farms=farms, month_starts=forecast_months
            )
            if needs_heifers
            else {}
        ),
        today=today,
        fiscal_year=fiscal_year,
    )


def _build_stock_forecast_rows(
    db: Session,
    *,
    farms: list[str],
    stock_group: str,
    shared: _ForecastSharedContext,
) -> list[dict[str, Any]]:
    group = normalize_stock_group(stock_group)
    seed_report = _load_accrual_seed_report(
        db,
        farms=farms,
        stock_group=group,
        shared=shared,
    )

    actual_rows: list[dict[str, Any]] = []
    for row in seed_report.get("rows", []):
        row_month = dt.date.fromisoformat(row["month_start"])
        if row_month >= shared.current_month:
            continue
        if (
            row_month < shared.range_start_month
            or row_month > shared.range_end_month
        ):
            continue
        actual_rows.append({**row, "source": "actual"})

    opening = _closing_through_month(
        [
            row
            for row in seed_report.get("rows", [])
            if dt.date.fromisoformat(row["month_start"]) < shared.current_month
        ],
        shared.last_actual_month,
    )
    if opening is None and actual_rows:
        opening = actual_rows[-1]["closing"]

    # Projected months continue from accrual closing so opening always equals the
    # prior month's closing. JV beef is excluded in valuations, not here — stripping
    # it at the actual→projected boundary created a large false cliff (and the
    # lightweight JV counter could over-count PATHWAY/GAME animals as beef).
    projected_rows: list[dict[str, Any]] = []
    rolling_opening = opening if opening is not None else 0
    if (
        shared.projected_month_starts
        and shared.projected_month_starts[0] == shared.range_start_month
    ):
        prior_month = _subtract_month(shared.range_start_month)
        if prior_month <= shared.last_actual_month:
            prior_closing = _closing_for_month(
                seed_report.get("rows", []),
                prior_month,
            )
            if prior_closing is not None:
                rolling_opening = prior_closing

    def _project(month_start: dt.date) -> dict[str, Any]:
        return _build_projected_row(
            db,
            farms=farms,
            stock_group=group,
            month_start=month_start,
            opening=rolling_opening,
            current_month=shared.current_month,
            today=shared.today,
            forecast_index=shared.forecast_index,
            heifers_due_index=shared.heifers_due_index,
        )

    # Next FY starts after last actual: walk this year's remaining projected
    # months so April opening equals March closing, not last actual.
    for month_start in shared.bridge_month_starts:
        rolling_opening = _project(month_start)["closing"]

    for month_start in shared.projected_month_starts:
        row = _project(month_start)
        projected_rows.append(row)
        rolling_opening = row["closing"]

    combined = actual_rows + projected_rows
    combined.sort(key=lambda row: row["month_start"])
    return combined


def build_stock_forecast_heads_index(
    db: Session,
    *,
    farms: list[str] | None = None,
    fiscal_year: int | None = None,
    today: dt.date | None = None,
    shared: _ForecastSharedContext | None = None,
    stock_groups: tuple[str, ...] | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, dict[str, dict[str, dict[str, int]]]]:
    """Per-farm projected head counts for valuation categories in one pass."""
    selected_farms = normalize_farms(farms)
    if not selected_farms:
        return {}

    groups = stock_groups or STOCK_FORECAST_GROUPS
    reference_today = today or dt.date.today()
    if shared is None:
        shared = _build_forecast_shared_context(
            db,
            farms=selected_farms,
            fiscal_year=fiscal_year,
            today=reference_today,
            stock_groups=groups,
            month_from=month_from,
            month_to=month_to,
        )

    heads: dict[str, dict[str, dict[str, dict[str, int]]]] = {
        farm: {} for farm in selected_farms
    }
    for stock_group in groups:
        category = VALUATION_CATEGORY_BY_STOCK_GROUP[stock_group]
        for farm in selected_farms:
            rows = _build_stock_forecast_rows(
                db,
                farms=[farm],
                stock_group=stock_group,
                shared=shared,
            )
            for row in rows:
                month_key = row["month_start"]
                heads[farm].setdefault(month_key, {})[category] = {
                    "opening": int(row["opening"]),
                    "closing": int(row["closing"]),
                }
    return heads


def build_stock_forecasts_page_report(
    db: Session,
    *,
    farms: list[str] | None = None,
    stock_group: str | None = None,
    fiscal_year: int | None = None,
    today: dt.date | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, Any]:
    """Stock movements and valuation forecasts in one pass (avoids duplicate work/OOM)."""
    from app.services.stock_valuation_forecasts import (
        build_stock_valuation_forecasts_report,
    )

    selected_farms = normalize_farms(farms)
    group = normalize_stock_group(stock_group)
    reference_today = today or dt.date.today()

    if not selected_farms:
        empty_stock = build_stock_forecasts_report(
            db,
            farms=[],
            stock_group=group,
            fiscal_year=fiscal_year,
            today=reference_today,
            month_from=month_from,
            month_to=month_to,
        )
        empty_valuation = build_stock_valuation_forecasts_report(
            db,
            farms=[],
            fiscal_year=fiscal_year,
            today=reference_today,
            month_from=month_from,
            month_to=month_to,
        )
        return {
            "stock_forecasts": empty_stock,
            "valuation_forecasts": empty_valuation,
        }

    shared = _build_forecast_shared_context(
        db,
        farms=selected_farms,
        fiscal_year=fiscal_year,
        today=reference_today,
        month_from=month_from,
        month_to=month_to,
    )
    forecast_heads = build_stock_forecast_heads_index(
        db,
        farms=selected_farms,
        fiscal_year=fiscal_year,
        today=reference_today,
        shared=shared,
        month_from=month_from,
        month_to=month_to,
    )
    stock_report = build_stock_forecasts_report(
        db,
        farms=selected_farms,
        stock_group=group,
        fiscal_year=fiscal_year,
        today=reference_today,
        shared=shared,
        month_from=month_from,
        month_to=month_to,
    )
    valuation_report = build_stock_valuation_forecasts_report(
        db,
        farms=selected_farms,
        fiscal_year=fiscal_year,
        today=reference_today,
        shared=shared,
        forecast_heads=forecast_heads,
        month_from=month_from,
        month_to=month_to,
    )
    return {
        "stock_forecasts": stock_report,
        "valuation_forecasts": valuation_report,
    }


def build_stock_forecasts_report(
    db: Session,
    *,
    farms: list[str] | None = None,
    stock_group: str | None = None,
    fiscal_year: int | None = None,
    today: dt.date | None = None,
    shared: _ForecastSharedContext | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, Any]:
    selected_farms = normalize_farms(farms)
    group = normalize_stock_group(stock_group)
    reference_today = today or dt.date.today()
    current_month = _month_start(reference_today)
    last_actual_month = _subtract_month(current_month)

    year_options = available_fiscal_years(db)
    range_start, range_end, slider_min, slider_max = resolve_stock_forecast_window(
        fiscal_year=fiscal_year,
        month_from=month_from,
        month_to=month_to,
    )

    empty: dict[str, Any] = {
        "rows": [],
        "sales_reasons": list(SALES_TABLE_REASON_ORDER),
        "stock_group": group,
        **_period_payload(
            year_options=year_options,
            fiscal_year=fiscal_year,
            range_start=range_start,
            range_end=range_end,
            slider_min=slider_min,
            slider_max=slider_max,
            last_actual_month=last_actual_month,
            current_month=current_month,
        ),
    }

    if not selected_farms:
        return empty

    if shared is None:
        shared = _build_forecast_shared_context(
            db,
            farms=selected_farms,
            fiscal_year=fiscal_year,
            today=reference_today,
            month_from=month_from,
            month_to=month_to,
        )
    combined = _build_stock_forecast_rows(
        db,
        farms=selected_farms,
        stock_group=group,
        shared=shared,
    )

    return {
        "rows": combined,
        "sales_reasons": list(SALES_TABLE_REASON_ORDER),
        "stock_group": group,
        **_period_payload(
            year_options=year_options,
            fiscal_year=fiscal_year,
            range_start=shared.range_start_month,
            range_end=shared.range_end_month,
            slider_min=shared.slider_min_month,
            slider_max=shared.slider_max_month,
            last_actual_month=shared.last_actual_month,
            current_month=shared.current_month,
        ),
    }
