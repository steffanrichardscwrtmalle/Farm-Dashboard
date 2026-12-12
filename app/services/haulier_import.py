"""Import milk haulier collection reports (emailed XLSX) into the database.

Sources, in priority order:
* LOCAL_HAULIER_DIR - a local folder of XLSX files (development; skips Graph mail).
* Microsoft Graph mail - the configured mailbox(es), reading XLSX attachments
  sent by HAULIER_SENDER within the lookback window.

Rows are keyed by (farm, collection_date, sample_id) so re-importing the same
report (the haulier resends a running monthly sheet near-daily) updates rather
than duplicates. After upsert, stale keys within each *authoritative* imported
month are pruned (so re-dated loads do not linger on the old day), then a
dedupe pass keeps the email with the best coverage for that month (day count,
then recency). Stray cross-month dates in a later workbook must not wipe a
prior month.
"""

from __future__ import annotations

import datetime as dt
import os
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.config import (
    GRAPH_CLIENT_ID_CM,
    GRAPH_CLIENT_SECRET_CM,
    GRAPH_TENANT_ID_CM,
    HAULIER_LOOKBACK_DAYS,
    HAULIER_MAILBOX_CM,
    HAULIER_MAILBOX_GAD,
    HAULIER_SENDER_DOMAIN,
    LOCAL_HAULIER_DIR,
    graph_cm_is_configured,
)
from app.models import MilkCollection, NmlMilkResult
from app.services.graph_mail import iter_attachments
from app.services.graph_onedrive import get_access_token_for, graph_is_configured
from app.services.haulier_collections import is_editable_collection_source

_FIELDS = (
    "farm",
    "driver",
    "vehicle_reg",
    "arrival_time",
    "depart_time",
    "volume_litres",
    "temp_c",
    "temp_raw",
)

_XLSX_EXT = (".xlsx",)
_XLSX_CTYPES = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
)

# Oldest date used when importing full mailbox history (effectively "everything").
_EPOCH = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)

# A month in one workbook is "authoritative" when it has this many distinct days,
# or when it ties for the most days in that file. Fewer-day months are treated as
# stray cross-month noise and neither prune nor win dedupe against a fuller month.
_MIN_DAYS_FOR_MONTH_AUTHORITY = 7


def _source_file_allowlist(
    source_files: Iterable[str] | None = None,
) -> set[str] | None:
    """Optional filename filter from args and/or HAULIER_IMPORT_SOURCE_FILES."""
    names: set[str] = set()
    if source_files:
        names.update(n.strip() for n in source_files if n and n.strip())
    env_raw = os.getenv("HAULIER_IMPORT_SOURCE_FILES", "").strip()
    if env_raw:
        names.update(n.strip() for n in env_raw.split(",") if n.strip())
    return names or None


def _message_id_allowlist(
    message_ids: Iterable[str] | None = None,
) -> set[str] | None:
    """Optional Graph message-id filter from args and/or HAULIER_IMPORT_MESSAGE_IDS."""
    ids: set[str] = set()
    if message_ids:
        ids.update(m.strip() for m in message_ids if m and m.strip())
    env_raw = os.getenv("HAULIER_IMPORT_MESSAGE_IDS", "").strip()
    if env_raw:
        ids.update(m.strip() for m in env_raw.split(",") if m.strip())
    return ids or None


