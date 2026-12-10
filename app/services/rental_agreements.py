"""Land rental agreements and monthly rent schedules for benchmarking."""

from __future__ import annotations

import calendar
import datetime as dt
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models import HERD_FARM_OPTIONS, RentalAgreement, RentalAgreementPayment
from app.services.benchmarking import (
    ration_month_range,
    ration_period_meta,
)
from app.services.events_common import (
    _fiscal_year_calendar_bounds,
    _fiscal_year_from_date,
)
from app.services.hp_schedules import _add_month, _normalize_start_month


def _normalize_business(business: str) -> str:
    normalized = business.strip().upper()
    if normalized not in HERD_FARM_OPTIONS:
        raise ValueError(f"Business must be one of: {', '.join(HERD_FARM_OPTIONS)}")
    return normalized


def _normalize_farm_name(farm_name: str) -> str:
    normalized = farm_name.strip()
    if not normalized:
        raise ValueError("Farm name is required")
    return normalized


def _normalize_farm_size(farm_size: float) -> float:
    try:
        value = float(farm_size)
    except (TypeError, ValueError) as exc:
        raise ValueError("Farm size must be a number") from exc
    if value < 0:
        raise ValueError("Farm size cannot be negative")
    return value


def _normalize_payment_day(payment_day: int | None) -> int:
    try:
        value = 1 if payment_day is None else int(payment_day)
    except (TypeError, ValueError) as exc:
        raise ValueError("Payment day must be a whole number") from exc
    if value < 1 or value > 31:
        raise ValueError("Payment day must be between 1 and 31")
    return value


def rent_payment_due_date(payment_month: dt.date, payment_day: int | None) -> dt.date:
    """Calendar date the rent goes out in payment_month (clamped to month length)."""
    month = _month_start(payment_month)
    day = min(
        _normalize_payment_day(payment_day),
        calendar.monthrange(month.year, month.month)[1],
    )
    return dt.date(month.year, month.month, day)


def _round_money(value: float) -> float:
    return round(value, 2)


def _per_acre(total: float | None, farm_size: float | None) -> float | None:
    if total is None or farm_size is None or farm_size <= 0:
        return None
    return round(total / farm_size, 2)


def _month_start(value: dt.date) -> dt.date:
    return value.replace(day=1)


def _prior_year_month(month: dt.date) -> dt.date:
    return dt.date(month.year - 1, month.month, 1)


def _amount_from_prior_years(
    stored: dict[dt.date, float], month: dt.date
) -> float | None:
    if not stored:
        return None
    earliest = min(stored)
    cursor = _prior_year_month(month)
    while cursor >= earliest:
        value = stored.get(cursor)
        if value is not None:
            return value
        cursor = _prior_year_month(cursor)
    return None


def _serialize_agreement(
    agreement: RentalAgreement,
    *,
    months: list[dt.date],
    amounts_by_month: dict[dt.date, float],
) -> dict[str, Any]:
    amounts: dict[str, float | None] = {}
    entered: dict[str, float | None] = {}
    total = 0.0
    has_amount = False
    for month in months:
        stored = amounts_by_month.get(month)
        entered[month.isoformat()] = stored
        value = (
            stored if stored is not None else _amount_from_prior_years(amounts_by_month, month)
        )
        amounts[month.isoformat()] = value
        if value is not None:
            total += value
            has_amount = True
    year_total = _round_money(total) if has_amount else None
    return {
        "id": agreement.id,
        "business": agreement.business,
        "farm_name": agreement.farm_name,
        "farm_size": agreement.farm_size,
        "payment_day": int(agreement.payment_day or 1),
        "sort_order": agreement.sort_order,
        "amounts": amounts,
        "entered_amounts": entered,
        "total": year_total,
        "per_acre": _per_acre(year_total, agreement.farm_size),
    }


def _empty_month_totals(months: list[dt.date]) -> dict[str, float | None]:
    return {month.isoformat(): None for month in months}


def _sum_month_maps(
    maps: list[dict[str, float | None]],
    months: list[dt.date],
) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    for month in months:
        key = month.isoformat()
        values = [m[key] for m in maps if m.get(key) is not None]
        result[key] = _round_money(sum(values)) if values else None
    return result


