from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import DATABASE_URL
from app.models import DEFAULT_BUSINESS, SUPPLIER_WYNNSTAY, Base, User

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DATA_DIR = _PROJECT_ROOT / "data"

if DATABASE_URL.startswith("sqlite"):
    if DATABASE_URL.startswith("sqlite:///") and not DATABASE_URL.startswith("sqlite:////"):
        db_path = DATABASE_URL.replace("sqlite:///", "", 1)
        if not os.path.isabs(db_path):
            db_path = str(_PROJECT_ROOT / db_path)
        DATABASE_URL = f"sqlite:///{Path(db_path).as_posix()}"

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine_kwargs: dict = {"connect_args": connect_args}
if not DATABASE_URL.startswith("sqlite"):
    engine_kwargs["pool_pre_ping"] = True

engine = create_engine(DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

_LEGACY_TABLES = ("category_rules", "product_rules")


def init_db() -> None:
    if DATABASE_URL.startswith("sqlite"):
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    _drop_legacy_tables()
    _migrate_invoice_lines_schema()
    _migrate_supplier_schema()
    _migrate_herd_inventory_schema()
    _migrate_pedigree_registration_schema()
    _migrate_genomic_results_schema()
    _migrate_ahdb_bulls_schema()
    _migrate_nml_results_schema()
    _migrate_milk_collections_schema()
    _migrate_milk_statements_schema()
    _migrate_cattle_sales_schema()
    _migrate_cow_events_schema()
    _dedupe_fresh_cow_events()
    _migrate_sales_payments_schema()
    _migrate_fallen_stock_schema()
    _migrate_herd_births_schema()
    _migrate_stock_accruals_schema()
    _migrate_stock_purchases_schema()
    _migrate_user_permissions()
    _migrate_feedlync_auth()
    _migrate_feed_usage_schema()
    _migrate_hr_schema()
    _migrate_benchmarking_schema()
    _migrate_financial_forecasts_schema()
    _migrate_rations_schema()
    _migrate_cropping_schema()
    _migrate_hp_schedules_schema()
    _migrate_standing_orders_schema()
    _migrate_rental_agreements_schema()
    _migrate_xero_line_amount_types()
    _migrate_xero_aged_payable_marks()
    _migrate_xero_sync_watermarks()
    _migrate_parlour_schema()
    _migrate_sensehub_calf_assignments_schema()
    _seed_financial_forecasts()
    _seed_crop_types()
    _seed_hp_schedules()
    _seed_gad_milk_collections()
    _seed_feed_contracts()
    _seed_feed_usage_ration_assignments()
    _seed_cwrt_malle_leave_sheet()
    _seed_known_cts_receipt()


def _seed_known_cts_receipt() -> None:
    from app.services.cts_movements import ensure_accepted_de_off_movement

    with SessionLocal() as db:
        ensure_accepted_de_off_movement(db)


def _seed_cwrt_malle_leave_sheet() -> None:
    from app.services.hr_service import apply_cwrt_malle_leave_sheet_if_needed

    with SessionLocal() as db:
        apply_cwrt_malle_leave_sheet_if_needed(db)


def _seed_feed_usage_ration_assignments() -> None:
    from app.services.feed_usage_settings import seed_ration_assignments_if_empty

    with SessionLocal() as db:
        seed_ration_assignments_if_empty(db)


def _seed_feed_contracts() -> None:
    from app.services.feed_contracts import seed_feed_contracts_if_empty

    with SessionLocal() as db:
        seed_feed_contracts_if_empty(db)


def _migrate_sensehub_calf_assignments_schema() -> None:
    inspector = inspect(engine)
    if "sensehub_calf_assignments" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("sensehub_calf_assignments")}
    if "sent_to_sensehub" in columns:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE sensehub_calf_assignments "
                "ADD COLUMN sent_to_sensehub BOOLEAN DEFAULT FALSE"
            )
        )


def _migrate_parlour_schema() -> None:
    """Add email provenance columns and lag-phase fields on milk-flow rows."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "parlour_milk_flow_imports" not in tables:
        return
    columns = {col["name"] for col in inspector.get_columns("parlour_milk_flow_imports")}
    with engine.begin() as conn:
        if "source_message_id" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE parlour_milk_flow_imports "
                    "ADD COLUMN source_message_id VARCHAR(256)"
                )
            )
        if "source_received" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE parlour_milk_flow_imports "
                    "ADD COLUMN source_received TIMESTAMP"
                )
            )
        # GAD reports label the mid-day milking Afternoon; app uses Day.
        for table in ("parlour_milk_flow_imports", "parlour_milk_flow_rows"):
            if table not in tables:
                continue
            conn.execute(
                text(
                    f"UPDATE {table} SET shift = 'Day' "
                    "WHERE lower(shift) IN ('afternoon', 'afternnoon', 'aftenoon')"
                )
            )
        if "parlour_milk_flow_rows" in tables:
            row_cols = {
                col["name"] for col in inspector.get_columns("parlour_milk_flow_rows")
            }
            if "identification_seconds" not in row_cols:
                conn.execute(
                    text(
                        "ALTER TABLE parlour_milk_flow_rows "
                        "ADD COLUMN identification_seconds INTEGER"
                    )
                )
            if "lag_phase_seconds" not in row_cols:
                conn.execute(
                    text(
                        "ALTER TABLE parlour_milk_flow_rows "
                        "ADD COLUMN lag_phase_seconds INTEGER"
                    )
                )

def _migrate_xero_aged_payable_marks() -> None:
    """Store Xero ContactID on invoices and persist Aged Payables colour marks."""
    from app.models import XeroAgedPayableMarks

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "xero_invoices" in tables:
        cols = {col["name"] for col in inspector.get_columns("xero_invoices")}
        if "contact_id" not in cols:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE xero_invoices ADD COLUMN contact_id VARCHAR(64)")
                )
    if "xero_aged_payable_marks" not in tables:
        XeroAgedPayableMarks.__table__.create(bind=engine, checkfirst=True)


def _migrate_xero_sync_watermarks() -> None:
    """Remember when each Xero organisation last completed a document sync."""
    inspector = inspect(engine)
    if "xero_organisations" not in set(inspector.get_table_names()):
        return
    cols = {col["name"] for col in inspector.get_columns("xero_organisations")}
    wanted = (
        "invoices_synced_at",
        "credit_notes_synced_at",
        "journals_synced_at",
        "bank_synced_at",
    )
    with engine.begin() as conn:
        for name in wanted:
            if name not in cols:
                conn.execute(
                    text(f"ALTER TABLE xero_organisations ADD COLUMN {name} TIMESTAMP")
                )


def _migrate_xero_line_amount_types() -> None:
    """Add LineAmountTypes columns used to strip VAT from Inclusive Xero docs."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        if "xero_invoices" in tables:
            cols = {col["name"] for col in inspector.get_columns("xero_invoices")}
            if "line_amount_types" not in cols:
                conn.execute(
                    text("ALTER TABLE xero_invoices ADD COLUMN line_amount_types VARCHAR(16)")
                )
        if "xero_bank_transactions" in tables:
            cols = {
                col["name"] for col in inspector.get_columns("xero_bank_transactions")
            }
            if "line_amount_types" not in cols:
                conn.execute(
                    text(
                        "ALTER TABLE xero_bank_transactions "
                        "ADD COLUMN line_amount_types VARCHAR(16)"
                    )
                )


