"""Annual cropping plans for the Budgets section.

Figures are stored per farm and financial year. Annual £ totals feed Financial
Forecasts via ``build_cropping_cost_index`` (monthly share of each farm's plan).
Expected dry matter stays on this plan for a future forage link and is not a
£ budget figure.

Cost rules used by the totals:
- Chemical, seed and sundries apply to the full acreage.
- Fertiliser and harvest cost are £ per acre, charged on the acres taken at each cut
  (acres × average cuts).
Each cut stores the percentage of the crop acreage taken at that cut.
Cuts is the sum of those percentages (100% + 80% + 50% is 2.3).
A crop with no cuts saved is treated as one cut of the whole acreage.
Expected dry matter is tonnes per acre cut. Total dry matter is acres cut × that rate.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    HERD_FARM_OPTIONS,
    CropType,
    CroppingCostMonthAllocation,
    CroppingForecastLine,
)
from app.services.farm_schedule import FARM_LABELS

# (name, is_perennial). Grazing is the only perennial in the starter list.
DEFAULT_CROP_TYPES: tuple[tuple[str, bool], ...] = (
    ("Maize", False),
    ("Spring Barley", False),
    ("Winter Wheat", False),
    ("Hybrid Rye", False),
    ("Grazing", True),
)

# Registered in financial_data_sources / Monthly Budget fill (per-farm, not combined).
BUDGET_SOURCE_KEYS: tuple[tuple[str, str], ...] = (
    ("cropping.chemical", "Chemical (£/month)"),
    ("cropping.fertiliser", "Fertiliser (£/month)"),
    ("cropping.seed", "Seed (£/month)"),
    ("cropping.sundries", "Sundries (£/month)"),
    ("cropping.harvest", "Harvest (£/month)"),
)
# Back-compat alias for callers/tests that still use the old name.
FUTURE_BUDGET_SOURCE_KEYS = BUDGET_SOURCE_KEYS

_COST_FIELDS: tuple[str, ...] = (
    "chemical",
    "fertiliser",
    "seed",
    "sundries",
    "harvest",
)
COST_CATEGORIES: frozenset[str] = frozenset(_COST_FIELDS)

_CATEGORY_LABELS: dict[str, str] = {
    "chemical": "Chemical £",
    "fertiliser": "Fertiliser £",
    "seed": "Seed £",
    "sundries": "Sundries £",
    "harvest": "Harvest £",
}


def budget_sources() -> list[dict[str, str]]:
    """Cropping cost keys exposed in the Financial Forecasts data-source registry."""
    return [{"key": key, "label": label} for key, label in BUDGET_SOURCE_KEYS]


def future_budget_sources() -> list[dict[str, str]]:
    """Alias for ``budget_sources`` (kept for older imports/tests)."""
    return budget_sources()


def seed_crop_types_if_empty(db: Session) -> None:
    existing = db.scalar(select(func.count()).select_from(CropType))
    if existing:
        return
    for index, (name, is_perennial) in enumerate(DEFAULT_CROP_TYPES):
        db.add(
            CropType(
                name=name,
                is_perennial=is_perennial,
                sort_order=index,
            )
        )
    db.commit()


def _farm(farm: str) -> str:
    code = (farm or "").strip().upper()
    if code not in HERD_FARM_OPTIONS:
        raise ValueError("Farm must be CM or GAD")
    return code


def _crop_payload(row: CropType) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "is_perennial": bool(row.is_perennial),
        "sort_order": row.sort_order,
    }


def list_crop_types(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(CropType)
        .where(CropType.is_active.is_(True))
        .order_by(CropType.sort_order, CropType.name)
    ).all()
    return [_crop_payload(row) for row in rows]


def _find_by_name(db: Session, name: str) -> CropType | None:
    return db.scalar(select(CropType).where(func.lower(CropType.name) == name.lower()))


def create_crop_type(
    db: Session,
    *,
    name: str,
    is_perennial: bool,
    user_id: int | None,
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Crop name is required")
    existing = _find_by_name(db, clean_name)
    if existing is not None and existing.is_active:
        raise ValueError(f"A crop named '{clean_name}' already exists")
    if existing is not None:
        existing.name = clean_name
        existing.is_perennial = bool(is_perennial)
        existing.is_active = True
        db.commit()
        db.refresh(existing)
        return _crop_payload(existing)

    max_order = db.scalar(select(func.coalesce(func.max(CropType.sort_order), -1)))
    row = CropType(
        name=clean_name,
        is_perennial=bool(is_perennial),
        sort_order=int(max_order or -1) + 1,
        created_by_user_id=user_id,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"A crop named '{clean_name}' already exists") from exc
    db.refresh(row)
    return _crop_payload(row)


def update_crop_type(
    db: Session,
    *,
    crop_type_id: int,
    name: str,
    is_perennial: bool,
) -> dict[str, Any]:
    row = db.get(CropType, crop_type_id)
    if row is None or not row.is_active:
        raise ValueError("Crop not found")
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Crop name is required")
    other = _find_by_name(db, clean_name)
    if other is not None and other.id != row.id:
        raise ValueError(f"A crop named '{clean_name}' already exists")
    row.name = clean_name
    row.is_perennial = bool(is_perennial)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"A crop named '{clean_name}' already exists") from exc
    db.refresh(row)
    return _crop_payload(row)


def deactivate_crop_type(db: Session, *, crop_type_id: int) -> None:
    row = db.get(CropType, crop_type_id)
    if row is None or not row.is_active:
        raise ValueError("Crop not found")
    row.is_active = False
    db.commit()


def _optional_number(value: Any, label: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a number") from exc
    if number < 0:
        raise ValueError(f"{label} cannot be negative")
    return number


MAX_CUTS = 8
DEFAULT_CUT_PERCENTAGES: tuple[float, ...] = (100.0,)


def _ordinal(number: int) -> str:
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def normalize_cut_percentages(value: Any) -> list[float]:
    """Return cut percentages. Missing or empty means one cut of the whole acreage."""
    if value is None or value == "":
        return list(DEFAULT_CUT_PERCENTAGES)
    if not isinstance(value, (list, tuple)):
        raise ValueError("Cuts must be a list of percentages")
    if len(value) == 0:
        return list(DEFAULT_CUT_PERCENTAGES)
    if len(value) > MAX_CUTS:
        raise ValueError(f"A crop can have at most {MAX_CUTS} cuts")
    cleaned: list[float] = []
    for index, raw in enumerate(value, start=1):
        number = _optional_number(raw, f"Cut {index}")
        if number is None:
            number = 0.0
        if number > 100:
            raise ValueError(f"Cut {index} cannot be more than 100%")
        cleaned.append(round(number, 2))
    return cleaned


def average_cuts(percentages: list[float]) -> float:
    """Sum of cut shares. 100% + 80% + 50% is an average of 2.3 cuts."""
    return round(sum(percentages) / 100.0, 2)


def cut_breakdown(
    percentages: list[float],
    acres: float | None,
) -> list[dict[str, Any]]:
    """Acres taken at each cut: percentage of the crop acreage."""
    return [
        {
            "cut": index,
            "label": _ordinal(index),
            "percent": percent,
            "acres": (
                round(acres * percent / 100.0, 2) if acres is not None else None
            ),
        }
        for index, percent in enumerate(percentages, start=1)
    ]


def harvested_acres(acres: float | None, percentages: list[float]) -> float:
    """Acres taken across every cut. One full cut of 100 acres is 100."""
    return round((acres or 0.0) * sum(percentages) / 100.0, 2)


def line_costs(
    *,
    acres: float | None,
    chemical_cost_per_acre: float | None,
    fertiliser_cost_per_acre: float | None,
    seed_cost_per_acre: float | None,
    sundries_cost_per_acre: float | None,
    harvest_cost_per_acre: float | None,
    cut_percentages: list[float] | None,
    expected_dm_tonnes: float | None,
) -> dict[str, float | None]:
    """£ totals and dry-matter yield for one crop line."""
    area = acres or 0.0
    percentages = normalize_cut_percentages(cut_percentages)
    cut_acres = harvested_acres(acres, percentages)
    chemical_total = round(area * (chemical_cost_per_acre or 0.0), 2)
    fertiliser_total = round(cut_acres * (fertiliser_cost_per_acre or 0.0), 2)
    seed_total = round(area * (seed_cost_per_acre or 0.0), 2)
    sundries_total = round(area * (sundries_cost_per_acre or 0.0), 2)
    harvest_total = round(cut_acres * (harvest_cost_per_acre or 0.0), 2)
    dm_total = (
        round(cut_acres * expected_dm_tonnes, 3)
        if expected_dm_tonnes is not None
        else None
    )
    return {
        "seed_acres": area,
        "harvested_acres": cut_acres,
        "chemical_total": chemical_total,
        "fertiliser_total": fertiliser_total,
        "seed_total": seed_total,
        "sundries_total": sundries_total,
        "harvest_total": harvest_total,
        "variable_cost_total": round(
            chemical_total + fertiliser_total + seed_total + sundries_total + harvest_total,
            2,
        ),
        "dm_total": dm_total,
    }


def _line_payload(crop: dict[str, Any], line: CroppingForecastLine | None) -> dict[str, Any]:
    acres = line.acres if line else None
    percentages = normalize_cut_percentages(
        line.cut_percentages if line is not None else None
    )
    expected_dm = line.expected_dm_tonnes if line else None
    chemical = line.chemical_cost_per_acre if line else None
    fertiliser = line.fertiliser_cost_per_acre if line else None
    seed = line.seed_cost_per_acre if line else None
    sundries = line.sundries_cost_per_acre if line else None
    harvest = line.harvest_cost_per_acre if line else None
    costs = line_costs(
        acres=acres,
        chemical_cost_per_acre=chemical,
        fertiliser_cost_per_acre=fertiliser,
        seed_cost_per_acre=seed,
        sundries_cost_per_acre=sundries,
        harvest_cost_per_acre=harvest,
        cut_percentages=percentages,
        expected_dm_tonnes=expected_dm,
    )
    return {
        "crop_type_id": crop["id"],
        "name": crop["name"],
        "is_perennial": crop["is_perennial"],
        "sort_order": crop["sort_order"],
        "acres": acres,
        "cut_percentages": percentages,
        "average_cuts": average_cuts(percentages),
        "cuts": cut_breakdown(percentages, acres),
        "expected_dm_tonnes": expected_dm,
        "chemical_cost_per_acre": chemical,
        "fertiliser_cost_per_acre": fertiliser,
        "seed_cost_per_acre": seed,
        "sundries_cost_per_acre": sundries,
        "harvest_cost_per_acre": harvest,
        **costs,
    }


def _empty_totals() -> dict[str, float]:
    return {
        "acres": 0.0,
        "dm_total": 0.0,
        "chemical_total": 0.0,
        "fertiliser_total": 0.0,
        "seed_total": 0.0,
        "sundries_total": 0.0,
        "harvest_total": 0.0,
        "variable_cost_total": 0.0,
    }


def _add_totals(totals: dict[str, float], row: dict[str, Any]) -> None:
    totals["acres"] = round(totals["acres"] + (row["acres"] or 0.0), 2)
    totals["dm_total"] = round(
        totals["dm_total"] + (row["dm_total"] or 0.0), 3
    )
    totals["chemical_total"] = round(
        totals["chemical_total"] + float(row["chemical_total"]), 2
    )
    totals["fertiliser_total"] = round(
        totals["fertiliser_total"] + float(row["fertiliser_total"]), 2
    )
    totals["seed_total"] = round(totals["seed_total"] + float(row["seed_total"]), 2)
    totals["sundries_total"] = round(
        totals["sundries_total"] + float(row["sundries_total"]), 2
    )
    totals["harvest_total"] = round(
        totals["harvest_total"] + float(row["harvest_total"]), 2
    )
    totals["variable_cost_total"] = round(
        totals["variable_cost_total"] + float(row["variable_cost_total"]), 2
    )


def _forecast_for_farm(
    db: Session,
    *,
    fiscal_year: int,
    farm_code: str,
    crops: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    crop_rows = crops if crops is not None else list_crop_types(db)
    lines = db.scalars(
        select(CroppingForecastLine).where(
            CroppingForecastLine.fiscal_year == fiscal_year,
            CroppingForecastLine.farm == farm_code,
        )
    ).all()
    by_crop = {line.crop_type_id: line for line in lines}
    rows = [_line_payload(crop, by_crop.get(crop["id"])) for crop in crop_rows]
    totals = _empty_totals()
    weighted_cuts = 0.0
    weighted_acres = 0.0
    for row in rows:
        _add_totals(totals, row)
        if row["acres"]:
            weighted_cuts += row["acres"] * row["average_cuts"]
            weighted_acres += row["acres"]
    totals["average_cuts"] = (
        round(weighted_cuts / weighted_acres, 2) if weighted_acres else None
    )
    return {
        "fiscal_year": int(fiscal_year),
        "farm": farm_code,
        "farm_label": FARM_LABELS[farm_code],
        "rows": rows,
        "totals": totals,
    }


def get_cropping_forecast(
    db: Session,
    *,
    fiscal_year: int,
    farm: str,
) -> dict[str, Any]:
    return _forecast_for_farm(
        db,
        fiscal_year=fiscal_year,
        farm_code=_farm(farm),
    )


def combine_farm_totals(farms: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum per-farm totals into one all-farms footer.

    Acres and £/DM totals are added. Average cuts is weighted by each farm's
    acres, matching the per-farm footer rule.
    """
    totals = _empty_totals()
    weighted_cuts = 0.0
    weighted_acres = 0.0
    for farm in farms:
        farm_totals = farm.get("totals") or {}
        _add_totals(totals, farm_totals)
        acres = farm_totals.get("acres") or 0.0
        cuts = farm_totals.get("average_cuts")
        if acres and cuts is not None:
            weighted_cuts += float(acres) * float(cuts)
            weighted_acres += float(acres)
    totals["average_cuts"] = (
        round(weighted_cuts / weighted_acres, 2) if weighted_acres else None
    )
    return totals