def _totals_payload(
    amounts: dict[str, float | None],
    months: list[dt.date],
) -> dict[str, Any]:
    values = [amounts[month.isoformat()] for month in months if amounts.get(month.isoformat()) is not None]
    total = _round_money(sum(values)) if values else None
    return {"amounts": amounts, "total": total}


def list_rental_agreements(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(RentalAgreement)
        .where(RentalAgreement.is_active.is_(True))
        .order_by(
            RentalAgreement.business,
            RentalAgreement.sort_order,
            RentalAgreement.farm_name,
        )
    ).all()
    return [
        {
            "id": row.id,
            "business": row.business,
            "farm_name": row.farm_name,
            "farm_size": row.farm_size,
            "payment_day": int(row.payment_day or 1),
            "sort_order": row.sort_order,
        }
        for row in rows
    ]


def create_rental_agreement(
    db: Session,
    *,
    business: str,
    farm_name: str,
    farm_size: float,
    payment_day: int = 1,
    user_id: int | None = None,
) -> dict[str, Any]:
    business = _normalize_business(business)
    farm_name = _normalize_farm_name(farm_name)
    farm_size = _normalize_farm_size(farm_size)
    payment_day = _normalize_payment_day(payment_day)

    existing = db.scalars(
        select(RentalAgreement).where(
            RentalAgreement.business == business,
            func.lower(RentalAgreement.farm_name) == farm_name.lower(),
        )
    ).first()
    if existing is not None:
        if existing.is_active:
            raise ValueError(f"A rental agreement for '{farm_name}' already exists on {business}")
        existing.is_active = True
        existing.farm_name = farm_name
        existing.farm_size = farm_size
        existing.payment_day = payment_day
        existing.updated_by_user_id = user_id
        db.commit()
        db.refresh(existing)
        return {
            "id": existing.id,
            "business": existing.business,
            "farm_name": existing.farm_name,
            "farm_size": existing.farm_size,
            "payment_day": int(existing.payment_day or 1),
            "sort_order": existing.sort_order,
        }

    max_sort = db.scalar(select(func.max(RentalAgreement.sort_order))) or 0
    agreement = RentalAgreement(
        business=business,
        farm_name=farm_name,
        farm_size=farm_size,
        payment_day=payment_day,
        sort_order=int(max_sort) + 1,
        created_by_user_id=user_id,
        updated_by_user_id=user_id,
    )
    db.add(agreement)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"A rental agreement for '{farm_name}' already exists on {business}") from exc
    db.refresh(agreement)
    return {
        "id": agreement.id,
        "business": agreement.business,
        "farm_name": agreement.farm_name,
        "farm_size": agreement.farm_size,
        "payment_day": int(agreement.payment_day or 1),
        "sort_order": agreement.sort_order,
    }


def update_rental_agreement(
    db: Session,
    *,
    agreement_id: int,
    business: str,
    farm_name: str,
    farm_size: float,
    payment_day: int = 1,
    user_id: int | None = None,
) -> dict[str, Any]:
    agreement = db.get(RentalAgreement, agreement_id)
    if agreement is None or not agreement.is_active:
        raise ValueError("Rental agreement not found")

    business = _normalize_business(business)
    farm_name = _normalize_farm_name(farm_name)
    farm_size = _normalize_farm_size(farm_size)
    payment_day = _normalize_payment_day(payment_day)

    clash = db.scalars(
        select(RentalAgreement).where(
            RentalAgreement.business == business,
            func.lower(RentalAgreement.farm_name) == farm_name.lower(),
            RentalAgreement.id != agreement_id,
            RentalAgreement.is_active.is_(True),
        )
    ).first()
    if clash is not None:
        raise ValueError(f"A rental agreement for '{farm_name}' already exists on {business}")

    agreement.business = business
    agreement.farm_name = farm_name
    agreement.farm_size = farm_size
    agreement.payment_day = payment_day
    agreement.updated_by_user_id = user_id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"A rental agreement for '{farm_name}' already exists on {business}") from exc
    db.refresh(agreement)
    return {
        "id": agreement.id,
        "business": agreement.business,
        "farm_name": agreement.farm_name,
        "farm_size": agreement.farm_size,
        "payment_day": int(agreement.payment_day or 1),
        "sort_order": agreement.sort_order,
    }


