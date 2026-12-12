"""Mortality cost report for Office Admin — value of animals on the day they died."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import STOCK_GROUP_OPTIONS, CowEvent
from app.services.events_common import (
    _fiscal_year_calendar_bounds,
    _fiscal_year_from_date,
    _iter_month_starts,
    death_report_event_clause,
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


def _death_base_query(selected_farms: list[str]):
    return (
        select(
            CowEvent.event_date,
            CowEvent.farm,
            CowEvent.lact,
            CowEvent.cbrd,
            CowEvent.gndr,
            CowEvent.bdat,
        )
        .where(death_report_event_clause())
        .where(CowEvent.event_date.isnot(None))
        .where(CowEvent.farm.in_(selected_farms))
    )


def _date_bounds_for_farms(
    db: Session,
    selected_farms: list[str],
) -> tuple[dt.date, dt.date] | None:
    row = db.execute(
        select(func.min(CowEvent.event_date), func.max(CowEvent.event_date))
        .where(death_report_event_clause())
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
        .where(death_report_event_clause())
        .where(CowEvent.event_date.isnot(None))
        .where(CowEvent.farm.in_(selected_farms))
        .where(CowEvent.fiscal_year.isnot(None))
        .distinct()
        .order_by(CowEvent.fiscal_year.desc())
    ).all()
    return [int(year) for (year,) in rows if year is not None]


def build_mortality_cost_report(
    db: Session,
    *,
    farms: list[str] | None = None,
    stock_groups: list[str] | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
    fiscal_year: int | None = None,
) -> dict[str, Any]:
    selected_farms = normalize_farms(farms)
    selected_groups = normalize_stock_groups(stock_groups)
    group_set = set(selected_groups)

    empty: dict[str, Any] = {
        "rows": [],
        "categories": selected_groups,
        "category_labels": {g: CATEGORY_LABELS[g] for g in selected_groups},
        "date_bounds": None,
        "fiscal_year_options": [],
        "selected_fiscal_year": fiscal_year,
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
                "Cost is the inventory valuation of each animal on the day it died "
                "(true DIED events; TB/OFS counted as sales elsewhere)."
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

    empty["date_bounds"] = {
        "min": max(_month_start(slider_min), _month_start(bounds_min)).isoformat(),
        "max": min(
            _last_day_of_month(_month_start(slider_max)),
            bounds_max,
        ).isoformat(),
    }

    query = (
        _death_base_query(selected_farms)
        .where(CowEvent.event_date >= effective_from)
        .where(CowEvent.event_date <= effective_to)
    )
    if fiscal_year is not None:
        query = query.where(CowEvent.fiscal_year == fiscal_year)

    # Pivot: month_start → category → {deaths, cost}
    pivot: dict[dt.date, dict[str, dict[str, float | int]]] = {}
    for event_date, _farm, lact, cbrd, gndr, bdat in db.execute(query).all():
        if event_date is None:
            continue
        stock_group, _category, value = value_at_death(
            lact=lact,
            cbrd=cbrd,
            gndr=gndr,
            bdat=bdat,
            event_date=event_date,
        )
        if stock_group not in group_set:
            continue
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
        "totals": {
            "deaths": total_deaths,
            "cost": round(total_cost, 0),
            "by_category": totals_by_cat,
        },
        "methodology": empty["methodology"],
    }
