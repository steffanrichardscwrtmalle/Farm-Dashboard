"""Mortality cost report for Office Admin — value of animals on the day they died."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import STOCK_GROUP_OPTIONS, CowEvent
from app.services.events_common import (
    _fiscal_year_calendar_bounds,
    _fiscal_year_from_date,
    _iter_month_starts,
    normalize_farms,
)
from app.services.inventory_valuation import METHODOLOGY_SUMMARY, compute_value
from app.services.stock_group import (
    stock_group_from_event_fields,
    valuation_category_from_stock_group,
)

VALID_STOCK_GROUPS = set(STOCK_GROUP_OPTIONS)
CATEGORY_LABELS: dict[str, str] = {
    "cows": "Cows",
    "youngstock": "Youngstock",
    "beef": "Beef",
}

# API/UI token for DIED rows with null/blank remark.
BLANK_REASON_TOKEN = "__blank__"
BLANK_REASON_LABEL = "(Blank)"

# Unticked by default in the reason multi-select (still available to include).
DEFAULT_EXCLUDED_REASONS: frozenset[str] = frozenset({"OFS", "TB", "OTHER", "BVD"})


def normalize_stock_groups(stock_groups: list[str] | None) -> list[str]:
    """Return selected stock groups in canonical order; empty input → all groups."""
    if not stock_groups:
        return list(STOCK_GROUP_OPTIONS)
    seen: set[str] = set()
    for value in stock_groups:
        normalized = (value or "").strip().lower()
        if normalized in VALID_STOCK_GROUPS:
            seen.add(normalized)
    selected = [group for group in STOCK_GROUP_OPTIONS if group in seen]
    return selected or list(STOCK_GROUP_OPTIONS)


def reason_key_from_remark(remark: str | None) -> str:
    value = (remark or "").strip()
    return BLANK_REASON_TOKEN if not value else value


def reason_label(key: str) -> str:
    return BLANK_REASON_LABEL if key == BLANK_REASON_TOKEN else key


def is_default_excluded_reason(key: str) -> bool:
    if key == BLANK_REASON_TOKEN:
        return False
    return key.strip().upper() in DEFAULT_EXCLUDED_REASONS


def normalize_reason_keys(reasons: list[str] | None) -> list[str] | None:
    """None → use defaults later; otherwise return unique tokens preserving order."""
    if reasons is None:
        return None
    selected: list[str] = []
    seen: set[str] = set()
    for value in reasons:
        raw = (value or "").strip()
        if not raw or raw == BLANK_REASON_TOKEN:
            key = BLANK_REASON_TOKEN
        else:
            key = raw
        if key not in seen:
            selected.append(key)
            seen.add(key)
    return selected


def default_selected_reasons(available: list[str]) -> list[str]:
    return [key for key in available if not is_default_excluded_reason(key)]


def _month_start(value: dt.date) -> dt.date:
    return value.replace(day=1)


def _last_day_of_month(month_start: dt.date) -> dt.date:
    if month_start.month == 12:
        next_month = dt.date(month_start.year + 1, 1, 1)
    else:
        next_month = dt.date(month_start.year, month_start.month + 1, 1)
    return next_month - dt.timedelta(days=1)


def _aged_days_at_death(bdat: dt.date | None, event_date: dt.date) -> int:
    if bdat is None:
        return 0
    try:
        return max(0, (event_date - bdat).days)
    except (TypeError, ValueError):
        return 0


def value_at_death(
    *,
    lact: int | float | None,
    cbrd: int | float | None,
    gndr: str | None,
    bdat: dt.date | None,
    event_date: dt.date,
) -> tuple[str, str, float]:
    """Return (stock_group, valuation_category, £) using inventory valuation rules."""
    stock_group = stock_group_from_event_fields(lact, cbrd, gndr)
    category = valuation_category_from_stock_group(stock_group)
    aged_days = _aged_days_at_death(bdat, event_date)
    return stock_group, category, float(compute_value(lact, category, aged_days))


def _empty_group_bucket() -> dict[str, float | int]:
    return {"deaths": 0, "cost": 0.0}


def _died_event_clause():
    """All DIED events (including TB/OFS); reason multi-select decides inclusion."""
    return CowEvent.event == "DIED"


def _death_base_query(selected_farms: list[str], *, detail: bool = False):
    columns = [
        CowEvent.event_date,
        CowEvent.farm,
        CowEvent.lact,
        CowEvent.cbrd,
        CowEvent.gndr,
        CowEvent.bdat,
        CowEvent.remark,
        CowEvent.dim,  # needed for DIM / AGED metric filters on the main report
    ]
    if detail:
        columns.extend(
            [
                CowEvent.cow_id,
                CowEvent.etag,
            ]
        )
    return (
        select(*columns)
        .where(_died_event_clause())
        .where(CowEvent.event_date.isnot(None))
        .where(CowEvent.farm.in_(selected_farms))
    )


def _parse_optional_int(value: int | float | str | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _parse_optional_float(value: int | float | str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed:  # NaN
        return None
    return parsed


def normalize_metric_range_filters(
    *,
    age_months_min: int | float | str | None = None,
    age_months_max: int | float | str | None = None,
    lact_min: int | float | str | None = None,
    lact_max: int | float | str | None = None,
    dim_min: int | float | str | None = None,
    dim_max: int | float | str | None = None,
    value_min: int | float | str | None = None,
    value_max: int | float | str | None = None,
) -> dict[str, int | float | None]:
    """Normalize optional min/max metric filters; swap inverted bounds."""
    pairs = {
        "age_months": (
            _parse_optional_int(age_months_min),
            _parse_optional_int(age_months_max),
        ),
        "lact": (_parse_optional_int(lact_min), _parse_optional_int(lact_max)),
        "dim": (_parse_optional_int(dim_min), _parse_optional_int(dim_max)),
        "value": (
            _parse_optional_float(value_min),
            _parse_optional_float(value_max),
        ),
    }
    out: dict[str, int | float | None] = {}
    for key, (lo, hi) in pairs.items():
        if lo is not None and hi is not None and lo > hi:
            lo, hi = hi, lo
        out[f"{key}_min"] = lo
        out[f"{key}_max"] = hi
    return out


def metric_filters_active(filters: dict[str, int | float | None] | None) -> bool:
    if not filters:
        return False
    return any(filters.get(key) is not None for key in filters)


def _in_metric_range(
    value: int | float | None,
    lo: int | float | None,
    hi: int | float | None,
) -> bool:
    if lo is None and hi is None:
        return True
    if value is None:
        return False
    if lo is not None and value < lo:
        return False
    if hi is not None and value > hi:
        return False
    return True


def matches_metric_filters(
    *,
    age_months: int | None,
    lact: int | None,
    dim: int | None,
    value: float | None,
    filters: dict[str, int | float | None] | None,
) -> bool:
    """True when animal metrics fall within optional main-page range filters."""
    if not metric_filters_active(filters):
        return True
    assert filters is not None
    return (
        _in_metric_range(
            age_months, filters.get("age_months_min"), filters.get("age_months_max")
        )
        and _in_metric_range(lact, filters.get("lact_min"), filters.get("lact_max"))
        and _in_metric_range(dim, filters.get("dim_min"), filters.get("dim_max"))
        and _in_metric_range(value, filters.get("value_min"), filters.get("value_max"))
    )


def _resolve_effective_window(
    *,
    bounds_min: dt.date,
    bounds_max: dt.date,
    month_from: dt.date | None,
    month_to: dt.date | None,
    fiscal_year: int | None,
) -> tuple[dt.date, dt.date, dict[str, str]]:
    if fiscal_year is not None:
        slider_min, slider_max = _fiscal_year_calendar_bounds(fiscal_year)
    else:
        slider_min, slider_max = bounds_min, bounds_max

    effective_from = month_from if month_from is not None else slider_min
    effective_to = month_to if month_to is not None else slider_max
    effective_from = max(_month_start(effective_from), _month_start(slider_min), _month_start(bounds_min))
    effective_to = min(
        _last_day_of_month(_month_start(effective_to)),
        slider_max if fiscal_year is not None else bounds_max,
        bounds_max,
    )
    if effective_from > effective_to:
        effective_from, effective_to = (
            _month_start(effective_to),
            _last_day_of_month(_month_start(effective_from)),
        )

    date_bounds = {
        "min": max(_month_start(slider_min), _month_start(bounds_min)).isoformat(),
        "max": min(
            _last_day_of_month(_month_start(slider_max)),
            bounds_max,
        ).isoformat(),
    }
    return effective_from, effective_to, date_bounds


def _resolve_selected_reasons(
    db: Session,
    *,
    selected_farms: list[str],
    requested_reasons: list[str] | None,
    effective_from: dt.date,
    effective_to: dt.date,
    fiscal_year: int | None,
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    available_reasons = _list_reason_keys(
        db,
        selected_farms=selected_farms,
        month_from=effective_from,
        month_to=effective_to,
        fiscal_year=fiscal_year,
    )
    if requested_reasons is None:
        selected_reasons = default_selected_reasons(available_reasons)
    else:
        available_set = set(available_reasons)
        selected_reasons = [key for key in requested_reasons if key in available_set]
    return (
        available_reasons,
        selected_reasons,
        _reason_options_payload(available_reasons, selected_reasons),
    )


def _format_dim(dim: float | int | None) -> int | None:
    if dim is None:
        return None
    try:
        return int(round(float(dim)))
    except (TypeError, ValueError):
        return None


def age_months_from_days(age_days: int | None) -> int | None:
    """Whole months at death (days // 30), same basis as Fallen Stock."""
    if age_days is None or age_days < 0:
        return None
    return age_days // 30


def format_age_total_months(age_days: int | None) -> str:
    """Display age as total months only, e.g. 1y 10m → 22m."""
    months = age_months_from_days(age_days)
    if months is None:
        return "—"
    return f"{months}m"


def _animal_detail_row(
    *,
    event_date: dt.date,
    farm: str,
    lact: int | float | None,
    cbrd: int | float | None,
    gndr: str | None,
    bdat: dt.date | None,
    remark: str | None,
    cow_id: str | None,
    etag: str | None,
    dim: float | int | None,
) -> dict[str, Any]:
    stock_group, _category, value = value_at_death(
        lact=lact,
        cbrd=cbrd,
        gndr=gndr,
        bdat=bdat,
        event_date=event_date,
    )
    if bdat is None:
        age_days: int | None = None
    else:
        raw_days = (event_date - bdat).days
        age_days = raw_days if raw_days >= 0 else None
    age_months = age_months_from_days(age_days)
    reason_key = reason_key_from_remark(remark)
    try:
        lact_int = None if lact is None else int(lact)
    except (TypeError, ValueError):
        lact_int = None
    # Dairy cows: lactation DIM. Youngstock/Beef: AGED (days at death).
    if stock_group == "cows":
        dim_value = _format_dim(dim)
        dim_kind = "dim"
    else:
        dim_value = age_days
        dim_kind = "aged"
    return {
        "cow_id": (cow_id or "").strip() or "—",
        "etag": (etag or "").strip() or "—",
        "farm": farm,
        "event_date": event_date.isoformat(),
        "reason": reason_label(reason_key),
        "reason_key": reason_key,
        "age_days": age_days,
        "age_months": age_months,
        "age": format_age_total_months(age_days),
        "lact": lact_int,
        "dim": dim_value,
        "dim_kind": dim_kind,
        "stock_group": stock_group,
        "value": round(float(value), 0),
    }


def _apply_reason_filter(query, selected_reasons: list[str]):
    if not selected_reasons:
        return query.where(False)
    include_blank = BLANK_REASON_TOKEN in selected_reasons
    named = [key for key in selected_reasons if key != BLANK_REASON_TOKEN]
    conditions = []
    if named:
        conditions.append(CowEvent.remark.in_(named))
    if include_blank:
        conditions.append(
            or_(
                CowEvent.remark.is_(None),
                func.trim(CowEvent.remark) == "",
            )
        )
    if not conditions:
        return query.where(False)
    return query.where(or_(*conditions))


def _date_bounds_for_farms(
    db: Session,
    selected_farms: list[str],
) -> tuple[dt.date, dt.date] | None:
    row = db.execute(
        select(func.min(CowEvent.event_date), func.max(CowEvent.event_date))
        .where(_died_event_clause())
        .where(CowEvent.event_date.isnot(None))
        .where(CowEvent.farm.in_(selected_farms))
    ).one()
    bounds_min, bounds_max = row[0], row[1]
    if bounds_min is None or bounds_max is None:
        return None
    return bounds_min, bounds_max


def _fiscal_year_options_for_farms(db: Session, selected_farms: list[str]) -> list[int]:
    rows = db.execute(
        select(CowEvent.fiscal_year)
        .where(_died_event_clause())
        .where(CowEvent.event_date.isnot(None))
        .where(CowEvent.farm.in_(selected_farms))
        .where(CowEvent.fiscal_year.isnot(None))
        .distinct()
        .order_by(CowEvent.fiscal_year.desc())
    ).all()
    return [int(year) for (year,) in rows if year is not None]


def _list_reason_keys(
    db: Session,
    *,
    selected_farms: list[str],
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
    fiscal_year: int | None = None,
) -> list[str]:
    query = (
        select(CowEvent.remark)
        .where(_died_event_clause())
        .where(CowEvent.event_date.isnot(None))
        .where(CowEvent.farm.in_(selected_farms))
        .distinct()
    )
    if month_from is not None:
        query = query.where(CowEvent.event_date >= month_from)
    if month_to is not None:
        query = query.where(CowEvent.event_date <= month_to)
    if fiscal_year is not None:
        query = query.where(CowEvent.fiscal_year == fiscal_year)

    keys: set[str] = set()
    for (remark,) in db.execute(query).all():
        keys.add(reason_key_from_remark(remark))

    # Stable order: named A–Z, blank last.
    named = sorted((key for key in keys if key != BLANK_REASON_TOKEN), key=str.upper)
    if BLANK_REASON_TOKEN in keys:
        named.append(BLANK_REASON_TOKEN)
    return named


def _reason_options_payload(available: list[str], selected: list[str]) -> list[dict[str, Any]]:
    selected_set = set(selected)
    return [
        {
            "value": key,
            "label": reason_label(key),
            "default_selected": not is_default_excluded_reason(key),
            "selected": key in selected_set,
        }
        for key in available
    ]


def build_mortality_cost_report(
    db: Session,
    *,
    farms: list[str] | None = None,
    stock_groups: list[str] | None = None,
    reasons: list[str] | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
    fiscal_year: int | None = None,
    age_months_min: int | float | str | None = None,
    age_months_max: int | float | str | None = None,
    lact_min: int | float | str | None = None,
    lact_max: int | float | str | None = None,
    dim_min: int | float | str | None = None,
    dim_max: int | float | str | None = None,
    value_min: int | float | str | None = None,
    value_max: int | float | str | None = None,
) -> dict[str, Any]:
    selected_farms = normalize_farms(farms)
    selected_groups = normalize_stock_groups(stock_groups)
    group_set = set(selected_groups)
    requested_reasons = normalize_reason_keys(reasons)
    metric_filters = normalize_metric_range_filters(
        age_months_min=age_months_min,
        age_months_max=age_months_max,
        lact_min=lact_min,
        lact_max=lact_max,
        dim_min=dim_min,
        dim_max=dim_max,
        value_min=value_min,
        value_max=value_max,
    )

    empty: dict[str, Any] = {
        "rows": [],
        "categories": selected_groups,
        "category_labels": {g: CATEGORY_LABELS[g] for g in selected_groups},
        "date_bounds": None,
        "fiscal_year_options": [],
        "selected_fiscal_year": fiscal_year,
        "reason_options": [],
        "selected_reasons": [],
        "metric_filters": metric_filters,
        "totals": {
            "deaths": 0,
            "cost": 0.0,
            "by_category": {g: _empty_group_bucket() for g in selected_groups},
        },
        "methodology": {
            "dairy_cows": METHODOLOGY_SUMMARY["dairy_cows"],
            "beef": METHODOLOGY_SUMMARY["beef"],
            "youngstock": METHODOLOGY_SUMMARY["youngstock"],
            "note": (
                "Cost is the inventory valuation of each animal on the day it died. "
                "Reason filter defaults exclude OFS, TB, Other, and BVD "
                "(tick to include)."
            ),
        },
    }

    if not selected_farms:
        return empty

    bounds = _date_bounds_for_farms(db, selected_farms)
    fiscal_year_options = _fiscal_year_options_for_farms(db, selected_farms)
    empty["fiscal_year_options"] = fiscal_year_options

    if bounds is None:
        return empty

    bounds_min, bounds_max = bounds
    effective_from, effective_to, date_bounds = _resolve_effective_window(
        bounds_min=bounds_min,
        bounds_max=bounds_max,
        month_from=month_from,
        month_to=month_to,
        fiscal_year=fiscal_year,
    )
    empty["date_bounds"] = date_bounds

    _available_reasons, selected_reasons, reason_options = _resolve_selected_reasons(
        db,
        selected_farms=selected_farms,
        requested_reasons=requested_reasons,
        effective_from=effective_from,
        effective_to=effective_to,
        fiscal_year=fiscal_year,
    )
    empty["reason_options"] = reason_options
    empty["selected_reasons"] = selected_reasons

    if not selected_reasons:
        return empty

    query = (
        _death_base_query(selected_farms)
        .where(CowEvent.event_date >= effective_from)
        .where(CowEvent.event_date <= effective_to)
    )
    query = _apply_reason_filter(query, selected_reasons)
    if fiscal_year is not None:
        query = query.where(CowEvent.fiscal_year == fiscal_year)

    # Pivot: month_start → category → {deaths, cost}
    pivot: dict[dt.date, dict[str, dict[str, float | int]]] = {}
    for event_date, _farm, lact, cbrd, gndr, bdat, _remark, dim in db.execute(query).all():
        if event_date is None:
            continue
        metrics = _animal_detail_row(
            event_date=event_date,
            farm=_farm or "",
            lact=lact,
            cbrd=cbrd,
            gndr=gndr,
            bdat=bdat,
            remark=_remark,
            cow_id=None,
            etag=None,
            dim=dim,
        )
        stock_group = metrics["stock_group"]
        if stock_group not in group_set:
            continue
        if not matches_metric_filters(
            age_months=metrics["age_months"],
            lact=metrics["lact"],
            dim=metrics["dim"],
            value=metrics["value"],
            filters=metric_filters,
        ):
            continue
        value = float(metrics["value"])
        month_key = _month_start(event_date)
        month_bucket = pivot.setdefault(
            month_key,
            {g: _empty_group_bucket() for g in selected_groups},
        )
        month_bucket[stock_group]["deaths"] = int(month_bucket[stock_group]["deaths"]) + 1
        month_bucket[stock_group]["cost"] = float(month_bucket[stock_group]["cost"]) + value

    rows: list[dict[str, Any]] = []
    totals_by_cat = {g: _empty_group_bucket() for g in selected_groups}
    total_deaths = 0
    total_cost = 0.0

    for month_start in _iter_month_starts(effective_from, effective_to):
        by_cat = pivot.get(month_start) or {g: _empty_group_bucket() for g in selected_groups}
        month_deaths = 0
        month_cost = 0.0
        categories_payload: dict[str, dict[str, float | int]] = {}
        for group in selected_groups:
            bucket = by_cat.get(group) or _empty_group_bucket()
            deaths = int(bucket["deaths"])
            cost = round(float(bucket["cost"]), 0)
            categories_payload[group] = {"deaths": deaths, "cost": cost}
            month_deaths += deaths
            month_cost += cost
            totals_by_cat[group]["deaths"] = int(totals_by_cat[group]["deaths"]) + deaths
            totals_by_cat[group]["cost"] = float(totals_by_cat[group]["cost"]) + cost
        total_deaths += month_deaths
        total_cost += month_cost
        rows.append(
            {
                "month_start": month_start.isoformat(),
                "event_month": month_start.strftime("%b-%y"),
                "fiscal_year": _fiscal_year_from_date(month_start),
                "categories": categories_payload,
                "deaths": month_deaths,
                "cost": round(month_cost, 0),
            }
        )

    for group in selected_groups:
        totals_by_cat[group]["cost"] = round(float(totals_by_cat[group]["cost"]), 0)

    return {
        "rows": rows,
        "categories": selected_groups,
        "category_labels": {g: CATEGORY_LABELS[g] for g in selected_groups},
        "date_bounds": empty["date_bounds"],
        "fiscal_year_options": fiscal_year_options,
        "selected_fiscal_year": fiscal_year,
        "reason_options": empty["reason_options"],
        "selected_reasons": selected_reasons,
        "metric_filters": metric_filters,
        "totals": {
            "deaths": total_deaths,
            "cost": round(total_cost, 0),
            "by_category": totals_by_cat,
        },
        "methodology": empty["methodology"],
    }


def list_mortality_line_detail(
    db: Session,
    *,
    month_start: dt.date,
    stock_group: str,
    farms: list[str] | None = None,
    reasons: list[str] | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
    fiscal_year: int | None = None,
    age_months_min: int | float | str | None = None,
    age_months_max: int | float | str | None = None,
    lact_min: int | float | str | None = None,
    lact_max: int | float | str | None = None,
    dim_min: int | float | str | None = None,
    dim_max: int | float | str | None = None,
    value_min: int | float | str | None = None,
    value_max: int | float | str | None = None,
) -> dict[str, Any]:
    """Animals contributing to one month × category cell under current filters."""
    selected_farms = normalize_farms(farms)
    selected_groups = normalize_stock_groups([stock_group])
    target_group = selected_groups[0]
    requested_reasons = normalize_reason_keys(reasons)
    metric_filters = normalize_metric_range_filters(
        age_months_min=age_months_min,
        age_months_max=age_months_max,
        lact_min=lact_min,
        lact_max=lact_max,
        dim_min=dim_min,
        dim_max=dim_max,
        value_min=value_min,
        value_max=value_max,
    )
    month_key = _month_start(month_start)
    month_end = _last_day_of_month(month_key)
    event_month = month_key.strftime("%b-%y")
    category_label = CATEGORY_LABELS[target_group]

    empty: dict[str, Any] = {
        "month_start": month_key.isoformat(),
        "event_month": event_month,
        "stock_group": target_group,
        "category_label": category_label,
        "animals": [],
        "deaths": 0,
        "cost": 0.0,
        "selected_reasons": [],
        "metric_filters": metric_filters,
    }

    if not selected_farms:
        return empty

    bounds = _date_bounds_for_farms(db, selected_farms)
    if bounds is None:
        return empty

    bounds_min, bounds_max = bounds
    effective_from, effective_to, _date_bounds = _resolve_effective_window(
        bounds_min=bounds_min,
        bounds_max=bounds_max,
        month_from=month_from,
        month_to=month_to,
        fiscal_year=fiscal_year,
    )

    # Clip the requested month to the active filter window.
    range_from = max(month_key, effective_from)
    range_to = min(month_end, effective_to)
    if range_from > range_to:
        return empty

    _available_reasons, selected_reasons, _reason_options = _resolve_selected_reasons(
        db,
        selected_farms=selected_farms,
        requested_reasons=requested_reasons,
        effective_from=effective_from,
        effective_to=effective_to,
        fiscal_year=fiscal_year,
    )
    empty["selected_reasons"] = selected_reasons
    if not selected_reasons:
        return empty

    query = (
        _death_base_query(selected_farms, detail=True)
        .where(CowEvent.event_date >= range_from)
        .where(CowEvent.event_date <= range_to)
    )
    query = _apply_reason_filter(query, selected_reasons)
    if fiscal_year is not None:
        query = query.where(CowEvent.fiscal_year == fiscal_year)
    query = query.order_by(CowEvent.event_date.asc(), CowEvent.cow_id.asc())

    animals: list[dict[str, Any]] = []
    total_cost = 0.0
    for (
        event_date,
        farm,
        lact,
        cbrd,
        gndr,
        bdat,
        remark,
        dim,
        cow_id,
        etag,
    ) in db.execute(query).all():
        if event_date is None:
            continue
        row = _animal_detail_row(
            event_date=event_date,
            farm=farm,
            lact=lact,
            cbrd=cbrd,
            gndr=gndr,
            bdat=bdat,
            remark=remark,
            cow_id=cow_id,
            etag=etag,
            dim=dim,
        )
        if row["stock_group"] != target_group:
            continue
        if not matches_metric_filters(
            age_months=row["age_months"],
            lact=row["lact"],
            dim=row["dim"],
            value=row["value"],
            filters=metric_filters,
        ):
            continue
        animals.append(row)
        total_cost += float(row["value"])

    return {
        "month_start": month_key.isoformat(),
        "event_month": event_month,
        "stock_group": target_group,
        "category_label": category_label,
        "animals": animals,
        "deaths": len(animals),
        "cost": round(total_cost, 0),
        "selected_reasons": selected_reasons,
        "metric_filters": metric_filters,
    }
