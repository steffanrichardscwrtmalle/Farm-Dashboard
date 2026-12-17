"""Combine ABS rows with an ST GBR females workbook."""

from __future__ import annotations

import datetime as dt
import io

import pandas as pd

from app.services import genomic_combine
from app.services.genomic_combine import (
    abs_rows_to_dataframe,
    combine_st_and_abs,
    combined_workbook_name,
    is_combined_workbook_name,
    store_combined_genomic_workbook,
    workbook_bytes_from_dataframe,
)
from app.services.genomic_import import GENOMIC_SHEET


def test_combined_workbook_naming() -> None:
    assert combined_workbook_name(dt.date(2026, 12, 17)) == (
        "ABS+ST Combined GBR Females - 2026-12-17.xlsx"
    )
    assert is_combined_workbook_name(
        "ABS+ST Combined GBR Females - 2026-12-17.xlsx"
    )
    assert not is_combined_workbook_name("Females All List GBR - 2026-12-17.xlsx")


def test_combine_abs_overwrites_matching_hbn_and_adds_new() -> None:
    st = pd.DataFrame(
        [
            {"HBN": "111", "EarTag Number": "UK111", "PLI": 100.0, "Milk": 10.0},
            {"HBN": "222", "EarTag Number": "UK222", "PLI": 200.0, "Milk": 20.0},
        ]
    )
    abs_df = abs_rows_to_dataframe(
        [
            {"HBN": "222", "EarTag Number": "GB222", "PLI": 250.0, "Milk": None},
            {"HBN": "333", "EarTag Number": "GB333", "PLI": 300.0, "Milk": 30.0},
        ]
    )
    combined = combine_st_and_abs(st, abs_df)
    by_hbn = combined.set_index("HBN")
    assert set(by_hbn.index) == {"111", "222", "333"}
    assert float(by_hbn.loc["222", "PLI"]) == 250.0
    # Blank ABS Milk keeps the ST value.
    assert float(by_hbn.loc["222", "Milk"]) == 20.0
    assert by_hbn.loc["222", "EarTag Number"] == "GB222"
    assert float(by_hbn.loc["333", "PLI"]) == 300.0
    assert float(by_hbn.loc["111", "PLI"]) == 100.0


def test_combine_abs_only_when_st_missing() -> None:
    abs_df = abs_rows_to_dataframe([{"HBN": "9", "PLI": 1.0}])
    combined = combine_st_and_abs(pd.DataFrame(), abs_df)
    assert list(combined["HBN"]) == ["9"]


def test_workbook_round_trip_sheet_name() -> None:
    frame = pd.DataFrame([{"HBN": "1", "PLI": 10}])
    content = workbook_bytes_from_dataframe(frame)
    assert content.startswith(b"PK")
    read = pd.read_excel(io.BytesIO(content), sheet_name=GENOMIC_SHEET)
    assert list(read["HBN"].astype(str)) == ["1"]


def test_store_combined_uploads_merged_workbook(monkeypatch) -> None:
    st_bytes = workbook_bytes_from_dataframe(
        pd.DataFrame([{"HBN": "111", "PLI": 100.0, "Milk": 5.0}])
    )
    monkeypatch.setattr(
        genomic_combine,
        "find_st_base_workbook_meta",
        lambda: {
            "relative_path": "Genomic Results/Females All List GBR - 2026-12-17.xlsx",
            "name": "Females All List GBR - 2026-12-17.xlsx",
            "last_modified": "2026-12-17T06:00:00Z",
        },
    )
    monkeypatch.setattr(
        genomic_combine,
        "download_herd_file",
        lambda _path: st_bytes,
    )
    uploaded: list[tuple[str, bytes]] = []
    monkeypatch.setattr(
        genomic_combine,
        "upload_herd_file",
        lambda path, content, content_type=None: uploaded.append((path, content)),
    )

    result = store_combined_genomic_workbook(
        [{"HBN": "111", "PLI": 150.0, "Milk": None}, {"HBN": "222", "PLI": 200.0}],
        day=dt.date(2026, 12, 17),
    )

    assert result["file_name"] == "ABS+ST Combined GBR Females - 2026-12-17.xlsx"
    assert result["relative_path"].endswith(result["file_name"])
    assert result["rows"] == 2
    assert result["abs_rows"] == 2
    assert result["st_rows"] == 1
    assert result["overlay_count"] == 1
    assert result["append_count"] == 1
    assert result["st_base"] == "Females All List GBR - 2026-12-17.xlsx"
    assert len(uploaded) == 1
    path, content = uploaded[0]
    assert path == result["relative_path"]
    merged = pd.read_excel(io.BytesIO(content), sheet_name=GENOMIC_SHEET)
    by_hbn = merged.set_index(merged["HBN"].astype(str))
    assert float(by_hbn.loc["111", "PLI"]) == 150.0
    assert float(by_hbn.loc["111", "Milk"]) == 5.0
    assert float(by_hbn.loc["222", "PLI"]) == 200.0
