#!/usr/bin/env python3
"""Offline checks of the forward database tables (forward/verify.py).

    python forward/verify_cli.py --tables-json forward_tables.json
    python forward/verify_cli.py --pg-url postgresql+psycopg://... --dump forward_tables.json

``--tables-json`` reads a dump (no database, no network). ``--pg-url`` reads the forward tables
with SELECT only, runs the same checks, and with ``--dump`` writes the rows it read so the run
can be repeated offline. Prints the report as JSON; exit status 0 when every check passes, 1 when
any fails. Session-final checks use the NYSE calendar when pandas_market_calendars is installed,
else the 13:00 ET (earliest close) bound; the report says which.
"""
import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from forward import verify as V                                              # noqa: E402


def _calendar(tables):
    days = [r[c] for t, c in (('price_daily', 'trade_date'), ('corp_action_coverage', 'covers_to'))
            for r in tables.get(t, [])]
    if not days:
        return None, 'no price days'
    try:
        from pit.windows import nyse_calendar
        from datetime import date
        days = [date.fromisoformat(d) if isinstance(d, str) else d for d in days]
        return nyse_calendar(min(days) - timedelta(days=10), max(days) + timedelta(days=10)), 'nyse'
    except (ImportError, ValueError, TypeError) as exc:
        return None, f'13:00 ET bound ({type(exc).__name__})'


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument('--tables-json', type=Path, help='a dump written by --dump')
    src.add_argument('--pg-url', help='read the forward tables from this database (SELECT only)')
    ap.add_argument('--dump', type=Path, help='with --pg-url: write the rows read to this file')
    args = ap.parse_args()
    if args.dump and not args.pg_url:
        ap.error('--dump needs --pg-url')

    if args.pg_url:
        from sqlalchemy import create_engine
        from pit.pg_source import forward_tables
        engine = create_engine(args.pg_url)
        with engine.connect() as connection:
            tables = forward_tables(connection)
        if args.dump:
            args.dump.write_text(V.dump(tables))
    else:
        tables = V.load(args.tables_json.read_text())
    calendar, how = _calendar(tables)
    report = V.verify(tables, calendar)
    report['session_check'] = how
    print(json.dumps(report, indent=1, ensure_ascii=False, sort_keys=True))
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
