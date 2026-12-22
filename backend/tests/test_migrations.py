from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def migration_config():
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    return cfg


def test_fresh_migration_is_idempotent_and_matches_models(tmp_path, monkeypatch):
    url = "sqlite:///" + str(tmp_path / "migration.db")
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = migration_config()
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    from app.core.schema import schema_ready, load_models
    from app.core.database import Base
    load_models()
    assert schema_ready(engine)
    for table in Base.metadata.sorted_tables:
        assert set(table.columns.keys()) == {c["name"] for c in inspect(engine).get_columns(table.name)}
    engine.dispose()


def test_dirty_history_blocks_migration_before_business_ddl(tmp_path, monkeypatch):
    url = "sqlite:///" + str(tmp_path / "legacy.db")
    monkeypatch.setenv("DATABASE_URL", url)
    engine = create_engine(url)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE emergencies (id INTEGER PRIMARY KEY,latitude FLOAT,longitude FLOAT,victims INTEGER,inbound_execution_id VARCHAR(255))"))
        c.execute(text("INSERT INTO emergencies VALUES (1,100,75,1,'same'),(2,15,75,1,'same')"))
    with pytest.raises(RuntimeError, match="Historical integrity repair"):
        command.upgrade(migration_config(), "head")
    assert not inspect(engine).has_table("workflow_jobs")
    engine.dispose()


def test_downgrade_refuses_to_erase_history(tmp_path, monkeypatch):
    url = "sqlite:///" + str(tmp_path / "retain.db")
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = migration_config()
    command.upgrade(cfg, "head")
    with pytest.raises(RuntimeError, match="compatible application rollback"):
        command.downgrade(cfg, "base")


def test_legacy_schema_adds_constraints_and_backfills(tmp_path, monkeypatch):
    url = "sqlite:///" + str(tmp_path / "upgrade.db")
    monkeypatch.setenv("DATABASE_URL", url)
    # A minimal pre-hardening schema exercises nullable expansion/backfills.
    from app.core.schema import load_models
    load_models()
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE emergencies (id INTEGER PRIMARY KEY,caller_name VARCHAR(255) NOT NULL,emergency_type VARCHAR(100) NOT NULL,location VARCHAR(500) NOT NULL,latitude FLOAT,longitude FLOAT,victims INTEGER)"))
        connection.execute(text("INSERT INTO emergencies (id,caller_name,emergency_type,location) VALUES (1,'Test','Medical','Unknown')"))
    # Early legacy installations lack many nullable columns; required status
    # needs an explicit migration default rather than inferred dispatch success.
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE emergencies ADD COLUMN status VARCHAR(30) NOT NULL DEFAULT 'pending'"))
    command.upgrade(migration_config(), "head")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT revision FROM emergencies WHERE id=1")).scalar() == 0
    assert len(inspect(engine).get_check_constraints("emergencies")) == 3
    engine.dispose()


def test_explicit_empty_downgrade_and_reupgrade(tmp_path, monkeypatch):
    from argparse import Namespace
    url = "sqlite:///" + str(tmp_path / "reversible.db")
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = migration_config()
    command.upgrade(cfg, "head")
    cfg.cmd_opts = Namespace(x=["allow_empty_downgrade=1"])
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    from app.core.schema import schema_ready
    assert schema_ready(engine)
    engine.dispose()
