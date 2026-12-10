"""Tests for debounced background refill of linked Monthly Budget rows."""

from __future__ import annotations

import datetime as dt
import threading

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base, FinancialForecastLine, FinancialForecastMapping
from app.services import financial_autorefresh as autorefresh
from app.services.financial_forecasts import (
    list_financial_mappings,
    seed_financial_forecasts_if_empty,
)
from app.services.hp_schedules import create_hp_schedule

FISCAL_YEAR = 2027


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    seed_financial_forecasts_if_empty(session)
    yield session
    session.close()


@pytest.fixture(autouse=True)
def _reset_queue(monkeypatch):
    monkeypatch.setenv("FINANCIAL_AUTOREFRESH", "on")
    autorefresh.clear_pending_refreshes()
    yield
    autorefresh.clear_pending_refreshes()


def _mapping(db: Session, heading: str) -> FinancialForecastMapping:
    row = db.scalars(
        select(FinancialForecastMapping).where(
            FinancialForecastMapping.heading == heading
        )
    ).first()
    assert row is not None
    return row


def _line(db: Session, mapping_id: int, month: dt.date, farm: str):
    return db.scalar(
        select(FinancialForecastLine).where(
            FinancialForecastLine.fiscal_year == FISCAL_YEAR,
            FinancialForecastLine.mapping_id == mapping_id,
            FinancialForecastLine.forecast_month == month,
            FinancialForecastLine.farm == farm,
        )
    )


def test_queued_hp_refresh_fills_linked_rows_and_keeps_manual_cells(
    db: Session,
) -> None:
    capital = _mapping(db, "Budget Capital Repayment HP")
    manual_id = next(
        row["id"] for row in list_financial_mappings(db) if not row.get("data_sources")
    )
    april = dt.date(2026, 4, 1)
    db.add(
        FinancialForecastLine(
            fiscal_year=FISCAL_YEAR,
            forecast_month=april,
            mapping_id=manual_id,
            farm="CM",
            amount=123.0,
        )
    )
    db.commit()

    create_hp_schedule(
        db,
        name="Tractor",
        business="CM",
        description="",
        monthly_capital=1000,
        monthly_interest=100,
        months=12,
        payment_day=18,
        start_month="2026-04",
    )
    autorefresh.schedule_financial_refresh(
        fiscal_years=[FISCAL_YEAR], prefixes=["hp_schedules"]
    )
    result = autorefresh.flush_pending_refreshes(db)

    assert result["updated"] > 0
    assert _line(db, capital.id, april, "CM").amount == 1000
    assert _line(db, manual_id, april, "CM").amount == 123.0


def test_requests_coalesce_by_year_prefix_and_farm() -> None:
    autorefresh.schedule_financial_refresh(
        fiscal_years=[2027], prefixes=["feed_purchases"], farms=["CM"]
    )
    autorefresh.schedule_financial_refresh(
        fiscal_years=[2027, 2028], prefixes=["feed_purchases"], farms=["GAD"]
    )
    autorefresh.schedule_financial_refresh(
        fiscal_years=[2027], prefixes=["rents", "not_a_source"]
    )
    pending = autorefresh._pending
    assert set(pending) == {2027, 2028}
    assert pending[2027].farms == {"feed_purchases": {"CM", "GAD"}, "rents": None}
    assert pending[2028].farms == {"feed_purchases": {"GAD"}}

    autorefresh.schedule_financial_refresh(
        fiscal_years=[2028], prefixes=["feed_purchases"]
    )
    assert pending[2028].farms == {"feed_purchases": None}


def test_debounce_runs_one_batch_for_many_saves(monkeypatch) -> None:
    calls: list[dict] = []
    done = threading.Event()

    def fake_run_batch(_db, batch):
        calls.append({year: dict(entry.farms) for year, entry in batch.items()})
        done.set()
        return {"updated": 0, "skipped": 0}

    class _FakeSession:
        def __enter__(self):
            return sessionmaker(bind=create_engine("sqlite://"))()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(autorefresh, "_run_batch", fake_run_batch)
    monkeypatch.setattr(autorefresh, "DEBOUNCE_SECONDS", 0.05)
    monkeypatch.setattr("app.db.SessionLocal", lambda: _FakeSession())

    for _ in range(20):
        autorefresh.schedule_financial_refresh(
            fiscal_years=[2027], prefixes=["milk_sales", "stock_valuations"]
        )
    assert done.wait(2)
    assert len(calls) == 1
    assert calls[0] == {2027: {"milk_sales": None, "stock_valuations": None}}


