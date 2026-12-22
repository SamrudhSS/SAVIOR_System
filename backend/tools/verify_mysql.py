"""Create an isolated test schema, run MySQL proofs, and remove only that schema."""
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

from dotenv import dotenv_values
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    url = make_url(os.environ.get("DATABASE_URL") or dotenv_values(root / ".env")["DATABASE_URL"])
    if url.get_backend_name() != "mysql":
        raise RuntimeError("MySQL connection required")
    database = "savior_test_" + uuid.uuid4().hex
    if not re.fullmatch(r"savior_test_[0-9a-f]{32}", database):
        raise RuntimeError("Invalid disposable database name")
    admin = create_engine(url.set(database=None), isolation_level="AUTOCOMMIT")
    created = False
    try:
        with admin.connect() as connection:
            connection.execute(text(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4"))
            created = True
        environment = dict(os.environ)
        environment["SAVIOR_TEST_MYSQL_URL"] = url.set(database=database).render_as_string(hide_password=False)
        environment["SAVIOR_REQUIRE_MYSQL_TESTS"] = "1"
        return subprocess.call([sys.executable, "-m", "pytest", "tests/test_mysql_integrity.py", "-q", "--tb=short",
                                "--basetemp=.test-mysql-tmp"], cwd=root, env=environment)
    finally:
        if created:
            with admin.connect() as connection:
                connection.execute(text(f"DROP DATABASE `{database}`"))
        admin.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
