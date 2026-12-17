"""ABS fetch cron entrypoint helpers (no live portal / OneDrive)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from app.services.abs_genomics import AbsGenomicsError
from scripts.fetch_abs_genomic_results import _fetch_abs_rows_isolated, main


def test_emit_abs_json_writes_rows_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    rows = [{"HBN": "1", "PLI": "10"}]
    with patch(
        "scripts.fetch_abs_genomic_results.fetch_abs_st_rows",
        return_value=rows,
    ):
        assert main(["--emit-abs-json"]) == 0
    out = capsys.readouterr().out.strip()
    assert json.loads(out) == rows


def test_fetch_abs_rows_isolated_parses_child_json() -> None:
    payload = [{"HBN": "736221"}]
    proc = MagicMock()
    proc.returncode = 0
    proc.stdout = json.dumps(payload)
    proc.stderr = "login ok\n"
    with patch("scripts.fetch_abs_genomic_results.subprocess.run", return_value=proc):
        assert _fetch_abs_rows_isolated(None) == payload


def test_fetch_abs_rows_isolated_raises_on_child_failure() -> None:
    proc = MagicMock()
    proc.returncode = 1
    proc.stdout = ""
    proc.stderr = "ABS genomic fetch failed: boom"
    with patch("scripts.fetch_abs_genomic_results.subprocess.run", return_value=proc):
        with pytest.raises(AbsGenomicsError, match="boom"):
            _fetch_abs_rows_isolated("eval-1")
