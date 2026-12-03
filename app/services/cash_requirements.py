"""Cash requirements: dated HP, standing order, and rent payments for the month and FY chart."""

from __future__ import annotations

import calendar
import datetime as dt
import io
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    HERD_FARM_OPTIONS,
    HpSchedule,
    RentalAgreement,
    RentalAgreementPayment,
    StandingOrder,
)
from app.services.benchmarking import fiscal_year_months
from app.services.events_common import _fiscal_year_from_date
from app.services.hp_schedules import _normalize_business, _payment_due_date
from app.services.rental_agreements import rent_payment_due_date
from app.services.standing_orders import iter_standing_order_due_dates

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

_XLSX_HEADERS = ("Date", "Type", "Business", "Name", "Amount", "Status")
_SOURCE_LABELS = {
    "hp": "HP",
    "rent": "Rent",
    "standing_order": "Standing order",
}


def _month_start(value: dt.date) -> dt.date:
    return value.replace(day=1)


def _normalize_month(value: dt.date | str | None, *, today: dt.date) -> dt.date:
    if value is None:
        return _month_start(today)
    if isinstance(value, str):
        raw = value.strip()
        if len(raw) == 7 and raw[4] == "-":
            raw = f"{raw}-01"
        value = dt.date.fromisoformat(raw)
    return _month_start(value)


def _days_in_month(month: dt.date) -> int:
    return calendar.monthrange(month.year, month.month)[1]


def _normalize_day_range(
    day_from: int | None,
    day_to: int | None,
    *,
    days_in_month: int,
) -> tuple[int, int]:
    start = 1 if day_from is None else int(day_from)
    end = days_in_month if day_to is None else int(day_to)
    if start < 1 or start > days_in_month:
        raise ValueError(f"day_from must be between 1 and {days_in_month}.")
    if end < 1 or end > days_in_month:
        raise ValueError(f"day_to must be between 1 and {days_in_month}.")
    if start > end:
        raise ValueError("day_from must be less than or equal to day_to.")
    return start, end


def _payment_day(row: dict[str, Any]) -> int:
    return int(str(row["due_date"])[8:10])


def _filter_payments_by_day(
    payments: list[dict[str, Any]],
    *,
    day_from: int,
    day_to: int,
) -> list[dict[str, Any]]:
    return [
        row
        for row in payments
        if day_from <= _payment_day(row) <= day_to
    ]


def _round_money(value: float) -> float:
    return round(value, 2)


def _source_label(source: str) -> str:
    return _SOURCE_LABELS.get(source, source or "")


def _is_paid(due_date: dt.date, today: dt.date) -> bool:
    return due_date <= today


def _payment_row(
    *,
    source: str,
    source_id: int,
    business: str,
    name: str,
    due_date: dt.date,
    amount: float,
    today: dt.date,
) -> dict[str, Any]:
    paid = _is_paid(due_date, today)
    return {
        "source": source,
        "source_id": source_id,
        "business": business,
        "name": name,
        "due_date": due_date.isoformat(),
        "due_label": due_date.strftime("%d %b %Y"),
        "amount": _round_money(amount),
        "paid": paid,
        "status": "paid" if paid else "due",
    }


def _hp_payments(
    db: Session,
    *,
    month_starts: list[dt.date],
    business: str | None,
    today: dt.date,
) -> list[dict[str, Any]]:
    month_set = set(month_starts)
    if not month_set:
        return []
    query = select(HpSchedule).where(HpSchedule.is_active.is_(True))
    if business:
        query = query.where(HpSchedule.business == business)
    rows = db.scalars(query).all()

    payments: list[dict[str, Any]] = []
    for row in rows:
        months = int(row.months)
        if months < 1:
            continue
        farm = (row.business or "CM").strip().upper()
        if farm not in HERD_FARM_OPTIONS:
            continue
        start = row.start_month.replace(day=1)
        amount = float(row.monthly_capital or 0) + float(row.monthly_interest or 0)
        if amount <= 0:
            continue
        payment_day = int(row.payment_day)
        for i in range(months):
            due = _payment_due_date(start, i, payment_day)
            if due.replace(day=1) not in month_set:
                continue
            payments.append(
                _payment_row(
                    source="hp",
                    source_id=row.id,
                    business=farm,
                    name=row.name,
                    due_date=due,
                    amount=amount,
                    today=today,
                )
            )
    return payments


