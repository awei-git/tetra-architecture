"""Workbench checks: database reachability and output row counts.

  wb_check.py db       connect with the configured database, list the schemas the pipeline needs;
                       exit 1 if the connection fails or a schema is missing
  wb_check.py counts   row count and latest date of the tables the pipeline writes (evidence:
                       rows, snapshot dates); exit 0 even when tables are empty
  wb_check.py keys STAGE...
                       which of the env keys a stage reads are set (names only, never values)

The database settings come from the unit's environment file (DATABASE_HOST, DATABASE_PORT,
DATABASE_NAME, DATABASE_USER, TETRA_DATABASE_PASSWORD; see env.example). Never prints the
database password or any key value.
"""

from __future__ import annotations

import os
import sys

REQUIRED_SCHEMAS = (
    "market", "economic", "news", "event", "factors", "fundamentals", "polymarket",
    "hyperliquid", "inference", "narrative", "signals", "report", "tetra_platform",
)

# (table, date column); the date column is None where the table has no single as-of column
COUNT_TABLES = (
    ("market.ohlcv", "timestamp"),
    ("economic.values", "timestamp"),
    ("news.articles", "published_at"),
    ("polymarket.snapshots", "snapshot_time"),
    ("hyperliquid.perp_snapshots", "snapshot_time"),
    ("factors.daily_factors", "as_of"),
    ("narrative.daily_state", "date"),
    ("report.daily", "date"),
    ("simulation.scenarios", "as_of"),
    ("tetra_platform.strategy_eval", "as_of"),
)

STAGE_KEYS = {
    "ingest": ("FRED_API_KEY", "POLYGON_API_KEY", "FINNHUB_API_KEY", "NEWS_API_KEY",
               "FMP_API_KEY", "ALPHAVANTAGE_API_KEY", "SEC_USER_AGENT"),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GEMINI_API_KEY",),
    "claude": ("ANTHROPIC_API_KEY",),
    "claude-cli": ("ANTHROPIC_API_KEY",),
}


def database_url(env=None):
    """SQLAlchemy URL from the environment file's database settings."""
    from sqlalchemy.engine import URL

    env = os.environ if env is None else env
    return URL.create("postgresql+psycopg", username=env.get("DATABASE_USER") or None,
                      password=env.get("TETRA_DATABASE_PASSWORD") or None,
                      host=env.get("DATABASE_HOST") or "127.0.0.1", port=int(env.get("DATABASE_PORT") or 5432),
                      database=env.get("DATABASE_NAME") or None)


def _redact(text: str, env=None) -> str:
    """First line of an error message with the database password masked."""
    env = os.environ if env is None else env
    password = env.get("TETRA_DATABASE_PASSWORD") or ""
    first = (text.strip().splitlines() or [""])[0]
    return first.replace(password, "***") if password else first


def _engine():
    from sqlalchemy import create_engine

    return create_engine(database_url(), future=True)


def check_db() -> int:
    from sqlalchemy import text

    try:
        with _engine().connect() as conn:
            version = conn.execute(text("SHOW server_version")).scalar()
            present = set(conn.execute(text("SELECT nspname FROM pg_namespace")).scalars())
    except Exception as exc:  # report and fail, without the URL
        print(f"db: FAIL {type(exc).__name__}: {_redact(str(exc))}")
        return 1
    missing = [s for s in REQUIRED_SCHEMAS if s not in present]
    print(f"db: connected, postgres {version}")
    if missing:
        print(f"db: FAIL missing schemas: {', '.join(missing)}")
        return 1
    print(f"db: all {len(REQUIRED_SCHEMAS)} schemas present")
    return 0


def counts() -> int:
    from sqlalchemy import text

    with _engine().connect() as conn:
        for table, column in COUNT_TABLES:
            try:
                latest = f", max({column})" if column else ""
                row = conn.execute(text(f"SELECT count(*){latest} FROM {table}")).one()
                print(f"{table}\trows={row[0]}" + (f"\tlatest={row[1]}" if column else ""))
            except Exception as exc:
                conn.rollback()
                print(f"{table}\tunavailable ({type(exc).__name__})")
    return 0


def keys(stages: list[str]) -> int:
    for stage in stages:
        names = STAGE_KEYS.get(stage, ())
        set_names = [n for n in names if (os.environ.get(n) or "").strip()]
        unset = [n for n in names if n not in set_names]
        print(f"keys[{stage}]: set={','.join(set_names) or '-'} unset={','.join(unset) or '-'}")
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("db", "counts", "keys"):
        print(__doc__, file=sys.stderr)
        return 64
    if argv[0] == "db":
        return check_db()
    if argv[0] == "counts":
        return counts()
    return keys(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
