"""Tests for sales payments Office Admin workflow."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base, CattleSaleLine, CowEvent, SalesPaymentRecord, User
from app.services.events_common import SALES_TABLE_REASON_ORDER
from app.services.sales_payments import list_sales_payments, normalize_sales_reasons


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session.add(
        CowEvent(
            farm="CM",
            cow_id="3001",
            etag="UK740651125211",
            event="SOLD",
            event_date=dt.date(2026, 6, 4),
            dest="EUROFARM",
            remark=None,
            gndr="F",
            bdat=dt.date(2022, 1, 1),
        )
    )
    session.add(
        CowEvent(
            farm="CM",
            cow_id="3002",
            etag="UK740651329749",
            event="SOLD",
            event_date=dt.date(2026, 6, 10),
            dest="EUROFARM",
            remark="CAR16",
            gndr="M",
            bdat=dt.date(2021, 6, 1),
        )
    )
    session.add(
        CattleSaleLine(
            farm="CM",
            etag="UK740651125211",
            sale_date=dt.date(2026, 6, 5),
            cold_weight_kg=402.0,
            reject_kg=0.0,
            amount_gbp=1234.56,
        )
    )
    session.commit()
    yield session
    session.close()


def test_normalize_sales_reasons_all_selected_includes_beef() -> None:
    selected = normalize_sales_reasons(["CULL", "TB", "OFS", "Beef", "Dairy"])
    assert selected == list(SALES_TABLE_REASON_ORDER)


def test_normalize_sales_reasons_beef_only() -> None:
    assert normalize_sales_reasons(["Beef"]) == ["Beef"]


def test_normalize_sales_reasons_empty_defaults_to_all() -> None:
    assert normalize_sales_reasons(None) == list(SALES_TABLE_REASON_ORDER)


def test_list_sales_payments_includes_matched_cattle_sale_amount(db: Session) -> None:
    result = list_sales_payments(db, farms=["CM"])
    by_etag = {row["etag"]: row for row in result["rows"]}
    assert by_etag["UK740651125211"]["amount_gbp"] == 1234.56
    assert by_etag["UK740651329749"]["amount_gbp"] is None


def test_list_sales_payments_filters_tb_remarks(db: Session) -> None:
    db.add(
        CowEvent(
            farm="CM",
            cow_id="3003",
            etag="UK740651TB001",
            event="SOLD",
            event_date=dt.date(2026, 6, 12),
            dest="MARKET",
            remark="TB",
            gndr="F",
            bdat=dt.date(2020, 1, 1),
        )
    )
    db.add(
        CowEvent(
            farm="CM",
            cow_id="3004",
            etag="UK740651TB002",
            event="SOLD",
            event_date=dt.date(2026, 6, 13),
            dest="MARKET",
            remark="CAR11",
            gndr="F",
            bdat=dt.date(2020, 2, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["CM"], reasons=["TB"])
    etags = {row["etag"] for row in result["rows"]}
    assert etags == {"UK740651TB001", "UK740651TB002"}


def test_list_sales_payments_has_amount_filter(db: Session) -> None:
    result = list_sales_payments(db, farms=["CM"], has_amount=True)
    assert result["total"] == 1
    assert result["rows"][0]["etag"] == "UK740651125211"


def test_list_sales_payments_includes_rejected_sale(db: Session) -> None:
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210100",
            etag="UK752261210100",
            event="SOLD",
            event_date=dt.date(2026, 6, 4),
            dest="EUROFARM",
            remark="CAR16",
            gndr="M",
            bdat=dt.date(2023, 3, 20),
        )
    )
    db.add(
        CattleSaleLine(
            farm="GAD",
            etag="UK752261210100",
            sale_date=dt.date(2026, 6, 5),
            cold_weight_kg=287.5,
            reject_kg=287.5,
            amount_gbp=0.0,
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["GAD"], has_amount=True)
    row = next(r for r in result["rows"] if r["etag"] == "UK752261210100")
    assert row["sale_rejected"] is True
    assert row["has_sale_amount"] is True
    assert row["amount_gbp"] == 0.0


def test_list_sales_payments_matches_foreign_etag_zero_padding(db: Session) -> None:
    # DairyComp keeps leading zeros after country letters; Eurofarm drops them.
    db.add(
        CowEvent(
            farm="CM",
            cow_id="214283270",
            etag="BE000214283270",
            event="SOLD",
            event_date=dt.date(2026, 6, 8),
            dest="EUROFARM",
            remark="CAR16",
            gndr="M",
            bdat=dt.date(2024, 1, 15),
        )
    )
    db.add(
        CattleSaleLine(
            farm="CM",
            etag="BE214283270",
            sale_date=dt.date(2026, 6, 9),
            cold_weight_kg=310.0,
            reject_kg=0.0,
            amount_gbp=888.0,
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["CM"])
    row = next(r for r in result["rows"] if r["etag"] == "BE000214283270")
    assert row["amount_gbp"] == 888.0
    assert row["has_sale_amount"] is True


def test_list_sales_payments_matches_pathway_calf_amount(db: Session) -> None:
    db.add(
        CowEvent(
            farm="CM",
            cow_id="135074",
            etag="UK740651135074",
            event="SOLD",
            event_date=dt.date(2026, 6, 29),
            dest="PATHWAY",
            gndr="M",
            bdat=dt.date(2026, 5, 1),
        )
    )
    db.add(
        CattleSaleLine(
            farm="CM",
            etag="UK740651135074",
            sale_date=dt.date(2026, 6, 29),
            kill_date=dt.date(2026, 6, 29),
            cold_weight_kg=64.0,
            amount_gbp=460.0,
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["CM"], has_amount=True)
    row = next(r for r in result["rows"] if r["etag"] == "UK740651135074")
    assert row["amount_gbp"] == 460.0
    assert row["has_sale_amount"] is True


def test_list_sales_payments_matches_buitelaar_calf_amount(db: Session) -> None:
    db.add(
        CowEvent(
            farm="CM",
            cow_id="135200",
            etag="UK740651135200",
            event="SOLD",
            event_date=dt.date(2026, 7, 23),
            dest="BUITELAAR",
            gndr="M",
            bdat=dt.date(2026, 6, 21),
        )
    )
    db.add(
        CattleSaleLine(
            farm="CM",
            etag="UK740651135200",
            sale_date=dt.date(2026, 7, 23),
            kill_date=dt.date(2026, 7, 23),
            cold_weight_kg=56.0,
            amount_gbp=365.0,
            buyer="Buitelaar",
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["CM"], has_amount=True)
    row = next(r for r in result["rows"] if r["etag"] == "UK740651135200")
    assert row["amount_gbp"] == 365.0
    assert row["has_sale_amount"] is True


def test_list_sales_payments_includes_game_event(db: Session) -> None:
    """GAME JV exits appear on the sales payments queue with DEST=GAMEJV - remark."""
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210200",
            etag="UK752261210200",
            event="GAME",
            event_date=dt.date(2026, 5, 15),
            dest="GAMECHANGER",
            remark="BATCH15",
            gndr="M",
            bdat=dt.date(2024, 4, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["GAD"])
    etags = {row["etag"] for row in result["rows"]}
    assert "UK752261210200" in etags
    row = next(r for r in result["rows"] if r["etag"] == "UK752261210200")
    assert row["event_date"] == "2026-05-15"
    assert row["dest"] == "GAMEJV - BATCH15"


def test_list_sales_payments_includes_path_event(db: Session) -> None:
    """PATH JV exits appear on the sales payments queue with DEST=PATHJV."""
    db.add(
        CowEvent(
            farm="CM",
            cow_id="135300",
            etag="UK740651135300",
            event="PATH",
            event_date=dt.date(2026, 5, 20),
            dest="PATHWAY",
            gndr="M",
            bdat=dt.date(2026, 3, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["CM"])
    etags = {row["etag"] for row in result["rows"]}
    assert "UK740651135300" in etags
    row = next(r for r in result["rows"] if r["etag"] == "UK740651135300")
    assert row["dest"] == "PATHJV"


def test_list_sales_payments_jv_exit_dest_is_display_label(db: Session) -> None:
    """GAME→GAMEJV - remark, PATH/PATHWAY→PATHJV; SOLD keeps event.dest."""
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210400",
            etag="UK752261210400",
            event="GAME",
            event_date=dt.date(2026, 5, 1),
            dest=None,
            remark="BATCH15",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.add(
        CowEvent(
            farm="CM",
            cow_id="135400",
            etag="UK740651135400",
            event="PATHWAY",
            event_date=dt.date(2026, 5, 2),
            dest="SOMETHING_ELSE",
            gndr="M",
            bdat=dt.date(2025, 1, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["CM", "GAD"])
    by_etag = {row["etag"]: row for row in result["rows"]}
    assert by_etag["UK752261210400"]["dest"] == "GAMEJV - BATCH15"
    assert by_etag["UK740651135400"]["dest"] == "PATHJV"
    # Fixture SOLD rows keep CowEvent.dest unchanged
    assert by_etag["UK740651125211"]["dest"] == "EUROFARM"


def test_list_sales_payments_game_without_remark_is_bare_gamejv(db: Session) -> None:
    """Blank GAME remark falls back to bare GAMEJV (no trailing dash)."""
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210450",
            etag="UK752261210450",
            event="GAME",
            event_date=dt.date(2026, 5, 3),
            dest="GAMECHANGER",
            remark=None,
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["GAD"])
    row = next(r for r in result["rows"] if r["etag"] == "UK752261210450")
    assert row["dest"] == "GAMEJV"


def test_list_sales_payments_sold_after_game_is_gamesold_with_remark(
    db: Session,
) -> None:
    """Later SOLD of a GAME animal shows GAMESOLD - <GAME remark>, not abattoir DEST."""
    etag = "UK752261210500"
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210500",
            etag=etag,
            event="GAME",
            event_date=dt.date(2026, 4, 10),
            dest="GAMECHANGER",
            remark="BATCH15",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210500",
            etag=etag,
            event="SOLD",
            event_date=dt.date(2026, 8, 1),
            dest="EUROFARM",
            remark="CAR16",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["GAD"])
    by_date = {
        row["event_date"]: row for row in result["rows"] if row["etag"] == etag
    }
    assert by_date["2026-04-10"]["dest"] == "GAMEJV - BATCH15"
    assert by_date["2026-08-01"]["dest"] == "GAMESOLD - BATCH15"


def test_list_sales_payments_dest_filter_matches_gamejv_remark_label(
    db: Session,
) -> None:
    """DEST filter exact-matches the GAMEJV - remark label; other DEST codes stay."""
    from app.services.sales_payments import list_dest_filter_options

    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210600",
            etag="UK752261210600",
            event="GAME",
            event_date=dt.date(2026, 5, 10),
            dest="GAMECHANGER",
            remark="BATCH15",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210601",
            etag="UK752261210601",
            event="GAME",
            event_date=dt.date(2026, 5, 11),
            dest="GAMECHANGER",
            remark="BATCH16",
            gndr="M",
            bdat=dt.date(2024, 2, 1),
        )
    )
    db.commit()

    options = list_dest_filter_options(db, farms=["GAD", "CM"])
    assert "GAMEJV - BATCH15" in options["dest_options"]
    assert "GAMEJV - BATCH16" in options["dest_options"]
    assert "EUROFARM" in options["dest_options"]

    filtered = list_sales_payments(db, farms=["GAD"], dest="GAMEJV - BATCH15")
    assert len(filtered["rows"]) == 1
    assert filtered["rows"][0]["etag"] == "UK752261210600"
    assert filtered["rows"][0]["dest"] == "GAMEJV - BATCH15"


def test_list_sales_payments_later_sold_after_game_appears_again(db: Session) -> None:
    """GAME then later SOLD: each exit is a separate pending payment row.

    Archiving the GAME payment must not suppress the subsequent SOLD.
    """
    etag = "UK752261210300"
    game_date = dt.date(2026, 4, 10)
    sold_date = dt.date(2026, 8, 1)
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210300",
            etag=etag,
            event="GAME",
            event_date=game_date,
            dest="GAMECHANGER",
            remark="BATCH15",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210300",
            etag=etag,
            event="SOLD",
            event_date=sold_date,
            dest="EUROFARM",
            remark="CAR16",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.add(
        SalesPaymentRecord(
            farm="GAD",
            cow_id="210300",
            etag=etag,
            event_date=game_date,
            paid_at=dt.datetime(2026, 4, 20),
            archived_at=dt.datetime(2026, 4, 20),
        )
    )
    db.commit()

    active = list_sales_payments(db, farms=["GAD"], status="active")
    active_rows = [row for row in active["rows"] if row["etag"] == etag]
    assert {row["event_date"] for row in active_rows} == {"2026-08-01"}
    assert active_rows[0]["dest"] == "GAMESOLD - BATCH15"

    archived = list_sales_payments(db, farms=["GAD"], status="archived")
    archived_rows = [row for row in archived["rows"] if row["etag"] == etag]
    assert {row["event_date"] for row in archived_rows} == {"2026-04-10"}
    assert archived_rows[0]["dest"] == "GAMEJV - BATCH15"

    all_rows = list_sales_payments(db, farms=["GAD"], status="all")
    all_for_etag = [row for row in all_rows["rows"] if row["etag"] == etag]
    assert {row["event_date"] for row in all_for_etag} == {"2026-04-10", "2026-08-01"}
    by_date = {row["event_date"]: row for row in all_for_etag}
    assert by_date["2026-04-10"]["archived_at"] is not None
    assert by_date["2026-08-01"]["archived_at"] is None


def test_list_sales_payments_status_all_includes_active_and_archived(db: Session) -> None:
    db.add(
        SalesPaymentRecord(
            farm="CM",
            cow_id="3001",
            etag="UK740651125211",
            event_date=dt.date(2026, 6, 4),
            paid_at=dt.datetime(2026, 6, 20),
            archived_at=dt.datetime(2026, 6, 20),
        )
    )
    db.commit()

    active = list_sales_payments(db, farms=["CM"], status="active")
    archived = list_sales_payments(db, farms=["CM"], status="archived")
    all_rows = list_sales_payments(db, farms=["CM"], status="all")

    active_etags = {row["etag"] for row in active["rows"]}
    archived_etags = {row["etag"] for row in archived["rows"]}
    all_etags = {row["etag"] for row in all_rows["rows"]}

    assert "UK740651125211" not in active_etags
    assert "UK740651329749" in active_etags
    assert archived_etags == {"UK740651125211"}
    assert all_etags == active_etags | archived_etags
    assert all_rows["total"] == active["total"] + archived["total"]


def test_list_sales_payments_search_matches_id_etag_dest(db: Session) -> None:
    by_id = list_sales_payments(db, farms=["CM"], search="3002")
    assert {row["etag"] for row in by_id["rows"]} == {"UK740651329749"}

    by_etag = list_sales_payments(db, farms=["CM"], search="125211")
    assert {row["etag"] for row in by_etag["rows"]} == {"UK740651125211"}

    by_dest = list_sales_payments(db, farms=["CM"], search="eurofarm")
    assert {row["etag"] for row in by_dest["rows"]} == {
        "UK740651125211",
        "UK740651329749",
    }

    no_match = list_sales_payments(db, farms=["CM"], search="DOES-NOT-EXIST")
    assert no_match["rows"] == []
    assert no_match["total"] == 0


def test_list_sales_payments_search_matches_gamejv_dest_label(db: Session) -> None:
    db.add(
        CowEvent(
            farm="GAD",
            cow_id="210700",
            etag="UK752261210700",
            event="GAME",
            event_date=dt.date(2026, 5, 12),
            dest="GAMECHANGER",
            remark="BATCH99",
            gndr="M",
            bdat=dt.date(2024, 1, 1),
        )
    )
    db.commit()

    result = list_sales_payments(db, farms=["GAD"], search="BATCH99")
    assert len(result["rows"]) == 1
    assert result["rows"][0]["etag"] == "UK752261210700"
    assert result["rows"][0]["dest"] == "GAMEJV - BATCH99"
