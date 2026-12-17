"""Friday pipeline: ST Strategy fetch, ABS fetch, combine, upload to OneDrive.

Designed for a single Render cron:

    python scripts/fetch_st_abs_genomic_results.py

Steps:
1. Download the ST GBR females workbook into ``Genomic Results`` (child process
   so Playwright/Chromium RSS is released before the next browser scrape).
2. Fetch ABS / Genus Genomic Sampling animals (also isolated — see
   ``fetch_abs_genomic_results``).
3. Merge ABS onto the ST workbook and upload
   ``ABS+ST Combined GBR Females - YYYY-MM-DD.xlsx``.

Sunday ``farm-dashboard-genomic-import`` imports the newest workbook as before.

Requires ``ST_STRATEGY_*``, ``ABS_GLOBAL_*``, and the same Graph OneDrive
settings as the genomic import. Use plan ``1c-2g``: Playwright + pandas/openpyxl
combine OOMs on the default 512 MiB cron plan.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import traceback
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.services.abs_genomics import AbsGenomicsError
from app.services.genomic_combine import store_combined_genomic_workbook
from app.services.graph_onedrive import graph_is_configured
from app.services.st_genomics import StGenomicsError
from scripts.fetch_abs_genomic_results import _fetch_abs_rows_isolated

_ST_SCRIPT = Path(__file__).resolve().parent / "fetch_st_genomic_results.py"


def _configure_stdio() -> None:
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass


def _run_st_fetch_isolated() -> None:
    """Run the ST cron script in a child so Chromium memory is fully freed."""
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.run(
        [sys.executable, str(_ST_SCRIPT)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
        if not proc.stdout.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        if not proc.stderr.endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise StGenomicsError(
            detail or f"ST fetch child exited with code {proc.returncode}."
        )


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(
        description=(
            "Fetch ST + ABS genomic animals, combine, and upload to OneDrive "
            "Genomic Results."
        )
    )
    parser.add_argument(
        "--evaluation-id",
        default=None,
        help="Optional ABS evaluation GUID (otherwise discovered from the portal Index).",
    )
    parser.add_argument(
        "--skip-st",
        action="store_true",
        help="Skip the ST Strategy download (reuse newest existing workbook).",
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
        if args.skip_st:
            print("Step: skipping ST download (--skip-st)…", flush=True)
        else:
            print("Step: downloading ST GBR female genomic workbook…", flush=True)
            _run_st_fetch_isolated()

        print("Step: downloading ABS Genomic Sampling animals…", flush=True)
        abs_rows = _fetch_abs_rows_isolated(args.evaluation_id)
        print(f"Fetched {len(abs_rows)} ABS animal row(s).", flush=True)

        print("Step: combining ST + ABS and uploading…", flush=True)
        result = store_combined_genomic_workbook(abs_rows)
        base = result.get("st_base") or "(none — ABS-only workbook)"
        print(
            f"Saved {result['relative_path']} "
            f"({result['bytes']:,} bytes, {result['rows']} rows; ST base: {base})",
            flush=True,
        )
        print(
            f"Match: overlay={result.get('overlay_count', 0)} "
            f"(ABS HBN already in ST), append={result.get('append_count', 0)} "
            f"(ABS-only); ST rows={result.get('st_rows', 0)}, "
            f"ABS rows={result.get('abs_rows', 0)}",
            flush=True,
        )
        return 0
    except (StGenomicsError, AbsGenomicsError) as exc:
        print(f"ST+ABS genomic fetch failed: {exc}", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:  # noqa: BLE001 - cron entry point: log and exit non-zero
        print(
            f"ST+ABS genomic fetch failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