def _normalize_sample_id(sample_id: str | None) -> str:
    """Canonical sample token for NML lookup (preserve leading zeros when present)."""
    raw = (sample_id or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return raw.zfill(3) if len(raw) <= 3 else raw
    return raw


def _nml_date_for_sample(
    db: Session,
    *,
    farm: str,
    sample_id: str,
    authoritative: set[tuple[str, int, int]],
) -> dt.date | None:
    """Map a sample_id to an NML sample_date inside this sheet's owned months.

    Used to recover loads whose date header was mistyped into another month
    (e.g. Nov samples 039-042 labelled '25 September' inside the Nov workbook).
    Sample numbers recycle across months, so matches are constrained to the
    workbook's authoritative (farm, year, month) set.
    """
    token = _normalize_sample_id(sample_id)
    if not token or not farm or not authoritative:
        return None
    farm_months = [(y, m) for f, y, m in authoritative if f == farm]
    if not farm_months:
        return None
    clauses = []
    for year, month in farm_months:
        start = dt.date(year, month, 1)
        if month == 12:
            end = dt.date(year + 1, 1, 1)
        else:
            end = dt.date(year, month + 1, 1)
        clauses.append(
            (NmlMilkResult.sample_date >= start) & (NmlMilkResult.sample_date < end)
        )
    # Match both zero-padded and bare numeric forms stored in NML.
    id_variants = {token, token.lstrip("0") or "0", sample_id.strip()}
    rows = db.scalars(
        select(NmlMilkResult).where(
            NmlMilkResult.farm == farm,
            NmlMilkResult.sample_id.in_(sorted(id_variants)),
            or_(*clauses),
        )
    ).all()
    dates = sorted({r.sample_date for r in rows if r.sample_date is not None})
    if len(dates) == 1:
        return dates[0]
    return None


def haulier_is_configured() -> bool:
    return bool(LOCAL_HAULIER_DIR) or graph_is_configured()


def _parse_received(value: Any) -> dt.datetime | None:
    """Parse a Graph ISO 'receivedDateTime' into a naive-UTC datetime."""
    if isinstance(value, dt.datetime):
        return value.replace(tzinfo=None)
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return parsed


def _mailbox_error_message(farm: str, mailbox: str, exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 403:
            return (
                f"{farm} ({mailbox}): access denied (403). Grant Mail.Read application "
                "permission and admin consent on the Entra app for this tenant."
            )
        if status == 401:
            return (
                f"{farm} ({mailbox}): authentication failed (401). "
                "Check GRAPH_CLIENT_SECRET for this tenant."
            )
        if status == 400:
            return (
                f"{farm} ({mailbox}): Graph rejected the mail query (400). "
                f"{exc.response.text[:200]}"
            )
        return f"{farm} ({mailbox}): Graph mail request failed ({status})."
    if isinstance(exc, FileNotFoundError):
        return f"{farm} ({mailbox}): {exc}"
    return f"{farm} ({mailbox}): {type(exc).__name__}: {exc}"


def _iter_sources(
    warnings: list[str], since: dt.datetime
) -> Iterator[dict[str, Any]]:
    """Yield {content, source_file, message_id, mailbox_farm} for each XLSX."""
    if LOCAL_HAULIER_DIR:
        folder = Path(LOCAL_HAULIER_DIR)
        if not folder.is_dir():
            raise FileNotFoundError(f"LOCAL_HAULIER_DIR not found: {folder}")
        for path in sorted(folder.rglob("*.xlsx")):
            if path.name.startswith("~$"):
                continue
            yield {
                "content": path.read_bytes(),
                "source_file": path.name,
                "message_id": None,
                "mailbox_farm": "CM",
                "received": dt.datetime.fromtimestamp(path.stat().st_mtime),
            }
        return

    cm_token = None
    if graph_cm_is_configured():
        cm_token = get_access_token_for(
            GRAPH_TENANT_ID_CM, GRAPH_CLIENT_ID_CM, GRAPH_CLIENT_SECRET_CM
        )

    mailboxes = [
        (HAULIER_MAILBOX_CM, "CM", cm_token),
        (HAULIER_MAILBOX_GAD, "GAD", None),
    ]
    for mailbox, farm, token in mailboxes:
        if not mailbox:
            continue
        try:
            for attachment in iter_attachments(
                mailbox,
                sender_domain=HAULIER_SENDER_DOMAIN,
                since=since,
                extensions=_XLSX_EXT,
                content_types=_XLSX_CTYPES,
                token=token,
            ):
                yield {
                    "content": attachment["content"],
                    "source_file": attachment["filename"],
                    "message_id": attachment["message_id"],
                    "mailbox_farm": farm,
                    "received": attachment.get("received"),
                }
        except Exception as exc:  # noqa: BLE001 - one mailbox must not abort the other
            warnings.append(_mailbox_error_message(farm, mailbox, exc))


def import_haulier_collections(
    db: Session,
    *,
    full_history: bool = False,
    days: int | None = None,
    source_files: Iterable[str] | None = None,
    message_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Read haulier XLSX reports from mail/local folder and upsert collections.

    ``days`` scans the last N days of mail (overrides the default lookback).
    When ``full_history`` is True, every matching email is scanned regardless of
    age; otherwise only the last ``HAULIER_LOOKBACK_DAYS`` days are checked.
    ``source_files`` (or env ``HAULIER_IMPORT_SOURCE_FILES``) limits processing
    to exact attachment filenames — used for safe single-file restores.
    ``message_ids`` (or env ``HAULIER_IMPORT_MESSAGE_IDS``) limits processing to
    specific Graph message ids — used when several resends share one filename.
    """
    if not haulier_is_configured():
        raise ValueError(
            "Haulier import is not configured. Set Graph API variables or LOCAL_HAULIER_DIR."
        )

    if days is not None and days > 0:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    elif full_history:
        since = _EPOCH
    else:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
            days=HAULIER_LOOKBACK_DAYS
        )

    allowlist = _source_file_allowlist(source_files)
    message_allowlist = _message_id_allowlist(message_ids)

    # Import lazily so a missing optional dep doesn't break app import.
    from app.services.haulier_xlsx import parse_haulier_xlsx

    parsed_by_key: dict[tuple, dict[str, Any]] = {}
    # Per (farm, year, month): newest email identity + the keys that email owns.
    # Prune must use the newest sheet's keys only — unioning every resend would
    # keep loads that a later sheet re-dated away (e.g. sample 116 on 4 Sept).
    newest_email_by_month: dict[tuple[str, int, int], tuple] = {}
    keys_by_month_email: dict[
        tuple[str, int, int], dict[str, set[tuple]]
    ] = defaultdict(dict)
    months_to_prune: set[tuple[str, int, int]] = set()
    files_processed = 0
    files_skipped = 0
    stray_months_ignored = 0
    stray_months_remapped = 0
    warnings: list[str] = []

    for source in _iter_sources(warnings, since):
        filename = source.get("source_file") or ""
        message_id = source.get("message_id") or ""
        if allowlist is not None and filename not in allowlist:
            files_skipped += 1
            continue
        if message_allowlist is not None and message_id not in message_allowlist:
            files_skipped += 1
            continue
        try:
            result = parse_haulier_xlsx(source["content"])
        except Exception:  # noqa: BLE001 - a single bad file must not abort the run
            files_skipped += 1
            continue

        rows = result.get("rows") or []
        if not rows:
            files_skipped += 1
            continue

        # Normalize farm on each row before deciding which months this file owns.
        prepared: list[dict[str, Any]] = []
        for row in rows:
            farm = row.get("farm") or source.get("mailbox_farm") or "CM"
            collection_date = row.get("collection_date")
            if collection_date is None:
                continue
            volume = row.get("volume_litres")
            try:
                vol_n = int(volume) if volume is not None and volume != "" else None
            except (TypeError, ValueError):
                vol_n = None
            if vol_n is None or vol_n <= 0:
                continue
            prepared.append({**row, "farm": farm, "collection_date": collection_date})

        if not prepared:
            files_skipped += 1
            continue

        authoritative = _authoritative_months(prepared)
        months_to_prune.update(authoritative)

        files_processed += 1
        received = _parse_received(source.get("received"))
        email_id = message_id or filename or ""
        email_keys_this_file: dict[tuple[str, int, int], set[tuple]] = defaultdict(set)
        for row in prepared:
            farm = row["farm"]
            collection_date = row["collection_date"]
            month_key = (farm, collection_date.year, collection_date.month)
            if month_key not in authoritative:
                # Stray cross-month date header — recover via NML when the sample
                # belongs to this workbook's primary month (mistyped day/month).
                remapped = _nml_date_for_sample(
                    db,
                    farm=farm,
                    sample_id=row.get("sample_id"),
                    authoritative=authoritative,
                )
                if remapped is None:
                    stray_months_ignored += 1
                    continue
                stray_months_remapped += 1
                collection_date = remapped
                row = {**row, "collection_date": collection_date}
                month_key = (farm, collection_date.year, collection_date.month)
                if month_key not in authoritative:
                    stray_months_ignored += 1
                    continue
            sample_id = (row.get("sample_id") or "").strip()
            key = _row_key(
                farm,
                collection_date,
                sample_id,
                row.get("arrival_time"),
            )
            record: dict[str, Any] = {
                "farm": farm,
                "collection_date": collection_date,
                "sample_id": sample_id or None,
                "source_message_id": source.get("message_id"),
                "source_file": source.get("source_file"),
                "source_received": received,
            }
            for field in _FIELDS:
                if field == "farm":
                    continue
                record[field] = row.get(field)
            # When the same load appears in several emails, keep the newest one.
            existing = parsed_by_key.get(key)
            if existing is None or _is_newer(received, existing.get("source_received")):
                parsed_by_key[key] = record
            email_keys_this_file[month_key].add(key)

        recency = (received or dt.datetime.min, email_id)
        for month_key, keys in email_keys_this_file.items():
            keys_by_month_email[month_key][email_id] = set(keys)
            current_best = newest_email_by_month.get(month_key)
            if current_best is None or recency >= current_best:
                newest_email_by_month[month_key] = recency

    prune_keys = _prune_keys_from_newest_emails(
        months_to_prune, newest_email_by_month, keys_by_month_email
    )
    # Drop same-sample rows the newest sheet still lists on two dates (e.g. 116
    # on both 4 Sept and 5 Sept); keep the later collection date only.
    prune_keys = {
        month_key: _collapse_duplicate_sample_dates(keys)
        for month_key, keys in prune_keys.items()
    }
    _drop_keys_not_in_prune_snapshots(parsed_by_key, prune_keys)
    inserted, updated = _upsert(db, parsed_by_key)
    # SessionLocal uses autoflush=False; prune/dedupe SELECTs must see inserts.
    db.flush()
    farms = {key[0] for key in parsed_by_key}
    stale_removed = _prune_stale_month_rows(
        db,
        parsed_by_key,
        months_to_prune=months_to_prune,
        prune_keys_by_month=prune_keys,
    )
    blank_removed = _prune_blank_volume_rows(db, farms)
    removed = _dedupe_month_emails(db, farms) + stale_removed + blank_removed
    db.commit()

    return {
        "files_processed": files_processed,
        "files_skipped": files_skipped,
        "rows_inserted": inserted,
        "rows_updated": updated,
        "rows_total": inserted + updated,
        "duplicates_removed": removed,
        "blank_volumes_removed": blank_removed,
        "stray_month_rows_ignored": stray_months_ignored,
        "stray_month_rows_remapped": stray_months_remapped,
        "warnings": warnings,
        "imported_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


def _prune_keys_from_newest_emails(
    months_to_prune: set[tuple[str, int, int]],
    newest_email_by_month: dict[tuple[str, int, int], tuple],
    keys_by_month_email: dict[tuple[str, int, int], dict[str, set[tuple]]],
) -> dict[tuple[str, int, int], set[tuple]]:
    """Snapshot keys for prune: only the newest email per month."""
    prune_keys: dict[tuple[str, int, int], set[tuple]] = {}
    for month_key in months_to_prune:
        recency = newest_email_by_month.get(month_key)
        if recency is None:
            continue
        _received, email_id = recency
        prune_keys[month_key] = set(keys_by_month_email.get(month_key, {}).get(email_id, set()))
    return prune_keys


def _collapse_duplicate_sample_dates(keys: set[tuple]) -> set[tuple]:
    """Keep one row per sample_id: the latest collection_date wins.

    Haulier sheets sometimes leave a re-dated sample on its old day as well as
    the new one (sample 116 on both 4 Sept and 5 Sept in the final Sept file).
    """
    best_by_sample: dict[tuple[str, str], tuple] = {}
    passthrough: set[tuple] = set()
    for key in keys:
        if len(key) < 3:
            passthrough.add(key)
            continue
        farm, collection_date, sample_id = key[0], key[1], key[2]
        if not sample_id or not isinstance(collection_date, dt.date):
            passthrough.add(key)
            continue
        sample_key = (str(farm), str(sample_id))
        current = best_by_sample.get(sample_key)
        if current is None or collection_date > current[1]:
            best_by_sample[sample_key] = key
    return passthrough | set(best_by_sample.values())


def _drop_keys_not_in_prune_snapshots(
    parsed_by_key: dict[tuple, dict[str, Any]],
    prune_keys_by_month: dict[tuple[str, int, int], set[tuple]],
) -> None:
    """Remove upsert candidates that the newest-email snapshot rejected."""
    if not prune_keys_by_month:
        return
    allowed: set[tuple] = set()
    for keys in prune_keys_by_month.values():
        allowed.update(keys)
    for key in list(parsed_by_key):
        farm, collection_date = key[0], key[1]
        if not isinstance(collection_date, dt.date):
            continue
        month_key = (farm, collection_date.year, collection_date.month)
        if month_key not in prune_keys_by_month:
            continue
        if key not in allowed:
            del parsed_by_key[key]


def _row_key(
    farm: str,
    collection_date: dt.date,
    sample_id: str,
    arrival: dt.time | None,
) -> tuple:
    """Natural key for a load. Falls back to arrival time when no sample.

    Two sample-less loads on the same day always have different arrival times,
    so arrival is a stable identity that survives a volume correction.
    """
    if sample_id:
        return (farm, collection_date, sample_id)
    return (farm, collection_date, "", arrival)


def _is_newer(candidate: dt.datetime | None, current: dt.datetime | None) -> bool:
    """True if ``candidate`` is a more recent email than ``current``."""
    if candidate is None:
        return False
    if current is None:
        return True
    return candidate >= current


def _prune_blank_volume_rows(db: Session, farms: set[str]) -> int:
    """Delete loads with missing or zero volume (not real collections)."""
    if not farms:
        return 0
    result = db.execute(
        delete(MilkCollection).where(
            MilkCollection.farm.in_(farms),
            or_(
                MilkCollection.volume_litres.is_(None),
                MilkCollection.volume_litres <= 0,
            ),
        )
    )
    return int(result.rowcount or 0)


def _email_id(row: MilkCollection) -> str:
    """Stable identity for the email/report a row came from."""
    return row.source_message_id or row.source_file or ""


def _email_recency(row: MilkCollection) -> tuple:
    """Recency of the email a row came from (newest compares greatest)."""
    return (
        row.source_received or dt.datetime.min,
        row.imported_at or dt.datetime.min,
    )


def _authoritative_months(
    rows: Iterable[dict[str, Any]],
) -> set[tuple[str, int, int]]:
    """Return (farm, year, month) keys this workbook is allowed to own.

    A month is authoritative when it has the most distinct collection days in
    the file, or at least ``_MIN_DAYS_FOR_MONTH_AUTHORITY`` days. Thin stray
    months (a few Sept dates inside a Nov sheet) are excluded.
    """
    days_by_month: dict[tuple[str, int, int], set[dt.date]] = defaultdict(set)
    for row in rows:
        collection_date = row.get("collection_date")
        farm = row.get("farm")
        if collection_date is None or not farm:
            continue
        days_by_month[(farm, collection_date.year, collection_date.month)].add(
            collection_date
        )
    if not days_by_month:
        return set()
    max_days = max(len(days) for days in days_by_month.values())
    accepted: set[tuple[str, int, int]] = set()
    for key, days in days_by_month.items():
        count = len(days)
        if count == max_days or count >= _MIN_DAYS_FOR_MONTH_AUTHORITY:
            accepted.add(key)
    return accepted


def _prune_stale_month_rows(
    db: Session,
    parsed_by_key: dict[tuple, dict[str, Any]],
    *,
    months_to_prune: set[tuple[str, int, int]] | None = None,
    prune_keys_by_month: dict[tuple[str, int, int], set[tuple]] | None = None,
) -> int:
    """Drop haulier rows that are no longer in this import's month snapshot.

    Upsert keys include collection_date, so a re-dated load (e.g. sample 093
    moved from 24 Jul to 25 Jul after a parser fix) inserts the new row but
    leaves the old one. Only months this import is authoritative for are
    pruned — stray cross-month dates must not wipe a prior month.

    When ``prune_keys_by_month`` is set (preferred for multi-resend imports),
    each month is pruned against that month's newest email keys only — not the
    union of every historical resend in the same batch.
    """
    if not parsed_by_key and not prune_keys_by_month:
        return 0

    if months_to_prune is None:
        months_to_prune = _authoritative_months(parsed_by_key.values())
    if not months_to_prune:
        return 0

    removed = 0
    for farm, year, month in months_to_prune:
        month_start = dt.date(year, month, 1)
        if month == 12:
            month_end = dt.date(year + 1, 1, 1)
        else:
            month_end = dt.date(year, month + 1, 1)
        if prune_keys_by_month is not None:
            snapshot = prune_keys_by_month.get((farm, year, month), set())
        else:
            snapshot = {
                key
                for key in parsed_by_key
                if key[0] == farm
                and isinstance(key[1], dt.date)
                and key[1].year == year
                and key[1].month == month
            }
        rows = db.scalars(
            select(MilkCollection).where(
                MilkCollection.farm == farm,
                MilkCollection.collection_date >= month_start,
                MilkCollection.collection_date < month_end,
            )
        ).all()
        for row in rows:
            if is_editable_collection_source(row.source_file):
                continue
            key = _row_key(
                row.farm or "",
                row.collection_date,
                (row.sample_id or "").strip(),
                row.arrival_time,
            )
            if key not in snapshot:
                db.delete(row)
                removed += 1
    return removed


def _dedupe_month_emails(db: Session, farms: set[str]) -> int:
    """Make each (farm, month) reflect the email with the best month coverage.

    The haulier resends a running monthly sheet. Prefer the email with the most
    distinct collection days for that month; break ties by recency. A newer
    email that only contributed a handful of stray days must not erase a fuller
    older month snapshot.
    """
    if not farms:
        return 0
    rows = db.scalars(
        select(MilkCollection).where(MilkCollection.farm.in_(farms))
    ).all()

    by_month: dict[tuple[str, int, int], list[MilkCollection]] = defaultdict(list)
    for row in rows:
        if row.collection_date is None:
            continue
        # Manual/seed entries are kept alongside emailed haulier sheets.
        if is_editable_collection_source(row.source_file):
            continue
        month = (row.collection_date.year, row.collection_date.month)
        by_month[(row.farm or "", *month)].append(row)

    removed = 0
    for group in by_month.values():
        emails: dict[str, list[MilkCollection]] = defaultdict(list)
        for row in group:
            emails[_email_id(row)].append(row)
        if len(emails) < 2:
            continue
        winner = max(
            emails,
            key=lambda eid: (
                len({r.collection_date for r in emails[eid] if r.collection_date}),
                max(_email_recency(r) for r in emails[eid]),
            ),
        )
        for eid, items in emails.items():
            if eid == winner:
                continue
            for row in items:
                db.delete(row)
                removed += 1
    return removed


def _upsert(
    db: Session,
    parsed_by_key: dict[tuple, dict[str, Any]],
) -> tuple[int, int]:
    if not parsed_by_key:
        return (0, 0)

    farms = {key[0] for key in parsed_by_key}
    existing_rows = db.scalars(
        select(MilkCollection).where(MilkCollection.farm.in_(farms))
    ).all()
    existing_by_key = {
        _row_key(
            row.farm,
            row.collection_date,
            (row.sample_id or "").strip(),
            row.arrival_time,
        ): row
        for row in existing_rows
    }

    inserted = 0
    updated = 0
    for key, record in parsed_by_key.items():
        row = existing_by_key.get(key)
        if row is None:
            db.add(MilkCollection(**record))
            inserted += 1
            continue
        for field in (*_FIELDS, "source_message_id", "source_file", "source_received"):
            setattr(row, field, record.get(field))
        updated += 1

    return (inserted, updated)
