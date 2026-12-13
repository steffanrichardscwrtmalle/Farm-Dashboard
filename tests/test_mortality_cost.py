from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base, CowEvent
from app.services.inventory_valuation import compute_value
from app.services.mortality_cost import (
    BLANK_REASON_TOKEN,
    age_months_from_days,
    build_mortality_cost_report,
    default_selected_reasons,
    format_age_total_months,
    is_default_excluded_reason,
    list_mortality_line_detail,
    matches_metric_filters,
    normalize_metric_range_filters,
    normalize_stock_groups,
    value_at_death,
)


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    try:
        yield session
    finally:
        session.close()


def _died(
    *,
    farm: str,
    cow_id: str,
    event_date: dt.date,
    lact: int | None,
    bdat: dt.date | None,
    remark: str | None = "NATURAL",
    cbrd: int | None = 50,
    gndr: str | None = "F",
    dim: float | None = None,
    fiscal_year: int | None = None,
) -> CowEvent:
    fy = fiscal_year
    if fy is None:
        fy = event_date.year + 1 if event_date.month >= 4 else event_date.year
    return CowEvent(
        farm=farm,
        cow_id=cow_id,
        etag=f"UK{cow_id}",
        event="DIED",
        event_date=event_date,
        lact=lact,
        bdat=bdat,
        remark=remark,
        cbrd=cbrd,
        gndr=gndr,
        dim=dim,
        fiscal_year=fy,
        month_label=event_date.strftime("%b-%y"),
    )


def test_normalize_stock_groups_defaults_to_all() -> None:
    assert normalize_stock_groups(None) == ["cows", "youngstock", "beef"]
    assert normalize_stock_groups([]) == ["cows", "youngstock", "beef"]


def test_normalize_stock_groups_preserves_order_and_dedupes() -> None:
    assert normalize_stock_groups(["beef", "cows", "beef", "invalid"]) == [
        "cows",
        "beef",
    ]


def test_default_excluded_reasons() -> None:
    assert is_default_excluded_reason("OFS")
    assert is_default_excluded_reason("tb")
    assert is_default_excluded_reason("Other")
    assert is_default_excluded_reason("BVD")
    assert not is_default_excluded_reason("NATURAL")
    assert not is_default_excluded_reason("SMALL")
    assert not is_default_excluded_reason(BLANK_REASON_TOKEN)
    assert default_selected_reasons(["NATURAL", "OFS", "TB", "OTHER", "BVD", "SMALL"]) == [
        "NATURAL",
        "SMALL",
    ]


def test_value_at_death_uses_lact_fixed_prices() -> None:
    event_date = dt.date(2026, 6, 15)
    group, category, value = value_at_death(
        lact=2,
        cbrd=50,
        gndr="F",
        bdat=dt.date(2020, 1, 1),
        event_date=event_date,
    )
    assert group == "cows"
    assert category == "Dairy"
    assert value == 2200.0


def test_value_at_death_youngstock_age_curve() -> None:
    event_date = dt.date(2026, 6, 15)
    bdat = dt.date(2025, 6, 15)
    aged = (event_date - bdat).days
    group, category, value = value_at_death(
        lact=0,
        cbrd=50,
        gndr="F",
        bdat=bdat,
        event_date=event_date,
    )
    assert group == "youngstock"
    assert category == "Youngstock"
    assert value == compute_value(0, "Youngstock", aged)


