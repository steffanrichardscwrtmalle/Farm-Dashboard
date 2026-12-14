"""Build the pending BCMS movement / birth / death queue for Record Movements."""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import cts_farm_credentials
from app.models import (
    CowEvent,
    CtsOnHolding,
    CtsPendingEventDateOverride,
    CtsReportedMovement,
    HerdBirth,
    HerdInventory,
    PedigreeRegistrationRecord,
    StockPurchaseAnimal,
)
from app.services.cts_client import normalize_cts_etag
from app.services.bcms_breeds import bcms_breed_from_cbrd

logger = logging.getLogger(__name__)

MOVEMENT_TYPES = ("birth", "sale", "death", "move_on")
# UK BCMS: births within 17 days; sales / on-movements within 3 days; deaths within 7 days.
REPORTING_DEADLINE_DAYS = {
    "birth": 17,
    "sale": 3,
    "death": 7,
    "move_on": 3,
}
_UK = ZoneInfo("Europe/London")
_ACTIVE_REPORT_STATUSES = ("sent", "ok", "accepted")
_SUPPRESS_PENDING_STATUSES = ("sent", "ok", "accepted", "archived")
_STALE_AWAITING_MESSAGE = (
    "Not reflected on CTS cattle-on-holding after overnight refresh; "
    "returned to pending to retry."
)
_ARCHIVED_MESSAGE = "Confirmed on CTS cattle-on-holding."
# Off-CTS exit queue (slaughterhouse death clears holding before we report):
# only include SOLD from this date onwards. Deaths already off CTS are archived
# instead — CTS rejects a second death when the animal is already dead/cleared.
_OFF_CTS_EXIT_PENDING_FROM = dt.date(2026, 8, 5)
# England: a birth must be registered within 27 days. A calf that dies in that
# window, before BCMS has the birth, cannot be reported as a death until the
# birth itself has been accepted.
UNREGISTERED_DEATH_MAX_AGE_DAYS = 27
_NOT_ON_BCMS_MESSAGE = (
    "This animal does not exist on BCMS, so it cannot be entered as sold or died."
)
_ALREADY_DEAD_ON_CTS_MESSAGE = (
    "Already dead / cleared on CTS cattle-on-holding; death does not need reporting."
)


def _inventory_is_move_on(inv: HerdInventory) -> bool:
    """Bought-in / enrolled: inventory EDAT present and different from BDAT.

    Born-on-farm animals have EDAT = BDAT. Prefer inventory EDAT over events.
    """
    if inv.edat is None or inv.bdat is None:
        return False
    return inv.edat != inv.bdat


def _holding_for(farm: str) -> str:
    creds = cts_farm_credentials(farm)
    return (creds or {}).get("holding") or ""


def _breed_label(
    *candidates: str | None,
    cbrd: int | float | None = None,
) -> str:
    """Prefer CBRD→BCMS mapping; fall back to an existing letter breed code."""
    mapped = bcms_breed_from_cbrd(cbrd)
    if mapped:
        return mapped
    for raw in candidates:
        text = (raw or "").strip().upper()
        if not text or text.isdigit():
            continue
        if text in {"HOLSTEIN", "BEEF"}:
            continue
        return text
    return ""


def _uk_calendar_date(when: dt.datetime | None) -> dt.date | None:
    """Interpret naive datetimes as UTC (how reported_at is stored)."""
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(_UK).date()


def _reported_keys(db: Session, farm: str) -> set[tuple[str, str, dt.date]]:
    rows = db.execute(
        select(
            CtsReportedMovement.movement_type,
            CtsReportedMovement.etag,
            CtsReportedMovement.event_date,
        ).where(
            CtsReportedMovement.farm == farm.upper(),
            CtsReportedMovement.status.in_(_SUPPRESS_PENDING_STATUSES),
        )
    ).all()
    return {
        (movement_type, key, event_date)
        for movement_type, etag, event_date in rows
        if movement_type
        and event_date
        and (key := normalize_cts_etag(etag))
    }


def active_awaiting_cts_etags(db: Session, farm: str) -> set[str]:
    """Normalised eartags with a send still awaiting CTS holding catch-up.

    Statuses ``sent`` / ``ok`` / ``accepted`` mean the farm has already reported
    the movement; overnight holding sync has not confirmed it yet.
    """
    rows = db.execute(
        select(CtsReportedMovement.etag).where(
            CtsReportedMovement.farm == farm.upper(),
            CtsReportedMovement.status.in_(_ACTIVE_REPORT_STATUSES),
        )
    ).all()
    return {
        key
        for (etag,) in rows
        if (key := normalize_cts_etag(etag))
    }


def _still_awaiting_cts(
    *,
    movement_type: str,
    etag: str,
    on_cts: set[str],
) -> bool:
    if movement_type in {"birth", "move_on"}:
        return etag not in on_cts
    if movement_type in {"sale", "death"}:
        return etag in on_cts
    return False


