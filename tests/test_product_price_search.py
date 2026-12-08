"""Tests for Wynnstay Product Prices search filtering."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base, InvoiceLine, SUPPLIER_WYNNSTAY
from app.services.product_price_by_month import get_product_price_by_month


@pytest.fixture
def db() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    session.add_all(
        [
            InvoiceLine(
                supplier=SUPPLIER_WYNNSTAY,
                business="Cwrt Malle",
                product_code="FEED-100",
                category="Feed",
                product_description="Dairy Cake 18%",
                farm_description="Cwrt Malle Dairy",
                quantity=10,
                price=250.0,
                goods_value=2500.0,
                invoice_date=dt.date(2025, 11, 5),
            ),
            InvoiceLine(
                supplier=SUPPLIER_WYNNSTAY,
                business="Cwrt Malle",
                product_code="CHEM-22",
                category="Chemicals",
                product_description="Teat Dip Concentrate",
                farm_description="Green Acre Dairy",
                quantity=2,
                price=40.0,
                goods_value=80.0,
                invoice_date=dt.date(2025, 11, 8),
            ),
            InvoiceLine(
                supplier=SUPPLIER_WYNNSTAY,
                business="Cwrt Malle",
                product_code="FEED-200",
                category="Feed",
                product_description="Calf Pellets",
                farm_description="Cwrt Malle Dairy",
                quantity=5,
                price=20.0,
                goods_value=-100.0,
                invoice_date=dt.date(2025, 11, 12),
            ),
        ]
    )
    session.commit()
    yield session
    session.close()


def _product_labels(rows: list[dict]) -> set[str]:
    labels: set[str] = set()

    def walk(nodes: list[dict]) -> None:
        for node in nodes:
            if node["level"] == "product_description":
                labels.add(node["label"])
            walk(node.get("children") or [])

    walk(rows)
    return labels


def test_search_matches_product_description(db: Session) -> None:
    result = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="dairy cake",
    )
    assert result["search"] == "dairy cake"
    assert _product_labels(result["rows"]) == {"Dairy Cake 18%"}


def test_search_matches_category_and_farm(db: Session) -> None:
    by_category = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="chemicals",
    )
    assert _product_labels(by_category["rows"]) == {"Teat Dip Concentrate"}

    by_farm = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="green acre",
    )
    assert _product_labels(by_farm["rows"]) == {"Teat Dip Concentrate"}


def test_search_matches_product_code(db: Session) -> None:
    result = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="FEED-100",
    )
    assert _product_labels(result["rows"]) == {"Dairy Cake 18%"}


def test_search_composes_with_credit_filter(db: Session) -> None:
    with_credit = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="feed",
        include_credit=True,
    )
    without_credit = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="feed",
        include_credit=False,
    )
    assert _product_labels(with_credit["rows"]) == {"Dairy Cake 18%", "Calf Pellets"}
    assert _product_labels(without_credit["rows"]) == {"Dairy Cake 18%"}


def test_search_empty_state(db: Session) -> None:
    result = get_product_price_by_month(
        db,
        from_month="2025-11",
        to_month="2025-11",
        search="zzznomatch",
    )
    assert result["rows"] == []
    assert result["search"] == "zzznomatch"