def test_disabled_flag_skips_queue(monkeypatch) -> None:
    monkeypatch.setenv("FINANCIAL_AUTOREFRESH", "off")
    autorefresh.schedule_financial_refresh(fiscal_years=[2027], prefixes=["rents"])
    assert autorefresh._pending == {}


def test_affected_fiscal_years_scopes_single_year_and_later(db: Session) -> None:
    from app.api.benchmarking_routes import _affected_fiscal_years
    from app.services.benchmarking import available_fiscal_years

    options = available_fiscal_years(db)
    first = options[0]
    assert _affected_fiscal_years(first, None, None, db=db) == [first]
    assert _affected_fiscal_years(first, None, None, db=db, include_later=True) == options
    assert _affected_fiscal_years(None, None, None, db=db) == options


def test_deactivated_hp_schedule_clears_source_filled_cells(db: Session) -> None:
    from app.services.financial_forecast_autofill import (
        fill_financial_forecasts_from_data_sources,
    )
    from app.services.hp_schedules import deactivate_hp_schedule

    capital = _mapping(db, "Budget Capital Repayment HP")
    april = dt.date(2026, 4, 1)
    may = dt.date(2026, 5, 1)
    schedule = create_hp_schedule(
        db,
        name="Loader",
        business="CM",
        description="",
        monthly_capital=700,
        monthly_interest=10,
        months=12,
        payment_day=18,
        start_month="2026-04",
    )
    fill_financial_forecasts_from_data_sources(
        db, fiscal_year=FISCAL_YEAR, source_prefixes=("hp_schedules.",)
    )
    assert _line(db, capital.id, april, "CM").amount == 700
    assert _line(db, capital.id, april, "CM").source_filled is True

    # A value a user typed into the row (e.g. before it was linked) is kept.
    typed = _line(db, capital.id, may, "CM")
    typed.amount = 55.0
    typed.source_filled = False
    db.commit()

    deactivate_hp_schedule(db, schedule_id=schedule["id"])
    result = fill_financial_forecasts_from_data_sources(
        db, fiscal_year=FISCAL_YEAR, source_prefixes=("hp_schedules.",)
    )
    assert result["updated"] >= 1
    assert _line(db, capital.id, april, "CM") is None
    assert _line(db, capital.id, may, "CM").amount == 55.0


def test_failed_source_build_does_not_clear_cells(db: Session, monkeypatch) -> None:
    from app.services import financial_forecast_autofill as autofill

    capital = _mapping(db, "Budget Capital Repayment HP")
    april = dt.date(2026, 4, 1)
    create_hp_schedule(
        db,
        name="Mixer",
        business="CM",
        description="",
        monthly_capital=300,
        monthly_interest=5,
        months=12,
        payment_day=1,
        start_month="2026-04",
    )
    autofill.fill_financial_forecasts_from_data_sources(
        db, fiscal_year=FISCAL_YEAR, source_prefixes=("hp_schedules.",)
    )

    def boom(*_args, **_kwargs):
        raise RuntimeError("source down")

    monkeypatch.setattr(autofill, "build_hp_payment_index", boom)
    autofill.fill_financial_forecasts_from_data_sources(
        db, fiscal_year=FISCAL_YEAR, source_prefixes=("hp_schedules.",)
    )
    assert _line(db, capital.id, april, "CM").amount == 300


def test_refill_after_herd_import_records_month(db: Session, monkeypatch) -> None:
    calls: list[dict] = []

    def fake_fill(_db, **kwargs):
        calls.append(kwargs)
        return {"updated": 3, "skipped": 0, "mappings_filled": 1}

    monkeypatch.setattr(
        "app.services.financial_forecast_autofill.fill_financial_forecasts_from_data_sources",
        fake_fill,
    )
    today = dt.date(2026, 12, 10)
    assert autorefresh.herd_refill_due_for_new_month(db, today=today)
    result = autorefresh.refill_after_herd_import(db, today=today)
    assert result["updated"] == 3
    assert calls[0]["all_budget_years"] is True
    assert set(calls[0]["source_prefixes"]) == {
        "milk_sales.",
        "feed_purchases.",
        "stock_valuations.",
    }
    assert not autorefresh.herd_refill_due_for_new_month(db, today=today)
    assert autorefresh.herd_refill_due_for_new_month(db, today=dt.date(2027, 1, 1))