def deactivate_rental_agreement(db: Session, *, agreement_id: int) -> None:
    agreement = db.get(RentalAgreement, agreement_id)
    if agreement is None or not agreement.is_active:
        raise ValueError("Rental agreement not found")
    agreement.is_active = False
    db.commit()


def save_rental_payments(
    db: Session,
    *,
    fiscal_year: int | None,
    rows: list[dict[str, Any]],
    user_id: int | None = None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, int]:
    """Upsert monthly rent amounts for the visible fiscal year or date range."""
    months = set(
        ration_month_range(
            fiscal_year=fiscal_year, month_from=month_from, month_to=month_to
        )
    )
    updated = 0
    cleared = 0

    for row in rows:
        agreement_id = int(row["agreement_id"])
        agreement = db.get(RentalAgreement, agreement_id)
        if agreement is None or not agreement.is_active:
            raise ValueError(f"Rental agreement {agreement_id} not found")

        payment_month = row["payment_month"]
        if isinstance(payment_month, str):
            payment_month = dt.date.fromisoformat(payment_month)
        payment_month = _month_start(payment_month)
        if payment_month not in months:
            label = (
                f"fiscal year {fiscal_year}"
                if fiscal_year is not None
                else "the selected date range"
            )
            raise ValueError(
                f"Payment month {payment_month.isoformat()} is outside {label}"
            )

        raw_amount = row.get("amount")
        existing = db.scalars(
            select(RentalAgreementPayment).where(
                RentalAgreementPayment.agreement_id == agreement_id,
                RentalAgreementPayment.payment_month == payment_month,
            )
        ).first()

        if raw_amount is None or raw_amount == "":
            if existing is not None:
                db.delete(existing)
                cleared += 1
            continue

        amount = float(raw_amount)
        if amount < 0:
            raise ValueError("Rent amount cannot be negative")
        amount = _round_money(amount)

        if existing is None:
            db.add(
                RentalAgreementPayment(
                    agreement_id=agreement_id,
                    payment_month=payment_month,
                    amount=amount,
                    updated_by_user_id=user_id,
                )
            )
        else:
            existing.amount = amount
            existing.updated_by_user_id = user_id
        updated += 1

    db.commit()
    return {"updated": updated, "cleared": cleared}


