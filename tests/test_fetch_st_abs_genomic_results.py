"""Combined ST+ABS genomics cron entrypoint (no live portal / OneDrive)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.services.abs_genomics import AbsGenomicsError
from app.services.st_genomics import StGenomicsError
from scripts.fetch_st_abs_genomic_results import _run_st_fetch_isolated, main


def test_run_st_fetch_isolated_ok() -> None:
    proc = MagicMock()
    proc.returncode = 0
    proc.stdout = "Saved Genomic Results/foo.xlsx (12 bytes)\n"
    proc.stderr = ""
    with patch("scripts.fetch_st_abs_genomic_results.subprocess.run", return_value=proc):
        _run_st_fetch_isolated()


def test_run_st_fetch_isolated_raises_on_failure() -> None:
    proc = MagicMock()
    proc.returncode = 1
    proc.stdout = ""
    proc.stderr = "ST genomic fetch failed: boom"
    with patch("scripts.fetch_st_abs_genomic_results.subprocess.run", return_value=proc):
        with pytest.raises(StGenomicsError, match="boom"):
            _run_st_fetch_isolated()


def test_main_runs_st_abs_combine() -> None:
    abs_rows = [{"HBN": "1"}]
    combine_result = {
        "relative_path": "Genomic Results/ABS+ST Combined GBR Females - 2026-12-17.xlsx",
        "bytes": 100,
        "rows": 10,
        "st_base": "Females All List GBR - 2026-12-17.xlsx",
    }
    with (
        patch("scripts.fetch_st_abs_genomic_results.graph_is_configured", return_value=True),
        patch("scripts.fetch_st_abs_genomic_results._run_st_fetch_isolated") as st_fetch,
        patch(
            "scripts.fetch_st_abs_genomic_results._fetch_abs_rows_isolated",
            return_value=abs_rows,
        ) as abs_fetch,
        patch(
            "scripts.fetch_st_abs_genomic_results.store_combined_genomic_workbook",
            return_value=combine_result,
        ) as combine,
    ):
        assert main([]) == 0
        st_fetch.assert_called_once_with()
        abs_fetch.assert_called_once_with(None)
        combine.assert_called_once_with(abs_rows)


def test_main_skip_st() -> None:
    with (
        patch("scripts.fetch_st_abs_genomic_results.graph_is_configured", return_value=True),
        patch("scripts.fetch_st_abs_genomic_results._run_st_fetch_isolated") as st_fetch,
        patch(
            "scripts.fetch_st_abs_genomic_results._fetch_abs_rows_isolated",
            return_value=[],
        ),
        patch(
            "scripts.fetch_st_abs_genomic_results.store_combined_genomic_workbook",
            return_value={
                "relative_path": "Genomic Results/x.xlsx",
                "bytes": 1,
                "rows": 0,
                "st_base": None,
            },
        ),
    ):
        assert main(["--skip-st"]) == 0
        st_fetch.assert_not_called()


def test_main_propagates_abs_failure() -> None:
    with (
        patch("scripts.fetch_st_abs_genomic_results.graph_is_configured", return_value=True),
        patch("scripts.fetch_st_abs_genomic_results._run_st_fetch_isolated"),
        patch(
            "scripts.fetch_st_abs_genomic_results._fetch_abs_rows_isolated",
            side_effect=AbsGenomicsError("no login"),
        ),
    ):
        assert main([]) == 1