def archive_confirmed_movements(db: Session, farm: str) -> dict[str, Any]:
    """Move accepted sends into Archive once CTS holding reflects them.

    - birth / move_on: ear tag now present on ``cts_on_holding``
    - sale / death: ear tag no longer present on ``cts_on_holding``
    """
    farm_key = farm.upper()
    if farm_key not in {"CM", "GAD"}:
        raise ValueError(f"Unsupported farm: {farm}")

    on_cts = _cts_etag_set(db, farm_key)
    reported_rows = db.scalars(
        select(CtsReportedMovement).where(
            CtsReportedMovement.farm == farm_key,
            CtsReportedMovement.status.in_(_ACTIVE_REPORT_STATUSES),
        )
    ).all()

    archived: list[dict[str, Any]] = []
    for reported in reported_rows:
        movement_type = (reported.movement_type or "").strip().lower()
        etag = normalize_cts_etag(reported.etag)
        if not movement_type or not etag or reported.event_date is None:
            continue
        if _still_awaiting_cts(
            movement_type=movement_type, etag=etag, on_cts=on_cts
        ):
            continue
        reported.status = "archived"
        reported.error_message = _ARCHIVED_MESSAGE
        archived.append(
            {
                "movement_type": movement_type,
                "etag": etag,
                "event_date": reported.event_date.isoformat(),
                "reported_at": (
                    reported.reported_at.isoformat(sep=" ", timespec="minutes")
                    if reported.reported_at is not None
                    else None
                ),
            }
        )

    if archived:
        db.commit()
        logger.info(
            "Archived %s CTS-confirmed movement(s) for %s",
            len(archived),
            farm_key,
        )
    return {
        "farm": farm_key,
        "archived_count": len(archived),
        "archived": archived,
    }


def requeue_stale_awaiting_movements(
    db: Session,
    farm: str,
    *,
    as_of: dt.date | None = None,
) -> dict[str, Any]:
    """Mark stale accepted sends as failed so they return to Pending.

    After a successful CTS cattle-on-holding sync, any birth/move-on still missing
    from the snapshot (or sale/death still present) whose UK send date is before
    today is treated as failed. Status becomes ``failed``, which removes the row
    from Awaiting CTS and from the reported suppress-list used by Pending.
    """
    farm_key = farm.upper()
    if farm_key not in {"CM", "GAD"}:
        raise ValueError(f"Unsupported farm: {farm}")

    today_uk = as_of or dt.datetime.now(_UK).date()
    on_cts = _cts_etag_set(db, farm_key)
    reported_rows = db.scalars(
        select(CtsReportedMovement).where(
            CtsReportedMovement.farm == farm_key,
            CtsReportedMovement.status.in_(_ACTIVE_REPORT_STATUSES),
        )
    ).all()

    requeued: list[dict[str, Any]] = []
    for reported in reported_rows:
        movement_type = (reported.movement_type or "").strip().lower()
        etag = normalize_cts_etag(reported.etag)
        if not movement_type or not etag or reported.event_date is None:
            continue
        if not _still_awaiting_cts(
            movement_type=movement_type, etag=etag, on_cts=on_cts
        ):
            continue
        sent_uk = _uk_calendar_date(reported.reported_at)
        if sent_uk is None or sent_uk >= today_uk:
            # Same UK calendar day as send — give CTS the overnight refresh.
            continue
        reported.status = "failed"
        reported.error_message = _STALE_AWAITING_MESSAGE
        requeued.append(
            {
                "movement_type": movement_type,
                "etag": etag,
                "event_date": reported.event_date.isoformat(),
                "reported_at": (
                    reported.reported_at.isoformat(sep=" ", timespec="minutes")
                    if reported.reported_at is not None
                    else None
                ),
            }
        )

    if requeued:
        db.commit()
        logger.info(
            "Requeued %s stale awaiting CTS movement(s) for %s",
            len(requeued),
            farm_key,
        )
    return {"farm": farm_key, "requeued_count": len(requeued), "requeued": requeued}


def _cts_etag_set(db: Session, farm: str) -> set[str]:
    return {
        key
        for etag in db.scalars(
            select(CtsOnHolding.etag).where(CtsOnHolding.farm == farm.upper())
        ).all()
        if (key := normalize_cts_etag(etag))
    }


def _inventory_by_etag(db: Session, farm: str) -> dict[str, HerdInventory]:
    out: dict[str, HerdInventory] = {}
    for row in db.scalars(
        select(HerdInventory).where(HerdInventory.farm == farm.upper())
    ):
        key = normalize_cts_etag(row.etag)
        if key:
            out.setdefault(key, row)
    return out


