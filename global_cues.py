"""
global_cues.py
--------------
Daily closes of the global markets that move the Indian open (US indices, US VIX, crude oil, gold, dollar index,
dollar-rupee, US 10-year yield), saved in your own database (market_data.db, table "global_daily").
Yahoo has years of daily history for these, so unlike news and option data they can be studied right away.

Information for research only: no trading rule and no alert uses it.

Run:   python global_cues.py fetch          download and save (the daily 16:00 collection does this by itself)
       python global_cues.py status         what is stored
"""

import argparse
import sqlite3
import warnings

import numpy as np
import pandas as pd

import candle_store

warnings.simplefilter("ignore")

# key -> (Yahoo symbol, what it is)
SYMBOLS = {
    "sp500": ("^GSPC", "S&P 500"),
    "nasdaq": ("^IXIC", "Nasdaq Composite"),
    "usvix": ("^VIX", "US VIX (fear index)"),
    "crude": ("CL=F", "WTI crude oil"),
    "brent": ("BZ=F", "Brent crude oil"),
    "gold": ("GC=F", "Gold"),
    "dxy": ("DX-Y.NYB", "US dollar index"),
    "usdinr": ("INR=X", "US dollar in rupees"),
    "us10y": ("^TNX", "US 10-year yield (%)"),
}
CHANGE_ZERO = ("usvix", "us10y")            # levels / point changes are used for these, a % change for the others


def fetch_history(period: str = "3y") -> dict:
    """{key: Series of daily closes (index = date)}; a symbol that fails is left out."""
    import yfinance as yf
    out = {}
    for key, (symbol, _) in SYMBOLS.items():
        try:
            df = yf.download(symbol, period=period, interval="1d", progress=False, auto_adjust=False)
            if df is None or df.empty:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            s = df["Close"].dropna()
            s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
            if len(s):
                out[key] = s
        except Exception:
            continue
    return out


def save(con: sqlite3.Connection, series: dict) -> int:
    rows = [(key, d.strftime("%Y-%m-%d"), float(v)) for key, s in series.items() for d, v in s.items()]
    with con:
        con.executemany("INSERT OR REPLACE INTO global_daily VALUES (?,?,?)", rows)
    return len(rows)


def collect(con: sqlite3.Connection) -> str:
    series = fetch_history()
    if not series:
        return "global cues: not available right now"
    n = save(con, series)
    missing = [k for k in SYMBOLS if k not in series]
    return f"global cues: saved {n} daily values for {len(series)} of {len(SYMBOLS)} markets" + (
        f" (missing: {', '.join(missing)})" if missing else "")


def load(path: str = candle_store.DB_FILE) -> dict:
    """{key: Series of daily closes} from the saved table. Empty dict when nothing is saved."""
    con = candle_store.connect(path)
    try:
        df = pd.read_sql_query("SELECT sym, day, close FROM global_daily ORDER BY sym, day", con)
    finally:
        con.close()
    return {sym: pd.Series(g["close"].values, index=pd.to_datetime(g["day"])) for sym, g in df.groupby("sym")}


def features_for_days(series: dict, days) -> pd.DataFrame:
    """
    One row per Indian trading day. Every value comes from the last global close dated BEFORE that day (a US close of
    Thursday is known on Friday morning in India), so nothing from the future is used.
    Columns g_<key>: % change of that close against the close before it (usvix: the level, us10y: the point change).
    """
    days = pd.DatetimeIndex(pd.to_datetime(list(days))).normalize().astype("datetime64[ns]")
    left = pd.DataFrame({"day": days}).sort_values("day")
    out = pd.DataFrame(index=days)
    for key, s in series.items():
        s = s.dropna().sort_index()
        if len(s) < 3:
            continue
        if key == "usvix":
            val = s
        elif key == "us10y":
            val = s.diff()
        else:
            val = s.pct_change() * 100
        right = pd.DataFrame({"day": pd.DatetimeIndex(s.index).astype("datetime64[ns]"), "v": val.values}).dropna().sort_values("day")
        merged = pd.merge_asof(left, right, on="day", allow_exact_matches=False)     # strictly earlier dates
        out[f"g_{key}"] = merged["v"].values
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["fetch", "status"])
    ap.add_argument("--db", default=candle_store.DB_FILE)
    a = ap.parse_args()
    con = candle_store.connect(a.db)
    if a.action == "fetch":
        print(collect(con))
    for key, (symbol, name) in SYMBOLS.items():
        r = con.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM global_daily WHERE sym=?", (key,)).fetchone()
        print(f"  {key:<8}{name:<26}{symbol:<10}{r[0]:>5} days  {r[1] or '-'} -> {r[2] or '-'}")
    con.close()


if __name__ == "__main__":
    main()
