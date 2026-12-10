"""Tests for cropping forecasts."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base
from app.services.benchmarking import add_forecast_fiscal_year
from app.services.cropping_forecasts import (
    build_cropping_cost_index,
    combine_crop_rows,
    combine_farm_totals,
    copy_cropping_forecast_year,
    create_crop_type,
    cropping_cost_totals,
    deactivate_crop_type,
    even_month_percentages,
    future_budget_sources,
    get_cost_month_allocation,
    get_cropping_forecast,
    line_costs,
    list_cropping_forecasts,
    save_cost_month_allocation,
    save_cropping_forecast,
    seed_crop_types_if_empty,
    update_crop_type,
)
from app.services.financial_data_sources import (
    FINANCIAL_DATA_SOURCE_KEYS,
    list_financial_data_sources,
)


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    yield session
    session.close()


def test_budget_sources_are_registered() -> None:
    keys = [source["key"] for source in future_budget_sources()]
    assert keys == [
        "cropping.chemical",
        "cropping.fertiliser",
        "cropping.seed",
        "cropping.sundries",
        "cropping.harvest",
    ]
    assert set(keys) <= FINANCIAL_DATA_SOURCE_KEYS
    pages = list_financial_data_sources()["pages"]
    cropping = next(page for page in pages if page["page_key"] == "cropping")
    assert cropping["page"] == "Cropping Forecasts"
    assert [item["key"] for item in cropping["sources"]] == keys


def test_cropping_cost_index_is_per_farm_monthly(db: Session) -> None:
    seed_crop_types_if_empty(db)
    maize = next(
        row
        for row in get_cropping_forecast(db, fiscal_year=2027, farm="CM")["rows"]
        if row["name"] == "Maize"
    )
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 120,
                "cut_percentages": [100],
                "chemical_cost_per_acre": 10,
                "fertiliser_cost_per_acre": 20,
                "seed_cost_per_acre": 30,
            }
        ],
        user_id=None,
    )
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="GAD",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 60,
                "cut_percentages": [100],
                "chemical_cost_per_acre": 10,
                "fertiliser_cost_per_acre": 20,
                "seed_cost_per_acre": 30,
            }
        ],
        user_id=None,
    )

    index = build_cropping_cost_index(db, fiscal_year=2027)
    april = dt.date(2026, 4, 1)
    # CM annual: chemical 1200, fertiliser 2400, seed 3600 → /12
    assert index[("CM", april)]["chemical"] == 100.0
    assert index[("CM", april)]["fertiliser"] == 200.0
    assert index[("CM", april)]["seed"] == 300.0
    # GAD is half the acreage — separate, not combined with CM
    assert index[("GAD", april)]["chemical"] == 50.0
    assert index[("GAD", april)]["fertiliser"] == 100.0
    assert index[("GAD", april)]["seed"] == 150.0
    assert ("CM", april) in index and ("GAD", april) in index
    # Combined total would be 150 chemical/month; neither farm cell holds that.
    assert index[("CM", april)]["chemical"] != 150.0
    assert index[("GAD", april)]["chemical"] != 150.0


def test_cost_month_allocation_overrides_even_split(db: Session) -> None:
    seed_crop_types_if_empty(db)
    maize = next(
        row
        for row in get_cropping_forecast(db, fiscal_year=2027, farm="CM")["rows"]
        if row["name"] == "Maize"
    )
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 100,
                "cut_percentages": [100],
                "chemical_cost_per_acre": 12,
            }
        ],
        user_id=None,
    )
    # Annual chemical = 1200. Custom: 50% Apr, 50% May, rest 0.
    percentages = [0.0] * 12
    percentages[0] = 50.0
    percentages[1] = 50.0
    saved = save_cost_month_allocation(
        db,
        fiscal_year=2027,
        farm="CM",
        category="chemical",
        percentages=percentages,
        user_id=1,
    )
    assert saved["custom"] is True
    assert saved["months"][0]["label"] == "Apr-26"
    assert saved["months"][0]["percent"] == 50.0

    listed = list_cropping_forecasts(db, fiscal_year=2027)
    assert listed["cost_month_allocations"]["CM"] == ["chemical"]
    assert listed["cost_month_allocations"]["GAD"] == []

    index = build_cropping_cost_index(db, fiscal_year=2027)
    april = dt.date(2026, 4, 1)
    may = dt.date(2026, 5, 1)
    june = dt.date(2026, 6, 1)
    assert index[("CM", april)]["chemical"] == 600.0
    assert index[("CM", may)]["chemical"] == 600.0
    assert index[("CM", june)]["chemical"] == 0.0
    # No custom allocation → still even ÷12
    default = get_cost_month_allocation(
        db, fiscal_year=2027, farm="GAD", category="fertiliser"
    )
    assert default["custom"] is False
    assert [month["percent"] for month in default["months"]] == even_month_percentages(12)


def test_copy_year_includes_cost_month_allocations(db: Session) -> None:
    seed_crop_types_if_empty(db)
    maize = next(
        row
        for row in get_cropping_forecast(db, fiscal_year=2027, farm="CM")["rows"]
        if row["name"] == "Maize"
    )
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 10,
                "cut_percentages": [100],
                "seed_cost_per_acre": 5,
            }
        ],
        user_id=None,
    )
    percentages = [0.0] * 12
    percentages[0] = 100.0
    save_cost_month_allocation(
        db,
        fiscal_year=2027,
        farm="CM",
        category="seed",
        percentages=percentages,
        user_id=None,
    )
    copy_cropping_forecast_year(db, from_year=2027, to_year=2028, user_id=None)
    copied = get_cost_month_allocation(
        db, fiscal_year=2028, farm="CM", category="seed"
    )
    assert copied["custom"] is True
    assert copied["months"][0]["percent"] == 100.0
    assert copied["months"][0]["label"] == "Apr-27"


def test_seed_crop_types_once(db: Session) -> None:
    seed_crop_types_if_empty(db)
    seed_crop_types_if_empty(db)
    forecast = get_cropping_forecast(db, fiscal_year=2027, farm="CM")
    assert [row["name"] for row in forecast["rows"]] == [
        "Maize",
        "Spring Barley",
        "Winter Wheat",
        "Hybrid Rye",
        "Grazing",
    ]
    perennial = {row["name"]: row["is_perennial"] for row in forecast["rows"]}
    assert perennial["Grazing"] is True
    assert perennial["Maize"] is False
    assert forecast["rows"][0]["cut_percentages"] == [100]
    assert forecast["rows"][0]["average_cuts"] == 1
    assert forecast["totals"]["variable_cost_total"] == 0
    assert forecast["totals"]["average_cuts"] is None


def test_fertiliser_follows_acres_cut_and_seed_uses_full_acreage() -> None:
    annual = line_costs(
        acres=100,
        chemical_cost_per_acre=20,
        fertiliser_cost_per_acre=40,
        seed_cost_per_acre=50,
        sundries_cost_per_acre=8,
        harvest_cost_per_acre=12,
        cut_percentages=[100],
        expected_dm_tonnes=5,
    )
    assert annual["chemical_total"] == 2000
    assert annual["fertiliser_total"] == 4000
    assert annual["seed_total"] == 5000
    assert annual["sundries_total"] == 800
    assert annual["harvest_total"] == 1200
    assert annual["variable_cost_total"] == 13000
    assert annual["dm_total"] == 500

    grazing = line_costs(
        acres=2000,
        chemical_cost_per_acre=10,
        fertiliser_cost_per_acre=30,
        seed_cost_per_acre=80,
        sundries_cost_per_acre=None,
        harvest_cost_per_acre=None,
        cut_percentages=[100, 80, 70, 55, 40],
        expected_dm_tonnes=None,
    )
    assert grazing["harvested_acres"] == 6900
    assert grazing["fertiliser_total"] == 2000 * 3.45 * 30
    assert grazing["chemical_total"] == 20000
    assert grazing["seed_total"] == 160000
    assert grazing["dm_total"] is None


def test_save_is_per_farm_and_year(db: Session) -> None:
    seed_crop_types_if_empty(db)
    forecast = get_cropping_forecast(db, fiscal_year=2027, farm="cm")
    maize = next(row for row in forecast["rows"] if row["name"] == "Maize")
    grazing = next(row for row in forecast["rows"] if row["name"] == "Grazing")
    saved = save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 80,
                "cut_percentages": [100],
                "expected_dm_tonnes": 400,
                "chemical_cost_per_acre": 15,
                "fertiliser_cost_per_acre": 45,
                "seed_cost_per_acre": 60,
            },
            {
                "crop_type_id": grazing["crop_type_id"],
                "acres": 150,
                "cut_percentages": [100, 80, 50],
                "expected_dm_tonnes": 900,
                "chemical_cost_per_acre": 5,
                "fertiliser_cost_per_acre": 25,
                "seed_cost_per_acre": 70,
            },
        ],
        user_id=1,
    )
    by_name = {row["name"]: row for row in saved["rows"]}
    assert by_name["Maize"]["seed_total"] == 4800
    assert by_name["Grazing"]["seed_total"] == 10500
    assert by_name["Grazing"]["chemical_total"] == 750
    assert by_name["Grazing"]["fertiliser_total"] == 8625
    assert by_name["Grazing"]["average_cuts"] == 2.3
    assert [cut["acres"] for cut in by_name["Grazing"]["cuts"]] == [150, 120, 75]
    assert saved["totals"]["dm_total"] == 342500
    assert saved["totals"]["average_cuts"] == 1.85

    other_farm = get_cropping_forecast(db, fiscal_year=2027, farm="GAD")
    assert other_farm["totals"]["variable_cost_total"] == 0
    other_year = get_cropping_forecast(db, fiscal_year=2028, farm="CM")
    assert other_year["totals"]["variable_cost_total"] == 0

    totals = cropping_cost_totals(db, fiscal_year=2027, farm="CM")
    assert totals["chemical"] == saved["totals"]["chemical_total"]
    assert totals["fertiliser"] == saved["totals"]["fertiliser_total"]
    assert totals["seed"] == saved["totals"]["seed_total"]
    assert totals["variable_cost"] == (
        totals["chemical"] + totals["fertiliser"] + totals["seed"] + totals["sundries"] + totals["harvest"]
    )


def test_create_update_and_remove_crop(db: Session) -> None:
    created = create_crop_type(db, name="Wholecrop", is_perennial=False, user_id=1)
    updated = update_crop_type(
        db,
        crop_type_id=created["id"],
        name="Wholecrop Rye",
        is_perennial=True,
    )
    assert updated["is_perennial"] is True
    forecast = get_cropping_forecast(db, fiscal_year=2027, farm="GAD")
    assert [row["name"] for row in forecast["rows"]] == ["Wholecrop Rye"]

    with pytest.raises(ValueError, match="already exists"):
        create_crop_type(db, name="wholecrop rye", is_perennial=False, user_id=None)

    deactivate_crop_type(db, crop_type_id=created["id"])
    assert get_cropping_forecast(db, fiscal_year=2027, farm="GAD")["rows"] == []
    restored = create_crop_type(db, name="Wholecrop Rye", is_perennial=False, user_id=None)
    assert restored["id"] == created["id"]
    assert restored["is_perennial"] is False


def test_grass_cuts_are_a_share_of_the_acreage(db: Session) -> None:
    crop = create_crop_type(db, name="Grazing", is_perennial=True, user_id=None)
    saved = save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": crop["id"],
                "acres": 2000,
                "cut_percentages": [100, 80, 50, 0, 0],
                "harvest_cost_per_acre": 10,
            }
        ],
        user_id=None,
    )
    grazing = saved["rows"][0]
    assert grazing["average_cuts"] == 2.3
    assert [cut["label"] for cut in grazing["cuts"]] == [
        "1st",
        "2nd",
        "3rd",
        "4th",
        "5th",
    ]
    assert [cut["acres"] for cut in grazing["cuts"]] == [2000, 1600, 1000, 0, 0]
    assert grazing["harvested_acres"] == 4600
    assert grazing["harvest_total"] == 46000


def test_rejects_bad_farm_and_cuts(db: Session) -> None:
    crop = create_crop_type(db, name="Maize", is_perennial=False, user_id=None)
    with pytest.raises(ValueError, match="CM or GAD"):
        get_cropping_forecast(db, fiscal_year=2027, farm="BOTH")
    with pytest.raises(ValueError, match="more than 100%"):
        save_cropping_forecast(
            db,
            fiscal_year=2027,
            farm="CM",
            rows=[{"crop_type_id": crop["id"], "cut_percentages": [150]}],
            user_id=None,
        )


def test_list_cropping_forecasts_orders_farms_alphabetically(db: Session) -> None:
    seed_crop_types_if_empty(db)
    payload = list_cropping_forecasts(db, fiscal_year=2027)
    assert [farm["farm_label"] for farm in payload["farms"]] == [
        "Cwrt Malle",
        "Green Acre Dairy",
    ]
    assert [farm["farm"] for farm in payload["farms"]] == ["CM", "GAD"]
    assert payload["rows"] == combine_crop_rows(payload["farms"])
    assert payload["totals"] == combine_farm_totals(payload["farms"])
    assert payload["totals"]["acres"] == 0
    assert payload["totals"]["variable_cost_total"] == 0
    assert payload["totals"]["average_cuts"] is None
    assert [row["name"] for row in payload["rows"]] == [
        "Maize",
        "Spring Barley",
        "Winter Wheat",
        "Hybrid Rye",
        "Grazing",
    ]
    assert all(row["acres"] == 0 for row in payload["rows"])


def test_list_cropping_forecasts_includes_all_farms_per_crop_summary(db: Session) -> None:
    seed_crop_types_if_empty(db)
    forecast = get_cropping_forecast(db, fiscal_year=2027, farm="CM")
    maize = next(row for row in forecast["rows"] if row["name"] == "Maize")
    grazing = next(row for row in forecast["rows"] if row["name"] == "Grazing")
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 100,
                "cut_percentages": [100],
                "chemical_cost_per_acre": 10,
                "fertiliser_cost_per_acre": 20,
                "seed_cost_per_acre": 30,
                "sundries_cost_per_acre": 4,
                "harvest_cost_per_acre": 5,
                "expected_dm_tonnes": 2,
            },
            {
                "crop_type_id": grazing["crop_type_id"],
                "acres": 50,
                "cut_percentages": [100, 100],
                "chemical_cost_per_acre": 2,
                "fertiliser_cost_per_acre": 8,
                "seed_cost_per_acre": 0,
                "sundries_cost_per_acre": 1,
                "harvest_cost_per_acre": 3,
                "expected_dm_tonnes": 4,
            },
        ],
        user_id=None,
    )
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="GAD",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 40,
                "cut_percentages": [100, 50],
                "chemical_cost_per_acre": 12,
                "fertiliser_cost_per_acre": 15,
                "seed_cost_per_acre": 25,
                "sundries_cost_per_acre": 3,
                "harvest_cost_per_acre": 6,
                "expected_dm_tonnes": 2.5,
            },
            {
                "crop_type_id": grazing["crop_type_id"],
                "acres": 200,
                "cut_percentages": [100, 50],
                "chemical_cost_per_acre": 5,
                "fertiliser_cost_per_acre": 10,
                "seed_cost_per_acre": 0,
                "sundries_cost_per_acre": 2,
                "harvest_cost_per_acre": 8,
                "expected_dm_tonnes": 3,
            },
        ],
        user_id=None,
    )

    payload = list_cropping_forecasts(db, fiscal_year=2027)
    rows = payload["rows"]
    totals = payload["totals"]
    cm = next(farm for farm in payload["farms"] if farm["farm"] == "CM")
    gad = next(farm for farm in payload["farms"] if farm["farm"] == "GAD")
    by_name = {row["name"]: row for row in rows}

    assert rows == combine_crop_rows(payload["farms"])
    assert totals == combine_farm_totals(payload["farms"])

    maize_summary = by_name["Maize"]
    assert maize_summary["acres"] == 140
    # Weighted cuts: (100×1 + 40×1.5) / 140 = 1.142… → 1.14
    assert maize_summary["average_cuts"] == 1.14
    assert maize_summary["chemical_total"] == round(
        next(r for r in cm["rows"] if r["name"] == "Maize")["chemical_total"]
        + next(r for r in gad["rows"] if r["name"] == "Maize")["chemical_total"],
        2,
    )
    assert maize_summary["variable_cost_total"] == round(
        next(r for r in cm["rows"] if r["name"] == "Maize")["variable_cost_total"]
        + next(r for r in gad["rows"] if r["name"] == "Maize")["variable_cost_total"],
        2,
    )

    grazing_summary = by_name["Grazing"]
    assert grazing_summary["acres"] == 250
    # Weighted cuts: (50×2 + 200×1.5) / 250 = 1.6
    assert grazing_summary["average_cuts"] == 1.6
    assert grazing_summary["dm_total"] == round(
        next(r for r in cm["rows"] if r["name"] == "Grazing")["dm_total"]
        + next(r for r in gad["rows"] if r["name"] == "Grazing")["dm_total"],
        3,
    )

    assert totals["acres"] == 390
    # Footer weighted cuts: (140×1.14 + 250×1.6) / 390
    assert totals["average_cuts"] == combine_farm_totals(payload["farms"])["average_cuts"]
    assert totals["variable_cost_total"] == round(
        cm["totals"]["variable_cost_total"] + gad["totals"]["variable_cost_total"],
        2,
    )
    assert round(sum(row["variable_cost_total"] for row in rows), 2) == totals[
        "variable_cost_total"
    ]


def test_copy_cropping_forecast_year_inherits_rows(db: Session) -> None:
    seed_crop_types_if_empty(db)
    forecast = get_cropping_forecast(db, fiscal_year=2027, farm="CM")
    maize = next(row for row in forecast["rows"] if row["name"] == "Maize")
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 80,
                "cut_percentages": [100, 50],
                "chemical_cost_per_acre": 15,
                "fertiliser_cost_per_acre": 45,
                "seed_cost_per_acre": 60,
                "sundries_cost_per_acre": 4,
                "harvest_cost_per_acre": 12,
                "expected_dm_tonnes": 5,
            }
        ],
        user_id=1,
    )
    save_cropping_forecast(
        db,
        fiscal_year=2027,
        farm="GAD",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 40,
                "cut_percentages": [100],
                "seed_cost_per_acre": 55,
            }
        ],
        user_id=1,
    )

    created = copy_cropping_forecast_year(db, from_year=2027, to_year=2028, user_id=2)
    assert created == 2

    cm_next = get_cropping_forecast(db, fiscal_year=2028, farm="CM")
    cm_maize = next(row for row in cm_next["rows"] if row["name"] == "Maize")
    assert cm_maize["acres"] == 80
    assert cm_maize["cut_percentages"] == [100, 50]
    assert cm_maize["chemical_cost_per_acre"] == 15
    assert cm_maize["harvest_cost_per_acre"] == 12

    gad_next = get_cropping_forecast(db, fiscal_year=2028, farm="GAD")
    gad_maize = next(row for row in gad_next["rows"] if row["name"] == "Maize")
    assert gad_maize["acres"] == 40
    assert gad_maize["seed_cost_per_acre"] == 55

    # Existing target rows are left alone on a second copy.
    save_cropping_forecast(
        db,
        fiscal_year=2028,
        farm="CM",
        rows=[{"crop_type_id": maize["crop_type_id"], "acres": 99}],
        user_id=None,
    )
    assert copy_cropping_forecast_year(db, from_year=2027, to_year=2028) == 0
    assert (
        next(
            row
            for row in get_cropping_forecast(db, fiscal_year=2028, farm="CM")["rows"]
            if row["name"] == "Maize"
        )["acres"]
        == 99
    )


def test_add_fiscal_year_copies_cropping_rows(db: Session) -> None:
    seed_crop_types_if_empty(db)
    today = dt.date(2026, 12, 10)
    forecast = get_cropping_forecast(db, fiscal_year=2028, farm="CM")
    maize = next(row for row in forecast["rows"] if row["name"] == "Maize")
    save_cropping_forecast(
        db,
        fiscal_year=2028,
        farm="CM",
        rows=[
            {
                "crop_type_id": maize["crop_type_id"],
                "acres": 120,
                "seed_cost_per_acre": 70,
            }
        ],
        user_id=None,
    )

    result = add_forecast_fiscal_year(db, today=today, user_id=9)
    assert result["created"] is True
    assert result["fiscal_year"] == 2029
    assert result["cropping_rows_copied"] == 1
    copied = get_cropping_forecast(db, fiscal_year=2029, farm="CM")
    copied_maize = next(row for row in copied["rows"] if row["name"] == "Maize")
    assert copied_maize["acres"] == 120
    assert copied_maize["seed_cost_per_acre"] == 70
