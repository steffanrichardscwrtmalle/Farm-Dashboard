"""Debounced background refill of Monthly Budget rows linked to data sources.

Upstream saves (livestock forecasts, rations, HP, rents, cropping, …) call
``schedule_financial_refresh``. Requests are coalesced per fiscal year, source
prefix and farm, then the existing fill logic runs in ``replace`` mode for only
the mappings linked to those prefixes, so manual (unlinked) rows are untouched.

Production runs a single gunicorn worker, so an in-process timer is enough for
web saves. Cron/import processes refill synchronously via
``refill_after_herd_import``. Every refill (web, manual button, cron) holds
``exclusive_refill``: a thread lock plus a Postgres advisory lock, so refills in
separate processes never write the same budget cells at once.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlalchemy import text

from app.models import HERD_FARM_OPTIONS

logger = logging.getLogger(__name__)

DEBOUNCE_SECONDS = float(os.getenv("FINANCIAL_AUTOREFRESH_DEBOUNCE_SECONDS", "4"))

SOURCE_PREFIXES: frozenset[str] = frozenset(
    {
        "milk_sales",
        "stock_sales_purchases",
        "feed_purchases",
        "hp_schedules",
        "rents",
        "stock_valuations",
        "cropping",
    }
)

LIVESTOCK_PREFIXES: tuple[str, ...] = (
    "milk_sales",
    "stock_sales_purchases",
    "feed_purchases",
    "stock_valuations",
)


@dataclass
class _PendingYear:
    # Farms per prefix; None means every farm.
    farms: dict[str, set[str] | None] = field(default_factory=dict)
    user_id: int | None = None


_state_lock = threading.Lock()
_run_lock = threading.Lock()
_pending: dict[int, _PendingYear] = {}
_timer: threading.Timer | None = None


# Arbitrary app-wide key for pg_advisory_lock ("FDBR").
ADVISORY_LOCK_KEY = 0x46444252
LOCK_TIMEOUT_SECONDS = float(os.getenv("FINANCIAL_REFILL_LOCK_TIMEOUT_SECONDS", "900"))

# Herd imports change actual head counts, which feed these sources for every
# budget year (actual closing counts roll into the forecast months).
HERD_IMPORT_PREFIXES: tuple[str, ...] = (
    "milk_sales",
    "feed_purchases",
    "stock_valuations",
)
LAST_HERD_REFILL_MONTH_KEY = "financial_forecasts.last_herd_refill_month"


def _engine_for(db):
    if db is None:
        from app.db import engine

        return engine
    bind = db.get_bind()
    return getattr(bind, "engine", bind)


@contextmanager
def _db_advisory_lock(db, timeout_seconds: float) -> Iterator[None]:
    engine = _engine_for(db)
    if engine.dialect.name != "postgresql":
        yield
        return
    # A dedicated connection keeps the session-level lock across the fill's commits.
    conn = engine.connect()
    try:
        deadline = time.monotonic() + timeout_seconds
        while not conn.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": ADVISORY_LOCK_KEY}
        ).scalar():
            conn.rollback()
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "Timed out waiting for another Monthly Budget refill to finish"
                )
            time.sleep(2)
        conn.commit()
        try:
            yield
        finally:
            conn.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": ADVISORY_LOCK_KEY}
            )
            conn.commit()
    finally:
        conn.close()


@contextmanager
def exclusive_refill(db=None, *, timeout_seconds: float | None = None) -> Iterator[None]:
    """Serialise refills within this process and across web/cron processes."""
    with _run_lock:
        with _db_advisory_lock(
            db, LOCK_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
        ):
            yield


def autorefresh_enabled() -> bool:
    return os.getenv("FINANCIAL_AUTOREFRESH", "on").strip().lower() not in (
        "0",
        "off",
        "false",
        "no",
    )


def _merge_request(
    fiscal_years: Iterable[int],
    prefixes: Iterable[str],
    farms: Iterable[str] | None,
    user_id: int | None,
) -> bool:
    prefix_list = [p for p in prefixes if p in SOURCE_PREFIXES]
    year_list = sorted({int(y) for y in fiscal_years})
    if not prefix_list or not year_list:
        return False
    farm_set = (
        {f for f in farms if f in HERD_FARM_OPTIONS} if farms is not None else None
    )
    if farm_set is not None and not farm_set:
        farm_set = None
    for year in year_list:
        entry = _pending.setdefault(year, _PendingYear())
        if user_id is not None:
            entry.user_id = user_id
        for prefix in prefix_list:
            if prefix in entry.farms:
                current = entry.farms[prefix]
                if current is None or farm_set is None:
                    entry.farms[prefix] = None
                else:
                    current.update(farm_set)
            else:
                entry.farms[prefix] = None if farm_set is None else set(farm_set)
    return True


def schedule_financial_refresh(
    *,
    fiscal_years: Iterable[int],
    prefixes: Iterable[str],
    farms: Iterable[str] | None = None,
    user_id: int | None = None,
) -> None:
    """Queue a debounced refill of linked Monthly Budget rows."""
    global _timer
    if not autorefresh_enabled():
        return
    with _state_lock:
        if not _merge_request(fiscal_years, prefixes, farms, user_id):
            return
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(DEBOUNCE_SECONDS, _run_from_timer)
        _timer.daemon = True
        _timer.start()


def _take_pending() -> dict[int, _PendingYear]:
    global _pending
    with _state_lock:
        batch = _pending
        _pending = {}
        return batch


def _run_batch(db, batch: dict[int, _PendingYear]) -> dict[str, int]:
    from app.services.financial_forecast_autofill import (
        fill_financial_forecasts_from_data_sources,
    )

    totals = {"updated": 0, "skipped": 0}
    for year in sorted(batch):
        entry = batch[year]
        # Group prefixes that share the same farm scope into one fill call.
        groups: dict[tuple[str, ...] | None, list[str]] = {}
        for prefix, farms in entry.farms.items():
            key = None if farms is None else tuple(sorted(farms))
            groups.setdefault(key, []).append(prefix)
        for farm_key, prefixes in groups.items():
            try:
                result = fill_financial_forecasts_from_data_sources(
                    db,
                    fiscal_year=year,
                    farms=list(farm_key) if farm_key else None,
                    fill_mode="replace",
                    user_id=entry.user_id,
                    source_prefixes=tuple(f"{p}." for p in sorted(prefixes)),
                )
            except Exception:
                db.rollback()
                logger.exception(
                    "Financial auto-refresh failed for FY %s (%s)", year, prefixes
                )
                continue
            totals["updated"] += result["updated"]
            totals["skipped"] += result["skipped"]
    return totals


def flush_pending_refreshes(db=None) -> dict[str, int]:
    """Run queued refills now (used by the timer and by tests)."""
    global _timer
    with _state_lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
    totals = {"updated": 0, "skipped": 0}
    while True:
        batch = _take_pending()
        if not batch:
            break
        if db is not None:
            with exclusive_refill(db):
                result = _run_batch(db, batch)
        else:
            from app.db import SessionLocal

            with SessionLocal() as session:
                with exclusive_refill(session):
                    result = _run_batch(session, batch)
        totals["updated"] += result["updated"]
        totals["skipped"] += result["skipped"]
    if totals["updated"]:
        logger.info(
            "Financial auto-refresh updated %s linked cells", totals["updated"]
        )
    return totals


def _run_from_timer() -> None:
    try:
        flush_pending_refreshes()
    except Exception:
        logger.exception("Financial auto-refresh run failed")


def clear_pending_refreshes() -> None:
    global _timer, _pending
    with _state_lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        _pending = {}


def _read_setting(db, key: str) -> str | None:
    from sqlalchemy import select

    from app.models import AppSetting

    return db.scalar(select(AppSetting.value).where(AppSetting.key == key))


def _write_setting(db, key: str, value: str) -> None:
    from sqlalchemy import select

    from app.models import AppSetting

    row = db.scalar(select(AppSetting).where(AppSetting.key == key))
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def herd_refill_due_for_new_month(db, *, today: dt.date | None = None) -> bool:
    """True when no herd refill has run yet this calendar month.

    Actual/forecast month boundaries move at month end even when no herd file
    changed, so the daily import refills once per month regardless.
    """
    month = (today or dt.date.today()).strftime("%Y-%m")
    return _read_setting(db, LAST_HERD_REFILL_MONTH_KEY) != month


def refill_after_herd_import(db, *, today: dt.date | None = None) -> dict[str, int]:
    """Synchronously refill herd-driven linked rows for every budget year.

    For cron/import processes, which have no web timer. Holds the cross-process
    advisory lock so it never overlaps a web or manual refill.
    """
    from app.services.financial_forecast_autofill import (
        fill_financial_forecasts_from_data_sources,
    )

    with exclusive_refill(db):
        result = fill_financial_forecasts_from_data_sources(
            db,
            fiscal_year=None,
            all_budget_years=True,
            fill_mode="replace",
            today=today,
            source_prefixes=tuple(f"{p}." for p in HERD_IMPORT_PREFIXES),
        )
    _write_setting(
        db,
        LAST_HERD_REFILL_MONTH_KEY,
        (today or dt.date.today()).strftime("%Y-%m"),
    )
    return result


def queue_refill_after_herd_import(db=None) -> None:
    """Web-process variant: debounce via the in-process timer."""
    from app.services.benchmarking import available_fiscal_years

    schedule_financial_refresh(
        fiscal_years=available_fiscal_years(db), prefixes=HERD_IMPORT_PREFIXES
    )
