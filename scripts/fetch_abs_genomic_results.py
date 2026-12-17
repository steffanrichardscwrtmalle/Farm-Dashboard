"""Download ABS/Genus genomic animals, merge with the ST workbook, upload.

Designed for a Friday Render cron after the ST Strategy fetch:

    python scripts/fetch_abs_genomic_results.py

Requires ``ABS_GLOBAL_EMAIL``, ``ABS_GLOBAL_PASSWORD``, and the same Graph
OneDrive settings as the ST genomic fetch. The newest workbook in
``Genomic Results`` (normally the ST ``Females All List GBR`` export) is the
merge base; the combined file is what ``scripts/import_genomic_results.py``
loads next.

Playwright/Chromium runs in a child process so its RSS is released before the
pandas/openpyxl combine step (the 512 MiB default cron plan OOMs otherwise).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any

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


def _fetch_abs_rows_isolated(evaluation_id: str | None) -> list[dict[str, Any]]:
    """Fetch ABS rows in a child process so Chromium memory is fully freed."""
    cmd = [sys.executable, str(Path(__file__).resolve()), "--emit-abs-json"]
    if evaluation_id:
        cmd.extend(["--evaluation-id", evaluation_id])
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    # Child progress / errors go to stderr; keep them visible in cron logs.
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        if not proc.stderr.endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise AbsGenomicsError(
            detail or f"ABS fetch child exited with code {proc.returncode}."
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AbsGenomicsError(
            "ABS fetch child did not return JSON animal rows."
        ) from exc
    if not isinstance(payload, list):
        raise AbsGenomicsError("ABS fetch child JSON must be a list of rows.")
    return payload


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
    parser.add_argument(
        "--emit-abs-json",
        action="store_true",
        help=argparse.SUPPRESS,  # internal: child process mode for memory isolation
    )
    args = parser.parse_args(argv)

    if args.emit_abs_json:
        try:
            rows = fetch_abs_st_rows(evaluation_id=args.evaluation_id)
            json.dump(rows, sys.stdout, separators=(",", ":"))
            sys.stdout.write("\n")
            sys.stdout.flush()
            return 0
        except AbsGenomicsError as exc:
            print(f"ABS genomic fetch failed: {exc}", file=sys.stderr, flush=True)
            return 1
        except Exception as exc:  # noqa: BLE001 - cron entry point
            print(
                f"ABS genomic fetch failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            traceback.print_exc()
            return 1

    if not graph_is_configured():
        print(
            "OneDrive is not configured. Set Graph API variables or LOCAL_HERD_EXPORT_DIR.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    try:
        print("Step: downloading ABS Genomic Sampling animals…", flush=True)
        abs_rows = _fetch_abs_rows_isolated(args.evaluation_id)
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