def _migrate_rental_agreements_schema() -> None:
    """Ensure rental agreement tables exist and have payment_day."""
    from app.models import RentalAgreement, RentalAgreementPayment

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "rental_agreements" not in tables:
        RentalAgreement.__table__.create(bind=engine, checkfirst=True)
    if "rental_agreement_payments" not in tables:
        RentalAgreementPayment.__table__.create(bind=engine, checkfirst=True)

    inspector = inspect(engine)
    if "rental_agreements" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("rental_agreements")}
    if "payment_day" in columns:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE rental_agreements ADD COLUMN payment_day INTEGER DEFAULT 1"
            )
        )
        conn.execute(
            text(
                "UPDATE rental_agreements SET payment_day = 1 "
                "WHERE payment_day IS NULL OR payment_day < 1 OR payment_day > 31"
            )
        )


def _migrate_hp_schedules_schema() -> None:
    """Ensure hp_schedules has monthly amounts, description, and business."""
    from app.models import HERD_FARM_OPTIONS, HpSchedule

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "hp_schedules" not in tables:
        HpSchedule.__table__.create(bind=engine, checkfirst=True)
        return

    columns = {col["name"] for col in inspector.get_columns("hp_schedules")}
    needs_rebuild = not (
        "monthly_capital" in columns and "monthly_interest" in columns
    )
    if needs_rebuild:
        cascade = "" if DATABASE_URL.startswith("sqlite") else " CASCADE"
        with engine.begin() as conn:
            conn.execute(text(f"DROP TABLE IF EXISTS hp_schedules{cascade}"))
        HpSchedule.__table__.create(bind=engine, checkfirst=True)
        return

    with engine.begin() as conn:
        if "description" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE hp_schedules ADD COLUMN description VARCHAR(255) DEFAULT ''"
                )
            )
        if "business" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE hp_schedules ADD COLUMN business VARCHAR(8) DEFAULT 'CM'"
                )
            )
            conn.execute(text("UPDATE hp_schedules SET business = 'CM' WHERE business IS NULL OR business = ''"))
            # Best-effort index; unique (business, name) is enforced in app logic for legacy DBs.
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_hp_schedules_business ON hp_schedules (business)"
                )
            )
        else:
            # Keep any blank values on CM.
            conn.execute(
                text(
                    "UPDATE hp_schedules SET business = 'CM' "
                    "WHERE business IS NULL OR business = '' "
                    f"OR business NOT IN ({', '.join(repr(v) for v in HERD_FARM_OPTIONS)})"
                )
            )


def _migrate_standing_orders_schema() -> None:
    """Ensure standing_orders exists, names are not unique, and frequency columns exist."""
    from app.models import StandingOrder

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "standing_orders" not in tables:
        StandingOrder.__table__.create(bind=engine, checkfirst=True)
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
    if "standing_orders" not in tables:
        return

    unique_names = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("standing_orders")
        if constraint.get("name")
    }
    index_names = {
        index["name"] for index in inspector.get_indexes("standing_orders") if index.get("name")
    }
    columns = {col["name"] for col in inspector.get_columns("standing_orders")}

    with engine.begin() as conn:
        if (
            "uq_standing_order_business_name" in unique_names
            or "uq_standing_order_business_name" in index_names
        ):
            if DATABASE_URL.startswith("sqlite"):
                conn.execute(text("DROP INDEX IF EXISTS uq_standing_order_business_name"))
            else:
                conn.execute(
                    text(
                        "ALTER TABLE standing_orders "
                        "DROP CONSTRAINT IF EXISTS uq_standing_order_business_name"
                    )
                )
        if "frequency" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE standing_orders "
                    "ADD COLUMN frequency VARCHAR(16) DEFAULT 'monthly'"
                )
            )
            conn.execute(
                text(
                    "UPDATE standing_orders SET frequency = 'monthly' "
                    "WHERE frequency IS NULL OR frequency = ''"
                )
            )
        if "interval_days" not in columns:
            conn.execute(text("ALTER TABLE standing_orders ADD COLUMN interval_days INTEGER"))


def _migrate_financial_forecasts_schema() -> None:
    """financial_forecast_* tables are created via metadata; migrate legacy schemas."""
    from app.models import (
        FinancialForecastLine,
        FinancialForecastMapping,
        FinancialForecastMappingSource,
        FinancialForecastOption,
    )

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    needs_rebuild = False
    if "financial_forecast_lines" in tables:
        columns = {col["name"] for col in inspector.get_columns("financial_forecast_lines")}
        if "mapping_id" not in columns:
            needs_rebuild = True

    if needs_rebuild:
        cascade = "" if DATABASE_URL.startswith("sqlite") else " CASCADE"
        with engine.begin() as conn:
            for table in (
                "financial_forecast_mapping_sources",
                "financial_forecast_lines",
                "financial_forecast_mappings",
                "financial_forecast_options",
            ):
                conn.execute(text(f"DROP TABLE IF EXISTS {table}{cascade}"))
        FinancialForecastOption.__table__.create(bind=engine, checkfirst=True)
        FinancialForecastMapping.__table__.create(bind=engine, checkfirst=True)
        FinancialForecastMappingSource.__table__.create(bind=engine, checkfirst=True)
        FinancialForecastLine.__table__.create(bind=engine, checkfirst=True)
        return

    # Ensure the data-source link table exists on databases created before it was
    # added (it maps each heading mapping to one or more benchmarking sources).
    FinancialForecastMappingSource.__table__.create(bind=engine, checkfirst=True)

    if "financial_forecast_lines" not in tables:
        return

    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_financial_forecast_fy_mapping "
                "ON financial_forecast_lines (fiscal_year, mapping_id)"
            )
        )

    line_columns = {
        col["name"] for col in inspect(engine).get_columns("financial_forecast_lines")
    }
    if "source_filled" not in line_columns:
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE financial_forecast_lines "
                        "ADD COLUMN source_filled BOOLEAN"
                    )
                )
        except Exception:
            # Web and cron processes may migrate at the same moment on deploy.
            if "source_filled" not in {
                col["name"]
                for col in inspect(engine).get_columns("financial_forecast_lines")
            }:
                raise


