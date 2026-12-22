"""An actual process claim, independent of uvicorn's command-line flags."""
from sqlalchemy import text


def acquire_single_process(engine):
    if engine.dialect.name != "mysql":
        return None
    connection = engine.connect()
    name = "savior:worker:" + str(engine.url.database)
    try:
        if connection.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": name}).scalar() != 1:
            raise RuntimeError("Another SAVIOR backend process already owns this database")
        return connection
    except Exception:
        connection.close()
        raise


def release_single_process(connection) -> None:
    if connection is not None:
        try:
            name = "savior:worker:" + str(connection.engine.url.database)
            connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
        finally:
            connection.close()