def _pedigree_tags_by_etag(db: Session, farm: str) -> dict[str, dict[str, str]]:
    """Dam/sire ear tags (DREG/SREG) from inventory, falling back to pedigree."""
    out: dict[str, dict[str, str]] = {}

    def _set(etag: str | None, *, dreg: str | None = None, sreg: str | None = None) -> None:
        key = normalize_cts_etag(etag)
        if not key:
            return
        slot = out.setdefault(key, {})
        dreg_val = (dreg or "").strip()
        sreg_val = (sreg or "").strip()
        if dreg_val and "dreg" not in slot:
            slot["dreg"] = dreg_val
        if sreg_val and "sreg" not in slot:
            slot["sreg"] = sreg_val

    for row in db.scalars(
        select(HerdInventory).where(HerdInventory.farm == farm.upper())
    ):
        _set(row.etag, dreg=row.dreg, sreg=row.sreg)
    for row in db.scalars(
        select(PedigreeRegistrationRecord).where(
            PedigreeRegistrationRecord.farm == farm.upper()
        )
    ):
        _set(row.etag, dreg=row.dreg, sreg=row.sreg)
    return out


def _exit_events_by_etag(db: Session, farm: str) -> dict[str, CowEvent]:
    """Latest original SOLD/DIED CowEvent per normalized etag.

    Uses DairyComp event type as stored (DIED stays DIED). Import no longer
    rewrites DIED+TB/OFS to SOLD; those remain deaths for BCMS.
    """
    rows = db.scalars(
        select(CowEvent)
        .where(
            CowEvent.farm == farm.upper(),
            CowEvent.event.in_(("SOLD", "DIED")),
            CowEvent.event_date.isnot(None),
        )
        .order_by(CowEvent.event_date.desc(), CowEvent.id.desc())
    ).all()
    out: dict[str, CowEvent] = {}
    for row in rows:
        key = normalize_cts_etag(row.etag)
        if not key or key in out:
            continue
        out[key] = row
    return out


def _age_days(dob: dt.date | None, *, as_of: dt.date | None = None) -> int | None:
    if dob is None:
        return None
    days = ((as_of or dt.date.today()) - dob).days
    return days if days >= 0 else None


def parse_pending_row_id(row_id: str) -> tuple[str, str, str, dt.date]:
    """Parse ``movement_type:farm:etag:YYYY-MM-DD`` pending row ids."""
    parts = [p for p in str(row_id or "").split(":") if p != ""]
    if len(parts) < 4:
        raise ValueError("Invalid pending movement id.")
    movement_type = parts[0].strip().lower()
    farm = parts[1].strip().upper()
    etag = normalize_cts_etag(":".join(parts[2:-1]))
    try:
        source_event_date = dt.date.fromisoformat(parts[-1][:10])
    except ValueError as exc:
        raise ValueError("Invalid pending movement id date.") from exc
    if movement_type not in MOVEMENT_TYPES or not etag or farm not in {"CM", "GAD"}:
        raise ValueError("Invalid pending movement id.")
    return movement_type, farm, etag, source_event_date


def _event_date_overrides(
    db: Session, farm: str
) -> dict[tuple[str, str, dt.date], dt.date]:
    rows = db.scalars(
        select(CtsPendingEventDateOverride).where(
            CtsPendingEventDateOverride.farm == farm.upper()
        )
    ).all()
    out: dict[tuple[str, str, dt.date], dt.date] = {}
    for row in rows:
        etag = normalize_cts_etag(row.etag)
        movement_type = (row.movement_type or "").strip().lower()
        if not etag or not movement_type or row.source_event_date is None:
            continue
        if row.event_date is None:
            continue
        out[(movement_type, etag, row.source_event_date)] = row.event_date
    return out


def _effective_event_date(
    *,
    movement_type: str,
    etag: str,
    source_event_date: dt.date,
    overrides: dict[tuple[str, str, dt.date], dt.date],
) -> dt.date:
    return overrides.get((movement_type, etag, source_event_date), source_event_date)


def _is_suppressed_pending(
    *,
    movement_type: str,
    etag: str,
    source_event_date: dt.date,
    effective_event_date: dt.date,
    reported: set[tuple[str, str, dt.date]],
) -> bool:
    """Suppress when either the source or edited date was already reported."""
    return (
        (movement_type, etag, source_event_date) in reported
        or (movement_type, etag, effective_event_date) in reported
    )