def _seed_financial_forecasts() -> None:
    from app.services.financial_forecasts import seed_financial_forecasts_if_empty

    with SessionLocal() as db:
        seed_financial_forecasts_if_empty(db)


def _seed_crop_types() -> None:
    from app.services.cropping_forecasts import seed_crop_types_if_empty

    with SessionLocal() as db:
        seed_crop_types_if_empty(db)


def _seed_hp_schedules() -> None:
    from app.services.hp_schedules import seed_hp_schedules_if_empty

    with SessionLocal() as db:
        seed_hp_schedules_if_empty(db)


def _seed_gad_milk_collections() -> None:
    from app.services.gad_milk_seed import seed_gad_milk_collections

    with SessionLocal() as db:
        seed_gad_milk_collections(db)


def _migrate_benchmarking_schema() -> None:
    """benchmark_forecast_lines is created via metadata; ensure helpful indexes exist."""
    inspector = inspect(engine)
    if "benchmark_forecast_lines" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_benchmark_forecast_fy_metric "
                "ON benchmark_forecast_lines (fiscal_year, metric)"
            )
        )


def _migrate_cropping_schema() -> None:
    """Add cut percentages, and turn an old harvest count into that many full cuts."""
    import json

    inspector = inspect(engine)
    if "cropping_forecast_lines" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("cropping_forecast_lines")}
    column_type = "TEXT" if DATABASE_URL.startswith("sqlite") else "JSON"
    with engine.begin() as conn:
        if "cut_percentages" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE cropping_forecast_lines "
                    f"ADD COLUMN cut_percentages {column_type}"
                )
            )
        if "harvest_cost_per_acre" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE cropping_forecast_lines "
                    "ADD COLUMN harvest_cost_per_acre FLOAT"
                )
            )
        if "sundries_cost_per_acre" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE cropping_forecast_lines "
                    "ADD COLUMN sundries_cost_per_acre FLOAT"
                )
            )
        if "harvest_count" not in columns:
            return
        rows = conn.execute(
            text(
                "SELECT id, harvest_count FROM cropping_forecast_lines "
                "WHERE cut_percentages IS NULL AND harvest_count IS NOT NULL "
                "AND harvest_count > 0"
            )
        ).fetchall()
        assignment = (
            ":percentages"
            if DATABASE_URL.startswith("sqlite")
            else "CAST(:percentages AS JSON)"
        )
        for row_id, harvest_count in rows:
            count = min(int(harvest_count), 8)
            conn.execute(
                text(
                    "UPDATE cropping_forecast_lines "
                    f"SET cut_percentages = {assignment} WHERE id = :row_id"
                ),
                {"percentages": json.dumps([100] * count), "row_id": row_id},
            )


