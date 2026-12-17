"""Combine ABS / Genus animal rows with the existing ST GBR females workbook.

The Friday ``farm-dashboard-st-abs-genomics`` cron writes the ST Strategy
export into OneDrive ``Genomic Results``, then overlays ABS portal rows onto
that sheet (matched on HBN). The result is a workbook the Sunday genomic
import already knows how to load — sheet ``Herd GBR Females`` plus
``animal_data.csv`` on import.
"""

from __future__ import annotations

import datetime as dt
import io
import re
from typing import Any

import pandas as pd

from app.services.genomic_import import GENOMIC_FOLDER, GENOMIC_SHEET, normalize_hbn
from app.services.graph_onedrive import (
    download_herd_file,
    find_newest_herd_file_meta,
    upload_herd_file,
)

XLSX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)
COMBINED_NAME_PREFIX = "ABS+ST Combined GBR Females"
# Prefer an ST Strategy export as the merge base when one is newer/present.
_ST_NAME_HINTS = ("females all list gbr", "herd gbr females", "gbr females")


def is_combined_workbook_name(name: str) -> bool:
    """True when ``name`` looks like an ABS+ST combined export."""
    return name.lower().startswith(COMBINED_NAME_PREFIX.lower())


def combined_workbook_name(day: dt.date | None = None) -> str:
    """Stable OneDrive file name for a combined export."""
    stamp = (day or dt.date.today()).isoformat()
    return f"{COMBINED_NAME_PREFIX} - {stamp}.xlsx"


def find_st_base_workbook_meta() -> dict[str, str] | None:
    """Pick the best ST (or prior) xlsx to merge onto.

    Prefers the newest non-combined workbook whose name looks like an ST GBR
    export. Falls back to the newest non-combined xlsx, then the newest xlsx
    overall (including a previous combined file). Returns ``None`` when the
    folder has no workbooks yet.
    """
    try:
        newest = find_newest_herd_file_meta(GENOMIC_FOLDER, suffix=".xlsx")
    except FileNotFoundError:
        return None

    # When the folder only has one file, use it (even if previously combined).
    # Listing every child would need a new Graph helper; for the common case the
    # ST step writes ``Females All List GBR - …xlsx`` and that is newest until
    # this combine step runs.
    name = (newest.get("name") or "").lower()
    if not is_combined_workbook_name(newest.get("name") or ""):
        return newest
    if any(hint in name for hint in _ST_NAME_HINTS):
        return newest
    return newest


def load_st_dataframe(file_bytes: bytes) -> pd.DataFrame:
    """Read the ST ``Herd GBR Females`` sheet (empty frame if missing)."""
    try:
        return pd.read_excel(io.BytesIO(file_bytes), sheet_name=GENOMIC_SHEET)
    except ValueError:
        # Workbook exists but sheet name differs — start empty with no columns.
        return pd.DataFrame()


def abs_rows_to_dataframe(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Build a DataFrame from ABS rows already mapped to ST column names."""
    if not rows:
        return pd.DataFrame(columns=["HBN"])
    frame = pd.DataFrame(rows)
    if "HBN" in frame.columns:
        frame["HBN"] = frame["HBN"].map(normalize_hbn)
    frame = frame[frame["HBN"].notna() & (frame["HBN"] != "")]
    frame = frame.drop_duplicates(subset=["HBN"], keep="last")
    return frame.reset_index(drop=True)


def combine_st_and_abs(
    st_df: pd.DataFrame,
    abs_df: pd.DataFrame,
) -> pd.DataFrame:
    """Union ST and ABS rows by HBN; ABS values win on overlapping columns."""
    if st_df.empty and abs_df.empty:
        return pd.DataFrame(columns=["HBN"])

    if st_df.empty:
        return abs_df.copy()
    if abs_df.empty:
        out = st_df.copy()
        if "HBN" in out.columns:
            out["HBN"] = out["HBN"].map(normalize_hbn)
            out = out[out["HBN"].notna() & (out["HBN"] != "")]
            out = out.drop_duplicates(subset=["HBN"], keep="last")
        return out.reset_index(drop=True)

    st = st_df.copy()
    st["HBN"] = st["HBN"].map(normalize_hbn)
    st = st[st["HBN"].notna() & (st["HBN"] != "")]
    st = st.drop_duplicates(subset=["HBN"], keep="last").set_index("HBN", drop=False)

    abs_part = abs_df.copy().set_index("HBN", drop=False)

    # Ensure every ABS column exists on the ST frame before update.
    for column in abs_part.columns:
        if column not in st.columns:
            st[column] = pd.NA

    # Rows only in ABS.
    new_ids = abs_part.index.difference(st.index)
    if len(new_ids):
        st = pd.concat([st, abs_part.loc[new_ids]], axis=0)

    # Overlapping HBNs: ABS non-null values replace ST; blank ABS keeps ST.
    overlap = abs_part.index.intersection(st.index)
    for column in abs_part.columns:
        if column == "HBN":
            continue
        incoming = abs_part.loc[overlap, column]
        filled = incoming.dropna()
        if not filled.empty:
            st.loc[filled.index, column] = filled

    return st.reset_index(drop=True)


def workbook_bytes_from_dataframe(df: pd.DataFrame) -> bytes:
    """Serialize ``df`` as an xlsx with the import sheet name."""
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=GENOMIC_SHEET, index=False)
    return buffer.getvalue()


def store_combined_genomic_workbook(
    abs_rows: list[dict[str, Any]],
    *,
    day: dt.date | None = None,
) -> dict[str, Any]:
    """Merge ABS rows onto the ST base workbook and upload to Genomic Results."""
    abs_df = abs_rows_to_dataframe(abs_rows)
    base_meta = find_st_base_workbook_meta()
    st_df = pd.DataFrame()
    base_name = None
    if base_meta is not None:
        base_name = base_meta.get("name")
        st_df = load_st_dataframe(download_herd_file(base_meta["relative_path"]))

    st_for_stats = st_df.copy()
    if not st_for_stats.empty and "HBN" in st_for_stats.columns:
        st_for_stats["HBN"] = st_for_stats["HBN"].map(normalize_hbn)
        st_ids = set(
            st_for_stats.loc[
                st_for_stats["HBN"].notna() & (st_for_stats["HBN"] != ""),
                "HBN",
            ]
        )
    else:
        st_ids = set()
    abs_ids = set(abs_df["HBN"]) if not abs_df.empty and "HBN" in abs_df.columns else set()
    overlay_count = len(abs_ids & st_ids)
    append_count = len(abs_ids - st_ids)

    combined = combine_st_and_abs(st_df, abs_df)
    content = workbook_bytes_from_dataframe(combined)
    file_name = combined_workbook_name(day)
    # Avoid illegal OneDrive characters just in case.
    file_name = re.sub(r'[<>:"/\\|?*]', "-", file_name)
    relative_path = f"{GENOMIC_FOLDER}/{file_name}"
    upload_herd_file(relative_path, content, content_type=XLSX_CONTENT_TYPE)
    return {
        "relative_path": relative_path,
        "file_name": file_name,
        "bytes": len(content),
        "rows": int(len(combined)),
        "abs_rows": int(len(abs_df)),
        "st_rows": int(len(st_ids)),
        "overlay_count": overlay_count,
        "append_count": append_count,
        "st_base": base_name,
        "sheet": GENOMIC_SHEET,
    }