def set_pending_event_date(
    db: Session,
    *,
    farm: str,
    row_id: str,
    event_date: dt.date,
) -> dict[str, Any]:
    """Persist an edited event date for a pending BCMS row.

    The pending row id stays keyed by the original source event date so selection
    and retries remain stable; preview/send use the overridden date.
    """
    farm_key = farm.strip().upper()
    if farm_key not in {"CM", "GAD"}:
        raise ValueError(f"Unsupported farm: {farm}")

    movement_type, id_farm, etag, source_event_date = parse_pending_row_id(row_id)
    if id_farm != farm_key:
        raise ValueError("Pending movement id does not match farm.")

    pending = list_pending_movements(db, farm_key)
    match = next((row for row in pending["rows"] if row["id"] == row_id), None)
    if match is None:
        raise ValueError("Pending movement not found.")

    existing = db.scalar(
        select(CtsPendingEventDateOverride).where(
            CtsPendingEventDateOverride.farm == farm_key,
            CtsPendingEventDateOverride.movement_type == movement_type,
            CtsPendingEventDateOverride.etag == etag,
            CtsPendingEventDateOverride.source_event_date == source_event_date,
        )
    )
    if event_date == source_event_date:
        if existing is not None:
            db.delete(existing)
            db.commit()
    elif existing is not None:
        existing.event_date = event_date
        existing.updated_at = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        db.commit()
    else:
        db.add(
            CtsPendingEventDateOverride(
                farm=farm_key,
                movement_type=movement_type,
                etag=etag,
                source_event_date=source_event_date,
                event_date=event_date,
            )
        )
        db.commit()

    refreshed = list_pending_movements(db, farm_key)
    row = next((r for r in refreshed["rows"] if r["id"] == row_id), None)
    if row is None:
        raise ValueError("Pending movement not found after date update.")
    return row


def _row(
    *,
    movement_type: str,
    farm: str,
    etag: str,
    cow_id: str,
    event_date: dt.date | None,
    sex: str,
    breed: str,
    dob: dt.date | None = None,
    dreg: str = "",
    sreg: str = "",
    source: str = "",
    source_event_date: dt.date | None = None,
) -> dict[str, Any] | None:
    if not etag or event_date is None:
        return None
    id_date = source_event_date or event_date
    row = {
        "id": f"{movement_type}:{farm}:{etag}:{id_date.isoformat()}",
        "movement_type": movement_type,
        "farm": farm,
        "etag": etag,
        "cow_id": cow_id or "",
        "event_date": event_date.isoformat(),
        "days_since_event": _age_days(event_date),
        "sex": (sex or "").strip().upper()[:1],
        "breed": (breed or "").strip(),
        "dob": dob.isoformat() if dob else None,
        "age_days": _age_days(dob),
        "dreg": (dreg or "").strip(),
        "sreg": (sreg or "").strip(),
        "source": source,
    }
    if source_event_date is not None and source_event_date != event_date:
        row["source_event_date"] = source_event_date.isoformat()
        row["event_date_edited"] = True
    else:
        row["source_event_date"] = id_date.isoformat()
        row["event_date_edited"] = False
    return row


def _births_by_etag(db: Session, farm: str) -> dict[str, HerdBirth]:
    out: dict[str, HerdBirth] = {}
    rows = db.scalars(
        select(HerdBirth)
        .where(HerdBirth.farm == farm.upper(), HerdBirth.bdat.isnot(None))
        .order_by(HerdBirth.bdat.desc())
    ).all()
    for row in rows:
        key = normalize_cts_etag(row.etag)
        if key and key not in out:
            out[key] = row
    return out


def _purchases_by_etag(db: Session, farm: str) -> dict[str, StockPurchaseAnimal]:
    out: dict[str, StockPurchaseAnimal] = {}
    rows = db.scalars(
        select(StockPurchaseAnimal)
        .where(StockPurchaseAnimal.farm == farm.upper())
        .order_by(StockPurchaseAnimal.edat.desc())
    ).all()
    for row in rows:
        key = normalize_cts_etag(row.etag)
        if key and key not in out:
            out[key] = row
    return out


def is_deadline_day(row: dict[str, Any]) -> bool:
    """True when Days Since Event equals the UK reporting deadline for that type."""
    days = row.get("days_since_event")
    if days is None or days == "":
        return False
    limit = REPORTING_DEADLINE_DAYS.get(row.get("movement_type") or "")
    if limit is None:
        return False
    try:
        return int(days) == limit
    except (TypeError, ValueError):
        return False


def deadline_day_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if is_deadline_day(row)]


def _died_before_bcms_registration(
    *,
    etag: str,
    exit_ev: CowEvent,
    birth: HerdBirth | None,
    reported: set[tuple[str, str, dt.date]],
) -> bool:
    """True when a sale/death cannot be sent because BCMS has never had the animal.

    A calf born on the farm and sold or died within 27 days, with no accepted
    birth, is not on CTS. BCMS rejects a sold/died movement for that tag.
    """
    if exit_ev.event not in {"DIED", "SOLD"} or exit_ev.event_date is None:
        return False
    if birth is None or birth.bdat is None:
        return False
    age_days = (exit_ev.event_date - birth.bdat).days
    if age_days < 0 or age_days > UNREGISTERED_DEATH_MAX_AGE_DAYS:
        return False
    return ("birth", etag, birth.bdat) not in reported


def _archive_exits(
    db: Session,
    *,
    farm: str,
    items: list[dict[str, Any]],
    error_message: str,
) -> None:
    if not items:
        return
    mark_movements_reported(
        db,
        farm=farm,
        items=items,
        status="archived",
        error_message=error_message,
    )