def _migrate_rations_schema() -> None:
    """ration_* tables are created via metadata; ensure helpful indexes exist."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        if "ration_ingredient_costs" in tables:
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_ration_ingredient_cost_fy "
                    "ON ration_ingredient_costs (fiscal_year)"
                )
            )
        if "farm_ration_inclusions" in tables:
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_farm_ration_inclusion_fy_ration "
                    "ON farm_ration_inclusions (fiscal_year, ration_id)"
                )
            )


def _migrate_user_permissions() -> None:
    import json

    from app.auth.permissions import (
        DEFAULT_EDITOR_PERMISSIONS,
        DEFAULT_VIEWER_PERMISSIONS,
        ACTION_CATTLE_SALES_IMPORT,
        ACTION_MILK_COLLECTIONS_IMPORT,
        ACTION_MILK_QUALITY_IMPORT,
        ACTION_MILK_STATEMENTS_IMPORT,
        PAGE_CATTLE_SALES,
        PAGE_EVENTS,
        PAGE_FEED_RATE,
        PAGE_FEED_CONTRACTS,
        PAGE_MILK_QUALITY,
        PAGE_MILK_STATEMENTS,
        PAGE_SENSEHUB,
        parse_permissions,
        serialize_permissions,
    )
    from app.auth.roles import LEGACY_ROLE_EDITOR, LEGACY_ROLE_VIEWER, ROLE_USER

    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return

    columns = {col["name"] for col in inspector.get_columns("users")}
    with engine.begin() as conn:
        if "permissions" not in columns:
            conn.execute(text("ALTER TABLE users ADD COLUMN permissions TEXT"))

    from sqlalchemy import select

    with SessionLocal() as db:
        users = list(db.scalars(select(User)).all())
        changed = False
        for user in users:
            if user.role == LEGACY_ROLE_EDITOR:
                user.role = ROLE_USER
                if not user.permissions:
                    user.permissions = serialize_permissions(DEFAULT_EDITOR_PERMISSIONS)
                changed = True
            elif user.role == LEGACY_ROLE_VIEWER:
                user.role = ROLE_USER
                if not user.permissions:
                    user.permissions = serialize_permissions(DEFAULT_VIEWER_PERMISSIONS)
                changed = True
            elif user.role == ROLE_USER and not user.permissions:
                user.permissions = serialize_permissions(DEFAULT_VIEWER_PERMISSIONS)
                changed = True
            elif user.role == ROLE_USER and user.permissions:
                perms = parse_permissions(user.permissions)
                actions = list(perms.get("actions", []))
                if ACTION_MILK_STATEMENTS_IMPORT not in actions and (
                    ACTION_MILK_QUALITY_IMPORT in actions
                    or ACTION_MILK_COLLECTIONS_IMPORT in actions
                ):
                    actions.append(ACTION_MILK_STATEMENTS_IMPORT)
                    perms["actions"] = sorted(set(actions))
                    user.permissions = serialize_permissions(perms)
                    changed = True
                pages = list(perms.get("pages", []))
                if PAGE_CATTLE_SALES not in pages and PAGE_MILK_QUALITY in pages:
                    pages.append(PAGE_CATTLE_SALES)
                    perms["pages"] = sorted(set(pages))
                    user.permissions = serialize_permissions(perms)
                    changed = True
                if PAGE_SENSEHUB not in pages and PAGE_EVENTS in pages:
                    pages.append(PAGE_SENSEHUB)
                    perms["pages"] = sorted(set(pages))
                    user.permissions = serialize_permissions(perms)
                    changed = True
                if PAGE_MILK_STATEMENTS not in pages and PAGE_MILK_QUALITY in pages:
                    pages.append(PAGE_MILK_STATEMENTS)
                    perms["pages"] = sorted(set(pages))
                    user.permissions = serialize_permissions(perms)
                    changed = True
                if PAGE_FEED_CONTRACTS not in pages and PAGE_FEED_RATE in pages:
                    pages.append(PAGE_FEED_CONTRACTS)
                    perms["pages"] = sorted(set(pages))
                    user.permissions = serialize_permissions(perms)
                    changed = True
                if ACTION_CATTLE_SALES_IMPORT not in actions and (
                    ACTION_MILK_QUALITY_IMPORT in actions
                    or ACTION_MILK_COLLECTIONS_IMPORT in actions
                    or ACTION_MILK_STATEMENTS_IMPORT in actions
                ):
                    actions.append(ACTION_CATTLE_SALES_IMPORT)
                    perms["actions"] = sorted(set(actions))
                    user.permissions = serialize_permissions(perms)
                    changed = True
        if changed:
            db.commit()


def _add_supplier_column(conn, table: str) -> None:
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN supplier VARCHAR(32) DEFAULT 'wynnstay'"))
    conn.execute(text(f"UPDATE {table} SET supplier = 'wynnstay' WHERE supplier IS NULL"))


def _migrate_mapping_options_supplier(conn) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS mapping_options_new (
                id INTEGER PRIMARY KEY,
                supplier VARCHAR(32) NOT NULL DEFAULT 'wynnstay',
                option_type VARCHAR(32) NOT NULL,
                value VARCHAR(255) NOT NULL,
                UNIQUE (supplier, option_type, value)
            )
            """
        )
    )
    conn.execute(
        text(
            """
            INSERT OR IGNORE INTO mapping_options_new (id, supplier, option_type, value)
            SELECT id, 'wynnstay', option_type, value FROM mapping_options
            """
        )
    )
    conn.execute(text("DROP TABLE mapping_options"))
    conn.execute(text("ALTER TABLE mapping_options_new RENAME TO mapping_options"))


def _migrate_herd_inventory_schema() -> None:
    inspector = inspect(engine)
    if "herd_inventory" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("herd_inventory")}
    new_columns = {
        "gender": "VARCHAR(8)",
        "aged": "INTEGER",
        "months_old": "INTEGER",
        "fiscal_year_due": "INTEGER",
        "sort_key": "INTEGER",
        "expected_month": "VARCHAR(16)",
        "value": "FLOAT",
        "ped": "INTEGER",
        "dped": "INTEGER",
        "dreg": "VARCHAR(64)",
        "sreg": "VARCHAR(64)",
        "mgreg": "VARCHAR(64)",
        "ggreg": "VARCHAR(64)",
        "sid": "VARCHAR(64)",
        "gid": "VARCHAR(64)",
        "gtest": "DATE",
        "subd": "DATE",
        "edat": "DATE",
        "pen": "VARCHAR(32)",
        "tbrd": "INTEGER",
        "remark": "VARCHAR(255)",
        "ewgt": "FLOAT",
        "httag": "VARCHAR(64)",
        "rum": "FLOAT",
    }
    with engine.begin() as conn:
        for name, col_type in new_columns.items():
            if name not in columns:
                conn.execute(text(f"ALTER TABLE herd_inventory ADD COLUMN {name} {col_type}"))


def _migrate_pedigree_registration_schema() -> None:
    inspector = inspect(engine)
    if "pedigree_registration_records" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("pedigree_registration_records")}
    new_columns = {"sid": "VARCHAR(64)"}
    with engine.begin() as conn:
        for name, col_type in new_columns.items():
            if name not in columns:
                conn.execute(
                    text(
                        f"ALTER TABLE pedigree_registration_records ADD COLUMN {name} {col_type}"
                    )
                )


def _migrate_genomic_results_schema() -> None:
    inspector = inspect(engine)
    if "genomic_results" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("genomic_results")}
    new_columns = {"sire_reg": "VARCHAR(64)"}
    with engine.begin() as conn:
        for name, col_type in new_columns.items():
            if name not in columns:
                conn.execute(
                    text(f"ALTER TABLE genomic_results ADD COLUMN {name} {col_type}")
                )


def _migrate_ahdb_bulls_schema() -> None:
    """Collapse international into proven, one row per HBN, unique on hbn."""
    inspector = inspect(engine)
    if "ahdb_bulls" not in inspector.get_table_names():
        return
    unique_names = {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("ahdb_bulls")
        if constraint.get("name")
    }
    index_names = {
        index["name"] for index in inspector.get_indexes("ahdb_bulls") if index.get("name")
    }
    with engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM ahdb_bulls WHERE list_type = 'international' AND hbn IN "
                "(SELECT hbn FROM ("
                "SELECT hbn FROM ahdb_bulls WHERE list_type != 'international'"
                "))"
            )
        )
        conn.execute(
            text("UPDATE ahdb_bulls SET list_type = 'proven' WHERE list_type = 'international'")
        )
        if DATABASE_URL.startswith("sqlite"):
            conn.execute(
                text(
                    "DELETE FROM ahdb_bulls WHERE id NOT IN "
                    "(SELECT MIN(id) FROM ahdb_bulls GROUP BY hbn)"
                )
            )
        else:
            conn.execute(
                text(
                    "DELETE FROM ahdb_bulls a USING ahdb_bulls b "
                    "WHERE a.hbn = b.hbn AND a.id > b.id"
                )
            )
        if (
            "uq_ahdb_bull_list_hbn" in unique_names
            or "uq_ahdb_bull_list_hbn" in index_names
        ):
            if DATABASE_URL.startswith("sqlite"):
                conn.execute(text("DROP INDEX IF EXISTS uq_ahdb_bull_list_hbn"))
            else:
                conn.execute(
                    text("ALTER TABLE ahdb_bulls DROP CONSTRAINT IF EXISTS uq_ahdb_bull_list_hbn")
                )
        if "uq_ahdb_bull_hbn" not in unique_names and "uq_ahdb_bull_hbn" not in index_names:
            if DATABASE_URL.startswith("sqlite"):
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_ahdb_bull_hbn ON ahdb_bulls (hbn)"))
            else:
                conn.execute(
                    text("ALTER TABLE ahdb_bulls ADD CONSTRAINT uq_ahdb_bull_hbn UNIQUE (hbn)")
                )


