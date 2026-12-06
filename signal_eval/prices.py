"""Adjusted daily closes for scoring, saved as the run's data snapshot."""
import hashlib

import pandas as pd


def fetch_closes(symbols, start, end):
    """Adjusted closes from Yahoo (yfinance), one column per symbol; missing symbols are absent."""
    import yfinance as yf
    data = yf.download(sorted(set(symbols)), start=str(start), end=str(end), auto_adjust=True,
                       progress=False, group_by='column', threads=False)
    closes = data['Close'] if isinstance(data.columns, pd.MultiIndex) else data[['Close']]
    closes = closes.dropna(axis=1, how='all')
    closes.index = pd.to_datetime(closes.index).date
    closes.index.name = 'date'
    return closes.sort_index()


def save_snapshot(closes, path):
    """Write the closes CSV and return ``sha256:<hex>`` of its bytes."""
    closes.round(6).to_csv(path)
    with open(path, 'rb') as f:
        return 'sha256:' + hashlib.sha256(f.read()).hexdigest()


def load_snapshot(path):
    closes = pd.read_csv(path, index_col='date', parse_dates=['date'])
    closes.index = closes.index.date
    with open(path, 'rb') as f:
        return closes, 'sha256:' + hashlib.sha256(f.read()).hexdigest()