def _archive_not_on_bcms(
    db: Session,
    *,
    farm: str,
    items: list[dict[str, Any]],
) -> None:
    _archive_exits(
        db, farm=farm, items=items, error_message=_NOT_ON_BCMS_MESSAGE
    )


def _archive_already_dead_on_cts(
    db: Session,
    *,
    farm: str,
    items: list[dict[str, Any]],
) -> None:
    _archive_exits(
        db, farm=farm, items=items, error_message=_ALREADY_DEAD_ON_CTS_MESSAGE
    )


def list_pending_movements(db: Session, farm: str) -> dict[str, Any]:
    """Pending BCMS queue from DairyComp inventory vs CTS reconcile.

    - Birth / move-on: in herd inventory, not on BCMS holding
    - Sale / death: on BCMS holding, not in herd inventory (with SOLD/DIED event)
    - Sale: also when already off CTS (from 2026-08-05), so same-day
      slaughterhouse registration still queues an off-move
    - Death already off CTS: CTS already shows the animal dead/cleared, so the
      death is archived instead of queued (send would be rejected)
    - A calf that died or was sold before BCMS registration is not queued.
      BCMS has no record of the animal, so the exit is archived instead.
    """
    farm_key = farm.upper()
    if farm_key not in {"CM", "GAD"}:
        raise ValueError(f"Unsupported farm: {farm}")

    holding = _holding_for(farm_key)
    reported = _reported_keys(db, farm_key)
    overrides = _event_date_overrides(db, farm_key)
    on_cts = _cts_etag_set(db, farm_key)
    inventory = _inventory_by_etag(db, farm_key)
    pedigree_tags = _pedigree_tags_by_etag(db, farm_key)
    exits = _exit_events_by_etag(db, farm_key)
    births = _births_by_etag(db, farm_key)
    purchases = _purchases_by_etag(db, farm_key)

    pending: list[dict[str, Any]] = []
    pending_exit_keys: set[tuple[str, str, dt.date]] = set()
    not_on_bcms: list[dict[str, Any]] = []
    already_dead_on_cts: list[dict[str, Any]] = []

    # Sales / deaths: on CTS, not in DairyComp inventory.
    cts_rows = db.scalars(
        select(CtsOnHolding).where(CtsOnHolding.farm == farm_key)
    ).all()
    for cts in cts_rows:
        etag = normalize_cts_etag(cts.etag)
        if not etag or etag in inventory:
            continue
        exit_ev = exits.get(etag)
        if exit_ev is None or exit_ev.event_date is None:
            continue
        movement_type = "death" if exit_ev.event == "DIED" else "sale"
        source_event_date = exit_ev.event_date
        event_date = _effective_event_date(
            movement_type=movement_type,
            etag=etag,
            source_event_date=source_event_date,
            overrides=overrides,
        )
        key = (movement_type, etag, source_event_date)
        if _is_suppressed_pending(
            movement_type=movement_type,
            etag=etag,
            source_event_date=source_event_date,
            effective_event_date=event_date,
            reported=reported,
        ):
            continue
        tags = pedigree_tags.get(etag) or {}
        row = _row(
            movement_type=movement_type,
            farm=farm_key,
            etag=etag,
            cow_id=exit_ev.cow_id or "",
            event_date=event_date,
            sex=cts.sex or (exit_ev.gndr or ""),
            breed=_breed_label(cts.breed, cbrd=exit_ev.cbrd),
            dob=cts.dob or exit_ev.bdat,
            dreg=tags.get("dreg", ""),
            sreg=tags.get("sreg", ""),
            source="cts_on_holding + cow_events",
            source_event_date=source_event_date,
        )
        if row:
            pending.append(row)
            pending_exit_keys.add(key)

    # Sales already cleared from CTS (e.g. buyer registered death same day).
    # Deaths already off CTS are already dead on CTS — archive, do not queue.
    for etag, exit_ev in exits.items():
        if not etag or etag in inventory or etag in on_cts:
            continue
        if exit_ev.event_date is None:
            continue
        if exit_ev.event_date < _OFF_CTS_EXIT_PENDING_FROM:
            continue
        movement_type = "death" if exit_ev.event == "DIED" else "sale"
        source_event_date = exit_ev.event_date
        event_date = _effective_event_date(
            movement_type=movement_type,
            etag=etag,
            source_event_date=source_event_date,
            overrides=overrides,
        )
        key = (movement_type, etag, source_event_date)
        if (
            _is_suppressed_pending(
                movement_type=movement_type,
                etag=etag,
                source_event_date=source_event_date,
                effective_event_date=event_date,
                reported=reported,
            )
            or key in pending_exit_keys
        ):
            continue
        if _died_before_bcms_registration(
            etag=etag,
            exit_ev=exit_ev,
            birth=births.get(etag),
            reported=reported,
        ):
            not_on_bcms.append(
                {
                    "movement_type": movement_type,
                    "etag": etag,
                    "event_date": source_event_date,
                }
            )
            continue
        if movement_type == "death":
            already_dead_on_cts.append(
                {
                    "movement_type": movement_type,
                    "etag": etag,
                    "event_date": source_event_date,
                }
            )
            continue
        tags = pedigree_tags.get(etag) or {}
        row = _row(
            movement_type=movement_type,
            farm=farm_key,
            etag=etag,
            cow_id=exit_ev.cow_id or "",
            event_date=event_date,
            sex=exit_ev.gndr or "",
            breed=_breed_label(None, cbrd=exit_ev.cbrd),
            dob=exit_ev.bdat,
            dreg=tags.get("dreg", ""),
            sreg=tags.get("sreg", ""),
            source="cow_events off inventory and cts",
            source_event_date=source_event_date,
        )
        if row:
            pending.append(row)
            pending_exit_keys.add(key)

    _archive_not_on_bcms(db, farm=farm_key, items=not_on_bcms)
    _archive_already_dead_on_cts(db, farm=farm_key, items=already_dead_on_cts)

    # Births / move-ons: in DairyComp inventory, not on CTS.
    # Prefer inventory EDAT (EDAT != BDAT → move_on); fall back to stock purchases.
    for etag, inv in inventory.items():
        if etag in on_cts:
            continue
        purchase = purchases.get(etag)
        birth = births.get(etag)
        inv_move_on = _inventory_is_move_on(inv)
        if inv_move_on or purchase is not None:
            movement_type = "move_on"
            source_event_date = inv.edat if inv_move_on else None
            if source_event_date is None and purchase is not None:
                source_event_date = purchase.edat
            sex = inv.gender or (purchase.gndr if purchase is not None else "") or ""
            breed = _breed_label(
                inv.sbrd,
                cbrd=(
                    inv.cbrd
                    if inv.cbrd is not None
                    else (purchase.cbrd if purchase is not None else None)
                ),
            )
            dob = inv.bdat or (purchase.bdat if purchase is not None else None)
            source = (
                "inventory not on cts + inv edat"
                if inv_move_on
                else "inventory not on cts + purchase"
            )
        else:
            movement_type = "birth"
            source_event_date = (birth.bdat if birth is not None else None) or inv.bdat
            sex = (birth.gndr if birth is not None else None) or inv.gender or ""
            # Prefer current inventory CBRD (mapped to BCMS); birth CBRD only if INV has none.
            breed = _breed_label(
                inv.sbrd,
                cbrd=(
                    inv.cbrd
                    if inv.cbrd is not None
                    else (birth.cbrd if birth is not None else None)
                ),
            )
            dob = (birth.bdat if birth is not None else None) or inv.bdat
            source = "inventory not on cts"
        if source_event_date is None:
            continue
        event_date = _effective_event_date(
            movement_type=movement_type,
            etag=etag,
            source_event_date=source_event_date,
            overrides=overrides,
        )
        if _is_suppressed_pending(
            movement_type=movement_type,
            etag=etag,
            source_event_date=source_event_date,
            effective_event_date=event_date,
            reported=reported,
        ):
            continue
        tags = pedigree_tags.get(etag) or {}
        row = _row(
            movement_type=movement_type,
            farm=farm_key,
            etag=etag,
            cow_id=inv.cow_id or "",
            event_date=event_date,
            sex=sex,
            breed=breed,
            dob=dob,
            dreg=(inv.dreg or "").strip() or tags.get("dreg", ""),
            sreg=(inv.sreg or "").strip() or tags.get("sreg", ""),
            source=source,
            source_event_date=source_event_date,
        )
        if row:
            pending.append(row)

    type_order = {name: idx for idx, name in enumerate(MOVEMENT_TYPES)}
    pending.sort(
        key=lambda r: (
            type_order.get(r["movement_type"], 99),
            r["event_date"] or "",
            r["etag"],
        )
    )

    counts = {name: 0 for name in MOVEMENT_TYPES}
    for row in pending:
        counts[row["movement_type"]] = counts.get(row["movement_type"], 0) + 1

    return {
        "farm": farm_key,
        "holding": holding,
        "counts": counts,
        "total": len(pending),
        "rows": pending,
    }