def combine_crop_rows(farms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate crop lines across farms into one read-only row per crop.

    Acres and £/DM totals sum. Average cuts is acre-weighted across farms for
    that crop. Per-acre rates are left off the summary (farms can differ).
    """
    by_crop: dict[int, dict[str, Any]] = {}
    weighted: dict[int, list[float]] = {}
    for farm in farms:
        for row in farm.get("rows") or []:
            crop_id = int(row["crop_type_id"])
            if crop_id not in by_crop:
                by_crop[crop_id] = {
                    "crop_type_id": crop_id,
                    "name": row["name"],
                    "is_perennial": bool(row["is_perennial"]),
                    "sort_order": row["sort_order"],
                    **_empty_totals(),
                    "average_cuts": None,
                }
                weighted[crop_id] = [0.0, 0.0]
            target = by_crop[crop_id]
            _add_totals(target, row)
            acres = row.get("acres") or 0.0
            cuts = row.get("average_cuts")
            if acres and cuts is not None:
                weighted[crop_id][0] += float(acres) * float(cuts)
                weighted[crop_id][1] += float(acres)
    rows = list(by_crop.values())
    for row in rows:
        crop_id = int(row["crop_type_id"])
        weighted_cuts, weighted_acres = weighted[crop_id]
        row["average_cuts"] = (
            round(weighted_cuts / weighted_acres, 2) if weighted_acres else None
        )
    rows.sort(key=lambda item: (item["sort_order"], str(item["name"]).casefold()))
    return rows


def list_cropping_forecasts(
    db: Session,
    *,
    fiscal_year: int,
) -> dict[str, Any]:
    """All farms for one FY, ordered alphabetically by farm label."""
    crops = list_crop_types(db)
    farms = sorted(
        (
            _forecast_for_farm(
                db,
                fiscal_year=fiscal_year,
                farm_code=farm_code,
                crops=crops,
            )
            for farm_code in HERD_FARM_OPTIONS
        ),
        key=lambda item: item["farm_label"].casefold(),
    )
    return {
        "fiscal_year": int(fiscal_year),
        "farms": farms,
        "rows": combine_crop_rows(farms),
        "totals": combine_farm_totals(farms),
        "cost_month_allocations": list_cost_month_allocation_flags(
            db, fiscal_year=fiscal_year
        ),
    }


_COPY_FIELDS: tuple[str, ...] = (
    "acres",
    "cut_percentages",
    "expected_dm_tonnes",
    "chemical_cost_per_acre",
    "fertiliser_cost_per_acre",
    "seed_cost_per_acre",
    "sundries_cost_per_acre",
    "harvest_cost_per_acre",
)


def copy_cropping_forecast_year(
    db: Session,
    *,
    from_year: int,
    to_year: int,
    user_id: int | None = None,
) -> int:
    """Copy cropping plan rows from one FY into another for every farm.

    Existing target rows for the same farm + crop are left unchanged. Also
    copies month-% allocations when the target farm+category is empty. Returns
    the number of new crop lines created.
    """
    if int(from_year) == int(to_year):
        return 0
    source_lines = db.scalars(
        select(CroppingForecastLine).where(
            CroppingForecastLine.fiscal_year == int(from_year)
        )
    ).all()
    existing = {
        (line.farm, line.crop_type_id)
        for line in db.scalars(
            select(CroppingForecastLine).where(
                CroppingForecastLine.fiscal_year == int(to_year)
            )
        ).all()
    }
    created = 0
    for source in source_lines:
        key = (source.farm, source.crop_type_id)
        if key in existing:
            continue
        line = CroppingForecastLine(
            fiscal_year=int(to_year),
            farm=source.farm,
            crop_type_id=source.crop_type_id,
            updated_by_user_id=user_id,
        )
        for field in _COPY_FIELDS:
            setattr(line, field, getattr(source, field))
        db.add(line)
        existing.add(key)
        created += 1

    source_allocs = db.scalars(
        select(CroppingCostMonthAllocation).where(
            CroppingCostMonthAllocation.fiscal_year == int(from_year)
        )
    ).all()
    existing_allocs = {
        (row.farm, row.category)
        for row in db.scalars(
            select(CroppingCostMonthAllocation).where(
                CroppingCostMonthAllocation.fiscal_year == int(to_year)
            )
        ).all()
    }
    alloc_created = 0
    for source in source_allocs:
        key = (source.farm, source.category)
        if key in existing_allocs:
            continue
        db.add(
            CroppingCostMonthAllocation(
                fiscal_year=int(to_year),
                farm=source.farm,
                category=source.category,
                month_percentages=list(source.month_percentages or []),
                updated_by_user_id=user_id,
            )
        )
        existing_allocs.add(key)
        alloc_created += 1

    if created or alloc_created:
        db.commit()
    return created


def copy_cropping_forecasts_for_new_years(
    db: Session,
    *,
    previous_max: int,
    new_max: int,
    user_id: int | None = None,
) -> int:
    """When FY options grow, inherit each new year from the year before it."""
    if new_max <= previous_max:
        return 0
    total = 0
    for year in range(previous_max + 1, new_max + 1):
        total += copy_cropping_forecast_year(
            db,
            from_year=year - 1,
            to_year=year,
            user_id=user_id,
        )
    return total


def cropping_cost_totals(
    db: Session,
    *,
    fiscal_year: int,
    farm: str,
) -> dict[str, float]:
    """Annual £ totals for one farm (never combined across CM and GAD)."""
    forecast = get_cropping_forecast(db, fiscal_year=fiscal_year, farm=farm)
    totals = forecast["totals"]
    return {
        "chemical": totals["chemical_total"],
        "fertiliser": totals["fertiliser_total"],
        "seed": totals["seed_total"],
        "sundries": totals["sundries_total"],
        "harvest": totals["harvest_total"],
        "variable_cost": totals["variable_cost_total"],
        "expected_dm_tonnes": totals["dm_total"],
    }


def _category(category: str) -> str:
    key = (category or "").strip().lower()
    if key not in COST_CATEGORIES:
        raise ValueError(
            "Category must be one of: " + ", ".join(_COST_FIELDS)
        )
    return key


def even_month_percentages(month_count: int = 12) -> list[float]:
    """Even ÷N split that still sums to 100 (last month takes the remainder)."""
    if month_count <= 0:
        return []
    each = round(100.0 / month_count, 2)
    values = [each] * (month_count - 1)
    values.append(round(100.0 - sum(values), 2))
    return values


def normalize_month_percentages(value: Any, *, month_count: int = 12) -> list[float]:
    """Validate a FY month-% list. Must have one entry per month and sum to 100."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("Month percentages must be a list")
    if len(value) != month_count:
        raise ValueError(f"Provide a percentage for each of the {month_count} months")
    cleaned: list[float] = []
    for index, raw in enumerate(value, start=1):
        number = _optional_number(raw, f"Month {index}")
        if number is None:
            number = 0.0
        if number > 100:
            raise ValueError(f"Month {index} cannot be more than 100%")
        cleaned.append(round(number, 2))
    total = round(sum(cleaned), 2)
    if abs(total - 100.0) > 0.05:
        raise ValueError(f"Month percentages must add up to 100% (currently {total}%)")
    return cleaned


def _allocation_months_payload(
    months: list[dt.date],
    percentages: list[float] | None,
    *,
    custom: bool,
) -> list[dict[str, Any]]:
    values = (
        list(percentages)
        if percentages is not None
        else even_month_percentages(len(months))
    )
    return [
        {
            "month": month.isoformat(),
            "label": month.strftime("%b-%y"),
            "percent": values[index] if index < len(values) else 0.0,
        }
        for index, month in enumerate(months)
    ]


def get_cost_month_allocation(
    db: Session,
    *,
    fiscal_year: int,
    farm: str,
    category: str,
) -> dict[str, Any]:
    """Return the month-% split for one farm/category, or the even ÷12 default."""
    from app.services.benchmarking import fiscal_year_months

    farm_code = _farm(farm)
    cat = _category(category)
    months = fiscal_year_months(fiscal_year)
    row = db.scalar(
        select(CroppingCostMonthAllocation).where(
            CroppingCostMonthAllocation.fiscal_year == int(fiscal_year),
            CroppingCostMonthAllocation.farm == farm_code,
            CroppingCostMonthAllocation.category == cat,
        )
    )
    custom = row is not None
    percentages = list(row.month_percentages) if row is not None else None
    return {
        "fiscal_year": int(fiscal_year),
        "farm": farm_code,
        "farm_label": FARM_LABELS[farm_code],
        "category": cat,
        "category_label": _CATEGORY_LABELS[cat],
        "custom": custom,
        "months": _allocation_months_payload(months, percentages, custom=custom),
    }


def list_cost_month_allocation_flags(
    db: Session,
    *,
    fiscal_year: int,
) -> dict[str, list[str]]:
    """Map farm → categories that have a saved custom month-% split."""
    rows = db.scalars(
        select(CroppingCostMonthAllocation).where(
            CroppingCostMonthAllocation.fiscal_year == int(fiscal_year)
        )
    ).all()
    flags: dict[str, list[str]] = {code: [] for code in HERD_FARM_OPTIONS}
    for row in rows:
        if row.farm in flags and row.category in COST_CATEGORIES:
            flags[row.farm].append(row.category)
    for farm_code in flags:
        flags[farm_code] = sorted(
            flags[farm_code], key=lambda item: _COST_FIELDS.index(item)
        )
    return flags


def save_cost_month_allocation(
    db: Session,
    *,
    fiscal_year: int,
    farm: str,
    category: str,
    percentages: list[Any],
    user_id: int | None,
) -> dict[str, Any]:
    """Persist a custom month-% split for Financial Forecasts fill."""
    from app.services.benchmarking import fiscal_year_months

    farm_code = _farm(farm)
    cat = _category(category)
    months = fiscal_year_months(fiscal_year)
    cleaned = normalize_month_percentages(percentages, month_count=len(months) or 12)
    row = db.scalar(
        select(CroppingCostMonthAllocation).where(
            CroppingCostMonthAllocation.fiscal_year == int(fiscal_year),
            CroppingCostMonthAllocation.farm == farm_code,
            CroppingCostMonthAllocation.category == cat,
        )
    )
    if row is None:
        row = CroppingCostMonthAllocation(
            fiscal_year=int(fiscal_year),
            farm=farm_code,
            category=cat,
        )
        db.add(row)
    row.month_percentages = cleaned
    row.updated_by_user_id = user_id
    db.commit()
    db.refresh(row)
    return get_cost_month_allocation(
        db, fiscal_year=fiscal_year, farm=farm_code, category=cat
    )


def _month_percent_lookup(
    db: Session,
    *,
    fiscal_year: int,
) -> dict[tuple[str, str], list[float]]:
    rows = db.scalars(
        select(CroppingCostMonthAllocation).where(
            CroppingCostMonthAllocation.fiscal_year == int(fiscal_year)
        )
    ).all()
    lookup: dict[tuple[str, str], list[float]] = {}
    for row in rows:
        if row.category not in COST_CATEGORIES:
            continue
        values = row.month_percentages or []
        if isinstance(values, list) and values:
            lookup[(row.farm, row.category)] = [float(item) for item in values]
    return lookup


def build_cropping_cost_index(
    db: Session,
    *,
    fiscal_year: int,
) -> dict[tuple[str, dt.date], dict[str, float]]:
    """Monthly share of annual crop costs keyed by (farm, month).

    Each farm keeps its own plan totals (Cwrt Malle vs Green Acre Dairy). When a
    custom month-% allocation is saved for a farm/category, that split is used;
    otherwise annual £ is spread evenly (÷12). Categories with a £0 annual total
    are omitted so empty plans do not overwrite mapped cells.
    """
    # Lazy import avoids a circular dependency with benchmarking.
    from app.services.benchmarking import fiscal_year_months

    months = fiscal_year_months(fiscal_year)
    month_count = len(months) or 12
    allocations = _month_percent_lookup(db, fiscal_year=fiscal_year)
    index: dict[tuple[str, dt.date], dict[str, float]] = {}
    for farm_code in HERD_FARM_OPTIONS:
        totals = cropping_cost_totals(db, fiscal_year=fiscal_year, farm=farm_code)
        for field in _COST_FIELDS:
            annual = float(totals.get(field) or 0.0)
            if annual == 0.0:
                continue
            percents = allocations.get((farm_code, field))
            if percents is None or len(percents) != month_count:
                share = round(annual / month_count, 2)
                for month in months:
                    index.setdefault((farm_code, month), {})[field] = share
                continue
            for month, percent in zip(months, percents):
                index.setdefault((farm_code, month), {})[field] = round(
                    annual * float(percent) / 100.0, 2
                )
    return index


def save_cropping_forecast(
    db: Session,
    *,
    fiscal_year: int,
    farm: str,
    rows: list[dict[str, Any]],
    user_id: int | None,
) -> dict[str, Any]:
    farm_code = _farm(farm)
    crops = {
        crop.id: crop
        for crop in db.scalars(select(CropType).where(CropType.is_active.is_(True)))
    }
    seen: set[int] = set()
    for raw in rows:
        crop_id = int(raw["crop_type_id"])
        if crop_id in seen:
            raise ValueError("Each crop can only appear once")
        seen.add(crop_id)
        crop = crops.get(crop_id)
        if crop is None:
            raise ValueError("Unknown crop")
        values = {
            "acres": _optional_number(raw.get("acres"), "Acres"),
            "cut_percentages": normalize_cut_percentages(raw.get("cut_percentages")),
            "expected_dm_tonnes": _optional_number(
                raw.get("expected_dm_tonnes"), "Expected dry matter per acre cut"
            ),
            "chemical_cost_per_acre": _optional_number(
                raw.get("chemical_cost_per_acre"), "Chemical cost per acre"
            ),
            "fertiliser_cost_per_acre": _optional_number(
                raw.get("fertiliser_cost_per_acre"), "Fertiliser cost per acre"
            ),
            "seed_cost_per_acre": _optional_number(
                raw.get("seed_cost_per_acre"), "Seed cost per acre"
            ),
            "sundries_cost_per_acre": _optional_number(
                raw.get("sundries_cost_per_acre"), "Sundries cost per acre"
            ),
            "harvest_cost_per_acre": _optional_number(
                raw.get("harvest_cost_per_acre"), "Harvest cost"
            ),
        }
        line = db.scalar(
            select(CroppingForecastLine).where(
                CroppingForecastLine.fiscal_year == fiscal_year,
                CroppingForecastLine.farm == farm_code,
                CroppingForecastLine.crop_type_id == crop_id,
            )
        )
        if line is None:
            line = CroppingForecastLine(
                fiscal_year=fiscal_year,
                farm=farm_code,
                crop_type_id=crop_id,
            )
            db.add(line)
        for field, value in values.items():
            setattr(line, field, value)
        line.updated_by_user_id = user_id
    db.commit()
    return get_cropping_forecast(db, fiscal_year=fiscal_year, farm=farm_code)
