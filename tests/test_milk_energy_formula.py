"""Energy Formula calculator settings persistence."""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base
from app.services.milk_energy_formula import (
    DEFAULTS,
    load_energy_formula_settings,
    sanitize_values,
    save_energy_formula_settings,
)


def _session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def test_load_returns_defaults_when_unsaved() -> None:
    assert load_energy_formula_settings(_session()) == DEFAULTS


def test_save_round_trips_and_updates_existing_row() -> None:
    db = _session()
    save_energy_formula_settings(db, {"protein_ppl_per_pct": 6.1, "volume_ppl": 5.5})
    saved = save_energy_formula_settings(db, {"protein_ppl_per_pct": 6.2})
    assert saved["protein_ppl_per_pct"] == 6.2
    assert saved["volume_ppl"] == DEFAULTS["volume_ppl"]
    assert load_energy_formula_settings(db) == saved


def test_sanitize_rejects_bad_values() -> None:
    values = sanitize_values(
        {
            "fat_ppl_per_pct": "2.7",
            "density_kg_per_l": 0,
            "lactose_pct": -1,
            "protein_mj_per_kg": "abc",
            "fat_mj_per_kg": float("nan"),
            "litres_per_cow_day": 0,
            "unknown": 9,
        }
    )
    assert values["fat_ppl_per_pct"] == 2.7
    assert values["density_kg_per_l"] == DEFAULTS["density_kg_per_l"]
    assert values["lactose_pct"] == DEFAULTS["lactose_pct"]
    assert values["protein_mj_per_kg"] == DEFAULTS["protein_mj_per_kg"]
    assert values["fat_mj_per_kg"] == DEFAULTS["fat_mj_per_kg"]
    assert values["litres_per_cow_day"] == 0
    assert "unknown" not in values
