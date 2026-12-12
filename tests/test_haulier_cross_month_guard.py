"""Guards against stray cross-month haulier dates wiping a prior month."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.models import Base, MilkCollection
from app.services.haulier_import import (
    _authoritative_months,
    _dedupe_month_emails,
    _prune_stale_month_rows,
    _row_key,
    _upsert,
)


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _sept_rows() -> list[MilkCollection]:
    rows = []
    for day in range(1, 31):
        rows.append(
            MilkCollection(
                farm="CM",
                collection_date=dt.date(2026, 9, day),
                sample_id=f"{day:03d}",
                volume_litres=28000 + day,
                source_file="Cwrt Malle - 09 Sept 2026.xlsx",
                source_message_id="msg-sept",
                source_received=dt.datetime(2026, 10, 1, 7, 5, 0),
            )
        )
    return rows


def test_authoritative_months_ignores_thin_stray_month() -> None:
    prepared = [
        {"farm": "CM", "collection_date": dt.date(2026, 11, day)}
        for day in range(1, 30)
    ]
    prepared.append({"farm": "CM", "collection_date": dt.date(2026, 9, 25)})
    assert _authoritative_months(prepared) == {("CM", 2026, 11)}


def test_nov_sheet_with_sept_stray_does_not_prune_september() -> None:
    db = _session()
    for row in _sept_rows():
        db.add(row)
    db.commit()

    # November workbook is authoritative for November only; four Sept loads are
    # stray and must not enter the prune set for September.
    nov_parsed = {
        _row_key("CM", dt.date(2026, 11, day), f"n{day:02d}", None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 11, day),
            "sample_id": f"n{day:02d}",
            "volume_litres": 27000 + day,
            "source_file": "Cwrt Malle - 11 Nov  2026.xlsx",
            "source_message_id": "msg-nov",
            "source_received": dt.datetime(2026, 12, 1, 9, 45, 0),
        }
        for day in range(1, 30)
    }
    # Simulate what would happen if strays were incorrectly accepted into the
    # snapshot: prune must still refuse to touch September when months_to_prune
    # is November-only.
    months_to_prune = {("CM", 2026, 11)}
    _upsert(db, nov_parsed)
    removed = _prune_stale_month_rows(
        db, nov_parsed, months_to_prune=months_to_prune
    )
    db.commit()

    sept = db.scalars(
        select(MilkCollection).where(
            MilkCollection.farm == "CM",
            MilkCollection.collection_date >= dt.date(2026, 9, 1),
            MilkCollection.collection_date < dt.date(2026, 10, 1),
        )
    ).all()
    assert len(sept) == 30
    assert removed == 0


def test_dedupe_prefers_fuller_older_month_over_newer_strays() -> None:
    db = _session()
    for row in _sept_rows():
        db.add(row)
    # Newer Nov email contributed only four Sept-25 loads (the wipe scenario).
    for sample, volume in (("039", 28018), ("040", 28016), ("041", 28014), ("042", 28527)):
        db.add(
            MilkCollection(
                farm="CM",
                collection_date=dt.date(2026, 9, 25),
                sample_id=sample,
                volume_litres=volume,
                source_file="Cwrt Malle - 11 Nov  2026.xlsx",
                source_message_id="msg-nov",
                source_received=dt.datetime(2026, 12, 1, 9, 45, 0),
            )
        )
    db.commit()

    removed = _dedupe_month_emails(db, {"CM"})
    db.commit()

    remaining = db.scalars(
        select(MilkCollection).where(
            MilkCollection.farm == "CM",
            MilkCollection.collection_date >= dt.date(2026, 9, 1),
            MilkCollection.collection_date < dt.date(2026, 10, 1),
        )
    ).all()
    assert removed == 4
    assert len(remaining) == 30
    assert all(r.source_message_id == "msg-sept" for r in remaining)


def test_prune_still_removes_redated_loads_within_authoritative_month() -> None:
    db = _session()
    for sample, volume in (("090", 28173), ("091", 28015), ("093", 28217), ("094", 28222)):
        db.add(
            MilkCollection(
                farm="CM",
                collection_date=dt.date(2026, 7, 24),
                sample_id=sample,
                volume_litres=volume,
                source_file="Cwrt Malle - 07 July 2026.xlsx",
                source_message_id="msg-july",
                source_received=dt.datetime(2026, 8, 1, 8, 0, 0),
            )
        )
    db.commit()

    parsed = {
        _row_key("CM", dt.date(2026, 7, 24), "090", None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 7, 24),
            "sample_id": "090",
            "volume_litres": 28173,
            "source_file": "Cwrt Malle - 07 July 2026.xlsx",
            "source_message_id": "msg-july",
            "source_received": dt.datetime(2026, 8, 1, 8, 0, 0),
        },
        _row_key("CM", dt.date(2026, 7, 24), "091", None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 7, 24),
            "sample_id": "091",
            "volume_litres": 28015,
            "source_file": "Cwrt Malle - 07 July 2026.xlsx",
            "source_message_id": "msg-july",
            "source_received": dt.datetime(2026, 8, 1, 8, 0, 0),
        },
        _row_key("CM", dt.date(2026, 7, 25), "093", None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 7, 25),
            "sample_id": "093",
            "volume_litres": 28217,
            "source_file": "Cwrt Malle - 07 July 2026.xlsx",
            "source_message_id": "msg-july",
            "source_received": dt.datetime(2026, 8, 1, 8, 0, 0),
        },
        _row_key("CM", dt.date(2026, 7, 25), "094", None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 7, 25),
            "sample_id": "094",
            "volume_litres": 28222,
            "source_file": "Cwrt Malle - 07 July 2026.xlsx",
            "source_message_id": "msg-july",
            "source_received": dt.datetime(2026, 8, 1, 8, 0, 0),
        },
    }
    _upsert(db, parsed)
    removed = _prune_stale_month_rows(
        db, parsed, months_to_prune={("CM", 2026, 7)}
    )
    db.commit()
    assert removed == 2
