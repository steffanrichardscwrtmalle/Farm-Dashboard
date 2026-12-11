"""Milk contract "energy formula" calculator settings (persisted in AppSetting)."""

from __future__ import annotations

import json
import math
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AppSetting

SETTING_KEY = "milk_energy_formula"

DEFAULTS: dict[str, float] = {
    "protein_ppl_per_pct": 5.88,
    "fat_ppl_per_pct": 2.56,
    "volume_ppl": 6.2,
    "density_kg_per_l": 1.03,
    "lactose_pct": 4.85,
    "protein_mj_per_kg": 24.48,
    "lactose_mj_per_kg": 16.53,
    "fat_mj_per_kg": 38.87,
    "litres_per_cow_day": 44.0,
    "fat_pct": 4.0,
    "protein_pct": 3.5,
}

# Values that are divisors in the calculator must stay strictly positive.
_POSITIVE_KEYS = frozenset(
    {
        "density_kg_per_l",
        "lactose_pct",
        "protein_mj_per_kg",
        "lactose_mj_per_kg",
        "fat_mj_per_kg",
    }
)
_MAX_VALUE = 1_000_000.0


def sanitize_values(raw: dict[str, Any] | None) -> dict[str, float]:
    """Return a full settings dict: known keys only, finite numbers, defaults for gaps."""
    out = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return out
    for key, default in DEFAULTS.items():
        if key not in raw:
            continue
        try:
            value = float(raw[key])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value < 0 or value > _MAX_VALUE:
            continue
        if key in _POSITIVE_KEYS and value <= 0:
            continue
        out[key] = value
    return out


def load_energy_formula_settings(db: Session) -> dict[str, float]:
    row = db.scalar(select(AppSetting).where(AppSetting.key == SETTING_KEY))
    if row is None or not (row.value or "").strip():
        return dict(DEFAULTS)
    try:
        parsed = json.loads(row.value)
    except (TypeError, ValueError):
        return dict(DEFAULTS)
    return sanitize_values(parsed)


def save_energy_formula_settings(db: Session, raw: dict[str, Any]) -> dict[str, float]:
    values = sanitize_values(raw)
    payload = json.dumps(values)
    row = db.scalar(select(AppSetting).where(AppSetting.key == SETTING_KEY))
    if row is None:
        db.add(AppSetting(key=SETTING_KEY, value=payload))
    else:
        row.value = payload
    db.commit()
    return values
