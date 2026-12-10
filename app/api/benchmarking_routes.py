"""Benchmarking API routes."""

from __future__ import annotations

import datetime as dt
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth.deps import require_action, require_page
from app.auth.permissions import ACTION_BENCHMARKING_EDIT, PAGE_BENCHMARKING
from app.db import get_db
from app.models import User
from app.services.benchmarking import (
    add_forecast_fiscal_year,
    available_fiscal_years,
    list_forecasts,
    list_metric_definitions,
    parse_fiscal_year_filter,
    ration_month_range,
    save_forecasts,
)
from app.services.benchmarking_farm_rations import (
    create_farm_ration,
    deactivate_farm_ration,
    get_farm_ration_workbook,
    get_ration_cost_comparison,
    normalize_farm_code,
    save_farm_ration_inclusions,
    update_farm_ration,
)
from app.services.benchmarking_rations import (
    create_ingredient,
    deactivate_ingredient,
    list_ingredient_categories,
    list_ingredient_costs,
    list_ingredients,
    save_ingredient_costs,
    update_ingredient,
)
from app.services.cash_requirements import (
    XLSX_CONTENT_TYPE,
    build_cash_requirements_report,
    build_cash_requirements_xlsx,
    cash_requirements_xlsx_filename,
)
from app.services.cropping_forecasts import (
    create_crop_type,
    deactivate_crop_type,
    get_cost_month_allocation,
    get_cropping_forecast,
    list_cropping_forecasts,
    save_cost_month_allocation,
    save_cropping_forecast,
    update_crop_type,
)
from app.services.feed_purchase_forecasts import build_feed_purchase_forecasts_report
from app.services.events_common import _fiscal_year_from_date
from app.services.financial_autorefresh import (
    LIVESTOCK_PREFIXES,
    SOURCE_PREFIXES,
    exclusive_refill,
    schedule_financial_refresh,
)
from app.services.financial_data_sources import list_financial_data_sources
from app.services.financial_forecast_autofill import (
    fill_financial_forecasts_from_data_sources,
    refresh_milk_sales_financial_forecasts,
)
from app.services.financial_forecasts import (
    add_financial_option,
    create_financial_mapping,
    delete_financial_mapping,
    delete_financial_option,
    list_band_definitions,
    list_financial_forecasts,
    list_financial_mappings,
    list_financial_options,
    prior_year_budget_for_mapping,
    save_financial_forecasts,
    update_financial_mapping,
    update_financial_option,
)
from app.services.hp_schedules import (
    build_hp_payment_chart,
    create_hp_schedule,
    deactivate_hp_schedule,
    list_hp_schedules,
    update_hp_schedule,
)
from app.services.milk_sales_forecasts import build_milk_sales_forecasts_report
from app.services.rental_agreements import (
    build_rental_agreements_report,
    build_rental_payment_chart,
    create_rental_agreement,
    deactivate_rental_agreement,
    save_rental_payments,
    update_rental_agreement,
)
from app.services.standing_orders import (
    build_standing_order_payment_chart,
    create_standing_order,
    deactivate_standing_order,
    list_standing_orders,
    update_standing_order,
)
from app.services.stock_sales_purchases_forecasts import (
    build_stock_sales_purchases_forecasts_report,
)
from app.services.stock_forecasts import (
    build_stock_forecasts_page_report,
    build_stock_forecasts_report,
)
from app.services.stock_valuation_forecasts import build_stock_valuation_forecasts_report

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/benchmarking")


class ForecastRowBody(BaseModel):
    forecast_month: dt.date
    farm: str
    quantity: float | None = None
    unit_price: float | None = None
    births: float | None = None


class SaveForecastsBody(BaseModel):
    fiscal_year: int | str
    month_from: dt.date | None = None
    month_to: dt.date | None = None
    metric: str
    rows: list[ForecastRowBody] = Field(default_factory=list)


@router.get("/forecasts/metrics")
def api_benchmarking_metrics(
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"metrics": list_metric_definitions()}


