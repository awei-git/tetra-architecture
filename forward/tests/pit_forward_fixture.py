"""Loads tests/fixtures/pit_forward_tables.json: a small forward database as it would read back
after two prices runs, two macro runs, one nowcast run and one failed nowcast run.

The fixture was produced by the forward collectors' fixture builder (not part of this repository)
over synthetic inputs: synthetic Yahoo-shaped bars for SPY, made-up payroll and nowcast values.
Every run record carries ``rows_v2`` computed from the rows as the writer held them, and the
records are hash-chained with ``pit.ledger.row_hash``.
"""
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

from forward import verify as V
from pit.pit_store import ET
from pit.windows import Session, TradingCalendar

HERE = Path(__file__).resolve().parent
PATH = HERE / 'fixtures' / 'pit_forward_tables.json'
HALF_DAY = date(2024, 11, 29)


def et(d, hh=0, mm=0):
    return datetime.combine(d, time(hh, mm), ET)


def calendar(start, end):
    """Weekday sessions 09:30-16:00 ET (13:00 on HALF_DAY): the calendar the fixture was built on."""
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(Session(d, et(d, 9, 30), et(d, 13 if d == HALF_DAY else 16)))
        d += timedelta(days=1)
    return TradingCalendar(days)


CAL = calendar(date(2026, 10, 20), date(2026, 12, 31))


def raw():
    """{table: [row]} in JSON form (what ``forward.verify.dump`` writes)."""
    return json.loads(PATH.read_text())['tables']


def typed():
    """{table: [row]} with Python types, as ``pit.pg_source.forward_tables`` reads them."""
    errors = []
    out = {name: V.coerce(name, rows, errors) for name, rows in raw().items()}
    assert not errors, errors
    return out