def _migrate_nml_results_schema() -> None:
    """nml_milk_results is created via metadata; ensure helpful indexes exist."""
    if not DATABASE_URL.startswith("sqlite"):
        return
    inspector = inspect(engine)
    if "nml_milk_results" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_nml_farm_sample_date "
                "ON nml_milk_results (farm, sample_date)"
            )
        )


def _migrate_milk_collections_schema() -> None:
    """milk_collections is created via metadata; add later columns/indexes."""
    inspector = inspect(engine)
    if "milk_collections" not in inspector.get_table_names():
        return
    columns = {col["name"]: col for col in inspector.get_columns("milk_collections")}
    with engine.begin() as conn:
        if "source_received" not in columns:
            conn.execute(
                text("ALTER TABLE milk_collections ADD COLUMN source_received TIMESTAMP")
            )
        if "cows_in_milk" not in columns:
            conn.execute(
                text("ALTER TABLE milk_collections ADD COLUMN cows_in_milk INTEGER")
            )

    # Sample numbers may be blank; make the column nullable so blanks store as
    # NULL (NULLs are distinct in the unique constraint, so several sample-less
    # loads can share a day).
    sample_col = columns.get("sample_id")
    if sample_col is not None and not sample_col.get("nullable", True):
        if DATABASE_URL.startswith("sqlite"):
            _rebuild_milk_collections_sqlite()
        else:
            with engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE milk_collections ALTER COLUMN sample_id DROP NOT NULL")
                )

    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE milk_collections SET sample_id = NULL "
                "WHERE sample_id IS NOT NULL AND TRIM(sample_id) = ''"
            )
        )
        if DATABASE_URL.startswith("sqlite"):
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_milk_collections_farm_sample "
                    "ON milk_collections (farm, sample_id)"
                )
            )
    _dedupe_milk_collections()


def _rebuild_milk_collections_sqlite() -> None:
    """Recreate milk_collections so sample_id is nullable (SQLite can't ALTER)."""
    from app.models import MilkCollection

    old_cols = {
        col["name"]
        for col in inspect(engine).get_columns("milk_collections")
    }
    copy_cols = [
        "id",
        "farm",
        "collection_date",
        "driver",
        "vehicle_reg",
        "arrival_time",
        "depart_time",
        "volume_litres",
        "temp_c",
        "temp_raw",
        "source_message_id",
        "source_file",
        "source_received",
        "imported_at",
    ]
    if "cows_in_milk" in old_cols:
        copy_cols.insert(copy_cols.index("temp_raw") + 1, "cows_in_milk")
    col_list = ", ".join(copy_cols)
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE milk_collections RENAME TO milk_collections_old")
        )
    MilkCollection.__table__.create(bind=engine)
    with engine.begin() as conn:
        # NULLIF turns blank sample numbers into NULL during the copy.
        conn.execute(
            text(
                f"INSERT INTO milk_collections (sample_id, {col_list}) "
                f"SELECT NULLIF(TRIM(sample_id), ''), {col_list} "
                "FROM milk_collections_old"
            )
        )
        conn.execute(text("DROP TABLE milk_collections_old"))


def _migrate_milk_statements_schema() -> None:
    """milk_statements is created via metadata; ensure helpful indexes exist."""
    if not DATABASE_URL.startswith("sqlite"):
        return
    inspector = inspect(engine)
    if "milk_statements" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_milk_statements_farm_month "
                "ON milk_statements (farm, statement_month)"
            )
        )


def _migrate_cattle_sales_schema() -> None:
    """cattle_sale_lines is created via metadata; ensure helpful indexes exist."""
    inspector = inspect(engine)
    if "cattle_sale_lines" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("cattle_sale_lines")}
    with engine.begin() as conn:
        if "reject_kg" not in columns:
            conn.execute(text("ALTER TABLE cattle_sale_lines ADD COLUMN reject_kg FLOAT"))
        if "kill_date" not in columns:
            conn.execute(text("ALTER TABLE cattle_sale_lines ADD COLUMN kill_date DATE"))
        if "buyer" not in columns:
            conn.execute(text("ALTER TABLE cattle_sale_lines ADD COLUMN buyer VARCHAR(64)"))
            # Backfill from known remittance filenames.
            conn.execute(
                text(
                    "UPDATE cattle_sale_lines SET buyer = 'Pathway' "
                    "WHERE buyer IS NULL AND ("
                    "lower(coalesce(source_file, '')) LIKE '%pathway%' "
                    "OR lower(coalesce(source_file, '')) LIKE 'pwa%' "
                    "OR lower(coalesce(source_file, '')) LIKE '% pwa%' "
                    "OR lower(coalesce(source_file, '')) LIKE 'pwa%.pdf'"
                    ")"
                )
            )
            conn.execute(
                text(
                    "UPDATE cattle_sale_lines SET buyer = 'Euro Farm Wales' "
                    "WHERE buyer IS NULL"
                )
            )
        if "review_status" not in columns:
            conn.execute(
                text(
                    "ALTER TABLE cattle_sale_lines ADD COLUMN review_status VARCHAR(16)"
                )
            )
        if DATABASE_URL.startswith("sqlite"):
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cattle_sale_farm_date "
                    "ON cattle_sale_lines (farm, sale_date)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cattle_sale_buyer "
                    "ON cattle_sale_lines (buyer)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cattle_sale_review_status "
                    "ON cattle_sale_lines (review_status)"
                )
            )