@router.get("/forecasts")
def api_list_forecasts(
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return list_forecasts(
        db, fiscal_year=year, month_from=range_from, month_to=range_to
    )


@router.put("/forecasts")
def api_save_forecasts(
    body: SaveForecastsBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    year, range_from, range_to = _resolve_ration_period(
        body.fiscal_year, body.month_from, body.month_to
    )
    try:
        saved = save_forecasts(
            db,
            fiscal_year=year,
            month_from=range_from,
            month_to=range_to,
            metric=body.metric,
            rows=[row.model_dump() for row in body.rows],
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if body.metric in ("milk_price", "milk_yield"):
        try:
            with exclusive_refill(db):
                refresh_milk_sales_financial_forecasts(
                    db,
                    fiscal_year=year,
                    month_from=range_from,
                    month_to=range_to,
                    user_id=user.id,
                )
        except Exception:
            db.rollback()
    else:
        # Head counts roll forward month to month, so later budget years move too.
        _queue_budget_refresh(
            LIVESTOCK_PREFIXES,
            fiscal_years=_affected_fiscal_years(
                year, range_from, range_to, db=db, include_later=True
            ),
            user_id=user.id,
            db=db,
        )
    return saved


class CreateIngredientBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    category: str


class UpdateIngredientBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    category: str


class IngredientCostRowBody(BaseModel):
    cost_month: dt.date
    ingredient_id: int
    cost: float | None = None


class SaveIngredientCostsBody(BaseModel):
    fiscal_year: int | str
    month_from: dt.date | None = None
    month_to: dt.date | None = None
    rows: list[IngredientCostRowBody] = Field(default_factory=list)


@router.get("/rations/categories")
def api_ration_categories(
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"categories": list_ingredient_categories()}


@router.get("/rations/ingredients")
def api_list_ration_ingredients(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"ingredients": list_ingredients(db)}


@router.post("/rations/ingredients")
def api_create_ration_ingredient(
    body: CreateIngredientBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        ingredient = create_ingredient(
            db,
            name=body.name,
            category=body.category,
            user_id=user.id,
        )
        return {"ingredient": ingredient}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/rations/ingredients/{ingredient_id}")
def api_update_ration_ingredient(
    ingredient_id: int,
    body: UpdateIngredientBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        ingredient = update_ingredient(
            db,
            ingredient_id=ingredient_id,
            name=body.name,
            category=body.category,
        )
        _queue_budget_refresh(("feed_purchases",), user_id=user.id, db=db)
        return {"ingredient": ingredient}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/rations/ingredients/{ingredient_id}")
def api_deactivate_ration_ingredient(
    ingredient_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        deactivate_ingredient(db, ingredient_id=ingredient_id)
        _queue_budget_refresh(("feed_purchases",), user_id=user.id, db=db)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/rations/ingredient-costs")
def api_list_ingredient_costs(
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return list_ingredient_costs(
        db, fiscal_year=year, month_from=range_from, month_to=range_to
    )


@router.put("/rations/ingredient-costs")
def api_save_ingredient_costs(
    body: SaveIngredientCostsBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    year, range_from, range_to = _resolve_ration_period(
        body.fiscal_year, body.month_from, body.month_to
    )
    saved = save_ingredient_costs(
        db,
        fiscal_year=year,
        month_from=range_from,
        month_to=range_to,
        rows=[row.model_dump() for row in body.rows],
        user_id=user.id,
    )
    _queue_budget_refresh(
        ("feed_purchases",),
        fiscal_years=_affected_fiscal_years(year, range_from, range_to, db=db),
        user_id=user.id,
        db=db,
    )
    return saved


class FarmRationBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    ingredient_ids: list[int] = Field(min_length=1)


class FarmRationInclusionRowBody(BaseModel):
    inclusion_month: dt.date
    ingredient_id: int
    kg_per_head: float | None = None


class SaveFarmRationInclusionsBody(BaseModel):
    fiscal_year: int | str
    month_from: dt.date | None = None
    month_to: dt.date | None = None
    rows: list[FarmRationInclusionRowBody] = Field(default_factory=list)


def _validate_farm_slug(farm: str) -> str:
    try:
        return normalize_farm_code(farm)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _resolve_ration_period(
    fiscal_year: str | int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
    db: Session | None = None,
) -> tuple[int | None, dt.date | None, dt.date | None]:
    years = available_fiscal_years(db)
    year, any_year = parse_fiscal_year_filter(fiscal_year)
    if any_year:
        return None, month_from, month_to
    if year is None:
        if fiscal_year not in (None, ""):
            raise HTTPException(
                status_code=400,
                detail=f"fiscal_year must be any or one of {years}",
            )
        year = years[0]
    if year not in years:
        raise HTTPException(
            status_code=400,
            detail=f"fiscal_year must be any or one of {years}",
        )
    return year, None, None


def _affected_fiscal_years(
    year: int | None,
    month_from: dt.date | None,
    month_to: dt.date | None,
    *,
    db: Session | None = None,
    include_later: bool = False,
) -> list[int]:
    """Budget years touched by a save (``year`` or an Any-range of months)."""
    options = available_fiscal_years(db)
    if year is not None:
        touched = {year}
    elif month_from is not None or month_to is not None:
        months = ration_month_range(
            fiscal_year=None, month_from=month_from, month_to=month_to, db=db
        )
        touched = {_fiscal_year_from_date(month) for month in months}
    else:
        return list(options)
    if include_later and touched:
        earliest = min(touched)
        touched.update(fy for fy in options if fy >= earliest)
    return sorted(fy for fy in touched if fy in options)


def _queue_budget_refresh(
    prefixes: tuple[str, ...] | list[str],
    *,
    fiscal_years: list[int] | None = None,
    farms: list[str] | None = None,
    user_id: int | None = None,
    db: Session | None = None,
) -> None:
    """Refill linked Monthly Budget rows in the background after an upstream save."""
    try:
        years = fiscal_years if fiscal_years is not None else available_fiscal_years(db)
        schedule_financial_refresh(
            fiscal_years=years, prefixes=prefixes, farms=farms, user_id=user_id
        )
    except Exception:
        logger.exception("Could not queue financial auto-refresh for %s", prefixes)


def _queue_mapping_refresh(
    data_sources: list[str], *, user_id: int | None, db: Session
) -> None:
    prefixes = {key.split(".", 1)[0] for key in data_sources if "." in key}
    if prefixes:
        _queue_budget_refresh(sorted(prefixes), user_id=user_id, db=db)


class AddFiscalYearBody(BaseModel):
    fiscal_year: int | None = None


@router.get("/fiscal-years")
def api_list_fiscal_years(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"fiscal_year_options": available_fiscal_years(db)}


@router.post("/fiscal-years")
def api_add_fiscal_year(
    body: AddFiscalYearBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    previous = set(available_fiscal_years(db))
    try:
        result = add_forecast_fiscal_year(db, body.fiscal_year, user_id=user.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    new_years = [fy for fy in result.get("fiscal_year_options", []) if fy not in previous]
    if new_years:
        _queue_budget_refresh(
            sorted(SOURCE_PREFIXES), fiscal_years=new_years, user_id=user.id, db=db
        )
    return result


@router.get("/rations/farms/{farm}")
def api_get_farm_rations(
    farm: str,
    fiscal_year: str | None = Query(None),
    ration_id: int | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    _validate_farm_slug(farm)
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return get_farm_ration_workbook(
        db,
        farm=farm,
        fiscal_year=year,
        ration_id=ration_id,
        month_from=range_from,
        month_to=range_to,
    )


@router.post("/rations/farms/{farm}")
def api_create_farm_ration(
    farm: str,
    body: FarmRationBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    farm_code = _validate_farm_slug(farm)
    try:
        ration = create_farm_ration(
            db,
            farm=farm,
            name=body.name,
            ingredient_ids=body.ingredient_ids,
            user_id=user.id,
        )
        _queue_budget_refresh(
            ("feed_purchases",), farms=[farm_code], user_id=user.id, db=db
        )
        return {"ration": ration}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/rations/farms/{farm}/{ration_id}")
def api_update_farm_ration(
    farm: str,
    ration_id: int,
    body: FarmRationBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    farm_code = _validate_farm_slug(farm)
    try:
        ration = update_farm_ration(
            db,
            ration_id=ration_id,
            farm=farm,
            name=body.name,
            ingredient_ids=body.ingredient_ids,
        )
        _queue_budget_refresh(
            ("feed_purchases",), farms=[farm_code], user_id=user.id, db=db
        )
        return {"ration": ration}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/rations/farms/{farm}/{ration_id}")
def api_deactivate_farm_ration(
    farm: str,
    ration_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    farm_code = _validate_farm_slug(farm)
    try:
        deactivate_farm_ration(db, ration_id=ration_id, farm=farm)
        _queue_budget_refresh(
            ("feed_purchases",), farms=[farm_code], user_id=user.id, db=db
        )
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/rations/farms/{farm}/{ration_id}/inclusions")
def api_save_farm_ration_inclusions(
    farm: str,
    ration_id: int,
    body: SaveFarmRationInclusionsBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    farm_code = _validate_farm_slug(farm)
    year, range_from, range_to = _resolve_ration_period(
        body.fiscal_year, body.month_from, body.month_to
    )
    try:
        saved = save_farm_ration_inclusions(
            db,
            farm=farm,
            ration_id=ration_id,
            fiscal_year=year,
            month_from=range_from,
            month_to=range_to,
            rows=[row.model_dump() for row in body.rows],
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _queue_budget_refresh(
        ("feed_purchases",),
        fiscal_years=_affected_fiscal_years(year, range_from, range_to, db=db),
        farms=[farm_code],
        user_id=user.id,
        db=db,
    )
    return saved


@router.get("/rations/cost-comparison")
def api_ration_cost_comparison(
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return get_ration_cost_comparison(
        db, fiscal_year=year, month_from=range_from, month_to=range_to
    )


@router.get("/stock-forecasts-page")
def api_stock_forecasts_page(
    farm: list[str] | None = Query(None),
    stock_group: str = Query("cows", pattern="^(cows|youngstock|beef)$"),
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return build_stock_forecasts_page_report(
        db,
        farms=farm,
        stock_group=stock_group,
        fiscal_year=year,
        month_from=range_from,
        month_to=range_to,
    )


@router.get("/stock-forecasts")
def api_stock_forecasts(
    farm: list[str] | None = Query(None),
    stock_group: str = Query("cows", pattern="^(cows|youngstock|beef)$"),
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return build_stock_forecasts_report(
        db,
        farms=farm,
        stock_group=stock_group,
        fiscal_year=year,
        month_from=range_from,
        month_to=range_to,
    )


@router.get("/stock-valuation-forecasts")
def api_stock_valuation_forecasts(
    farm: list[str] | None = Query(None),
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return build_stock_valuation_forecasts_report(
        db,
        farms=farm,
        fiscal_year=year,
        month_from=range_from,
        month_to=range_to,
    )


@router.get("/feed-purchase-forecasts")
def api_feed_purchase_forecasts(
    fiscal_year: int | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    years = available_fiscal_years(db)
    year = fiscal_year if fiscal_year is not None else years[0]
    if year not in years:
        raise HTTPException(
            status_code=400,
            detail=f"fiscal_year must be one of {years}",
        )
    return build_feed_purchase_forecasts_report(db, fiscal_year=year)


@router.get("/milk-sales-forecasts")
def api_milk_sales_forecasts(
    fiscal_year: int | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    years = available_fiscal_years(db)
    year = fiscal_year if fiscal_year is not None else years[0]
    if year not in years:
        raise HTTPException(
            status_code=400,
            detail=f"fiscal_year must be one of {years}",
        )
    return build_milk_sales_forecasts_report(db, fiscal_year=year)


@router.get("/stock-sales-purchases-forecasts")
def api_stock_sales_purchases_forecasts(
    fiscal_year: int | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    years = available_fiscal_years(db)
    year = fiscal_year if fiscal_year is not None else years[0]
    if year not in years:
        raise HTTPException(
            status_code=400,
            detail=f"fiscal_year must be one of {years}",
        )
    return build_stock_sales_purchases_forecasts_report(db, fiscal_year=year)


class FinancialOptionBody(BaseModel):
    option_type: str
    value: str = Field(min_length=1, max_length=255)


class FinancialOptionUpdateBody(BaseModel):
    value: str = Field(min_length=1, max_length=255)


class FinancialMappingBody(BaseModel):
    heading: str = Field(min_length=1, max_length=255)
    item_type: str = Field(min_length=1, max_length=64)
    band: str = Field(min_length=1, max_length=128)
    group: str = Field(min_length=1, max_length=128)
    data_sources: list[str] = Field(default_factory=list)


class FinancialForecastRowBody(BaseModel):
    mapping_id: int
    forecast_month: dt.date
    CM: float | None = None
    GAD: float | None = None


class SaveFinancialForecastsBody(BaseModel):
    fiscal_year: int | str
    month_from: dt.date | None = None
    month_to: dt.date | None = None
    band_id: str
    rows: list[FinancialForecastRowBody] = Field(default_factory=list)


class FillFinancialForecastsBody(BaseModel):
    fiscal_year: int | str | None = None
    month_from: dt.date | None = None
    month_to: dt.date | None = None
    farms: list[str] = Field(default_factory=list)
    fill_mode: str = "replace"
    source_prefixes: list[str] = Field(default_factory=list)
    all_budget_years: bool = False


@router.get("/financial-forecasts/options")
def api_financial_forecast_options(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return list_financial_options(db)


@router.post("/financial-forecasts/options")
def api_add_financial_forecast_option(
    body: FinancialOptionBody,
    db: Session = Depends(get_db),
    _: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        option = add_financial_option(db, body.option_type, body.value)
        return {"id": option.id, "option_type": option.option_type, "value": option.value}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/financial-forecasts/options/{option_id}")
def api_update_financial_forecast_option(
    option_id: int,
    body: FinancialOptionUpdateBody,
    db: Session = Depends(get_db),
    _: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        option = update_financial_option(db, option_id, body.value)
        return {"id": option.id, "option_type": option.option_type, "value": option.value}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/financial-forecasts/options/{option_id}")
def api_delete_financial_forecast_option(
    option_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        delete_financial_option(db, option_id)
        return {"deleted": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/financial-forecasts/data-sources")
def api_financial_forecast_data_sources(
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return list_financial_data_sources()


@router.get("/financial-forecasts/mappings")
def api_financial_forecast_mappings(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"items": list_financial_mappings(db)}


@router.post("/financial-forecasts/mappings")
def api_create_financial_forecast_mapping(
    body: FinancialMappingBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        mapping = create_financial_mapping(
            db,
            heading=body.heading,
            item_type=body.item_type,
            band=body.band,
            group=body.group,
            data_sources=body.data_sources,
        )
        _queue_mapping_refresh(body.data_sources, user_id=user.id, db=db)
        return {
            "id": mapping.id,
            "heading": mapping.heading,
            "item_type": mapping.item_type,
            "band": mapping.band,
            "group": mapping.group,
            "data_sources": body.data_sources,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - surface DB/schema errors as JSON
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not save mapping: {exc}") from exc


@router.put("/financial-forecasts/mappings/{mapping_id}")
def api_update_financial_forecast_mapping(
    mapping_id: int,
    body: FinancialMappingBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        mapping = update_financial_mapping(
            db,
            mapping_id,
            heading=body.heading,
            item_type=body.item_type,
            band=body.band,
            group=body.group,
            data_sources=body.data_sources,
        )
        _queue_mapping_refresh(body.data_sources, user_id=user.id, db=db)
        sources = list_financial_mappings(db)
        row = next((item for item in sources if item["id"] == mapping.id), None)
        return {
            "id": mapping.id,
            "heading": mapping.heading,
            "item_type": mapping.item_type,
            "band": mapping.band,
            "group": mapping.group,
            "data_sources": row["data_sources"] if row else body.data_sources,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - surface DB/schema errors as JSON
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Could not save mapping: {exc}") from exc


@router.delete("/financial-forecasts/mappings/{mapping_id}")
def api_delete_financial_forecast_mapping(
    mapping_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        delete_financial_mapping(db, mapping_id)
        return {"deleted": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/financial-forecasts/bands")
def api_financial_forecast_bands(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"bands": list_band_definitions(db)}


@router.get("/financial-forecasts/prior-year")
def api_financial_forecasts_prior_year(
    mapping_id: int = Query(...),
    farm: str = Query(...),
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    try:
        return prior_year_budget_for_mapping(
            db,
            mapping_id=mapping_id,
            farm=farm,
            fiscal_year=year,
            month_from=range_from,
            month_to=range_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/financial-forecasts")
def api_list_financial_forecasts(
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    return list_financial_forecasts(
        db, fiscal_year=year, month_from=range_from, month_to=range_to
    )


@router.post("/financial-forecasts/fill-from-sources")
def api_fill_financial_forecasts_from_sources(
    body: FillFinancialForecastsBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    if body.all_budget_years:
        year, range_from, range_to = None, None, None
    else:
        year, range_from, range_to = _resolve_ration_period(
            body.fiscal_year, body.month_from, body.month_to
        )
    try:
        with exclusive_refill(db):
            return fill_financial_forecasts_from_data_sources(
                db,
                fiscal_year=year,
                month_from=range_from,
                month_to=range_to,
                farms=None if body.all_budget_years else (body.farms or None),
                fill_mode=body.fill_mode,
                user_id=user.id,
                source_prefixes=(
                    tuple(body.source_prefixes) if body.source_prefixes else None
                ),
                all_budget_years=body.all_budget_years,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not refresh from data sources: {exc}",
        ) from exc


@router.put("/financial-forecasts")
def api_save_financial_forecasts(
    body: SaveFinancialForecastsBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    year, range_from, range_to = _resolve_ration_period(
        body.fiscal_year, body.month_from, body.month_to
    )
    try:
        return save_financial_forecasts(
            db,
            fiscal_year=year,
            month_from=range_from,
            month_to=range_to,
            band_id=body.band_id,
            rows=[row.model_dump() for row in body.rows],
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class HpScheduleBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    business: str = Field(default="CM", min_length=1, max_length=8)
    description: str = Field(default="", max_length=255)
    monthly_capital: float = Field(ge=0)
    monthly_interest: float = Field(ge=0)
    months: int = Field(ge=1, le=600)
    payment_day: int = Field(ge=1, le=31)
    start_month: dt.date


@router.get("/hp-schedules")
def api_list_hp_schedules(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"schedules": list_hp_schedules(db)}


@router.get("/hp-schedules/payment-chart")
def api_hp_payment_chart(
    business: str | None = Query(None),
    from_month: dt.date | None = Query(None),
    to_month: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        return build_hp_payment_chart(
            db,
            business=business,
            from_month=from_month,
            to_month=to_month,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/hp-schedules")
def api_create_hp_schedule(
    body: HpScheduleBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        result = {
            "schedule": create_hp_schedule(
                db,
                name=body.name,
                business=body.business,
                description=body.description,
                monthly_capital=body.monthly_capital,
                monthly_interest=body.monthly_interest,
                months=body.months,
                payment_day=body.payment_day,
                start_month=body.start_month,
                user_id=user.id,
            )
        }
        _queue_budget_refresh(("hp_schedules",), user_id=user.id, db=db)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/hp-schedules/{schedule_id}")
def api_update_hp_schedule(
    schedule_id: int,
    body: HpScheduleBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        result = {
            "schedule": update_hp_schedule(
                db,
                schedule_id=schedule_id,
                name=body.name,
                business=body.business,
                description=body.description,
                monthly_capital=body.monthly_capital,
                monthly_interest=body.monthly_interest,
                months=body.months,
                payment_day=body.payment_day,
                start_month=body.start_month,
                user_id=user.id,
            )
        }
        _queue_budget_refresh(("hp_schedules",), user_id=user.id, db=db)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/hp-schedules/{schedule_id}")
def api_deactivate_hp_schedule(
    schedule_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        deactivate_hp_schedule(db, schedule_id=schedule_id)
        _queue_budget_refresh(("hp_schedules",), user_id=user.id, db=db)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class StandingOrderBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    business: str = Field(default="CM", min_length=1, max_length=8)
    description: str = Field(default="", max_length=255)
    amount: float = Field(ge=0)
    months: int = Field(ge=1, le=600)
    frequency: str = Field(default="monthly")
    interval_days: int | None = None
    payment_day: int = Field(ge=1, le=31)
    start_month: dt.date


@router.get("/standing-orders")
def api_list_standing_orders(
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    return {"orders": list_standing_orders(db)}


@router.get("/standing-orders/payment-chart")
def api_standing_order_payment_chart(
    business: str | None = Query(None),
    from_month: dt.date | None = Query(None),
    to_month: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        return build_standing_order_payment_chart(
            db,
            business=business,
            from_month=from_month,
            to_month=to_month,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/standing-orders")
def api_create_standing_order(
    body: StandingOrderBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        return {
            "order": create_standing_order(
                db,
                name=body.name,
                business=body.business,
                description=body.description,
                amount=body.amount,
                months=body.months,
                frequency=body.frequency,
                interval_days=body.interval_days,
                payment_day=body.payment_day,
                start_month=body.start_month,
                user_id=user.id,
            )
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/standing-orders/{order_id}")
def api_update_standing_order(
    order_id: int,
    body: StandingOrderBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        return {
            "order": update_standing_order(
                db,
                order_id=order_id,
                name=body.name,
                business=body.business,
                description=body.description,
                amount=body.amount,
                months=body.months,
                frequency=body.frequency,
                interval_days=body.interval_days,
                payment_day=body.payment_day,
                start_month=body.start_month,
                user_id=user.id,
            )
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/standing-orders/{order_id}")
def api_deactivate_standing_order(
    order_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        deactivate_standing_order(db, order_id=order_id)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class RentalAgreementBody(BaseModel):
    business: str = Field(default="CM", min_length=1, max_length=8)
    farm_name: str = Field(min_length=1, max_length=128)
    farm_size: float = Field(ge=0)
    payment_day: int = Field(default=1, ge=1, le=31)


class RentalPaymentRowBody(BaseModel):
    agreement_id: int
    payment_month: dt.date
    amount: float | None = None


class SaveRentalPaymentsBody(BaseModel):
    fiscal_year: int | str
    month_from: dt.date | None = None
    month_to: dt.date | None = None
    rows: list[RentalPaymentRowBody] = Field(default_factory=list)


@router.get("/rental-agreements")
def api_rental_agreements_report(
    fiscal_year: str | None = Query(None),
    month_from: dt.date | None = Query(None),
    month_to: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    year, range_from, range_to = _resolve_ration_period(
        fiscal_year, month_from, month_to
    )
    try:
        return build_rental_agreements_report(
            db, fiscal_year=year, month_from=range_from, month_to=range_to
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/rental-agreements/payment-chart")
def api_rental_payment_chart(
    business: str | None = Query(None),
    from_month: dt.date | None = Query(None),
    to_month: dt.date | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        return build_rental_payment_chart(
            db,
            business=business,
            from_month=from_month,
            to_month=to_month,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/rental-agreements")
def api_create_rental_agreement(
    body: RentalAgreementBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        result = {
            "agreement": create_rental_agreement(
                db,
                business=body.business,
                farm_name=body.farm_name,
                farm_size=body.farm_size,
                payment_day=body.payment_day,
                user_id=user.id,
            )
        }
        _queue_budget_refresh(("rents",), user_id=user.id, db=db)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/rental-agreements/payments")
def api_save_rental_payments(
    body: SaveRentalPaymentsBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        year, range_from, range_to = _resolve_ration_period(
            body.fiscal_year, body.month_from, body.month_to
        )
        saved = save_rental_payments(
            db,
            fiscal_year=year,
            month_from=range_from,
            month_to=range_to,
            rows=[row.model_dump() for row in body.rows],
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _queue_budget_refresh(
        ("rents",),
        fiscal_years=_affected_fiscal_years(year, range_from, range_to, db=db),
        user_id=user.id,
        db=db,
    )
    return saved


@router.put("/rental-agreements/{agreement_id}")
def api_update_rental_agreement(
    agreement_id: int,
    body: RentalAgreementBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        result = {
            "agreement": update_rental_agreement(
                db,
                agreement_id=agreement_id,
                business=body.business,
                farm_name=body.farm_name,
                farm_size=body.farm_size,
                payment_day=body.payment_day,
                user_id=user.id,
            )
        }
        _queue_budget_refresh(("rents",), user_id=user.id, db=db)
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/rental-agreements/{agreement_id}")
def api_deactivate_rental_agreement(
    agreement_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        deactivate_rental_agreement(db, agreement_id=agreement_id)
        _queue_budget_refresh(("rents",), user_id=user.id, db=db)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class CreateCropTypeBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    is_perennial: bool = False


class UpdateCropTypeBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    is_perennial: bool = False


class CroppingForecastRowBody(BaseModel):
    crop_type_id: int
    acres: float | None = None
    cut_percentages: list[float] | None = None
    expected_dm_tonnes: float | None = None
    chemical_cost_per_acre: float | None = None
    fertiliser_cost_per_acre: float | None = None
    seed_cost_per_acre: float | None = None
    sundries_cost_per_acre: float | None = None
    harvest_cost_per_acre: float | None = None


class SaveCroppingForecastBody(BaseModel):
    fiscal_year: int
    farm: str
    rows: list[CroppingForecastRowBody] = Field(default_factory=list)


class SaveCroppingCostMonthAllocationBody(BaseModel):
    fiscal_year: int
    farm: str
    category: str
    percentages: list[float] = Field(default_factory=list)


@router.get("/cropping/forecasts")
def api_get_cropping_forecast(
    fiscal_year: int = Query(...),
    farm: str | None = Query(None),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        if farm:
            return get_cropping_forecast(db, fiscal_year=fiscal_year, farm=farm)
        return list_cropping_forecasts(db, fiscal_year=fiscal_year)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/cropping/forecasts")
def api_save_cropping_forecast(
    body: SaveCroppingForecastBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        saved = save_cropping_forecast(
            db,
            fiscal_year=body.fiscal_year,
            farm=body.farm,
            rows=[row.model_dump() for row in body.rows],
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _queue_budget_refresh(
        ("cropping",), fiscal_years=[body.fiscal_year], user_id=user.id, db=db
    )
    return saved


@router.get("/cropping/cost-month-allocations")
def api_get_cropping_cost_month_allocation(
    fiscal_year: int = Query(...),
    farm: str = Query(...),
    category: str = Query(...),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        return get_cost_month_allocation(
            db,
            fiscal_year=fiscal_year,
            farm=farm,
            category=category,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/cropping/cost-month-allocations")
def api_save_cropping_cost_month_allocation(
    body: SaveCroppingCostMonthAllocationBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        saved = save_cost_month_allocation(
            db,
            fiscal_year=body.fiscal_year,
            farm=body.farm,
            category=body.category,
            percentages=body.percentages,
            user_id=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _queue_budget_refresh(
        ("cropping",), fiscal_years=[body.fiscal_year], user_id=user.id, db=db
    )
    return saved


@router.post("/cropping/crops")
def api_create_crop_type(
    body: CreateCropTypeBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        return {
            "crop": create_crop_type(
                db,
                name=body.name,
                is_perennial=body.is_perennial,
                user_id=user.id,
            )
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/cropping/crops/{crop_type_id}")
def api_update_crop_type(
    crop_type_id: int,
    body: UpdateCropTypeBody,
    db: Session = Depends(get_db),
    _: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        return {
            "crop": update_crop_type(
                db,
                crop_type_id=crop_type_id,
                name=body.name,
                is_perennial=body.is_perennial,
            )
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/cropping/crops/{crop_type_id}")
def api_deactivate_crop_type(
    crop_type_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_action(ACTION_BENCHMARKING_EDIT)),
):
    try:
        deactivate_crop_type(db, crop_type_id=crop_type_id)
        _queue_budget_refresh(("cropping",), user_id=user.id, db=db)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cash-requirements")
def api_cash_requirements(
    business: str | None = Query(None),
    month: dt.date | None = Query(None),
    day_from: int | None = Query(None, ge=1, le=31),
    day_to: int | None = Query(None, ge=1, le=31),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        return build_cash_requirements_report(
            db,
            business=business,
            month=month,
            day_from=day_from,
            day_to=day_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/cash-requirements/export.xlsx")
def api_cash_requirements_export_xlsx(
    business: str | None = Query(None),
    month: dt.date | None = Query(None),
    day_from: int | None = Query(None, ge=1, le=31),
    day_to: int | None = Query(None, ge=1, le=31),
    db: Session = Depends(get_db),
    _: User = Depends(require_page(PAGE_BENCHMARKING)),
):
    try:
        report = build_cash_requirements_report(
            db,
            business=business,
            month=month,
            day_from=day_from,
            day_to=day_to,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    month_date = dt.date.fromisoformat(report["month"])
    filename = cash_requirements_xlsx_filename(
        month=month_date,
        day_from=int(report["day_from"]),
        day_to=int(report["day_to"]),
        business=report.get("business"),
    )
    return Response(
        content=build_cash_requirements_xlsx(report),
        media_type=XLSX_CONTENT_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
