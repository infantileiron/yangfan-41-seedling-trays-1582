"""Initial schema for a fresh Compose volume."""
from sqlalchemy import inspect, text

from src.models.account import Account
from src.models.audit import Event
from src.models.dataset import Dataset
from src.models.review import Review
from src.models.run import Run
from src.models.shift import ShiftPool

SCHEMA = (Account, Dataset, Run, Review, ShiftPool, Event)

# 既有命名卷上 create_all 不会补列，这里做幂等的轻量升级（PostgreSQL/SQLite 均可）。
ADDED_COLUMNS = {
    "runs": {
        "shift_id": "VARCHAR(40) NOT NULL DEFAULT 'default'",
        "prior_run_id": "VARCHAR(36)",
    },
}
ADDED_INDEXES = {
    "runs": ("ix_runs_shift_id", "shift_id"),
}


def migrate(engine):
    tables = [model.__table__ for model in SCHEMA]
    Account.metadata.create_all(engine, tables=tables)
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table, columns in ADDED_COLUMNS.items():
            if table not in existing_tables:
                continue
            present = {column["name"] for column in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in present:
                    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
        for table, (index_name, column) in ADDED_INDEXES.items():
            if table not in existing_tables:
                continue
            indexes = {index["name"] for index in inspector.get_indexes(table)}
            if index_name not in indexes:
                connection.execute(text(f"CREATE INDEX {index_name} ON {table} ({column})"))
