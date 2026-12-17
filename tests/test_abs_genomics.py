"""ABS portal row mapping helpers (no live login)."""

from __future__ import annotations

from app.services.abs_genomics import (
    abs_record_to_st_row,
    cells_to_record,
    hbn_from_full_ear_tag,
    looks_like_mfa_challenge,
)


def test_cells_to_record_flattens_v1_values() -> None:
    row = {
        "cells": [
            {"name": "VisualId", "v1": "736221"},
            {"name": "PLI", "v1": "681"},
            {"name": "Empty", "v1": "  "},
        ]
    }
    assert cells_to_record(row) == {
        "VisualId": "736221",
        "PLI": "681",
        "Empty": None,
    }


def test_abs_record_to_st_row_maps_traits_and_sire_fallback() -> None:
    record = {
        "VisualId": "736221",
        "FullEarTag": "GB740651736221",
        "SireName": "Undiscovered",
        "SireRegNumber": None,
        "SireId": "HO1234",
        "MilkKg": "949",
        "FatKg": "45.4",
        "ProtKg": "34.2",
        "FatPc": "0.08",
        "ProtPc": "0.03",
        "PLI": "681",
        "FertilityIndex": "2.5",
        "SCC": "-6",
        "Lifespan": "55",
        "Mastitis": "0.1",
        "EOM": "0.2",
        "TypeMerit": "0.14",
        "Mammary": "0.27",
        "LegsFeet": "-0.26",
        "STAT": "0.5",
        "CW": "0.1",
        "BD": "0.2",
    }
    row = abs_record_to_st_row(record)
    # HBN is last 12 digits of FullEarTag, not VisualId (last 6).
    assert row["HBN"] == "740651736221"
    assert row["EarTag Number"] == "GB740651736221"
    assert row["Sire"] == "Undiscovered"
    assert row["Sire Reg No ID"] == "HO1234"
    assert row["Milk"] == "949"
    assert row["Fat"] == "45.4"
    assert row["Protein"] == "34.2"
    assert row["Fat %"] == "0.08"
    assert row["Protein %"] == "0.03"
    assert row["PLI"] == "681"
    assert row["FI"] == "2.5"
    assert row["SCC"] == "-6"
    assert row["Life Span"] == "55"
    assert row["Milking Speed"] == "0.2"
    assert row["Legs and Feet"] == "-0.26"
    assert row["Stature"] == "0.5"
    assert row["Chest Width"] == "0.1"
    assert row["Body Depth"] == "0.2"


def test_abs_record_prefers_sire_reg_number() -> None:
    row = abs_record_to_st_row(
        {"SireRegNumber": "UK123", "SireId": "NAAB"}
    )
    assert row["Sire Reg No ID"] == "UK123"


def test_hbn_from_full_ear_tag_last_12_digits() -> None:
    assert hbn_from_full_ear_tag("GB740651436218") == "740651436218"
    assert hbn_from_full_ear_tag("UK740651436218") == "740651436218"
    assert hbn_from_full_ear_tag("740651436218") == "740651436218"
    assert hbn_from_full_ear_tag("GB-740651-436218") == "740651436218"
    assert hbn_from_full_ear_tag(None) is None
    assert hbn_from_full_ear_tag("") is None
    # Shorter digit bodies are kept as-is (no pad).
    assert hbn_from_full_ear_tag("GB12345") == "12345"


def test_abs_record_hbn_ignores_visual_id() -> None:
    row = abs_record_to_st_row(
        {
            "VisualId": "436218",
            "FullEarTag": "GB740651436218",
        }
    )
    assert row["HBN"] == "740651436218"
    assert row["HBN"] != "436218"


def test_looks_like_mfa_challenge_detects_common_prompts() -> None:
    assert looks_like_mfa_challenge("Enter your authenticator verification code")
    assert not looks_like_mfa_challenge("Invalid username or password")
