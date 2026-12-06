"""Shared test fixtures: a disposable PostgreSQL database per test.

With TETRA_TEST_POSTGRES_SOCKET set (an absolute, owner-only Unix socket directory, as CI
provides) the tests use that server. Otherwise a throwaway cluster is started on a private
socket in a temporary directory when ``initdb``, ``pg_ctl`` and ``postgres`` are installed, and
the PostgreSQL tests skip when they are not. Nothing listens on TCP.
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

PG_PORT = os.environ.get("TETRA_TEST_POSTGRES_PORT", "55439")
PG_USER = os.environ.get("TETRA_TEST_POSTGRES_USER", "tetra_test_owner")


def _server_bin():
    """A directory holding initdb, pg_ctl and postgres, or None."""
    candidates = [os.path.dirname(p) for p in (shutil.which("postgres"),) if p]
    candidates += sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)
    candidates += sorted(glob.glob("/opt/homebrew/opt/postgresql@*/bin"), reverse=True)
    for d in candidates:
        if all(os.access(os.path.join(d, b), os.X_OK) for b in ("initdb", "pg_ctl", "postgres")):
            return d
    return None


@pytest.fixture(scope="session")
def pg_socket(tmp_path_factory):
    """Owner-only socket directory of a running server: CI's, or a throwaway cluster."""
    given = os.environ.get("TETRA_TEST_POSTGRES_SOCKET")
    if given:
        yield Path(given)
        return
    pgbin = _server_bin()
    if pgbin is None:
        pytest.skip("no PostgreSQL server binary (initdb, pg_ctl, postgres) and TETRA_TEST_POSTGRES_SOCKET unset")
    base = tmp_path_factory.mktemp("pg")
    data = base / "data"
    # Unix socket paths are short (about 100 bytes); mkdtemp creates the directory owner-only.
    sock = Path(tempfile.mkdtemp(prefix="pgs", dir="/tmp"))
    subprocess.run([f"{pgbin}/initdb", "-D", str(data), "-U", PG_USER, "--auth=trust"], check=True,
                   capture_output=True, timeout=120)
    subprocess.run([f"{pgbin}/pg_ctl", "-D", str(data), "-o", f"-k {sock} -p {PG_PORT} -c listen_addresses=''",
                    "-l", str(base / "pg.log"), "-w", "start"], check=True, capture_output=True, timeout=120)
    try:
        yield sock
    finally:
        subprocess.run([f"{pgbin}/pg_ctl", "-D", str(data), "-m", "fast", "-w", "stop"], capture_output=True,
                       timeout=120)
        shutil.rmtree(sock, ignore_errors=True)


@pytest.fixture()
def pg_database(pg_socket):
    """(url, engine) of a fresh, empty database that is dropped after the test."""
    pytest.importorskip("psycopg")
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from sqlalchemy.engine import URL

    info = pg_socket.stat()
    if not pg_socket.is_absolute() or not pg_socket.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("PostgreSQL tests require an absolute, owner-only local socket directory")
    url = URL.create("postgresql+psycopg", username=PG_USER, database="postgres",
                     query={"host": str(pg_socket), "port": PG_PORT})
    admin = sqlalchemy.create_engine(url, isolation_level="AUTOCOMMIT")
    name = "tetra_test_" + uuid4().hex
    with admin.connect() as connection:
        connection.execute(sqlalchemy.text(f'CREATE DATABASE "{name}"'))
    url = url.set(database=name)
    engine = sqlalchemy.create_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(sqlalchemy.text(f'DROP DATABASE "{name}"'))
        admin.dispose()