def _standing_order_payments(
    db: Session,
    *,
    month_starts: list[dt.date],
    business: str | None,
    today: dt.date,
) -> list[dict[str, Any]]:
    month_set = set(month_starts)
    if not month_set:
        return []
    query = select(StandingOrder).where(StandingOrder.is_active.is_(True))
    if business:
        query = query.where(StandingOrder.business == business)
    rows = db.scalars(query).all()

    payments: list[dict[str, Any]] = []
    for row in rows:
        months = int(row.months)
        if months < 1:
            continue
        farm = (row.business or "CM").strip().upper()
        if farm not in HERD_FARM_OPTIONS:
            continue
        start = row.start_month.replace(day=1)
        amount = float(row.amount or 0)
        if amount <= 0:
            continue
        for due in iter_standing_order_due_dates(
            start_month=start,
            months=months,
            payment_day=int(row.payment_day),
            frequency=getattr(row, "frequency", None),
            interval_days=getattr(row, "interval_days", None),
        ):
            if due.replace(day=1) not in month_set:
                continue
            payments.append(
                _payment_row(
                    source="standing_order",
                    source_id=row.id,
                    business=farm,
                    name=row.name,
                    due_date=due,
                    amount=amount,
                    today=today,
                )
            )
    return payments


def _rent_payments(
    db: Session,
    *,
    month_starts: list[dt.date],
    business: str | None,
    today: dt.date,
) -> list[dict[str, Any]]:
    if not month_starts:
        return []
    query = (
        select(RentalAgreementPayment)
        .join(RentalAgreement)
        .options(selectinload(RentalAgreementPayment.agreement))
        .where(
            RentalAgreement.is_active.is_(True),
            RentalAgreementPayment.payment_month.in_(month_starts),
            RentalAgreementPayment.amount.isnot(None),
        )
    )
    if business:
        query = query.where(RentalAgreement.business == business)
    rows = db.scalars(query).all()

    payments: list[dict[str, Any]] = []
    for row in rows:
        amount = float(row.amount or 0)
        if amount <= 0:
            continue
        agreement = row.agreement
        farm = (agreement.business or "CM").strip().upper()
        if farm not in HERD_FARM_OPTIONS:
            continue
        due = rent_payment_due_date(row.payment_month, agreement.payment_day)
        payments.append(
            _payment_row(
                source="rent",
                source_id=agreement.id,
                business=farm,
                name=agreement.farm_name,
                due_date=due,
                amount=amount,
                today=today,
            )
        )
    return payments


def _sort_payments(payments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        payments,
        key=lambda row: (row["due_date"], row["source"], row["name"].lower()),
    )


def _summarise(payments: list[dict[str, Any]]) -> dict[str, float]:
    total = 0.0
    paid = 0.0
    remaining = 0.0
    for row in payments:
        amount = float(row["amount"])
        total += amount
        if row["paid"]:
            paid += amount
        else:
            remaining += amount
    return {
        "total": _round_money(total),
        "paid": _round_money(paid),
        "remaining": _round_money(remaining),
    }