def _reported_list_context(db: Session, farm_key: str) -> dict[str, Any]:
    return {
        "on_cts": _cts_etag_set(db, farm_key),
        "inventory": _inventory_by_etag(db, farm_key),
        "pedigree_tags": _pedigree_tags_by_etag(db, farm_key),
        "exits": _exit_events_by_etag(db, farm_key),
        "births": _births_by_etag(db, farm_key),
        "purchases": _purchases_by_etag(db, farm_key),
        "cts_by_etag": {
            key: row
            for row in db.scalars(
                select(CtsOnHolding).where(CtsOnHolding.farm == farm_key)
            ).all()
            if (key := normalize_cts_etag(row.etag))
        },
    }


def _display_row_for_reported(
    reported: CtsReportedMovement,
    *,
    farm_key: str,
    ctx: dict[str, Any],
    source: str,
) -> dict[str, Any] | None:
    movement_type = (reported.movement_type or "").strip().lower()
    etag = normalize_cts_etag(reported.etag)
    event_date = reported.event_date
    if not movement_type or not etag or event_date is None:
        return None

    inv = ctx["inventory"].get(etag)
    cts = ctx["cts_by_etag"].get(etag)
    tags = ctx["pedigree_tags"].get(etag) or {}
    exit_ev = ctx["exits"].get(etag)
    birth = ctx["births"].get(etag)
    purchase = ctx["purchases"].get(etag)

    if movement_type in {"sale", "death"}:
        cow_id = (exit_ev.cow_id if exit_ev is not None else "") or ""
        sex = (cts.sex if cts is not None else "") or (
            exit_ev.gndr if exit_ev is not None else ""
        )
        breed = _breed_label(
            cts.breed if cts is not None else None,
            cbrd=exit_ev.cbrd if exit_ev is not None else None,
        )
        dob = (cts.dob if cts is not None else None) or (
            exit_ev.bdat if exit_ev is not None else None
        )
        dreg = tags.get("dreg", "")
        sreg = tags.get("sreg", "")
    else:
        cow_id = (inv.cow_id if inv is not None else "") or ""
        if movement_type == "move_on" and (
            (inv is not None and _inventory_is_move_on(inv)) or purchase is not None
        ):
            sex = (
                (inv.gender if inv is not None else "")
                or (purchase.gndr if purchase is not None else "")
                or ""
            )
            breed = _breed_label(
                inv.sbrd if inv is not None else None,
                cbrd=(
                    inv.cbrd
                    if inv is not None and inv.cbrd is not None
                    else (purchase.cbrd if purchase is not None else None)
                ),
            )
            dob = (inv.bdat if inv is not None else None) or (
                purchase.bdat if purchase is not None else None
            )
        else:
            sex = (
                (birth.gndr if birth is not None else None)
                or (inv.gender if inv is not None else "")
                or ""
            )
            breed = _breed_label(
                inv.sbrd if inv is not None else None,
                cbrd=(
                    inv.cbrd
                    if inv is not None and inv.cbrd is not None
                    else (birth.cbrd if birth is not None else None)
                ),
            )
            dob = (birth.bdat if birth is not None else None) or (
                inv.bdat if inv is not None else None
            )
        dreg = (
            (inv.dreg if inv is not None else "") or ""
        ).strip() or tags.get("dreg", "")
        sreg = (
            (inv.sreg if inv is not None else "") or ""
        ).strip() or tags.get("sreg", "")

    row = _row(
        movement_type=movement_type,
        farm=farm_key,
        etag=etag,
        cow_id=cow_id,
        event_date=event_date,
        sex=sex,
        breed=breed,
        dob=dob,
        dreg=dreg,
        sreg=sreg,
        source=source,
    )
    if not row:
        return None
    row["receipt"] = (reported.receipt or "").strip()
    row["status"] = (reported.status or "").strip()
    row["error_message"] = (reported.error_message or "").strip()
    reported_at = reported.reported_at
    if reported_at is not None:
        row["reported_at"] = reported_at.isoformat(sep=" ", timespec="minutes")
    else:
        row["reported_at"] = None
    return row