def test_build_report_defaults_exclude_tb_ofs_other_bvd(db: Session) -> None:
    db.add_all(
        [
            _died(
                farm="CM",
                cow_id="1",
                event_date=dt.date(2026, 6, 10),
                lact=1,
                bdat=dt.date(2022, 1, 1),
                remark="NATURAL",
            ),
            _died(
                farm="CM",
                cow_id="2",
                event_date=dt.date(2026, 6, 12),
                lact=0,
                bdat=dt.date(2025, 6, 12),
                cbrd=40,
                gndr="F",
                remark="SMALL",
            ),
            _died(
                farm="CM",
                cow_id="3",
                event_date=dt.date(2026, 6, 14),
                lact=2,
                bdat=dt.date(2020, 1, 1),
                remark="TB",
            ),
            _died(
                farm="CM",
                cow_id="5",
                event_date=dt.date(2026, 6, 15),
                lact=2,
                bdat=dt.date(2020, 1, 1),
                remark="OFS",
            ),
            _died(
                farm="CM",
                cow_id="6",
                event_date=dt.date(2026, 6, 16),
                lact=0,
                bdat=dt.date(2025, 1, 1),
                cbrd=40,
                gndr="F",
                remark="OTHER",
            ),
            _died(
                farm="CM",
                cow_id="7",
                event_date=dt.date(2026, 6, 17),
                lact=0,
                bdat=dt.date(2025, 1, 1),
                cbrd=40,
                gndr="F",
                remark="BVD",
            ),
            _died(
                farm="GAD",
                cow_id="4",
                event_date=dt.date(2026, 7, 5),
                lact=0,
                bdat=dt.date(2025, 1, 1),
                cbrd=200,
                gndr="M",
                remark="NATURAL",
            ),
        ]
    )
    db.commit()

    report = build_mortality_cost_report(
        db,
        farms=["CM", "GAD"],
        stock_groups=["cows", "youngstock", "beef"],
        month_from=dt.date(2026, 6, 1),
        month_to=dt.date(2026, 7, 31),
    )

    assert report["totals"]["deaths"] == 3
    assert set(report["selected_reasons"]) == {"NATURAL", "SMALL"}
    option_by_value = {opt["value"]: opt for opt in report["reason_options"]}
    assert option_by_value["TB"]["default_selected"] is False
    assert option_by_value["OFS"]["default_selected"] is False
    assert option_by_value["OTHER"]["default_selected"] is False
    assert option_by_value["BVD"]["default_selected"] is False
    assert option_by_value["NATURAL"]["selected"] is True

    jun = next(row for row in report["rows"] if row["event_month"] == "Jun-26")
    jul = next(row for row in report["rows"] if row["event_month"] == "Jul-26")

    assert jun["categories"]["cows"]["deaths"] == 1
    assert jun["categories"]["cows"]["cost"] == 2500.0
    assert jun["categories"]["youngstock"]["deaths"] == 1
    assert jun["categories"]["youngstock"]["cost"] == compute_value(
        0, "Youngstock", 365
    )
    assert jun["categories"]["beef"]["deaths"] == 0

    assert jul["categories"]["beef"]["deaths"] == 1
    aged_beef = (dt.date(2026, 7, 5) - dt.date(2025, 1, 1)).days
    assert jul["categories"]["beef"]["cost"] == compute_value(0, "Beef", aged_beef)
    assert report["totals"]["cost"] == (
        jun["cost"] + jul["cost"]
    )


def test_reason_filter_can_include_tb(db: Session) -> None:
    db.add_all(
        [
            _died(
                farm="CM",
                cow_id="1",
                event_date=dt.date(2026, 6, 10),
                lact=1,
                bdat=dt.date(2022, 1, 1),
                remark="NATURAL",
            ),
            _died(
                farm="CM",
                cow_id="3",
                event_date=dt.date(2026, 6, 14),
                lact=2,
                bdat=dt.date(2020, 1, 1),
                remark="TB",
            ),
        ]
    )
    db.commit()

    report = build_mortality_cost_report(
        db,
        farms=["CM"],
        stock_groups=["cows"],
        reasons=["NATURAL", "TB"],
        month_from=dt.date(2026, 6, 1),
        month_to=dt.date(2026, 6, 30),
    )
    assert report["totals"]["deaths"] == 2
    assert report["totals"]["cost"] == 2500.0 + 2200.0


def test_category_filter_limits_rows(db: Session) -> None:
    db.add_all(
        [
            _died(
                farm="CM",
                cow_id="10",
                event_date=dt.date(2026, 5, 1),
                lact=3,
                bdat=dt.date(2018, 1, 1),
            ),
            _died(
                farm="CM",
                cow_id="11",
                event_date=dt.date(2026, 5, 2),
                lact=0,
                bdat=dt.date(2025, 5, 2),
                cbrd=30,
                gndr="F",
            ),
        ]
    )
    db.commit()

    report = build_mortality_cost_report(
        db,
        farms=["CM"],
        stock_groups=["cows"],
        month_from=dt.date(2026, 5, 1),
        month_to=dt.date(2026, 5, 31),
    )
    assert report["categories"] == ["cows"]
    assert report["totals"]["deaths"] == 1
    assert report["totals"]["cost"] == 1800.0
    assert report["totals"]["by_category"]["cows"]["deaths"] == 1