def _chart_months(
    *,
    month_starts: list[dt.date],
    payments: list[dict[str, Any]],
    today: dt.date,
) -> list[dict[str, Any]]:
    current_month = _month_start(today)
    buckets: dict[str, dict[str, float]] = {
        month.isoformat(): {"total": 0.0, "paid": 0.0, "remaining": 0.0}
        for month in month_starts
    }
    for row in payments:
        month_key = row["due_date"][:7] + "-01"
        bucket = buckets.get(month_key)
        if bucket is None:
            continue
        amount = float(row["amount"])
        bucket["total"] += amount
        if row["paid"]:
            bucket["paid"] += amount
        else:
            bucket["remaining"] += amount

    return [
        {
            "month": month.isoformat(),
            "month_label": month.strftime("%b-%y"),
            "is_current": month == current_month,
            "total": _round_money(buckets[month.isoformat()]["total"]),
            "paid": _round_money(buckets[month.isoformat()]["paid"]),
            "remaining": _round_money(buckets[month.isoformat()]["remaining"]),
        }
        for month in month_starts
    ]


def build_cash_requirements_report(
    db: Session,
    *,
    business: str | None = None,
    month: dt.date | str | None = None,
    day_from: int | None = None,
    day_to: int | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Dated HP, standing-order, and rent outflows for a month, plus FY monthly requirement."""
    as_of = today or dt.date.today()
    selected_month = _normalize_month(month, today=as_of)
    days_in_month = _days_in_month(selected_month)
    selected_day_from, selected_day_to = _normalize_day_range(
        day_from, day_to, days_in_month=days_in_month
    )
    fiscal_year = _fiscal_year_from_date(selected_month)
    months = fiscal_year_months(fiscal_year)

    business_filter = None
    if business and str(business).strip():
        business_filter = _normalize_business(business)

    all_payments = _sort_payments(
        _hp_payments(
            db, month_starts=months, business=business_filter, today=as_of
        )
        + _standing_order_payments(
            db, month_starts=months, business=business_filter, today=as_of
        )
        + _rent_payments(
            db, month_starts=months, business=business_filter, today=as_of
        )
    )
    selected_iso = selected_month.isoformat()
    month_payments = _filter_payments_by_day(
        [
            row
            for row in all_payments
            if row["due_date"][:7] + "-01" == selected_iso
        ],
        day_from=selected_day_from,
        day_to=selected_day_to,
    )
    month_totals = _summarise(month_payments)
    chart_months = _chart_months(
        month_starts=months, payments=all_payments, today=as_of
    )

    return {
        "today": as_of.isoformat(),
        "fiscal_year": fiscal_year,
        "business": business_filter,
        "month": selected_iso,
        "month_label": selected_month.strftime("%b-%y"),
        "days_in_month": days_in_month,
        "day_from": selected_day_from,
        "day_to": selected_day_to,
        "payments": month_payments,
        "totals": month_totals,
        "months": chart_months,
        "year_totals": _summarise(all_payments),
        "farm_options": list(HERD_FARM_OPTIONS),
    }


def cash_requirements_xlsx_filename(
    *,
    month: dt.date,
    day_from: int,
    day_to: int,
    business: str | None = None,
) -> str:
    month_key = month.strftime("%Y-%m")
    day_part = f"days_{day_from:02d}-{day_to:02d}"
    biz = (business or "all").strip().lower().replace(" ", "_") or "all"
    return f"cash_requirements_{month_key}_{day_part}_{biz}.xlsx"


def build_cash_requirements_xlsx(report: dict[str, Any]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Cash Requirements"
    ws.append(list(_XLSX_HEADERS))
    for row in report.get("payments") or []:
        ws.append(
            [
                row.get("due_label") or row.get("due_date") or "",
                _source_label(str(row.get("source") or "")),
                row.get("business") or "",
                row.get("name") or "",
                float(row.get("amount") or 0),
                "Gone out" if row.get("paid") else "Still to go",
            ]
        )

    widths = [14, 16, 10, 28, 12, 12]
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width
    header_font = Font(bold=True)
    for cell in ws[1]:
        cell.font = header_font
    for row_idx in range(2, ws.max_row + 1):
        ws.cell(row=row_idx, column=5).number_format = "£#,##0.00"

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
