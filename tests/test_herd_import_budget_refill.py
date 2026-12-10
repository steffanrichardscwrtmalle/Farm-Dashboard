"""Herd import crons refill herd-driven Monthly Budget rows."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"_script_{name}", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeSession:
    def expire_all(self):
        pass

    def close(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def herd_events(monkeypatch):
    module = _load_script("import_herd_events")
    monkeypatch.setattr(module, "init_db", lambda: None)
    monkeypatch.setattr(module, "SessionLocal", _FakeSession)
    monkeypatch.setattr(sys, "argv", ["import_herd_events.py"])
    monkeypatch.setattr(module, "rebuild_stock_valuation_snapshots", lambda db: {"rows_written": 0})
    monkeypatch.setattr(module, "rebuild_stock_accrual_snapshots", lambda db: {"rows_written": 0})
    refills: list[object] = []
    monkeypatch.setattr(
        module,
        "refill_after_herd_import",
        lambda db: refills.append(db) or {"updated": 1, "skipped": 0},
    )
    module._refills = refills
    return module


def _unchanged(*_args, **_kwargs):
    return {"skipped": True, "farms_imported": [], "farms_skipped": ["CM", "GAD"]}


def test_changed_herd_import_refills_budget(herd_events, monkeypatch) -> None:
    monkeypatch.setattr(
        herd_events,
        "import_cow_events",
        lambda db, force: {"farms_imported": ["CM"], "rows_imported": 5},
    )
    monkeypatch.setattr(herd_events, "import_herd_inventory", _unchanged)
    monkeypatch.setattr(herd_events, "import_herd_births", _unchanged)
    assert herd_events.main() == 0
    assert len(herd_events._refills) == 1


def test_unchanged_herd_import_refills_once_per_month(herd_events, monkeypatch) -> None:
    for name in ("import_cow_events", "import_herd_inventory", "import_herd_births"):
        monkeypatch.setattr(herd_events, name, _unchanged)
    monkeypatch.setattr(herd_events, "rebuild_stock_purchases", lambda db: {"changed": False})

    monkeypatch.setattr(herd_events, "herd_refill_due_for_new_month", lambda db: True)
    assert herd_events.main() == 0
    assert len(herd_events._refills) == 1

    monkeypatch.setattr(herd_events, "herd_refill_due_for_new_month", lambda db: False)
    assert herd_events.main() == 0
    assert len(herd_events._refills) == 1


def test_inventory_cron_refills_only_when_imported(monkeypatch) -> None:
    module = _load_script("import_herd_inventory")
    monkeypatch.setattr(module, "init_db", lambda: None)
    monkeypatch.setattr(module, "SessionLocal", _FakeSession)
    monkeypatch.setattr(module, "graph_is_configured", lambda: True)
    monkeypatch.setattr(sys, "argv", ["import_herd_inventory.py"])
    refills: list[object] = []
    monkeypatch.setattr(
        module, "refill_after_herd_import", lambda db: refills.append(db) or {"updated": 2}
    )

    monkeypatch.setattr(module, "import_herd_inventory", _unchanged)
    assert module.main() == 0
    assert refills == []

    monkeypatch.setattr(
        module,
        "import_herd_inventory",
        lambda db, force: {"farms_imported": ["GAD"], "rows_imported": 10},
    )
    assert module.main() == 0
    assert len(refills) == 1