def test_line_detail_lists_animals_for_month_category(db: Session) -> None:
    db.add_all(
        [
            _died(
                farm="CM",
                cow_id="101",
                event_date=dt.date(2026, 4, 8),
                lact=0,
                bdat=dt.date(2025, 4, 8),
                cbrd=40,
                gndr="F",
                remark="SMALL",
                dim=None,
            ),
            _died(
                farm="CM",
                cow_id="102",
                event_date=dt.date(2026, 4, 12),
                lact=2,
                bdat=dt.date(2020, 1, 1),
                remark="NATURAL",
                dim=210,
            ),
            _died(
                farm="CM",
                cow_id="103",
                event_date=dt.date(2026, 4, 15),
                lact=0,
                bdat=dt.date(2025, 1, 1),
                cbrd=40,
                gndr="F",
                remark="TB",
            ),
            _died(
                farm="GAD",
                cow_id="201",
                event_date=dt.date(2026, 4, 20),
                lact=0,
                bdat=dt.date(2025, 6, 1),
                cbrd=40,
                gndr="F",
                remark="SMALL",
            ),
        ]
    )
    db.commit()

    detail = list_mortality_line_detail(
        db,
        month_start=dt.date(2026, 4, 1),
        stock_group="youngstock",
        farms=["CM"],
        reasons=["NATURAL", "SMALL"],
        month_from=dt.date(2026, 4, 1),
        month_to=dt.date(2026, 4, 30),
    )

    assert detail["event_month"] == "Apr-26"
    assert detail["category_label"] == "Youngstock"
    assert detail["deaths"] == 1
    assert len(detail["animals"]) == 1
    animal = detail["animals"][0]
    assert animal["cow_id"] == "101"
    assert animal["farm"] == "CM"
    assert animal["reason"] == "SMALL"
    assert animal["event_date"] == "2026-04-08"
    assert animal["age_days"] == 365
    assert animal["age_months"] == 12
    assert animal["age"] == "12m"
    assert animal["lact"] == 0
    assert animal["dim"] == 365  # AGED days for youngstock
    assert animal["dim_kind"] == "aged"
    assert animal["value"] == compute_value(0, "Youngstock", 365)


def test_format_age_total_months_converts_years() -> None:
    # 1y 10m via days//365 and remainder//30 → 22 months total
    age_days = 365 + (10 * 30)
    assert age_months_from_days(age_days) == 22
    assert format_age_total_months(age_days) == "22m"
    assert format_age_total_months(90) == "3m"
    assert format_age_total_months(None) == "—"


def test_line_detail_includes_death_date_reason_dim(db: Session) -> None:
    db.add(
        _died(
            farm="CM",
            cow_id="55",
            event_date=dt.date(2026, 6, 18),
            lact=3,
            bdat=dt.date(2019, 3, 1),
            remark="NATURAL",
            dim=145.6,
        )
    )
    db.commit()

    detail = list_mortality_line_detail(
        db,
        month_start=dt.date(2026, 6, 1),
        stock_group="cows",
        farms=["CM"],
        reasons=["NATURAL"],
        month_from=dt.date(2026, 6, 1),
        month_to=dt.date(2026, 6, 30),
    )
    assert detail["deaths"] == 1
    animal = detail["animals"][0]
    assert animal["cow_id"] == "55"
    assert animal["event_date"] == "2026-06-18"
    assert animal["reason"] == "NATURAL"
    assert animal["lact"] == 3
    assert animal["dim"] == 146
    assert animal["dim_kind"] == "dim"
    assert animal["value"] == 1800.0
    assert animal["age"].endswith("m")
    assert animal["age_months"] == animal["age_days"] // 30
    assert animal["age"] == f"{animal['age_months']}m"


def test_line_detail_beef_dim_is_aged_days(db: Session) -> None:
    db.add(
        _died(
            farm="GAD",
            cow_id="77",
            event_date=dt.date(2026, 4, 20),
            lact=0,
            bdat=dt.date(2025, 10, 22),
            cbrd=200,
            gndr="M",
            remark="NATURAL",
            dim=999,  # lactation DIM ignored for beef
        )
    )
    db.commit()
    detail = list_mortality_line_detail(
        db,
        month_start=dt.date(2026, 4, 1),
        stock_group="beef",
        farms=["GAD"],
        reasons=["NATURAL"],
        month_from=dt.date(2026, 4, 1),
        month_to=dt.date(2026, 4, 30),
    )
    animal = detail["animals"][0]
    assert animal["dim_kind"] == "aged"
    assert animal["dim"] == animal["age_days"] == 180


