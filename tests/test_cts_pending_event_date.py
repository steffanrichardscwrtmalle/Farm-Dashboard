"""Pending BCMS event-date edit persistence and XML/send coverage."""

from __future__ import annotations

import datetime as dt
from unittest.mock import patch
from xml.etree import ElementTree as ET

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.models import (
    Base,
    CowEvent,
    CtsOnHolding,
    CtsPendingEventDateOverride,
    CtsReportedMovement,
)
from app.services.cts_movements import (
    list_pending_movements,
    mark_movements_reported,
    parse_pending_row_id,
    set_pending_event_date,
)
from app.services.cts_submit import send_pending_movements
from app.services.cts_submit_xml import build_preview_xml

_FAKE_CREDS = {
    "username": "256-271-732",
    "password": "secret-password",
    "holding": "55/271/0059",
}


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _seed_gad_death(session, *, event_date: dt.date) -> None:
    session.add(
        CtsOnHolding(
            farm="GAD",
            etag="UK613345000001",
            breed="AAX",
            sex="M",
            dob=dt.date(2024, 3, 1),
        )
    )
    session.add(
        CowEvent(
            farm="GAD",
            etag="UK613345000001",
            cow_id="613345",
            event="DIED",
            event_date=event_date,
            gndr="M",
        )
    )
    session.commit()


def test_parse_pending_row_id() -> None:
    movement_type, farm, etag, event_date = parse_pending_row_id(
        "death:GAD:UK613345000001:2026-12-04"
    )
    assert movement_type == "death"
    assert farm == "GAD"
    assert etag == "UK613345000001"
    assert event_date == dt.date(2026, 12, 4)


def test_set_pending_event_date_persists_and_recalculates_days() -> None:
    session = _session()
    source = dt.date(2026, 12, 4)
    edited = dt.date(2026, 12, 10)
    _seed_gad_death(session, event_date=source)

    before = list_pending_movements(session, "GAD")
    assert before["total"] == 1
    row = before["rows"][0]
    assert row["event_date"] == source.isoformat()
    assert row["event_date_edited"] is False
    row_id = row["id"]
    assert row_id.endswith(source.isoformat())

    updated = set_pending_event_date(
        session, farm="GAD", row_id=row_id, event_date=edited
    )

    assert updated["id"] == row_id
    assert updated["event_date"] == edited.isoformat()
    assert updated["source_event_date"] == source.isoformat()
    assert updated["event_date_edited"] is True
    assert updated["days_since_event"] == (dt.date.today() - edited).days

    stored = session.scalar(select(CtsPendingEventDateOverride))
    assert stored is not None
    assert stored.farm == "GAD"
    assert stored.movement_type == "death"
    assert stored.etag == "UK613345000001"
    assert stored.source_event_date == source
    assert stored.event_date == edited

    again = list_pending_movements(session, "GAD")
    assert again["rows"][0]["event_date"] == edited.isoformat()
    assert again["rows"][0]["days_since_event"] == (dt.date.today() - edited).days


def test_reset_pending_event_date_clears_override() -> None:
    session = _session()
    source = dt.date(2026, 12, 4)
    _seed_gad_death(session, event_date=source)
    row_id = list_pending_movements(session, "GAD")["rows"][0]["id"]
    set_pending_event_date(
        session, farm="GAD", row_id=row_id, event_date=dt.date(2026, 12, 8)
    )
    assert session.scalar(select(CtsPendingEventDateOverride)) is not None

    reset = set_pending_event_date(
        session, farm="GAD", row_id=row_id, event_date=source
    )
    assert reset["event_date"] == source.isoformat()
    assert reset["event_date_edited"] is False
    assert session.scalar(select(CtsPendingEventDateOverride)) is None


@patch("app.services.cts_submit_xml.cts_farm_credentials", return_value=_FAKE_CREDS)
def test_preview_xml_uses_edited_event_date(_creds) -> None:
    session = _session()
    source = dt.date(2026, 12, 4)
    edited = dt.date(2026, 12, 9)
    _seed_gad_death(session, event_date=source)
    row_id = list_pending_movements(session, "GAD")["rows"][0]["id"]
    updated = set_pending_event_date(
        session, farm="GAD", row_id=row_id, event_date=edited
    )

    filename, xml = build_preview_xml(
        [updated], farm="GAD", kind="movements", redact_password=True
    )
    assert "RegMovs" in filename
    root = ET.fromstring(xml.split("?>", 1)[-1])
    mov = next(
        el for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "Mov"
    )
    assert mov.attrib["Etg"] == "UK613345000001"
    assert mov.attrib["MDate"] == edited.isoformat()
    assert mov.attrib["MType"] == "death"


def test_mark_reported_with_edited_date_suppresses_pending() -> None:
    session = _session()
    source = dt.date(2026, 12, 4)
    edited = dt.date(2026, 12, 7)
    _seed_gad_death(session, event_date=source)
    row_id = list_pending_movements(session, "GAD")["rows"][0]["id"]
    updated = set_pending_event_date(
        session, farm="GAD", row_id=row_id, event_date=edited
    )

    mark_movements_reported(session, farm="GAD", items=[updated], status="accepted")
    after = list_pending_movements(session, "GAD")
    assert after["total"] == 0

    reported = session.scalar(select(CtsReportedMovement))
    assert reported is not None
    assert reported.event_date == edited
    assert reported.status == "accepted"


@patch("app.services.cts_submit.transfer_ctws")
@patch("app.services.cts_submit.cts_farm_credentials", return_value=_FAKE_CREDS)
@patch("app.services.cts_submit_xml.cts_farm_credentials", return_value=_FAKE_CREDS)
def test_send_uses_edited_event_date_in_xml(
    _creds_xml, _creds_submit, mock_transfer
) -> None:
    session = _session()
    source = dt.date(2026, 12, 4)
    edited = dt.date(2026, 12, 11)
    _seed_gad_death(session, event_date=source)
    row_id = list_pending_movements(session, "GAD")["rows"][0]["id"]
    updated = set_pending_event_date(
        session, farm="GAD", row_id=row_id, event_date=edited
    )
    updated["holding"] = _FAKE_CREDS["holding"]

    receipt_ns = "http://defra.bcms.ctws/asynchronous_receipt"
    mov_ns = "http://defra.bcms.ctws/register_movements_request_results"
    captured: list[ET.Element] = []

    def _side_effect(kind: str, request: ET.Element, **kwargs):
        if kind.startswith("Register_"):
            captured.append(request)
            return ET.fromstring(
                f'<AsyncReceipt xmlns="{receipt_ns}"><Receipt Num="99"/></AsyncReceipt>'
            )
        return ET.fromstring(
            f'<Results xmlns="{mov_ns}">'
            f'<Accept><Mov RowNum="1" Etg="UK613345000001"/></Accept>'
            f"</Results>"
        )

    mock_transfer.side_effect = _side_effect
    result = send_pending_movements(
        session,
        farm="GAD",
        rows=[updated],
        poll_attempts=2,
        poll_sleep_s=0,
    )
    assert result["accepted_count"] == 1
    assert captured
    mov = next(
        el for el in captured[0].iter() if el.tag.rsplit("}", 1)[-1] == "Mov"
    )
    assert mov.attrib["MDate"] == edited.isoformat()
    reported = session.scalar(select(CtsReportedMovement))
    assert reported is not None
    assert reported.event_date == edited
