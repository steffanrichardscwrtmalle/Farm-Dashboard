"""Guards against stray cross-month haulier dates wiping a prior month."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.models import Base, MilkCollection, NmlMilkResult
from app.services.haulier_import import (
    _authoritative_months,
    _collapse_duplicate_sample_dates,
    _dedupe_month_emails,
    _drop_keys_not_in_prune_snapshots,
    _message_id_allowlist,
    _nml_date_for_sample,
    _normalize_sample_id,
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


def test_multi_resend_prune_uses_newest_email_keys_only() -> None:
    """Older Sept resends must not keep loads the newest sheet re-dated away."""
    db = _session()
    # Stale state: sample 116 sitting on 4 Sept from an early sheet.
    db.add(
        MilkCollection(
            farm="CM",
            collection_date=dt.date(2026, 9, 4),
            sample_id="116",
            volume_litres=26315,
            source_file="Cwrt Malle - 09 Sept 2026.xlsx",
            source_message_id="msg-early",
            source_received=dt.datetime(2026, 9, 5, 8, 0, 0),
        )
    )
    db.add(
        MilkCollection(
            farm="CM",
            collection_date=dt.date(2026, 9, 4),
            sample_id="113",
            volume_litres=28017,
            source_file="Cwrt Malle - 09 Sept 2026.xlsx",
            source_message_id="msg-early",
            source_received=dt.datetime(2026, 9, 5, 8, 0, 0),
        )
    )
    db.commit()

    early_key_116 = _row_key("CM", dt.date(2026, 9, 4), "116", None)
    early_key_113 = _row_key("CM", dt.date(2026, 9, 4), "113", None)
    late_key_116 = _row_key("CM", dt.date(2026, 9, 5), "116", None)
    late_key_113 = _row_key("CM", dt.date(2026, 9, 4), "113", None)

    parsed = {
        early_key_116: {
            "farm": "CM",
            "collection_date": dt.date(2026, 9, 4),
            "sample_id": "116",
            "volume_litres": 26315,
            "source_file": "Cwrt Malle - 09 Sept 2026.xlsx",
            "source_message_id": "msg-early",
            "source_received": dt.datetime(2026, 9, 5, 8, 0, 0),
        },
        early_key_113: {
            "farm": "CM",
            "collection_date": dt.date(2026, 9, 4),
            "sample_id": "113",
            "volume_litres": 28017,
            "source_file": "Cwrt Malle - 09 Sept 2026.xlsx",
            "source_message_id": "msg-early",
            "source_received": dt.datetime(2026, 9, 5, 8, 0, 0),
        },
        # Newest email re-dates 116 to 5 Sept and keeps 113 on 4 Sept.
        late_key_116: {
            "farm": "CM",
            "collection_date": dt.date(2026, 9, 5),
            "sample_id": "116",
            "volume_litres": 28016,
            "source_file": "Cwrt Malle - 09 Sept 2026.xlsx",
            "source_message_id": "msg-final",
            "source_received": dt.datetime(2026, 10, 1, 7, 5, 0),
        },
        late_key_113: {
            "farm": "CM",
            "collection_date": dt.date(2026, 9, 4),
            "sample_id": "113",
            "volume_litres": 28017,
            "source_file": "Cwrt Malle - 09 Sept 2026.xlsx",
            "source_message_id": "msg-final",
            "source_received": dt.datetime(2026, 10, 1, 7, 5, 0),
        },
    }
    # Newest email wins per-key for upsert, but prune snapshot is newest-only.
    parsed[early_key_116] = parsed[early_key_116]  # still in union
    _upsert(db, parsed)
    prune_keys = {
        ("CM", 2026, 9): {late_key_116, late_key_113},
    }
    removed = _prune_stale_month_rows(
        db,
        parsed,
        months_to_prune={("CM", 2026, 9)},
        prune_keys_by_month=prune_keys,
    )
    db.commit()

    remaining = {
        (r.collection_date, r.sample_id, r.volume_litres)
        for r in db.scalars(select(MilkCollection)).all()
    }
    assert removed == 1
    assert remaining == {
        (dt.date(2026, 9, 4), "113", 28017),
        (dt.date(2026, 9, 5), "116", 28016),
    }


def test_collapse_duplicate_sample_dates_keeps_latest_day() -> None:
    keys = {
        _row_key("CM", dt.date(2026, 9, 4), "116", None),
        _row_key("CM", dt.date(2026, 9, 5), "116", None),
        _row_key("CM", dt.date(2026, 9, 4), "113", None),
    }
    collapsed = _collapse_duplicate_sample_dates(keys)
    assert collapsed == {
        _row_key("CM", dt.date(2026, 9, 5), "116", None),
        _row_key("CM", dt.date(2026, 9, 4), "113", None),
    }


def test_flush_lets_prune_see_pending_early_email_inserts() -> None:
    """autoflush=False must not let early-resend inserts escape prune/dedupe."""
    db = _session()
    # Existing month from the final Oct email.
    for sample, volume in (("113", 28017), ("114", 28015), ("115", 28014)):
        db.add(
            MilkCollection(
                farm="CM",
                collection_date=dt.date(2026, 9, 4),
                sample_id=sample,
                volume_litres=volume,
                source_file="Cwrt Malle - 09 Sept 2026.xlsx",
                source_message_id="msg-final",
                source_received=dt.datetime(2026, 10, 1, 7, 5, 0),
            )
        )
    db.commit()

    early_keys = {
        _row_key("CM", dt.date(2026, 9, 4), sample, None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 9, 4),
            "sample_id": sample,
            "volume_litres": volume,
            "source_file": "Cwrt Malle - 09 Sept 2026.xlsx",
            "source_message_id": "msg-early",
            "source_received": dt.datetime(2026, 9, 8, 11, 14, 0),
        }
        for sample, volume in (
            ("003", 28117),
            ("004", 28216),
            ("005", 28043),
            ("006", 28215),
        )
    }
    final_keys = {
        _row_key("CM", dt.date(2026, 9, 4), sample, None): {
            "farm": "CM",
            "collection_date": dt.date(2026, 9, 4),
            "sample_id": sample,
            "volume_litres": volume,
            "source_file": "Cwrt Malle - 09 Sept 2026.xlsx",
            "source_message_id": "msg-final",
            "source_received": dt.datetime(2026, 10, 1, 7, 5, 0),
        }
        for sample, volume in (("113", 28017), ("114", 28015), ("115", 28014))
    }
    parsed = {**early_keys, **final_keys}
    prune_keys = {("CM", 2026, 9): set(final_keys)}
    _drop_keys_not_in_prune_snapshots(parsed, prune_keys)
    _upsert(db, parsed)
    db.flush()
    removed = _prune_stale_month_rows(
        db,
        parsed,
        months_to_prune={("CM", 2026, 9)},
        prune_keys_by_month=prune_keys,
    )
    removed += _dedupe_month_emails(db, {"CM"})
    db.commit()

    remaining = {
        (r.collection_date, r.sample_id)
        for r in db.scalars(select(MilkCollection)).all()
    }
    assert remaining == {
        (dt.date(2026, 9, 4), "113"),
        (dt.date(2026, 9, 4), "114"),
        (dt.date(2026, 9, 4), "115"),
    }
    assert removed >= 0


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


def test_normalize_sample_id_zero_pads() -> None:
    assert _normalize_sample_id("39") == "039"
    assert _normalize_sample_id("039") == "039"
    assert _normalize_sample_id("") == ""


def test_message_id_allowlist_from_env(monkeypatch) -> None:
    monkeypatch.setenv("HAULIER_IMPORT_MESSAGE_IDS", "msg-a, msg-b")
    assert _message_id_allowlist() == {"msg-a", "msg-b"}
    assert _message_id_allowlist(["msg-c"]) == {"msg-a", "msg-b", "msg-c"}


def test_nml_remap_stray_sept_samples_to_november_dates() -> None:
    """Mistyped Sept headers in a Nov sheet remap via NML sample dates."""
    db = _session()
    for sample_id, day in (("039", 25), ("040", 25), ("041", 25), ("042", 26)):
        db.add(
            NmlMilkResult(
                farm="CM",
                producer_ref="389000184",
                sample_date=dt.date(2026, 11, day),
                sample_id=sample_id,
            )
        )
    db.commit()

    authoritative = {("CM", 2026, 11)}
    assert (
        _nml_date_for_sample(
            db, farm="CM", sample_id="039", authoritative=authoritative
        )
        == dt.date(2026, 11, 25)
    )
    assert (
        _nml_date_for_sample(
            db, farm="CM", sample_id="042", authoritative=authoritative
        )
        == dt.date(2026, 11, 26)
    )
    # Sample numbers recycle — a June NML hit must not win for a Nov sheet.
    db.add(
        NmlMilkResult(
            farm="CM",
            producer_ref="389000184",
            sample_date=dt.date(2026, 6, 5),
            sample_id="042",
        )
    )
    db.commit()
    assert (
        _nml_date_for_sample(
            db, farm="CM", sample_id="042", authoritative=authoritative
        )
        == dt.date(2026, 11, 26)
    )
    assert (
        _nml_date_for_sample(
            db, farm="CM", sample_id="999", authoritative=authoritative
        )
        is None
    )