def test_normalize_metric_range_filters_swaps_inverted_bounds() -> None:
    filters = normalize_metric_range_filters(
        age_months_min=20,
        age_months_max=5,
        value_min="100",
        value_max="50",
    )
    assert filters["age_months_min"] == 5
    assert filters["age_months_max"] == 20
    assert filters["value_min"] == 50.0
    assert filters["value_max"] == 100.0


def test_matches_metric_filters_null_excluded_when_active() -> None:
    filters = normalize_metric_range_filters(age_months_min=1, age_months_max=12)
    assert matches_metric_filters(
        age_months=6, lact=0, dim=100, value=200.0, filters=filters
    )
    assert not matches_metric_filters(
        age_months=None, lact=0, dim=100, value=200.0, filters=filters
    )


def test_metric_filters_affect_report_and_detail(db: Session) -> None:
    db.add_all(
        [
            _died(
                farm="CM",
                cow_id="301",
                event_date=dt.date(2026, 6, 10),
                lact=1,
                bdat=dt.date(2024, 6, 10),  # ~24 months
                remark="NATURAL",
                dim=80,
            ),
            _died(
                farm="CM",
                cow_id="302",
                event_date=dt.date(2026, 6, 12),
                lact=3,
                bdat=dt.date(2019, 1, 1),  # older
                remark="NATURAL",
                dim=200,
            ),
            _died(
                farm="CM",
                cow_id="303",
                event_date=dt.date(2026, 6, 14),
                lact=0,
                bdat=dt.date(2025, 12, 14),  # youngstock ~6 months
                cbrd=40,
                gndr="F",
                remark="SMALL",
            ),
        ]
    )
    db.commit()

    report = build_mortality_cost_report(
        db,
        farms=["CM"],
        stock_groups=["cows", "youngstock"],
        reasons=["NATURAL", "SMALL"],
        month_from=dt.date(2026, 6, 1),
        month_to=dt.date(2026, 6, 30),
        lact_min=1,
        lact_max=2,
        dim_min=50,
        dim_max=100,
    )
    assert report["totals"]["deaths"] == 1
    assert report["totals"]["by_category"]["cows"]["deaths"] == 1
    assert report["totals"]["by_category"]["youngstock"]["deaths"] == 0
    assert report["metric_filters"]["lact_min"] == 1
    assert report["metric_filters"]["dim_max"] == 100

    detail = list_mortality_line_detail(
        db,
        month_start=dt.date(2026, 6, 1),
        stock_group="cows",
        farms=["CM"],
        reasons=["NATURAL", "SMALL"],
        month_from=dt.date(2026, 6, 1),
        month_to=dt.date(2026, 6, 30),
        lact_min=1,
        lact_max=2,
        dim_min=50,
        dim_max=100,
    )
    assert detail["deaths"] == 1
    assert detail["animals"][0]["cow_id"] == "301"

    aged_detail = list_mortality_line_detail(
        db,
        month_start=dt.date(2026, 6, 1),
        stock_group="youngstock",
        farms=["CM"],
        reasons=["NATURAL", "SMALL"],
        month_from=dt.date(2026, 6, 1),
        month_to=dt.date(2026, 6, 30),
        dim_min=100,  # AGED days for youngstock (~182) should match
    )
    assert aged_detail["deaths"] == 1
    assert aged_detail["animals"][0]["cow_id"] == "303"
    assert aged_detail["animals"][0]["dim_kind"] == "aged"


def test_mortality_cost_page_hides_metric_filters_behind_icon() -> None:
    page = (
        Path(__file__).resolve().parents[1]
        / "templates"
        / "office_admin"
        / "mortality_cost.html"
    ).read_text(encoding="utf-8")
    category_at = page.index('aria-label="Category"')
    funnel_at = page.index('id="range-filter-btn"')
    reason_at = page.index('id="reason-dropdown"')
    modal_at = page.index('id="detail-modal"')
    assert category_at < funnel_at < reason_at < modal_at
    assert 'class="filter-funnel"' in page
    assert 'id="range-filter-panel" class="range-filter-panel" hidden' in page
    assert 'id="filter-age-min"' in page
    assert 'id="filter-lact-min"' in page
    assert 'id="filter-dim-min"' in page
    assert 'id="filter-value-min"' in page
    assert 'id="range-filter-clear"' in page
    modal = page[modal_at:page.index("{% endblock %}", modal_at)]
    assert 'id="filter-age-min"' not in modal
    assert "range-filter-btn" not in modal
    assert "filter-funnel" not in modal
    assert "Animal filters" not in page
    assert 'id="metric-filters-reset"' not in page
