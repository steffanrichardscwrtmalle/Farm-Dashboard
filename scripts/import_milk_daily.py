"""Daily cron: import haulier, NML, statements, cattle sales, and parlour milk-flow from email.

Run on a schedule (Render cron), e.g. every morning:
    python scripts/import_milk_daily.py

By default scans the last 2 days of mail (yesterday + today). Override with
``--days`` or the ``MILK_CRON_LOOKBACK_DAYS`` environment variable.
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.config import MILK_CRON_LOOKBACK_DAYS
from app.db import SessionLocal, init_db
from app.services.cattle_sales_import import import_cattle_sales
from app.services.haulier_import import import_haulier_collections
from app.services.milk_statements_import import import_milk_statements
from app.services.nml_import import import_nml_results
from app.services.parlour_email_import import import_parlour_milk_flow


def _haulier_source_files() -> list[str] | None:
    """Optional HAULIER_IMPORT_SOURCE_FILES filter for safe single-file restores."""
    raw = os.getenv("HAULIER_IMPORT_SOURCE_FILES", "").strip()
    if not raw:
        return None
    names = [part.strip() for part in raw.split(",") if part.strip()]
    return names or None


def _haulier_message_ids() -> list[str] | None:
    """Optional HAULIER_IMPORT_MESSAGE_IDS filter for one-email restores."""
    raw = os.getenv("HAULIER_IMPORT_MESSAGE_IDS", "").strip()
    if not raw:
        return None
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    return ids or None


def _delete_collection_ids(db) -> int:
    """Optional HAULIER_DELETE_COLLECTION_IDS=1,2,3 surgical deletes (ops one-shot)."""
    from sqlalchemy import delete

    from app.models import MilkCollection

    raw = os.getenv("HAULIER_DELETE_COLLECTION_IDS", "").strip()
    if not raw:
        return 0
    ids: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    if not ids:
        return 0
    result = db.execute(delete(MilkCollection).where(MilkCollection.id.in_(ids)))
    db.commit()
    return int(result.rowcount or 0)


def _configure_stdio() -> None:
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass


def _print_stats(label: str, stats: dict[str, Any]) -> None:
    print(
        f"{label}: processed {stats.get('files_processed', 0)} file(s), "
        f"skipped {stats.get('files_skipped', 0)}; "
        f"inserted {stats.get('rows_inserted', 0):,}, "
        f"updated {stats.get('rows_updated', 0):,} "
        f"({stats.get('rows_total', 0):,} rows).",
        flush=True,
    )
    for warning in stats.get("warnings") or []:
        print(f"WARNING [{label}]: {warning}", flush=True)
    remapped = stats.get("stray_month_rows_remapped")
    if remapped:
        print(f"  stray cross-month rows remapped via NML: {remapped}", flush=True)
    ignored = stats.get("stray_month_rows_ignored")
    if ignored:
        print(f"  stray cross-month rows ignored: {ignored}", flush=True)
    mailbox_stats = stats.get("mailbox_stats") or {}
    for farm, info in mailbox_stats.items():
        print(
            f"  {farm}: {info.get('pdfs_found', 0)} PDF(s) from {info.get('mailbox', '?')}",
            flush=True,
        )


def _run_step(
    label: str,
    fn: Callable[[], dict[str, Any]],
    *,
    failures: list[str],
) -> None:
    print(f"Step: {label}…", flush=True)
    try:
        stats = fn()
        _print_stats(label, stats)
    except Exception as exc:  # noqa: BLE001
        failures.append(f"{label}: {type(exc).__name__}: {exc}")
        print(f"FAILED [{label}]: {exc}", file=sys.stderr, flush=True)
        traceback.print_exc()


def main() -> int:
    _configure_stdio()

    parser = argparse.ArgumentParser(
        description=(
            "Import haulier collections, NML results, milk statements, "
            "cattle sales, and parlour milk-flow reports from email."
        )
    )
    parser.add_argument(
        "--days",
        type=int,
        default=MILK_CRON_LOOKBACK_DAYS,
        help=f"Scan this many days of mail (default: {MILK_CRON_LOOKBACK_DAYS}).",
    )
    args = parser.parse_args()
    days = args.days if args.days and args.days > 0 else MILK_CRON_LOOKBACK_DAYS

    print(f"Milk daily import — scanning last {days} day(s) of mail.", flush=True)

    init_db()
    db = SessionLocal()
    failures: list[str] = []
    try:
        deleted = _delete_collection_ids(db)
        if deleted:
            print(f"Surgical collection deletes: removed {deleted} row(s).", flush=True)

        haulier_files = _haulier_source_files()
        haulier_message_ids = _haulier_message_ids()
        if haulier_files:
            print(
                "Haulier source-file filter: "
                + ", ".join(haulier_files),
                flush=True,
            )
        if haulier_message_ids:
            print(
                "Haulier message-id filter: "
                + ", ".join(haulier_message_ids),
                flush=True,
            )
        _run_step(
            "Haulier collections",
            lambda: import_haulier_collections(
                db,
                days=days,
                source_files=haulier_files,
                message_ids=haulier_message_ids,
            ),
            failures=failures,
        )
        _run_step(
            "NML results",
            lambda: import_nml_results(db, days=days),
            failures=failures,
        )
        _run_step(
            "Milk statements",
            lambda: import_milk_statements(db, days=days),
            failures=failures,
        )
        _run_step(
            "Cattle sales",
            lambda: import_cattle_sales(db, days=days),
            failures=failures,
        )
        _run_step(
            "Parlour milk-flow",
            lambda: import_parlour_milk_flow(db, days=days),
            failures=failures,
        )
    finally:
        db.close()

    if failures:
        print(f"Finished with {len(failures)} failure(s).", file=sys.stderr, flush=True)
        return 1
    print("Milk daily import complete.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
