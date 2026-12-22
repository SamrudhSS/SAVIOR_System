"""Explicit schema ownership: importing application code never writes DDL."""
from importlib import import_module

SCHEMA_REVISION = "20261204_01"


def load_models() -> None:
    for name in ("emergency", "station", "dispatch_record", "transcript", "quarantined_webhook",
                 "intake", "workflow", "access_audit", "provider_event"):
        import_module(f"app.models.{name}")


def schema_ready(engine) -> bool:
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    if not inspector.has_table("alembic_version"):
        return False
    with engine.connect() as connection:
        if connection.execute(text("SELECT version_num FROM alembic_version")).scalar() != SCHEMA_REVISION:
            return False
    from app.core.database import Base
    load_models()
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            return False
        if not set(table.columns.keys()).issubset({column["name"] for column in inspector.get_columns(table.name)}):
            return False
    return True