def _sort_and_count_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    type_order = {name: idx for idx, name in enumerate(MOVEMENT_TYPES)}
    rows.sort(
        key=lambda r: (
            type_order.get(r["movement_type"], 99),
            r["event_date"] or "",
            r["etag"],
        )
    )
    counts = {name: 0 for name in MOVEMENT_TYPES}
    for row in rows:
        counts[row["movement_type"]] = counts.get(row["movement_type"], 0) + 1
    return rows, counts


def list_awaiting_cts_movements(db: Session, farm: str) -> dict[str, Any]:
    """Accepted BCMS submissions not yet reflected in the CTS holding snapshot.

    CTS cattle-on-holding often lags until the next overnight refresh, so:
    - birth / move_on: accepted, but ear tag still missing from ``cts_on_holding``
    - sale / death: accepted, but ear tag still present on ``cts_on_holding``

    Confirmed rows are promoted to Archive before this list is built.
    """
    farm_key = farm.upper()
    if farm_key not in {"CM", "GAD"}:
        raise ValueError(f"Unsupported farm: {farm}")

    archive_confirmed_movements(db, farm_key)

    holding = _holding_for(farm_key)
    ctx = _reported_list_context(db, farm_key)
    reported_rows = db.scalars(
        select(CtsReportedMovement)
        .where(
            CtsReportedMovement.farm == farm_key,
            CtsReportedMovement.status.in_(_ACTIVE_REPORT_STATUSES),
        )
        .order_by(CtsReportedMovement.reported_at.desc())
    ).all()

    awaiting: list[dict[str, Any]] = []
    for reported in reported_rows:
        movement_type = (reported.movement_type or "").strip().lower()
        etag = normalize_cts_etag(reported.etag)
        if not movement_type or not etag or reported.event_date is None:
            continue
        if not _still_awaiting_cts(
            movement_type=movement_type, etag=etag, on_cts=ctx["on_cts"]
        ):
            continue
        row = _display_row_for_reported(
            reported,
            farm_key=farm_key,
            ctx=ctx,
            source="accepted awaiting cts refresh",
        )
        if row:
            awaiting.append(row)

    awaiting, counts = _sort_and_count_rows(awaiting)
    return {
        "farm": farm_key,
        "holding": holding,
        "counts": counts,
        "total": len(awaiting),
        "rows": awaiting,
    }


