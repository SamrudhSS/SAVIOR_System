import os

from alembic import context
from sqlalchemy import create_engine

url = os.environ.get("DATABASE_URL")
if not url:
    raise RuntimeError("DATABASE_URL must be explicitly supplied to migrations")

from app.core.database import Base
from app.core.schema import load_models

load_models()
target_metadata = Base.metadata
if context.is_offline_mode():
    raise RuntimeError("Use an online disposable database to validate migrations")
with create_engine(url).connect() as connection:
    context.configure(connection=connection, target_metadata=target_metadata,
                      render_as_batch=connection.dialect.name == "sqlite")
    with context.begin_transaction():
        context.run_migrations()