def build_rental_agreements_report(
    db: Session,
    *,
    fiscal_year: int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[str, Any]:
    months = ration_month_range(
        fiscal_year=fiscal_year, month_from=month_from, month_to=month_to
    )
    agreements = db.scalars(
        select(RentalAgreement)
        .where(RentalAgreement.is_active.is_(True))
        .order_by(
            RentalAgreement.business,
            RentalAgreement.sort_order,
            RentalAgreement.farm_name,
        )
    ).all()
    agreement_ids = [row.id for row in agreements]

    payments_by_agreement: dict[int, dict[dt.date, float]] = {
        agreement_id: {} for agreement_id in agreement_ids
    }
    if agreement_ids:
        payment_query = select(RentalAgreementPayment).where(
            RentalAgreementPayment.agreement_id.in_(agreement_ids),
            RentalAgreementPayment.amount.isnot(None),
        )
        if months:
            payment_query = payment_query.where(
                RentalAgreementPayment.payment_month <= months[-1]
            )
        payments = db.scalars(payment_query).all()
        for payment in payments:
            payments_by_agreement.setdefault(payment.agreement_id, {})[
                _month_start(payment.payment_month)
            ] = float(payment.amount)

    serialized = [
        _serialize_agreement(
            agreement,
            months=months,
            amounts_by_month=payments_by_agreement.get(agreement.id, {}),
        )
        for agreement in agreements
    ]

    by_business: dict[str, list[dict[str, float | None]]] = {
        farm: [] for farm in HERD_FARM_OPTIONS
    }
    for row in serialized:
        by_business.setdefault(row["business"], []).append(row["amounts"])

    business_totals: dict[str, dict[str, Any]] = {}
    for farm in HERD_FARM_OPTIONS:
        amounts = _sum_month_maps(by_business.get(farm, []), months)
        business_totals[farm] = _totals_payload(amounts, months)

    all_amounts = [business_totals[farm]["amounts"] for farm in HERD_FARM_OPTIONS]
    business_totals["Total"] = _totals_payload(
        _sum_month_maps(all_amounts, months), months
    )

    return {
        **ration_period_meta(months, fiscal_year, db=db),
        "months": [month.isoformat() for month in months],
        "month_labels": [month.strftime("%b-%y") for month in months],
        "agreements": serialized,
        "business_totals": business_totals,
    }


def build_rental_payment_index(
    db: Session,
    *,
    fiscal_year: int | None,
    month_from: dt.date | None = None,
    month_to: dt.date | None = None,
) -> dict[tuple[str, dt.date], float]:
    """Monthly rent totals keyed by (business, month) for financial autofill."""
    report = build_rental_agreements_report(
        db, fiscal_year=fiscal_year, month_from=month_from, month_to=month_to
    )
    index: dict[tuple[str, dt.date], float] = {}
    for farm in HERD_FARM_OPTIONS:
        amounts = report["business_totals"].get(farm, {}).get("amounts", {})
        for month_iso, value in amounts.items():
            if value is None:
                continue
            index[(farm, dt.date.fromisoformat(month_iso))] = float(value)
    return index


def build_rental_payment_chart(
    db: Session,
    *,
    as_of: dt.date | None = None,
    business: str | None = None,
    from_month: dt.date | str | None = None,
    to_month: dt.date | str | None = None,
) -> dict[str, Any]:
    """Sum rental payments by month from the current fiscal-year start."""
    as_of = as_of or dt.date.today()
    fiscal_year = _fiscal_year_from_date(as_of)
    fy_start, _fy_end = _fiscal_year_calendar_bounds(fiscal_year)

    business_filter = None
    if business and str(business).strip():
        business_filter = _normalize_business(business)

    query = (
        select(RentalAgreementPayment)
        .join(RentalAgreement)
        .options(selectinload(RentalAgreementPayment.agreement))
        .where(
            RentalAgreement.is_active.is_(True),
            RentalAgreementPayment.amount.isnot(None),
        )
    )
    if business_filter:
        query = query.where(RentalAgreement.business == business_filter)
    rows = db.scalars(query).all()

    amount_by_month: dict[dt.date, float] = {}
    count_by_month: dict[dt.date, int] = {}
    data_max = fy_start

    for row in rows:
        amount = float(row.amount or 0)
        if amount <= 0:
            continue
        agreement = row.agreement
        farm = (agreement.business or "CM").strip().upper()
        if farm not in HERD_FARM_OPTIONS:
            continue
        due = rent_payment_due_date(row.payment_month, agreement.payment_day)
        month_key = due.replace(day=1)
        if month_key < fy_start:
            continue
        amount_by_month[month_key] = amount_by_month.get(month_key, 0.0) + amount
        count_by_month[month_key] = count_by_month.get(month_key, 0) + 1
        if month_key > data_max:
            data_max = month_key

    if not amount_by_month:
        data_max = fy_start

    available_from = fy_start
    available_to = data_max

    range_from = available_from
    range_to = available_to
    if from_month is not None and str(from_month).strip():
        range_from = _normalize_start_month(from_month)
    if to_month is not None and str(to_month).strip():
        range_to = _normalize_start_month(to_month)
    if range_from < available_from:
        range_from = available_from
    if range_to > available_to:
        range_to = available_to
    if range_to < range_from:
        range_to = range_from

    months_out: list[dict[str, Any]] = []
    cursor = range_from
    while cursor <= range_to:
        total = round(amount_by_month.get(cursor, 0.0), 2)
        months_out.append(
            {
                "month": cursor.isoformat(),
                "month_label": cursor.strftime("%b-%y"),
                "total": total,
                "payment_count": int(count_by_month.get(cursor, 0)),
            }
        )
        cursor = _add_month(cursor, 1)

    return {
        "fiscal_year": fiscal_year,
        "business": business_filter,
        "from_month": range_from.isoformat(),
        "to_month": range_to.isoformat(),
        "available_from": available_from.isoformat(),
        "available_to": available_to.isoformat(),
        "months": months_out,
        "totals": {
            "total": round(sum(m["total"] for m in months_out), 2),
            "payment_count": sum(m["payment_count"] for m in months_out),
        },
    }