def list_archived_movements(db: Session, farm: str) -> dict[str, Any]:
    """BCMS submissions confirmed against the CTS cattle-on-holding snapshot."""
    farm_key = farm.upper()
    if farm_key not in {"CM", "GAD"}:
        raise ValueError(f"Unsupported farm: {farm}")

    archive_confirmed_movements(db, farm_key)

    holding = _holding_for(farm_key)
    ctx = _reported_list_context(db, farm_key)
    reported_rows = db.scalars(
        select(CtsReportedMovement)
        .where(
            CtsReportedMovement.farm == farm_key,
            CtsReportedMovement.status == "archived",
        )
        .order_by(CtsReportedMovement.reported_at.desc())
    ).all()

    archived: list[dict[str, Any]] = []
    for reported in reported_rows:
        row = _display_row_for_reported(
            reported,
            farm_key=farm_key,
            ctx=ctx,
            source="archived confirmed on cts",
        )
        if row:
            archived.append(row)

    archived, counts = _sort_and_count_rows(archived)
    return {
        "farm": farm_key,
        "holding": holding,
        "counts": counts,
        "total": len(archived),
        "rows": archived,
    }


def ensure_accepted_de_off_movement(db: Session) -> None:
    """Remember the German off-movement BCMS already accepted.

    Receipt 45279203 was issued for DE0362628698 leaving CM on 2026-10-15.
    The send happened before this app stored a reported-movement row, so the
    pending queue would otherwise offer the same off-movement again.
    """
    farm = "CM"
    movement_type = "sale"
    event_date = dt.date(2026, 10, 15)
    etag = normalize_cts_etag("DE362628698")
    receipt = "45279203"
    rows = db.scalars(
        select(CtsReportedMovement).where(
            CtsReportedMovement.farm == farm,
            CtsReportedMovement.movement_type == movement_type,
            CtsReportedMovement.event_date == event_date,
        )
    ).all()
    match = next((row for row in rows if normalize_cts_etag(row.etag) == etag), None)
    if match is None:
        db.add(
            CtsReportedMovement(
                farm=farm,
                movement_type=movement_type,
                etag=etag,
                event_date=event_date,
                status="accepted",
                receipt=receipt,
                error_message=(
                    "BCMS accepted this off movement before the app recorded it."
                ),
            )
        )
        db.commit()
        return
    changed = False
    if match.etag != etag:
        match.etag = etag
        changed = True
    if match.status not in _SUPPRESS_PENDING_STATUSES:
        match.status = "accepted"
        changed = True
    if not match.receipt:
        match.receipt = receipt
        changed = True
    if changed:
        db.commit()


def mark_movements_reported(
    db: Session,
    *,
    farm: str,
    items: list[dict[str, Any]],
    status: str = "sent",
    receipt: str | None = None,
    error_message: str | None = None,
) -> int:
    """Record rows as reported so they drop out of the pending queue."""
    farm_key = farm.upper()
    added = 0
    for item in items:
        movement_type = str(item.get("movement_type") or "").strip().lower()
        etag = normalize_cts_etag(item.get("etag"))
        raw_date = item.get("event_date")
        if not movement_type or not etag or not raw_date:
            continue
        if isinstance(raw_date, dt.date):
            event_date = raw_date
        else:
            event_date = dt.date.fromisoformat(str(raw_date)[:10])
        existing = db.scalar(
            select(CtsReportedMovement).where(
                CtsReportedMovement.farm == farm_key,
                CtsReportedMovement.movement_type == movement_type,
                CtsReportedMovement.etag == etag,
                CtsReportedMovement.event_date == event_date,
            )
        )
        if existing is not None:
            existing.status = status
            existing.receipt = receipt
            existing.error_message = error_message
            existing.reported_at = dt.datetime.now(dt.timezone.utc).replace(
                tzinfo=None
            )
            continue
        db.add(
            CtsReportedMovement(
                farm=farm_key,
                movement_type=movement_type,
                etag=etag,
                event_date=event_date,
                status=status,
                receipt=receipt,
                error_message=error_message,
            )
        )
        added += 1
    db.commit()
    return added