def _dedupe_milk_collections() -> None:
    """Collapse each (farm, month) to its most recent email's data."""
    from sqlalchemy import select

    from app.models import MilkCollection
    from app.services.haulier_import import _dedupe_month_emails

    inspector = inspect(engine)
    if "milk_collections" not in inspector.get_table_names():
        return
    with SessionLocal() as db:
        farms = set(db.scalars(select(MilkCollection.farm).distinct()).all())
        removed = _dedupe_month_emails(db, {f for f in farms if f})
        if removed:
            db.commit()


def _migrate_cow_events_schema() -> None:
    inspector = inspect(engine)
    if "cow_events" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("cow_events")}
    with engine.begin() as conn:
        if "dest" not in columns:
            conn.execute(text("ALTER TABLE cow_events ADD COLUMN dest VARCHAR(128)"))
        if DATABASE_URL.startswith("sqlite"):
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_cow_events_sold_farm_date "
                    "ON cow_events (event, farm, event_date)"
                )
            )


def _dedupe_fresh_cow_events() -> None:
    """Remove duplicate FRESH / SOLD / DIED rows left in cow_events from older imports."""
    from app.services.herd_events_import import (
        remove_duplicate_exit_cow_events,
        remove_duplicate_fresh_cow_events,
    )

    inspector = inspect(engine)
    if "cow_events" not in inspector.get_table_names():
        return
    with SessionLocal() as db:
        removed = remove_duplicate_fresh_cow_events(db) + remove_duplicate_exit_cow_events(
            db
        )
        if removed:
            db.commit()


def _migrate_sales_payments_schema() -> None:
    if not DATABASE_URL.startswith("sqlite"):
        return
    inspector = inspect(engine)
    if "sales_payment_records" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_sales_payment_natural_key "
                "ON sales_payment_records (farm, cow_id, etag, event_date)"
            )
        )


def _migrate_fallen_stock_schema() -> None:
    if not DATABASE_URL.startswith("sqlite"):
        return
    inspector = inspect(engine)
    if "fallen_stock_records" not in inspector.get_table_names():
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_fallen_stock_natural_key "
                "ON fallen_stock_records (farm, cow_id, etag, event_date)"
            )
        )


def _migrate_herd_births_schema() -> None:
    inspector = inspect(engine)
    if "herd_births" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("herd_births")}
    if "category" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE herd_births ADD COLUMN category VARCHAR(16)"))


def _beef_baseline_start_month(farm: str):
    """Beef accruals start with dairy cows (CM Apr-24, GAD Dec-24)."""
    import datetime as dt

    if farm == "GAD":
        return dt.date(2024, 12, 1)
    return dt.date(2024, 4, 1)


def _beef_net_change_between(
    db: Session,
    *,
    farm: str,
    month_from: dt.date,
    month_to: dt.date,
) -> int:
    """Net beef movement from month_from through month_to (inclusive)."""
    from app.models import STOCK_GROUP_BEEF
    from app.services.events_common import _iter_month_starts
    from app.services.stock_accruals import (
        _ZERO_SALES,
        _fetch_beef_births_by_month,
        _fetch_event_count_by_month,
        _fetch_purchases_by_month,
        _fetch_sales_by_month,
        _last_day_of_month,
        _month_key,
    )

    calc_end = _last_day_of_month(month_to)
    sales = _fetch_sales_by_month(
        db, farm=farm, stock_group=STOCK_GROUP_BEEF, month_from=month_from, month_to=calc_end
    )
    deaths = _fetch_event_count_by_month(
        db,
        farm=farm,
        stock_group=STOCK_GROUP_BEEF,
        event_type="DIED",
        month_from=month_from,
        month_to=calc_end,
    )
    purchases = _fetch_purchases_by_month(
        db,
        farm=farm,
        stock_group=STOCK_GROUP_BEEF,
        month_from=month_from,
        month_to=calc_end,
    )
    births = _fetch_beef_births_by_month(
        db, farm=farm, month_from=month_from, month_to=calc_end
    )
    total = 0
    for month_start in _iter_month_starts(month_from, month_to):
        key = _month_key(month_start)
        sales_total = sum(sales.get(key, dict(_ZERO_SALES)).values())
        total += (
            births.get(key, 0)
            + purchases.get(key, 0)
            - sales_total
            - deaths.get(key, 0)
        )
    return total


def _extend_beef_opening_baselines(db: Session) -> None:
    """Move beef baselines back to CM Apr-24 / GAD Dec-24, preserving later openings."""
    from app.models import STOCK_GROUP_BEEF, StockOpeningBaseline

    import datetime as dt

    from sqlalchemy import select

    for farm in ("CM", "GAD"):
        beef = db.scalar(
            select(StockOpeningBaseline).where(
                StockOpeningBaseline.farm == farm,
                StockOpeningBaseline.stock_group == STOCK_GROUP_BEEF,
            )
        )
        if beef is None:
            continue

        new_month = _beef_baseline_start_month(farm)
        if beef.month_start <= new_month:
            continue

        old_month = beef.month_start
        month_before_old = (old_month - dt.timedelta(days=1)).replace(day=1)
        net = _beef_net_change_between(
            db, farm=farm, month_from=new_month, month_to=month_before_old
        )
        beef.opening_count = int(beef.opening_count) - net
        beef.month_start = new_month


