"""Download ABS/Genus genomic animals, merge with the ST workbook, upload.

Designed for a Friday Render cron after the ST Strategy fetch:

    python scripts/fetch_abs_genomic_results.py

Requires ``ABS_GLOBAL_EMAIL``, ``ABS_GLOBAL_PASSWORD``, and the same Graph
OneDrive settings as the ST genomic fetch. The newest workbook in
``Genomic Results`` (normally the ST ``Females All List GBR`` export) is the
merge base; the combined file is what ``scripts/import_genomic_results.py``
loads next.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.services.abs_genomics import AbsGenomicsError, fetch_abs_st_rows
from app.services.genomic_combine import store_combined_genomic_workbook
from app.services.graph_onedrive import graph_is_configured


def _configure_stdio() -> None:
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description="Fetch ABS genomic animals and merge with the ST GBR workbook."
    )
    parser.add_argument(
        "--evaluation-id",
        default=None,
        help="Optional ABS evaluation GUID (otherwise discovered from the portal Index).",
    )
    args = parser.parse_args(argv)

    if not graph_is_configured():
        print(
            "OneDrive is not configured. Set Graph API variables or LOCAL_HERD_EXPORT_DIR.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    try:
        print("Step: downloading ABS Genomic Sampling animals…", flush=True)
        abs_rows = fetch_abs_st_rows(evaluation_id=args.evaluation_id)
        print(f"Fetched {len(abs_rows)} ABS animal row(s).", flush=True)
        print("Step: combining with ST Genomic Results workbook…", flush=True)
        result = store_combined_genomic_workbook(abs_rows)
        base = result.get("st_base") or "(none — ABS-only workbook)"
        print(
            f"Saved {result['relative_path']} "
            f"({result['bytes']:,} bytes, {result['rows']} rows; ST base: {base})",
            flush=True,
        )
        return 0
    except AbsGenomicsError as exc:
        print(f"ABS genomic fetch failed: {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 - cron entry point: log and exit non-zero
        print(
            f"ABS genomic fetch failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
