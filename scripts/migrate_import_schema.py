"""Idempotent schema migration for statement imports.

Adds provenance/duplicate-detection columns to the tables the importer writes.
Safe to run on every startup. Run inside the backend container in Docker:

    docker exec -i mera_paisa python scripts/migrate_import_schema.py

On the host, set MIGRATION_DATABASE_URL when MySQL is not published locally.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text

from backend.config import DATABASE_URL


COLUMNS = {
    "income": {
        "import_fingerprint": "VARCHAR(32) NULL, INDEX idx_income_fingerprint (import_fingerprint)",
        "source_bank": "VARCHAR(20) NULL",
        "source_ref": "VARCHAR(100) NULL",
    },
    "expense": {
        "import_fingerprint": "VARCHAR(32) NULL, INDEX idx_expense_fingerprint (import_fingerprint)",
        "source_bank": "VARCHAR(20) NULL",
        "source_ref": "VARCHAR(100) NULL",
    },
    "stock_investment": {
        "import_fingerprint": "VARCHAR(32) NULL, INDEX idx_stock_fingerprint (import_fingerprint)",
        "source_bank": "VARCHAR(20) NULL",
        "source_ref": "VARCHAR(100) NULL",
    },
    "mutual_fund_investment": {
        "import_fingerprint": "VARCHAR(32) NULL, INDEX idx_mf_fingerprint (import_fingerprint)",
        "source_bank": "VARCHAR(20) NULL",
        "source_ref": "VARCHAR(100) NULL",
    },
}


def main() -> int:
    url = os.getenv("MIGRATION_DATABASE_URL") or DATABASE_URL
    engine = create_engine(url)
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())

    with engine.begin() as conn:
        conn.execute(text("SET SESSION lock_wait_timeout = 10"))
        for table, columns in COLUMNS.items():
            if table not in existing:
                print(f"! skipping missing table {table}")
                continue
            present = {col["name"] for col in inspector.get_columns(table)}
            for name, definition in columns.items():
                if name in present:
                    continue
                # MySQL cannot add a column and an index in one ALTER in all
                # versions; split definitions that contain INDEX.
                if ", INDEX" in definition:
                    column_def, index_name = definition.split(", INDEX ", 1)
                    index_name = index_name.split()[0]
                    conn.execute(
                        text(f"ALTER TABLE {table} ADD COLUMN {name} {column_def}")
                    )
                    conn.execute(
                        text(f"CREATE INDEX {index_name} ON {table} ({name})")
                    )
                else:
                    conn.execute(
                        text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    )
                print(f"+ {table}.{name}")

    print("Import schema migration complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