def _migrate_stock_accruals_schema() -> None:
    """Seed opening baselines once tables exist."""
    from app.models import (
        STOCK_GROUP_BEEF,
        STOCK_GROUP_COWS,
        STOCK_GROUP_YOUNGSTOCK,
        StockOpeningBaseline,
    )

    inspector = inspect(engine)
    if "stock_opening_baselines" not in inspector.get_table_names():
        return

    seeds = [
        ("CM", STOCK_GROUP_COWS, "2024-04-01", 2504),
        ("CM", STOCK_GROUP_YOUNGSTOCK, "2024-04-01", 1782),
        ("GAD", STOCK_GROUP_COWS, "2024-12-01", 851),
        ("GAD", STOCK_GROUP_YOUNGSTOCK, "2024-12-01", 1318),
        ("CM", STOCK_GROUP_BEEF, "2024-04-01", 217),
        ("GAD", STOCK_GROUP_BEEF, "2024-12-01", 13),
    ]

    import datetime as dt

    with SessionLocal() as db:
        from sqlalchemy import func, select

        count = db.scalar(select(func.count()).select_from(StockOpeningBaseline)) or 0
        if count > 0:
            baseline = db.scalar(
                select(StockOpeningBaseline).where(
                    StockOpeningBaseline.farm == "CM",
                    StockOpeningBaseline.stock_group == STOCK_GROUP_YOUNGSTOCK,
                    StockOpeningBaseline.month_start == dt.date(2024, 4, 1),
                )
            )
            if baseline and baseline.opening_count in (1780, 1781):
                baseline.opening_count = 1782
                db.commit()
            gad_ys = db.scalar(
                select(StockOpeningBaseline).where(
                    StockOpeningBaseline.farm == "GAD",
                    StockOpeningBaseline.stock_group == STOCK_GROUP_YOUNGSTOCK,
                    StockOpeningBaseline.month_start == dt.date(2024, 12, 1),
                )
            )
            if gad_ys and gad_ys.opening_count == 1319:
                gad_ys.opening_count = 1315
                db.commit()
            if gad_ys and gad_ys.opening_count == 1315:
                gad_ys.opening_count = 1318
                db.commit()
            for farm, legacy_month, opening in (
                ("CM", dt.date(2025, 4, 1), 74),
                ("GAD", dt.date(2025, 4, 1), 15),
            ):
                beef = db.scalar(
                    select(StockOpeningBaseline).where(
                        StockOpeningBaseline.farm == farm,
                        StockOpeningBaseline.stock_group == STOCK_GROUP_BEEF,
                    )
                )
                if beef is None:
                    db.add(
                        StockOpeningBaseline(
                            farm=farm,
                            stock_group=STOCK_GROUP_BEEF,
                            month_start=legacy_month,
                            opening_count=opening,
                        )
                    )
                    db.flush()
                elif beef.month_start == legacy_month:
                    if farm == "GAD" and beef.opening_count in (0, 13):
                        beef.opening_count = 15
                    if farm == "CM" and beef.opening_count in (0, 66):
                        beef.opening_count = 74
            _extend_beef_opening_baselines(db)
            cm_beef = db.scalar(
                select(StockOpeningBaseline).where(
                    StockOpeningBaseline.farm == "CM",
                    StockOpeningBaseline.stock_group == STOCK_GROUP_BEEF,
                )
            )
            if (
                cm_beef is not None
                and cm_beef.month_start == _beef_baseline_start_month("CM")
                and cm_beef.opening_count == 191
            ):
                cm_beef.opening_count = 217
            for farm, opening in (("CM", 217), ("GAD", 13)):
                new_month = _beef_baseline_start_month(farm)
                existing = db.scalar(
                    select(StockOpeningBaseline).where(
                        StockOpeningBaseline.farm == farm,
                        StockOpeningBaseline.stock_group == STOCK_GROUP_BEEF,
                    )
                )
                if existing is None:
                    db.add(
                        StockOpeningBaseline(
                            farm=farm,
                            stock_group=STOCK_GROUP_BEEF,
                            month_start=new_month,
                            opening_count=opening,
                        )
                    )
            db.commit()
            return

        for farm, stock_group, month_iso, opening in seeds:
            db.add(
                StockOpeningBaseline(
                    farm=farm,
                    stock_group=stock_group,
                    month_start=dt.date.fromisoformat(month_iso),
                    opening_count=opening,
                )
            )
        db.commit()


def _migrate_stock_purchases_schema() -> None:
    """Drop legacy manual purchase table; animal-level table is created via metadata."""
    inspector = inspect(engine)
    if "stock_purchase_records" in inspector.get_table_names():
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE stock_purchase_records"))


def _migrate_supplier_schema() -> None:
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())

    with engine.begin() as conn:
        for table in ("invoice_lines", "import_batches", "product_mapping_rules"):
            if table not in existing:
                continue
            columns = {col["name"] for col in inspector.get_columns(table)}
            if "supplier" not in columns:
                _add_supplier_column(conn, table)

        if "mapping_options" in existing:
            columns = {col["name"] for col in inspector.get_columns("mapping_options")}
            if "supplier" not in columns:
                if DATABASE_URL.startswith("sqlite"):
                    _migrate_mapping_options_supplier(conn)
                else:
                    _add_supplier_column(conn, "mapping_options")
                    conn.execute(
                        text(
                            "ALTER TABLE mapping_options "
                            "DROP CONSTRAINT IF EXISTS uq_mapping_option_type_value"
                        )
                    )
                    conn.execute(
                        text(
                            "ALTER TABLE mapping_options "
                            "ADD CONSTRAINT uq_mapping_option_supplier_type_value "
                            "UNIQUE (supplier, option_type, value)"
                        )
                    )


def _migrate_invoice_lines_schema() -> None:
    if not DATABASE_URL.startswith("sqlite"):
        return
    inspector = inspect(engine)
    if "invoice_lines" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("invoice_lines")}
    with engine.begin() as conn:
        if "business" not in columns:
            conn.execute(text("ALTER TABLE invoice_lines ADD COLUMN business VARCHAR(100)"))
            conn.execute(
                text("UPDATE invoice_lines SET business = :default WHERE business IS NULL"),
                {"default": DEFAULT_BUSINESS},
            )
        if "credit" not in columns:
            conn.execute(text("ALTER TABLE invoice_lines ADD COLUMN credit VARCHAR(10)"))
        conn.execute(
            text(
                "UPDATE invoice_lines SET credit = 'Yes' "
                "WHERE goods_value IS NOT NULL AND goods_value < 0"
            )
        )
        conn.execute(
            text(
                "UPDATE invoice_lines SET credit = 'No' "
                "WHERE goods_value IS NULL OR goods_value >= 0"
            )
        )


def _drop_legacy_tables() -> None:
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    to_drop = [t for t in _LEGACY_TABLES if t in existing]
    if not to_drop:
        return
    with engine.begin() as conn:
        for table in to_drop:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


def _migrate_feed_usage_schema() -> None:
    inspector = inspect(engine)
    if "feed_usage_records" not in inspector.get_table_names():
        return
    columns = {col["name"] for col in inspector.get_columns("feed_usage_records")}
    if "farm" in columns:
        return
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE feed_usage_records ADD COLUMN farm VARCHAR(8) DEFAULT ''")
        )


def _migrate_feedlync_auth() -> None:
    from app.services.feedlync_auth import seed_refresh_token_from_env

    inspector = inspect(engine)
    if "feedlync_auth" not in inspector.get_table_names():
        return
    with SessionLocal() as db:
        seed_refresh_token_from_env(db)


def _migrate_hr_schema() -> None:
    """Ensure contract storage exists; optionally seed default DocuSeal template."""
    from pathlib import Path

    from sqlalchemy import select

    from app.config import (
        CONTRACTS_STORAGE_DIR,
        DOCUSEAL_CWRTMALLE_TEMPLATE_ID,
        DOCUSEAL_CWRTMALLE_TEMPLATE_NAME,
        DOCUSEAL_GREENACRE_TEMPLATE_ID,
        DOCUSEAL_GREENACRE_TEMPLATE_NAME,
    )
    from app.models import ContractTemplate

    Path(CONTRACTS_STORAGE_DIR, "signed").mkdir(parents=True, exist_ok=True)

    inspector = inspect(engine)

    # Add new-starter columns to the employees table if missing.
    if "employees" in inspector.get_table_names():
        existing_cols = {col["name"] for col in inspector.get_columns("employees")}
        new_columns = {
            "business": "VARCHAR(64)",
            "employment_type": "VARCHAR(32)",
            "title": "VARCHAR(16)",
            "employee_number": "VARCHAR(64)",
            "working_days_per_week": "FLOAT",
            "working_hours_per_day": "FLOAT",
            "driving_license_number_enc": "TEXT",
            "license_points": "VARCHAR(255)",
            "right_to_work_share_code": "VARCHAR(64)",
            "bank_name": "VARCHAR(128)",
            "account_holder_name": "VARCHAR(128)",
            "sort_code_enc": "TEXT",
            "account_number_enc": "TEXT",
            "next_of_kin_name": "VARCHAR(255)",
            "next_of_kin_relationship": "VARCHAR(64)",
            "next_of_kin_phone": "VARCHAR(64)",
            "holidays_remaining": "FLOAT",
            "holidays_carry_forward": "FLOAT",
            "holiday_year_end": "DATE",
            "annual_leave_restart": "DATE",
            "annual_leave_days": "FLOAT",
            "holiday_hours_per_day": "FLOAT",
            "accommodation_deduction": "FLOAT",
            "accommodation_cadence": "VARCHAR(16)",
            "leaving_date": "DATE",
        }
        missing = {k: v for k, v in new_columns.items() if k not in existing_cols}
        if missing:
            with engine.begin() as conn:
                for name, ddl_type in missing.items():
                    conn.execute(
                        text(f"ALTER TABLE employees ADD COLUMN {name} {ddl_type}")
                    )
                if "employment_type" in missing:
                    conn.execute(
                        text(
                            "UPDATE employees SET employment_type = 'employed' "
                            "WHERE employment_type IS NULL OR employment_type = ''"
                        )
                    )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE employees SET holiday_hours_per_day = 8 "
                    "WHERE holiday_hours_per_day IS NULL "
                    "AND (employment_type IS NULL OR employment_type = '' "
                    "OR employment_type = 'employed')"
                )
            )
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "ix_employees_employee_number ON employees (employee_number)"
                )
            )

    inspector = inspect(engine)
    if "employee_pay_rates" not in inspector.get_table_names():
        from app.models import EmployeePayRate

        EmployeePayRate.__table__.create(bind=engine, checkfirst=True)
    _backfill_employee_pay_rates()

    inspector = inspect(engine)
    if "employee_timesheet_entries" not in inspector.get_table_names():
        from app.models import EmployeeTimesheetEntry

        EmployeeTimesheetEntry.__table__.create(bind=engine, checkfirst=True)
    else:
        ts_cols = {col["name"] for col in inspector.get_columns("employee_timesheet_entries")}
        ts_new = {
            "holiday_days": "FLOAT",
            "statutory_payments": "FLOAT",
        }
        ts_missing = {name: ddl for name, ddl in ts_new.items() if name not in ts_cols}
        if ts_missing:
            with engine.begin() as conn:
                for name, ddl_type in ts_missing.items():
                    conn.execute(
                        text(
                            "ALTER TABLE employee_timesheet_entries "
                            f"ADD COLUMN {name} {ddl_type}"
                        )
                    )

    if "contract_templates" not in inspector.get_table_names():
        return

    # (env var, display name, description) pairs to seed by DocuSeal template id.
    seeds = [
        (
            DOCUSEAL_CWRTMALLE_TEMPLATE_ID,
            DOCUSEAL_CWRTMALLE_TEMPLATE_NAME,
            "Cwrt Malle employment contract (seeded from env)",
        ),
        (
            DOCUSEAL_GREENACRE_TEMPLATE_ID,
            DOCUSEAL_GREENACRE_TEMPLATE_NAME,
            "Green Acre Dairy employment contract (seeded from env)",
        ),
    ]

    with SessionLocal() as db:
        added = False
        for raw_id, name, description in seeds:
            if not raw_id:
                continue
            try:
                template_id = int(raw_id)
            except ValueError:
                continue
            exists = db.scalar(
                select(ContractTemplate).where(
                    ContractTemplate.docuseal_template_id == template_id
                )
            )
            if exists:
                continue
            db.add(
                ContractTemplate(
                    name=name,
                    docuseal_template_id=template_id,
                    description=description,
                    is_active=True,
                )
            )
            added = True
        if added:
            db.commit()


def _backfill_employee_pay_rates() -> None:
    """Keep the current rate as the rate from each staff member's start date.

    Later adjustments are stored separately, so this does not invent history
    for rises that were overwritten before pay changes were recorded.
    """
    from sqlalchemy import select

    from app.models import PAY_TYPE_HOURLY, Employee, EmployeePayRate

    with SessionLocal() as db:
        existing_ids = set(db.scalars(select(EmployeePayRate.employee_id)).all())
        employees = db.scalars(select(Employee)).all()
        added = False
        for employee in employees:
            if employee.id in existing_ids or not employee.pay_rate_enc:
                continue
            db.add(
                EmployeePayRate(
                    employee_id=employee.id,
                    effective_from=employee.start_date,
                    pay_type=employee.pay_type or PAY_TYPE_HOURLY,
                    pay_rate_enc=employee.pay_rate_enc,
                )
            )
            added = True
        if added:
            db.commit()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
