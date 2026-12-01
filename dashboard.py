"""
dashboard.py
------------
Live chart + live candle analysis in your browser.

Run:
    pip install flask pandas yfinance
    python dashboard.py
It opens  http://127.0.0.1:5000  in your browser.

Options:
    python dashboard.py --port 5050
    python dashboard.py --no-browser

The chart uses TradingView "Lightweight Charts" (free library, loaded from the internet
by your browser, so you need internet on the computer).
"""

import argparse
import json
import os
import threading
import time
import webbrowser
from datetime import datetime, timedelta

import pandas as pd
from flask import Flask, Response, jsonify, request

import candle_journal as journal
import candle_memory
import telegram_notify as tg
from candle_patterns import PATTERN_INFO
from data_sources import (IST, INTERVAL_MINUTES, angel_futures, angel_option_contracts, angel_too_fast, drop_forming_candle,
                          fetch_angel_future, fetch_angel_index_price, fetch_angel_option, fetch_angel_option_oi, get_candles, option_lot_size)
import data_sources
from option_pricer import build_option_levels, get_vix_daily, is_holiday
from candle_analysis import closest_setup, live_analysis, near_miss, rejected_setups
import candle_chain
import candle_context
import news_feed
import risk_limits
import candle_store
from candle_signals import compute_features, TRADE_START_MIN, TRADE_END_MIN, EXPIRY_CUTOFF_MIN
from live_monitor import market_is_open
from trade_plan import build_trade_plan

tg.load_env_file()                        # optional .env file with the Telegram settings (never uploaded to Git)

app = Flask(__name__)

IST_OFFSET_SECONDS = 5 * 3600 + 30 * 60   # chart shows UTC, so we shift times to IST
MARKER_CANDLES = 200                      # show pattern arrows only on the last 200 candles
MARKER_TEXT_CANDLES = 40                  # show pattern names only on the last 40 candles
ANGEL_KEYS = ("ANGEL_API_KEY", "ANGEL_CLIENT_ID", "ANGEL_PIN", "ANGEL_TOTP_SECRET")


def default_source() -> str:
    """Angel One (live data, real option prices) when its four values are in .env, else Yahoo."""
    return "angel" if all(os.environ.get(k) for k in ANGEL_KEYS) else "yahoo"


JOIN_WAIT_SECONDS = 4.0                   # how long a page poll waits for a fresh build before showing the last copy
SERVE_STALE_SECONDS = 600                 # the last copy may be shown for this long while a fresh one is built
STALE_SECONDS = 300                       # if the data source fails, show the last good data for up to 5 minutes
CACHE_SECONDS = 10                        # do not call the data source more than every 10s
_cache = {}
SERVER_TOKEN = str(time.time())           # new value every time the server restarts (page auto-refresh)


def pretty(name: str) -> str:
    return name.replace("_", " ").title()


def chart_time(ts) -> int:
    return int(ts.timestamp()) + IST_OFFSET_SECONDS


_inflight = {}
_inflight_guard = threading.Lock()


def _spawn_once(key, fn, background: bool = False):
    """
    Run fn() in a background thread, but only ONE thread per key at a time (a second call returns the
    thread that is already running). background=True makes its Angel One calls low priority.
    """
    with _inflight_guard:
        running = _inflight.get(key)
        if running is not None and running.is_alive():
            return running

        def work():
            try:
                if background:
                    with data_sources.background_requests():
                        fn()
                else:
                    fn()
            except Exception as error:
                print(f"[background] {key}: {error}")
            finally:
                with _inflight_guard:
                    _inflight.pop(key, None)

        thread = threading.Thread(target=work, name=f"refresh-{key[0]}", daemon=True)
        _inflight[key] = thread
        thread.start()
        return thread


_future_cache = {}
FUTURE_CACHE_SECONDS = 60
FUTURE_STALE_SECONDS = 600    # an older copy may be shown while a fresh one is fetched in the background
FUTURE_DAYS = 6               # enough candles for the 20-candle volume average


def _fetch_futures(index: str, interval: str):
    try:
        contract = angel_futures(index)[0]
        now = datetime.now(IST)
        df = fetch_angel_future(index, interval, now - timedelta(days=FUTURE_DAYS), now, contract)
    except Exception as error:
        print(f"[futures] volume not available: {error}")
        df = None
    _future_cache[(index, interval)] = (time.time(), df)
    return df


def _live_futures(index: str, interval: str):
    """
    Recent candles of the nearest index future (real volume), only with Angel One. Cached for a minute;
    after that the old copy is used at once while a fresh one is fetched in the background (only the very
    first fetch waits). Returns None when it cannot be fetched: the VWAP then falls back to the day's average price.
    """
    key = (index, interval)
    cached = _future_cache.get(key)
    age = time.time() - cached[0] if cached else None
    if cached and age < FUTURE_CACHE_SECONDS:
        return cached[1]
    if cached and cached[1] is not None and age < FUTURE_STALE_SECONDS:
        _spawn_once(("futures", key), lambda: _fetch_futures(index, interval), background=True)
        return cached[1]
    return _fetch_futures(index, interval)


_chain_cache = {}
CHAIN_CACHE_SECONDS = 120


def _option_chain(source: str, index: str, spot: float):
    """
    Open-interest facts for the card. With Angel One: the CURRENT OI of the contracts around the index
    level (one read-only request, cached for a minute), compared with the last saved session. Otherwise,
    or if that fails: the last saved day (python candle_store.py backfill-options). None when nothing exists.
    The card never makes the page wait: the live numbers are fetched in the background, and until they
    arrive the old copy (or, the very first time, the last saved day) is shown.
    """
    key = (source, index)
    cached = _chain_cache.get(key)
    if cached and time.time() - cached[0] < CHAIN_CACHE_SECONDS:
        return cached[1]
    if source != "angel":
        return _chain_compute(source, index, spot)
    _spawn_once(("chain", key), lambda: _chain_compute(source, index, spot), background=True)
    if cached:
        return cached[1]
    return _chain_compute(source, index, spot, live=False, store=False)


def _chain_compute(source: str, index: str, spot: float, live: bool = True, store: bool = True):
    key = (source, index)
    result = None
    try:
        saved = candle_store.load_option_chain(index)
    except Exception as error:
        print(f"[chain] saved data not readable: {error}")
        saved = None
    if source == "angel" and live:
        try:
            contracts = angel_option_contracts(index, spot)
            oi, traded = fetch_angel_option_oi(contracts)
            current = {(c["strike"], c["side"]): oi[c["token"]] for c in contracts if c["token"] in oi}
            expiry = contracts[0]["expiry"].isoformat()
            before = candle_chain.previous_session(saved, expiry, datetime.now(IST).date()) if saved is not None else {}
            result = candle_chain.summarize(current, before, spot, expiry, "live", traded or "now")
        except Exception as error:
            print(f"[chain] live open interest not available: {error}")
    if result is None and saved is not None:
        snap = candle_chain.saved_snapshot(saved)
        if snap:
            expiry, current, before, day = snap
            result = candle_chain.summarize(current, before, spot, expiry, "saved", day)
    if store:
        _chain_cache[key] = (time.time(), result)
    return result


def build_payload(source: str, index: str, interval: str) -> dict:
    started = time.time()
    full = get_candles(source, index, interval, include_forming=True)
    t_candles = time.time() - started
    finished = drop_forming_candle(full, interval)
    if len(finished) < 5:
        raise RuntimeError("Not enough finished candles yet. Try again in a few minutes.")

    interval_min = INTERVAL_MINUTES[interval]
    t_mark = time.time()
    fut = _live_futures(index, interval) if source == "angel" else None
    t_futures = time.time() - t_mark
    t_mark = time.time()
    vix_daily = get_vix_daily()
    t_vix = time.time() - t_mark
    analysed = compute_features(finished, index, interval_min, vix_daily, fut)
    pattern_cols = list(PATTERN_INFO.keys())

    # --- candles for the chart (includes the running candle) ---
    candles = [
        {"time": chart_time(ts), "open": float(r.open), "high": float(r.high),
         "low": float(r.low), "close": float(r.close)}
        for ts, r in full.iterrows()
    ]

    # --- indicator lines on the chart: VWAP (one piece per day, it restarts every morning) and the two EMAs ---
    lines = {"ema9": [], "ema21": [], "vwap": []}
    vwap_day, vwap_points = None, None
    for ts, r in analysed.iterrows():
        t = chart_time(ts)
        if pd.notna(r["ema9"]):
            lines["ema9"].append({"time": t, "value": round(float(r["ema9"]), 2)})
        if pd.notna(r["ema21"]):
            lines["ema21"].append({"time": t, "value": round(float(r["ema21"]), 2)})
        if pd.notna(r["vwap"]):
            if ts.date() != vwap_day:
                vwap_day, vwap_points = ts.date(), []
                lines["vwap"].append(vwap_points)
            vwap_points.append({"time": t, "value": round(float(r["vwap"]), 2)})

    # --- zones where the rules say no (first 15 min / after 3 pm, expiry-day afternoon), day open, sub-panel series ---
    zones = []
    for ts, r in analysed.iterrows():
        if bool(r["is_expiry"]) and r["start_min"] >= EXPIRY_CUTOFF_MIN:
            zones.append({"time": chart_time(ts), "kind": "expiry"})
        elif r["start_min"] < TRADE_START_MIN or r["start_min"] + interval_min > TRADE_END_MIN:
            zones.append({"time": chart_time(ts), "kind": "time"})

    def _col(series, digits=2):
        return [{"time": chart_time(t), "value": round(float(v), digits)} for t, v in series.items() if pd.notna(v)]

    panels = {"adx": _col(analysed["adx"], 1), "vix": _col(analysed["vix_prev"], 2), "volx": _col(analysed["vol_ratio"], 2),
              "oi_pcr": [], "oi_flow": []}
    try:                                  # open interest panels use the SAVED option history only (no rule uses them)
        saved_oi = candle_store.load_option_chain(index)
        if len(saved_oi):
            oi = candle_chain.oi_features(saved_oi, analysed.index, interval_min)
            panels["oi_pcr"] = _col(oi["oi_pcr"], 2)
            panels["oi_flow"] = _col(oi["oi_flow"] * 100, 2)
    except Exception as error:
        print(f"[chart] open interest panels not available: {error}")
    close_all = analysed["close"]
    panels["rsi"] = _col(candle_context.rsi(close_all), 1)
    m = candle_context.macd(close_all)
    panels["macd"], panels["macd_signal"], panels["macd_hist"] = _col(m["macd"], 2), _col(m["signal"], 2), _col(m["hist"], 2)
    last_day = analysed["day"].iloc[-1]
    day_rows = analysed[analysed["day"] == last_day]
    levels = {k: (None if pd.isna(analysed.iloc[-1][k]) else round(float(analysed.iloc[-1][k]), 2))
              for k in ("pdh", "pdl", "pdc", "or_high", "or_low", "swing_high", "swing_low", "gap_pct")}
    levels["day_open"] = round(float(day_rows["open"].iloc[0]), 2)
    pivots = (candle_context.pivot_levels(levels["pdh"], levels["pdl"], levels["pdc"])
              if all(levels.get(k) is not None for k in ("pdh", "pdl", "pdc")) else None)
    try:                                                # plain information about the bigger picture; no rule uses it
        market_context = candle_context.market_context(_daily_history(index, full), last_day, float(full["close"].iloc[-1]),
                                                       vix_daily if vix_daily is not None else candle_store.load_vix())
    except Exception as error:
        print(f"[context] {error}")
        market_context = None

    # --- arrows on the chart + list of recent patterns ---
    markers, recent = [], []
    for ts, row in analysed.iterrows():
        found = [p for p in pattern_cols if bool(row[p])]
        if not found:
            continue
        leans = PATTERN_INFO[found[0]]["leans"]
        recent.append({
            "time": ts.strftime("%d %b %H:%M"),
            "patterns": [pretty(p) for p in found],
            "leans": leans,
        })
        if ts >= analysed.index[-MARKER_CANDLES:][0]:
            if leans == "CE":
                position, shape, color = "belowBar", "arrowUp", "#2bd4b4"
            elif leans == "PE":
                position, shape, color = "aboveBar", "arrowDown", "#ff7a70"
            else:
                position, shape, color = "aboveBar", "circle", "#9aa0a6"
            show_text = ts >= analysed.index[-MARKER_TEXT_CANDLES:][0]
            markers.append({"time": chart_time(ts), "position": position, "shape": shape,
                            "color": color,
                            "text": " + ".join(pretty(p) for p in found) if show_text else ""})

    # --- latest finished candle ---
    last_ts = analysed.index[-1]
    last = analysed.iloc[-1]
    found_now = []
    for name in pattern_cols:
        if bool(last[name]):
            info = PATTERN_INFO[name]
            found_now.append({"name": pretty(name), "leans": info["leans"],
                              "meaning": info["meaning"], "needs": info["needs"]})

    colour = "GREEN" if last["green"] else "RED" if last["red"] else "FLAT"
    if found_now:
        first = found_now[0]
        if first["leans"] == "WAIT":
            summary = (f"{first['name']} found. The market is confused. "
                       "Best action: wait for the next candle.")
        else:
            summary = (f"{first['name']} found. It leans towards {first['leans']}. "
                       "But this is only one candle. Wait until support / resistance and "
                       "volume also agree before thinking about a trade.")
    else:
        summary = "No clear pattern on the last finished candle. Best action: wait."

    now = datetime.now(IST)
    market_open = market_is_open(now)
    newest = full.index[-1]
    lag_min = max(0.0, (now - newest).total_seconds() / 60)
    delayed = market_open and lag_min > INTERVAL_MINUTES[interval] + 3
    current_price = float(full["close"].iloc[-1])
    plan = build_trade_plan(analysed, index, interval_min, current_price)
    try:
        analysis = live_analysis(plan, last_ts, interval_min, market_open, last)
        analysis["rejected"] = rejected_setups(analysed, index, interval_min)
        analysis["closest"] = closest_setup(analysed, index, interval_min)
    except Exception as error:                          # the explanation must never break the dashboard
        print(f"[analysis] problem: {error}")
        analysis = None

    t_mark = time.time()
    try:
        chain = _option_chain(source, index, current_price)
    except Exception as error:                          # a side card must never break the dashboard
        print(f"[chain] problem: {error}")
        chain = None
    t_chain = time.time() - t_mark

    try:
        news = _news_payload()
    except Exception as error:                          # news must never break the dashboard
        print(f"[news] {error}")
        news = None

    try:
        open_ideas = journal.open_ideas()
    except Exception as error:                          # advice must never break the dashboard
        print(f"[stop advice] {error}")
        open_ideas = []

    risk_cfg = risk_limits.settings()
    for it in open_ideas:                                # display-only: rupees per lot at the FIRST stop, and the lots that fit
        try:
            adv = it["advice"]
            if adv.get("buy_option") is not None and adv.get("first_stop_option") is not None:
                loss_unit = round(float(adv["buy_option"]) - float(adv["first_stop_option"]), 2)
                size = option_lot_size(it["index"].lower())
                it["lot"] = risk_limits.per_lot(loss_unit, 0.0, size)
                it["sizing"] = risk_limits.position_size(risk_cfg, loss_unit, size)
        except Exception as error:
            print(f"[lot size] {error}")
    try:
        risk = risk_limits.day_status(journal.today_stats(now.date()), risk_cfg)
    except Exception as error:
        print(f"[risk] could not read today's numbers: {error}")
        risk = None

    # Convert index levels into OPTION price levels (what you actually buy / sell)
    if plan["signal"] != "NONE":
        live_price, live_expiry = None, None
        if source == "angel":
            try:
                live = fetch_angel_option(index, plan["strike"], plan["signal"])
                live_price, live_expiry = live["ltp"], live["expiry"]
            except Exception as error:
                print(f"[option price] could not get live option price: {error}")
        try:
            plan["option_levels"] = build_option_levels(
                index, plan["signal"], plan["strike"], current_price,
                plan["entry"], plan["stop"], plan["target"],
                now=now, live_price=live_price, expiry=live_expiry)
        except Exception as error:
            print(f"[option price] could not calculate option levels: {error}")
        try:                                              # display-only: rupees per lot, and how many lots fit your risk (if set in .env)
            o = plan.get("option_levels")
            lot_size = option_lot_size(index) if o else None
            plan["lot"] = risk_limits.per_lot(o.get("loss_per_unit"), o.get("profit_per_unit"), lot_size) if o else None
            plan["sizing"] = risk_limits.position_size(risk_cfg, o.get("loss_per_unit"), lot_size) if o else None
        except Exception as error:
            print(f"[risk] per-lot numbers not available: {error}")

    # Automatic history: save every idea of today (even ones that already vanished from the card),
    # then check how earlier ideas ended. Finished ideas also go into the memory.
    def option_levels_for(idea: dict):
        """Option prices to save with a NEW idea, so they never have to be guessed later."""
        if (plan["signal"] != "NONE" and plan.get("option_levels")
                and plan.get("decision_time") == idea.get("decision_time")):
            # this is the idea on screen right now: save the price as it is at this moment
            saved = dict(plan["option_levels"])
            live_now = saved.get("price_source") == "live" and market_open and not delayed
            saved["captured"] = "live" if live_now else "estimate_now"
            saved["captured_at"] = now.isoformat(timespec="seconds")
            return saved
        # an idea found after the fact (it appeared while nobody was looking): best estimate
        return _estimate_option_levels(
            index, interval, idea["option"], idea["signal"], idea["signal_time"],
            idea["entry"], idea["stop"], idea["target"], (idea.get("context") or {}).get("vix"))

    def should_alert(idea: dict) -> bool:
        """
        Telegram alert only for the idea that is on screen right now, while the market is open.
        Ideas found after the fact are stale, so they are saved but not sent. Old data (free Yahoo
        is always about 15 minutes late) still sends the alert, marked DELAYED DATA, unless
        TELEGRAM_ALLOW_DELAYED=0.
        """
        if not tg.is_configured() or not market_open:
            return False
        if not _alert_allowed(index, interval):
            return False                                 # looking at another market in the page never sends an alert
        if plan["signal"] == "NONE" or plan.get("decision_time") != idea.get("decision_time"):
            return False
        return (not delayed) or tg.allow_delayed()

    def on_new_idea(idea: dict, levels, memory) -> None:
        tg.send_async(tg.format_idea(
            plan if plan.get("decision_time") == idea.get("decision_time") else idea,
            levels, memory, setup=journal.setup_line(idea.get("context") or {}),
            index=index, interval=interval, status=plan.get("status", ""),
            delayed_min=round(lag_min) if delayed else None))

    def on_finished(info: dict) -> None:
        tg.send_async(tg.format_result(info))

    try:
        journal.scan_today(analysed, index, interval, interval_min, now.date(),
                           now.isoformat(timespec="seconds"), option_levels_for,
                           should_alert, on_new_idea,
                           (lambda stats: risk_limits.check(stats, risk_cfg)) if risk_limits.limits_on(risk_cfg) else None)
        journal.update_results(analysed, index, interval_min, on_finished, _send_trail_alert)
        journal_summary = journal.summary()
    except Exception as error:
        print(f"[journal] problem: {error}")
        journal_summary = None
    try:                                                # heads-up for a setup that was one check short of an idea
        if (plan["signal"] == "NONE" and tg.is_configured() and market_open and _alert_allowed(index, interval)
                and ((not delayed) or tg.allow_delayed())):
            miss = near_miss(analysed, index, interval_min)
            if miss and miss["time"] == last_ts.strftime("%d %b %H:%M"):
                _near_miss_alert(index, interval, miss, now.date())
    except Exception as error:                          # a heads-up problem must never break the dashboard
        print(f"[near miss] {error}")
    return {
        "index": index.upper(),
        "interval": interval,
        "source": source,
        "updated": now.strftime("%H:%M:%S"),
        "market_open": market_open,
        "newest_candle": newest.strftime("%H:%M"),
        "data_lag_min": round(lag_min),
        "delayed": delayed,
        "learning_only": (not market_open) or delayed,
        "plan": plan,
        "analysis": analysis,
        "chain": chain,
        "open_ideas": open_ideas,
        "news": news,
        "timing": {"candles": round(t_candles, 2), "futures": round(t_futures, 2),
                   "vix": round(t_vix, 2), "chain": round(t_chain, 2), "total": round(time.time() - started, 2),
                   "angel": dict(data_sources.angel_stats, recent=list(data_sources.angel_recent[-14:]))},
        "risk": risk,
        "journal": journal_summary,
        "last_price": current_price,
        "prev_price": float(full["close"].iloc[-2]) if len(full) > 1 else None,
        "candle_running": market_open and len(full) > len(finished),     # after the close the dropped candle is just the closing print
        "candles": candles,
        "lines": lines,
        "levels": levels,
        "pivots": pivots,
        "context": market_context,
        "zones": zones,
        "panels": panels,
        "markers": markers,
        "latest": {
            "time": last_ts.strftime("%d %b %H:%M"),
            "open": float(last["open"]), "high": float(last["high"]),
            "low": float(last["low"]), "close": float(last["close"]),
            "colour": colour,
            "trend_before": last["prior_trend"],
            "patterns": found_now,
        },
        "summary": summary,
        "recent": list(reversed(recent))[:8],
    }


NEAR_MISS_FILE = "near_miss_sent.json"
_near_miss_lock = threading.Lock()


def _near_miss_alert(index: str, interval: str, info: dict, today, send=None) -> bool:
    """
    Send the "watch only" heads-up for a setup that was one check short of an idea, at most once per candle and at most
    NEAR_MISS_MAX per day (default 6, NEAR_MISS_ALERTS=0 turns it off). The candle is written down BEFORE sending, so a
    restart never repeats it. Returns True when a message was sent.
    """
    if os.environ.get("NEAR_MISS_ALERTS", "1").strip() == "0":
        return False
    limit = int(os.environ.get("NEAR_MISS_MAX", "6") or 6)
    key = f"{index}|{interval}|{info['time']}"
    day = today.isoformat()
    with _near_miss_lock:
        try:
            with open(NEAR_MISS_FILE, encoding="utf-8") as fh:
                sent = json.load(fh)
        except (OSError, ValueError):
            sent = {}
        sent = {k: v for k, v in sent.items() if v == day}      # only today matters
        if key in sent or len(sent) >= limit:
            return False
        sent[key] = day
        with open(NEAR_MISS_FILE, "w", encoding="utf-8") as fh:
            json.dump(sent, fh)
    (send or tg.send_async)(tg.format_near_miss({**info, "index": index, "interval": interval}))
    return True


_build_locks = {}
_build_locks_guard = threading.Lock()


def _fresh_payload(source: str, index: str, interval: str) -> dict:
    """
    The data for one market. Only ONE build per market runs at a time: requests that arrive while it
    is running wait for it and then use its result, so several tabs or the alert loop never repeat
    the same data-source calls (Angel One refuses too many requests).
    """
    key = (source, index, interval)
    with _build_locks_guard:
        lock = _build_locks.setdefault(key, threading.Lock())
    with lock:
        cached = _cache.get(key)
        if cached and time.time() - cached[0] < CACHE_SECONDS:
            return cached[1]
        payload = build_payload(source, index, interval)
        _cache[key] = (time.time(), payload)
        return payload


@app.route("/api/data")
def api_data():
    source = request.args.get("source", default_source())
    index = request.args.get("index", "nifty")
    interval = request.args.get("interval", "5m")

    if source not in ("yahoo", "angel") or index not in ("nifty", "sensex") \
            or interval not in INTERVAL_MINUTES:
        return jsonify({"error": "Invalid options."}), 400

    key = (source, index, interval)
    cached = _cache.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return jsonify(cached[1])

    # A routine poll never waits long: if the fresh build is not ready in a few seconds (Angel One calls are
    # queued), the last copy is shown at once and the next poll gets the new one. The Refresh button and a
    # change of market (?fresh=1) always wait for fresh numbers.
    if cached and request.args.get("fresh") != "1" and time.time() - cached[0] < SERVE_STALE_SECONDS:
        worker = _spawn_once(("payload", key), lambda: _fresh_payload(source, index, interval))
        worker.join(JOIN_WAIT_SECONDS)
        newest = _cache.get(key)
        if newest and newest[0] > cached[0]:
            return jsonify(newest[1])
        return jsonify({**cached[1], "refreshing": True})

    try:
        payload = _fresh_payload(source, index, interval)
    except Exception as error:
        busy = angel_too_fast(error=error)
        if cached and time.time() - cached[0] < STALE_SECONDS:
            # keep showing the last good numbers instead of an error box; the next refresh tries again
            return jsonify({**cached[1], "stale": True})
        if busy:
            return jsonify({"error": "Angel One is busy (too many requests). "
                                     "Waiting a few seconds and trying again automatically."}), 502
        return jsonify({"error": str(error)}), 502

    return jsonify(payload)


def _estimate_option_levels(index: str, interval: str, option: str, side: str, signal_time: str,
                            entry: float, stop: float, target: float, vix):
    """
    ESTIMATED option prices (buy / stop loss / target) as they would have been when an idea was made,
    worked out from the index levels and the India VIX saved with the idea (vix in %, e.g. 15.6).
    Returns None if anything is missing.
    """
    try:
        strike = int(str(option).split()[1])
        minutes = INTERVAL_MINUTES[interval]
        # the idea is known when the confirmation candle (the one after the signal candle) closes
        when = datetime.fromisoformat(signal_time) + timedelta(minutes=2 * minutes)
        levels = build_option_levels(
            index.lower(), side, strike, entry, entry, stop, target,
            now=when, sigma_override=(vix / 100.0) if vix else None)
        levels["captured"] = "estimate_at_decision"
        return levels
    except Exception as error:
        print(f"[option price estimate] {error}")
        return None


def _history_option_levels(item: dict):
    """Option prices for a past idea: the ones saved when it was made, else an estimate."""
    if item.get("option_levels"):
        return item["option_levels"]
    return _estimate_option_levels(item["index"], item["interval"], item["option"], item["side"],
                                   item["sort"], item["entry"], item["stop"], item["target"],
                                   item.get("vix"))


@app.route("/api/history")
def api_history():
    data = journal.history(limit=150)
    for item in data["items"]:
        item["option_levels"] = _history_option_levels(item)
    data["lessons"] = candle_memory.lessons()
    data["lot_sizes"] = {name.upper(): option_lot_size(name) for name in ("nifty", "sensex")}     # for the rupees-per-lot lines
    return jsonify(data)


@app.route("/api/version")
def api_version():
    """The page checks this. When it changes, the server was restarted after a code change."""
    response = jsonify({"token": SERVER_TOKEN})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/snapshot")
def api_snapshot():
    snap = journal.load_snapshot(request.args.get("key", ""))
    if snap is None:
        return jsonify({"error": "No chart saved yet. It is saved when the idea finishes."}), 404
    return jsonify(snap)


@app.route("/")
def home():
    return Response(PAGE, mimetype="text/html")


# ---------------------------------------------------------------------------
# Telegram alerts: a background loop that watches the markets, so an idea is found (and alerted)
# even when no browser tab is open. The alert itself is sent from inside build_payload(), which is
# also what a browser tab calls, so a new idea is alerted ONCE, whoever finds it first.
# ---------------------------------------------------------------------------
ALERT_POLL_SECONDS = 30


def _alert_markets() -> list:
    """The (index, interval) pairs to watch, from ALERT_MARKETS (default nifty:5m,sensex:5m)."""
    found = []
    for part in os.environ.get("ALERT_MARKETS", "nifty:5m,sensex:5m").split(","):
        index, _, interval = part.strip().lower().partition(":")
        if index in ("nifty", "sensex") and interval in INTERVAL_MINUTES and (index, interval) not in found:
            found.append((index, interval))
    return found or [("nifty", "5m"), ("sensex", "5m")]


ALERT_CANDLE_GRACE_SECONDS = 10       # after the close, one look this long after 3:30 pm is enough
_waiting_seen = {}                    # market -> (time, {"latest": {"time": newest finished candle}}) of the last results check


def _send_result_alert(info: dict) -> None:
    tg.send_async(tg.format_result(info))


def _send_trail_alert(info: dict) -> None:
    """Telegram advice to move the stop up (trailing stop). The journal calls it when the stop rose, only for alerted ideas."""
    if tg.is_configured():
        tg.send_async(tg.format_trail(info))


def _update_waiting_ideas(source: str, watched: set, now: datetime) -> int:
    """
    Check the result of saved ideas whose market is NOT one the alert loop watches and that nobody has open
    in the page (for example a 15-minute idea found while someone looked at 15 minutes). Without this such an
    idea would stay "waiting" until its market is looked at again. It only fetches candles and settles ideas
    that are already saved: it never makes a new idea and never sends a new-idea alert (the result alert goes
    out only for an idea that had a new-idea alert). Once per candle per market, with low priority in the
    Angel One queue. Returns how many markets were updated.
    """
    done = 0
    for index, interval in sorted(journal.waiting_markets()):
        interval_min = INTERVAL_MINUTES.get(interval)
        if interval_min is None or (index, interval) in watched:
            continue                                        # watched markets are settled by their normal build
        if now.hour * 60 + now.minute < 9 * 60 + 15 + interval_min:
            continue                                        # before the first candle of the day has closed
        key = (source, index, interval)
        for seen in (_cache.get(key), _waiting_seen.get(key)):
            if seen and _candle_already_seen(seen, interval_min, now):
                break                                       # already settled with the candle that just closed
        else:
            try:
                finished = drop_forming_candle(get_candles(source, index, interval, include_forming=True), interval)
                if len(finished) < 5:
                    continue
                features = compute_features(finished, index, interval_min, get_vix_daily(), None)
                journal.update_results(features, index, interval_min, _send_result_alert, _send_trail_alert)
                _waiting_seen[key] = (time.time(), {"latest": {"time": finished.index[-1].strftime("%d %b %H:%M")}})
                done += 1
            except Exception as error:
                print(f"[waiting ideas] {index} {interval}: {error}")
    return done


def _candle_already_seen(cached, interval_min: int, now: datetime) -> bool:
    """
    True when the cached build (built_at, payload) already includes the candle that closed most recently.
    The alert loop needs a market only once per candle (an idea can only appear when a candle closes), which
    keeps its Angel One calls few: Angel One refuses requests when there are many. If the data source is
    late with the new candle, the answer stays False and the next tick looks again.
    """
    built_at, payload = cached
    close = now.replace(hour=15, minute=30, second=0, microsecond=0)
    if now >= close:
        return built_at >= close.timestamp() + ALERT_CANDLE_GRACE_SECONDS      # after the close one look is enough
    boundary = now.replace(minute=(now.minute // interval_min) * interval_min if interval_min < 60 else 0,
                           second=0, microsecond=0)
    if built_at < boundary.timestamp():
        return False                                                           # built before this candle closed
    expected = (boundary - timedelta(minutes=interval_min)).strftime("%d %b %H:%M")
    return (payload.get("latest") or {}).get("time") == expected


def _alert_allowed(index: str, interval: str) -> bool:
    """New-idea alerts are sent only for the markets you chose (ALERT_MARKETS, default nifty:5m,sensex:5m)."""
    return (index, interval) in _alert_markets()


def _alert_tick(source: str = None, markets: list = None) -> int:
    """
    One look at every watched market. Runs only on weekdays from 9:10 to 16:00 IST (the last
    half hour after the close is for late results). Returns how many markets were checked.
    """
    source = source or os.environ.get("ALERT_SOURCE", default_source()).strip().lower()
    now = datetime.now(IST)
    minutes = now.hour * 60 + now.minute
    if now.weekday() >= 5 or is_holiday(now.date()) or not (9 * 60 + 10 <= minutes <= 16 * 60):
        return 0
    checked = 0
    for index, interval in (markets or _alert_markets()):
        key = (source, index, interval)
        cached = _cache.get(key)
        if cached and time.time() - cached[0] < CACHE_SECONDS:
            continue                                   # a browser tab just looked at it
        if cached and _candle_already_seen(cached, INTERVAL_MINUTES[interval], now):
            continue                                   # nothing new can have happened since the last candle closed
        try:
            _fresh_payload(source, index, interval)
            checked += 1
        except Exception as error:
            print(f"[alerts] {index} {interval}: {error}")
    try:                                                   # settle ideas of markets nobody is looking at
        _update_waiting_ideas(source, set(markets or _alert_markets()), now)
    except Exception as error:
        print(f"[waiting ideas] {error}")
    return checked


def _alert_loop() -> None:
    with data_sources.background_requests():              # this thread's Angel One calls wait for page requests
        while True:
            try:
                _alert_tick()
            except Exception as error:
                print(f"[alerts] problem: {error}")
            time.sleep(ALERT_POLL_SECONDS)


LIVE_TARGET_SECONDS = 15              # how often the live option price of a running idea is compared with its target price


def _live_target_tick(price_of=None, now: datetime = None, index_of=None) -> int:
    """
    For every alerted idea that is waiting for its first candle or running, compare the LIVE prices with its levels and send
    ONE message right away (the candle-close result still follows): "target price reached" or "stop loss price reached".
    Two checks, either one is enough: the live OPTION price against the saved option target / stop loss price, and the live
    INDEX level against the idea's index target / stop (the option prices are estimates and can be off). Weekdays 9:15-15:30
    only. A failed price read is skipped until the next look. Returns how many messages were sent.
    """
    now = now or datetime.now(IST)
    minutes = now.hour * 60 + now.minute
    if now.weekday() >= 5 or is_holiday(now.date()) or not (9 * 60 + 15 <= minutes <= 15 * 60 + 30):
        return 0
    price_of = price_of or (lambda idea: fetch_angel_option(idea["index"], idea["strike"], idea["side"])["ltp"])
    index_of = index_of or (lambda idea: fetch_angel_index_price(idea["index"]))
    sent = 0
    for idea in journal.live_watch():
        option_price = index_price = None
        try:
            option_price = float(price_of(idea))
        except Exception as error:
            print(f"[live target] {idea['option']}: no live option price ({error})")
        try:
            index_price = float(index_of(idea))
        except Exception as error:
            print(f"[live target] {idea['option']}: no live index price ({error})")
        up = idea["side"] == "CE"                                    # a call gains when the index rises, a put when it falls
        target_hit = ((option_price is not None and option_price >= idea["target_price"])
                      or (index_price is not None and idea.get("index_target") is not None
                          and (index_price >= idea["index_target"] if up else index_price <= idea["index_target"])))
        stop_hit = ((option_price is not None and idea.get("stop_price") is not None and option_price <= idea["stop_price"])
                    or (index_price is not None and idea.get("index_stop") is not None
                        and (index_price <= idea["index_stop"] if up else index_price >= idea["index_stop"])))
        info = {"option": idea["option"], "price": option_price, "index": idea["index"], "index_price": index_price,
                "target_price": idea["target_price"], "stop_price": idea.get("stop_price"),
                "index_target": idea.get("index_target"), "index_stop": idea.get("index_stop")}
        if target_hit and journal.mark_live_target(idea["key"]):          # marked BEFORE sending
            tg.send_async(tg.format_live_target(info))
            sent += 1
        elif stop_hit and journal.mark_live_target(idea["key"], journal.LIVE_STOP_FLAG):
            tg.send_async(tg.format_live_stop(info))
            sent += 1
    return sent


def _live_target_loop() -> None:
    with data_sources.background_requests():
        while True:
            try:
                _live_target_tick()
            except Exception as error:
                print(f"[live target] problem: {error}")
            time.sleep(LIVE_TARGET_SECONDS)


def start_live_target_loop() -> threading.Thread:
    thread = threading.Thread(target=_live_target_loop, name="live-target-loop", daemon=True)
    thread.start()
    return thread


NEWS_LOOP_SECONDS = 60               # how often the loop LOOKS; each feed is only asked when it is due (news_feed.py)


def _send_news_alerts() -> int:
    """Telegram message for market-moving headlines that are new (one message per look). Off with NEWS_ALERTS=off."""
    if not tg.is_configured() or str(os.environ.get("NEWS_ALERTS", "on")).strip().lower() in ("off", "0", "no", "false"):
        return 0
    con = candle_store.connect()
    try:
        items = news_feed.pending_alerts(con, int(time.time()))         # marked as handled before sending: never twice
    finally:
        con.close()
    if items:
        tg.send_async(tg.format_news(items))
    return len(items)


def _news_loop() -> None:
    while True:
        try:
            news_feed.run_once()
            _send_news_alerts()
        except Exception as error:
            print(f"[news] problem: {error}")
        time.sleep(NEWS_LOOP_SECONDS)


def start_news_loop() -> threading.Thread:
    thread = threading.Thread(target=_news_loop, name="news-loop", daemon=True)
    thread.start()
    return thread


_daily_cache = {}


def _daily_history(index: str, live: pd.DataFrame) -> pd.DataFrame:
    """Daily candles: the saved 5-minute history up to the first live day, then the live candles (cached for 10 minutes)."""
    cached = _daily_cache.get(index)
    if cached is None or time.time() - cached[0] > 600:
        try:
            saved = candle_context.daily_candles(candle_store.load_candles(index, "5m"))
        except Exception as error:
            print(f"[context] saved candles not readable: {error}")
            saved = pd.DataFrame(columns=["open", "high", "low", "close"])
        _daily_cache[index] = cached = (time.time(), saved)
    now_daily = candle_context.daily_candles(live)
    older = cached[1][cached[1].index < now_daily.index.min()] if len(now_daily) else cached[1]
    return pd.concat([older, now_daily])


_news_cache = {"at": 0.0, "value": None}


def _news_payload() -> dict:
    """The latest stored stories for the page, the market-moving ones of the last 3 days for the chart, and feed health."""
    if _news_cache["value"] is not None and time.time() - _news_cache["at"] < 30:
        return _news_cache["value"]
    con = candle_store.connect()
    try:
        now = int(time.time())
        status = news_feed.status(con)
        ok = sum(1 for f in status["feeds"] if f["ok"])
        checked = max((f["checked"] or 0) for f in status["feeds"]) if status["feeds"] else None
        value = {"latest": news_feed.latest(con, 15),
                 "marks": news_feed.latest(con, 40, important_only=True, since_ts=now - 3 * 86400),
                 "feeds_ok": ok, "feeds": len(news_feed.FEEDS), "items": status["items"],
                 "checked": (datetime.fromtimestamp(checked, IST).strftime("%H:%M") if checked else None)}
    finally:
        con.close()
    _news_cache.update(at=time.time(), value=value)
    return value


def start_alert_loop() -> threading.Thread:
    thread = threading.Thread(target=_alert_loop, name="alert-loop", daemon=True)
    thread.start()
    return thread


def _alert_banner() -> str:
    if not tg.is_configured():
        return ("Telegram alerts: OFF (add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to a .env file; "
                "see .env.example)")
    watching = ", ".join(f"{i.upper()} {t}" for i, t in _alert_markets())
    source = os.environ.get("ALERT_SOURCE", default_source()).strip().lower()
    text = f"Telegram alerts: ON (watching {watching}; data: {source})"
    if source == "yahoo" and tg.allow_delayed():
        text += ("\n  Note: free Yahoo data is about 15 minutes late, so each alert says DELAYED DATA. "
                 "Use Angel One for live data, or set TELEGRAM_ALLOW_DELAYED=0 to skip alerts on old data.")
    elif source == "yahoo":
        text += ("\n  Note: free Yahoo data is about 15 minutes late and TELEGRAM_ALLOW_DELAYED=0, "
                 "so NO alert will be sent. Remove that setting to get alerts.")
    return text


PAGE = r"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Candle Signal Dashboard - NIFTY / SENSEX</title>
<script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root, :root[data-theme="dark"] {
    --bg: #0b0f14; --surface: #131920; --surface2: #1a222c; --line: #263140; --sel: #243241;
    --text: #e8eef4; --muted: #8794a3; --soft: #9aa8b6; --blue: #4da3ff; --focus: #7ee8d6;
    --green: #2bd4b4; --red: #ff7a70; --amber: #f3b94d;
    --green-bg: #0f2b29; --red-bg: #341a1d; --amber-bg: #33280f;
    --green-bd: #1d5a52; --red-bd: #6b2d33; --amber-bd: #5c4716;
    --blue-bg: rgba(77,163,255,.13); --shadow: none; --accent: #2bd4b4;
    color-scheme: dark;
    --sans: Inter, system-ui, -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
  }
  :root[data-theme="light"] {
    --bg: #f5f6f8; --surface: #ffffff; --surface2: #f4f6f9; --line: #e6e9ef; --sel: #e8eef5;
    --text: #151c2a; --muted: #7a8596; --soft: #4b576a; --blue: #2563eb; --focus: #0f9d84;
    --green: #0f9d84; --red: #e0524b; --amber: #c27a07;
    --green-bg: #e6f5f1; --red-bg: #fdecea; --amber-bg: #fdf3e1;
    --green-bd: #a9dccf; --red-bd: #f3c1bd; --amber-bd: #ecd2a0;
    --blue-bg: rgba(37,99,235,.09); --shadow: none; --accent: #0f9d84;
    color-scheme: light;
  }
  * { box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; }
  body { margin: 0; background: var(--bg); color: var(--text); line-height: 1.35; font-family: var(--sans); font-size: 13.5px; }
  button, select { font: inherit; color: inherit; }
  button { cursor: pointer; }
  :focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
  [hidden] { display: none !important; }
  .up { color: var(--green); } .down { color: var(--red); } .muted { color: var(--muted); }
  .lvl-buy { color: var(--blue); }
  .small { font-size: 12px; }
  .wrap { max-width: 1480px; margin: 0 auto; padding: 0 20px; }
  h2 { font-weight: 600; }

  /* ---------- top bar ---------- */
  .topbar { background: var(--surface); border-bottom: 1px solid var(--line); position: sticky; top: 0; z-index: 30; }
  .bar { display: flex; align-items: center; gap: 12px 28px; min-height: 56px; flex-wrap: wrap; padding-top: 6px; padding-bottom: 6px; }
  .brand { display: flex; align-items: center; gap: 10px; }
  .logo { display: flex; align-items: center; justify-content: center; }
  .brand h1 { margin: 0; font-size: 19px; font-weight: 600; letter-spacing: -.02em; white-space: nowrap; }
  .brandtag { font-size: 12px; font-weight: 500; color: var(--accent); background: var(--green-bg); padding: 6px 14px; border-radius: 8px; white-space: nowrap; }
  .nav { display: flex; gap: 4px; align-self: stretch; }
  .navb { background: transparent; border: 0; border-bottom: 2px solid transparent; border-radius: 0; padding: 0 12px; font-size: 13.5px; font-weight: 500;
          color: var(--muted); min-height: 44px; }
  .navb:hover { color: var(--text); }
  .navb[aria-current="page"] { color: var(--accent); border-bottom-color: var(--accent); }
  .barright { margin-left: auto; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  select { background: var(--surface2); border: 1px solid var(--line); border-radius: 8px; padding: 0 10px; min-height: 36px; font-size: 13px; }
  .btn { background: var(--surface2); border: 1px solid var(--line); border-radius: 8px; padding: 0 14px; min-height: 36px;
         font-size: 13px; font-weight: 500; display: inline-flex; align-items: center; gap: 8px; }
  .btn:hover { border-color: var(--muted); }
  .btn.icon { padding: 0; width: 36px; justify-content: center; }
  .btn.sm { min-height: 30px; padding: 0 12px; font-size: 12.5px; background: var(--surface); }
  .btn.sm b { font-weight: 600; }
  .pill { display: inline-flex; align-items: center; gap: 8px; padding: 8px 16px; border-radius: 8px; font-size: 13px; font-weight: 500;
          background: var(--surface2); white-space: nowrap; color: var(--soft); }
  .pill .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .pill.open { background: var(--green-bg); color: var(--accent); }
  .pill.open .dot { background: var(--green); }
  .pill.warn { background: var(--amber-bg); color: var(--amber); }
  .pill.warn .dot { background: var(--amber); }
  .pill.ok { background: transparent; padding: 0; color: var(--green); font-size: 12.5px; }
  .pill.ok .dot { background: var(--green); }
  .pill.ok.idle { color: var(--muted); } .pill.ok.idle .dot { background: var(--muted); }

  #error { display: none; margin: 12px 0 0; background: var(--red-bg); border: 1px solid var(--red-bd);
           border-radius: 10px; padding: 8px 12px; align-items: center; gap: 12px; }
  #error.show { display: flex; }
  #error span { flex: 1; }
  #error button { background: transparent; border: 0; font-size: 18px; color: var(--muted); }

  main.page { padding: 14px 0 0; display: flex; flex-direction: column; gap: 14px; }

  /* ---------- market + price row ---------- */
  .inst { display: grid; grid-template-columns: 1fr auto 1fr; gap: 12px 24px; align-items: center; padding: 0 2px; }
  .instname { font-size: 12.5px; font-weight: 500; color: var(--soft); }
  .pricebox { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 14px; }
  .price { font-size: 32px; font-weight: 600; letter-spacing: -.03em; line-height: 1.1; }
  .change { font-size: 13.5px; font-weight: 500; }
  .instmid { display: flex; align-items: center; gap: 12px; }
  .instright { text-align: right; display: flex; flex-direction: column; align-items: flex-end; gap: 2px; }
  .vsep { width: 1px; height: 22px; background: var(--line); }
  .seg { display: inline-flex; gap: 2px; }
  .seg button { background: transparent; border: 0; border-radius: 8px; padding: 6px 16px; min-height: 34px; font-size: 13px; color: var(--muted); font-weight: 500; }
  .seg button:hover { color: var(--text); }
  .seg button[aria-pressed="true"] { background: var(--text); color: var(--surface); }
  :root[data-theme="dark"] .seg button[aria-pressed="true"] { background: var(--sel); color: var(--text); }

  /* ---------- decision banner ---------- */
  .decision { border-radius: 12px; border: 1px solid var(--line); background: var(--surface); padding: 12px 14px;
              display: grid; grid-template-columns: minmax(250px, 1fr) minmax(0, 2.4fr) 28px; gap: 10px 16px; align-items: center; }
  .dleft { min-width: 0; display: flex; gap: 14px; align-items: center; }
  .dicon { flex: none; width: 40px; height: 40px; border-radius: 10px; display: flex; align-items: center; justify-content: center;
           background: var(--amber-bg); color: var(--amber); }
  .decision.ce .dicon { background: var(--green-bg); color: var(--green); }
  .decision.pe .dicon { background: var(--red-bg); color: var(--red); }
  .dtext { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .kickrow { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; }
  .decision.none .kicker { display: none; }
  .decision .kicker { font-size: 10.5px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
  .decision h2 { margin: 0; font-size: 19px; line-height: 1.2; font-weight: 600; letter-spacing: -.015em; }
  .decision.ce h2 { color: var(--green); } .decision.pe h2 { color: var(--red); }
  .decision .sub { color: var(--muted); font-size: 12.5px; line-height: 1.35; }
  .tag { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 600; background: var(--amber-bg); color: var(--amber); }
  .chev { width: 28px; height: 28px; border-radius: 8px; border: 1px solid var(--line); background: var(--surface); color: var(--muted); font-size: 12px; padding: 0; }
  .chev[aria-expanded="true"] { transform: rotate(180deg); color: var(--text); }
  .tiles-wrap { grid-column: 1 / -1; }
  .tiles-wrap:empty { display: none; }
  .whypanel { grid-column: 1 / -1; border-top: 1px solid var(--line); padding-top: 10px; }
  .dstrip { margin-top: 10px; font-size: 12px; line-height: 1.4; color: var(--muted); }
  .dstrip:empty { display: none; }
  .tiles { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
  .tile { background: var(--surface2); border-radius: 10px; padding: 8px 12px; }
  .tile .lbl { font-size: 10.5px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
  .tile .val { font-size: 18px; font-weight: 600; font-family: var(--mono); letter-spacing: -.02em; line-height: 1.2; }
  .tile .note { font-size: 11px; color: var(--muted); }
  .tile.buy .val { color: var(--blue); } .tile.stop .val { color: var(--red); } .tile.target .val { color: var(--green); }
  .tiles-wrap .what { font-size: 12px; color: var(--soft); margin-bottom: 6px; }
  .tiles-wrap .what b { color: var(--text); }
  .stepcap { font-size: 12px; color: var(--muted); margin-bottom: 8px; }
  .stepcap:empty { display: none; }

  .steps { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  .step { min-width: 0; border-radius: 10px; padding: 9px 12px; background: var(--surface2); display: flex; flex-direction: column; gap: 2px; cursor: pointer; border: 1px solid transparent; }
  .step:hover { border-color: var(--line); }
  .step .st { display: flex; align-items: center; gap: 10px; font-size: 13px; font-weight: 600; color: var(--text); }
  .step .sn { font-size: 11px; font-weight: 500; color: var(--muted); font-family: var(--mono); }
  .step .sr { margin-left: auto; display: inline-flex; align-items: center; }
  .step .sd { font-size: 12px; line-height: 1.35; color: var(--muted); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .step.ok { background: var(--green-bg); } .step.ok .sr { color: var(--green); }
  .step.fail { background: var(--red-bg); } .step.fail .sn, .step.fail .st { color: var(--red); } .step.fail .sr { color: var(--red); }
  .step.wait .sr { color: var(--muted); }

  .leanrow { grid-column: 1 / -1; display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.5fr); gap: 10px 18px;
             border-top: 1px solid var(--line); padding-top: 10px; }
  .leanrow:empty { display: none; }
  .lean, .nearby { min-width: 0; font-size: 12.5px; line-height: 1.4; }
  .lean .lh, .nearby .lh { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .lean .cap2, .nearby .cap2 { font-size: 10.5px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
  .lean .lt { color: var(--soft); }
  .vchips { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
  .vchip { font-size: 11px; padding: 2px 8px; border-radius: 6px; background: var(--surface2); color: var(--muted); }
  .vchip.up { background: var(--green-bg); color: var(--green); }
  .vchip.down { background: var(--red-bg); color: var(--red); }
  .nearby .nm { font-weight: 600; color: var(--text); }
  .nearby .nsub { color: var(--muted); font-size: 12px; margin-top: 3px; }
  .pbar { display: flex; gap: 3px; margin-top: 6px; max-width: 360px; }
  .pbar i { flex: 1; height: 6px; border-radius: 3px; background: var(--line); }
  .pbar i.on { background: var(--green); }
  .lean .note2 { color: var(--muted); font-size: 11px; margin-top: 4px; }

  /* ---------- layout ---------- */
  .grid2 { display: grid; grid-template-columns: minmax(0, 1.75fr) minmax(340px, 1fr); gap: 14px; align-items: stretch; }
  .grid2b { display: grid; grid-template-columns: minmax(0, 1.75fr) minmax(340px, 1fr); gap: 14px; align-items: stretch; }
  .grid3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; align-items: start; }
  .detailrow { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 14px; align-items: start; }
  .col { display: flex; flex-direction: column; gap: 14px; min-width: 0; }
  .card { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 16px; box-shadow: var(--shadow); min-width: 0; }
  .card h3 { margin: 0 0 8px; font-size: 10.5px; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); font-weight: 600; }
  .card h3 .hint { text-transform: none; letter-spacing: 0; font-weight: 400; font-size: 12px; margin-left: 6px; }
  .ctitle { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: -.01em; }
  .cap { font-size: 10px; font-weight: 500; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); }
  .chead { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; }
  .row { display: flex; justify-content: space-between; gap: 10px; padding: 4px 0; border-top: 1px solid var(--line); }
  .row:first-of-type { border-top: 0; }
  .row .k { color: var(--muted); } .row .v { font-weight: 600; text-align: right; font-variant-numeric: tabular-nums; }

  /* chart card */
  .chartcard { display: flex; flex-direction: column; }
  .ch-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 20px; margin-bottom: 10px; }
  .ch-left { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; }
  .csub { font-size: 12px; color: var(--muted); }
  .legend { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; font-size: 12px; color: var(--soft); }
  .ld { display: inline-block; width: 7px; height: 7px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
  .ld.up { background: var(--green); } .ld.down { background: var(--red); } .ld.mute { background: var(--muted); }
  .ch-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 8px 0; border-top: 1px solid var(--line); margin-bottom: 8px; }
  .indleg { display: flex; align-items: center; gap: 4px; }
  .indb { background: transparent; border: 0; padding: 4px 8px; border-radius: 6px; font-size: 12px; color: var(--soft); display: inline-flex; align-items: center; gap: 6px; }
  .indb[aria-pressed="false"] { opacity: .4; }
  .indb i { display: inline-block; width: 14px; height: 2px; border-radius: 2px; }
  .menus { display: flex; gap: 8px; margin-left: 8px; }
  .menuwrap { position: relative; }
  .menu { position: absolute; top: calc(100% + 6px); left: 0; z-index: 25; min-width: 230px; max-height: 360px; overflow-y: auto; background: var(--surface);
          border: 1px solid var(--line); border-radius: 10px; padding: 6px; box-shadow: 0 8px 24px rgba(20,30,50,.16); }
  .mi { display: flex; align-items: center; gap: 10px; padding: 7px 10px; border-radius: 6px; font-size: 12.5px; cursor: pointer; }
  .mi:hover { background: var(--surface2); }
  .mi input { accent-color: var(--accent); margin: 0; }
  .mi i { width: 14px; height: 3px; border-radius: 2px; flex: none; }
  .mgroup { font-size: 10px; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); font-weight: 600; padding: 8px 10px 3px; }
  .zoom { margin-left: auto; display: flex; align-items: center; gap: 4px; }
  .zl { font-size: 11.5px; color: var(--muted); margin-right: 4px; }
  .zb { background: transparent; border: 0; border-radius: 6px; padding: 4px 12px; font-size: 12px; color: var(--muted); font-weight: 500; }
  .zb[aria-pressed="true"] { background: var(--green-bg); color: var(--accent); }
  #chart { flex: 1 1 0; min-height: clamp(320px, 46vh, 520px); border-radius: 6px; overflow: hidden; }
  .subpanel { margin-top: 6px; }
  .subpanel .subtitle { font-size: 10.5px; letter-spacing: .08em; text-transform: uppercase; font-weight: 600; color: var(--muted); padding: 2px 0 2px 4px; }
  .subchart { height: 96px; border-radius: 6px; overflow: hidden; }
  .subpanel .nodata { font-size: 12px; color: var(--muted); padding: 6px 4px; }
  .ftiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); margin-top: 12px; border-top: 1px solid var(--line); padding-top: 12px; gap: 0; }
  .ftile { padding: 0 14px; border-left: 1px solid var(--line); display: flex; flex-direction: column; gap: 2px; min-width: 0; }
  .ftile:first-child { border-left: 0; padding-left: 4px; }
  .ftile .lbl { font-size: 10px; letter-spacing: .08em; text-transform: uppercase; font-weight: 500; color: var(--muted); }
  .ftile .val { font-size: 16px; font-weight: 600; letter-spacing: -.01em; }
  .ftile .val.amber { color: var(--amber); }
  .ftiles:empty { display: none; }

  /* option chain */
  .chmeta { display: flex; justify-content: space-between; align-items: center; font-size: 12.5px; color: var(--soft); margin-bottom: 8px; }
  .oi-grid { display: grid; grid-template-columns: 54px minmax(0, 1fr) 64px minmax(0, 1fr) 54px; align-items: center; }
  .oi-hd { font-size: 9.5px; letter-spacing: .08em; text-transform: uppercase; font-weight: 600; color: var(--muted); padding: 7px 6px; background: var(--surface2); }
  .oi-hd.ce, .oi-hd.pe { padding-left: 8px; } .oi-hd.stk { text-align: center; }
  .oi-hd.dce { color: var(--red); } .oi-hd.dpe { color: var(--green); text-align: right; }
  .oi-c { padding: 4px 6px; font-size: 11.5px; position: relative; min-height: 25px; display: flex; align-items: center; }
  .oi-c.chg { color: var(--muted); font-size: 10.5px; } .oi-c.chg.pos { color: var(--green); } .oi-c.chg.neg { color: var(--red); }
  .oi-c.dpe { justify-content: flex-end; }
  .oi-c.stk { justify-content: center; font-weight: 600; }
  .oi-c.bar .fill { position: absolute; left: 0; top: 3px; bottom: 3px; border-radius: 3px; }
  .oi-c.ce .fill { background: var(--red-bg); } .oi-c.pe .fill { background: var(--green-bg); }
  .oi-c.bar span { position: relative; padding-left: 4px; }
  .oi-c.near.stk { background: var(--text); color: var(--surface); border-radius: 4px; }
  :root[data-theme="dark"] .oi-c.near.stk { background: var(--sel); color: var(--text); }
  .pcrbox { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 12px; padding: 12px 14px; background: var(--surface2); border-radius: 10px; }
  .pcrbox .big { font-size: 26px; font-weight: 600; letter-spacing: -.02em; display: inline-block; margin-right: 8px; }
  .pcrbox .lab { font-size: 10px; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); font-weight: 500; }
  .pcrbox .sm { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .pcrbox .walls { text-align: right; font-size: 12px; color: var(--muted); display: grid; grid-template-columns: auto auto; gap: 2px 14px; }
  .pcrbox .walls b { font-size: 13px; font-weight: 600; text-align: right; }
  .more { margin-top: 8px; background: transparent; border: 0; padding: 4px 0; font-size: 12px; color: var(--accent); font-weight: 500; }
  .more[aria-expanded="true"] { color: var(--muted); }
  .oi-facts { margin: 8px 0 0; padding: 8px 0 0 16px; border-top: 1px solid var(--line); font-size: 12px; line-height: 1.4; color: var(--soft); }
  .oi-facts li { margin: 0 0 2px; }
  .lcbox { margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--line); }
  .lchead { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 8px; }
  .ohlcrow { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; font-size: 12.5px; }
  .ohlcrow i { font-style: normal; color: var(--muted); font-size: 11px; margin-right: 3px; }
  .ohlcrow b { font-weight: 600; font-variant-numeric: tabular-nums; }
  .lcfoot { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 10px; font-size: 12px; flex-wrap: wrap; }
  .dotc { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px; background: var(--muted); }
  .dotc.GREEN { background: var(--green); } .dotc.RED { background: var(--red); }
  .linkb { background: transparent; border: 0; padding: 0; font-size: 12px; color: var(--muted); }
  .linkb.has { color: var(--accent); font-weight: 500; text-decoration: underline; text-underline-offset: 3px; }
  .pat { margin-top: 8px; padding: 6px 10px; border: 1px dashed var(--line); border-radius: 8px; font-size: 12.5px; color: var(--soft); }
  .pat .name { font-weight: 600; margin-right: 8px; color: var(--text); }

  .badge { display: inline-block; padding: 3px 10px; border-radius: 6px; font-size: 11px; font-weight: 600; white-space: nowrap; }
  .badge.CE { background: var(--green-bg); color: var(--green); }
  .badge.PE { background: var(--red-bg); color: var(--red); }
  .badge.WAIT { background: var(--surface2); color: var(--muted); }

  /* checklist */
  .pips { display: flex; align-items: center; gap: 4px; margin-bottom: 8px; }
  .pip { width: 30px; height: 6px; border-radius: 3px; background: var(--sel); }
  .pip.on { background: var(--green); }
  .pips span { margin-left: 6px; font-size: 13px; color: var(--soft); }
  .group { font-size: 10.5px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: .08em; margin: 10px 0 2px; }
  .check { display: flex; gap: 12px; padding: 6px 0; align-items: flex-start; border-top: 1px solid var(--line); font-size: 12.5px; line-height: 1.35; }
  .check .ic { flex: none; width: 18px; height: 18px; border-radius: 50%; display: inline-flex; align-items: center;
               justify-content: center; font-size: 10px; font-weight: 800; }
  .check.ok .ic { background: var(--green-bg); color: var(--green); }
  .check.no .ic { background: var(--red-bg); color: var(--red); }

  .badge-src { font-size: 11px; font-weight: 700; padding: 1px 7px; border-radius: 6px; }
  .badge-src.live { background: var(--green-bg); color: var(--green); }
  .badge-src.est { background: var(--amber-bg); color: var(--amber); }
  .box { margin-top: 6px; padding: 6px 10px; border-radius: 10px; border: 1px solid var(--line); background: var(--surface2); font-size: 12.5px; }
  .box.warn { border-color: var(--amber-bd); background: var(--amber-bg); }
  .box.agrees { border-color: var(--green-bd); } .box.warns { border-color: var(--red-bd); }
  details { margin-top: 8px; border: 1px solid var(--line); border-radius: 10px; background: var(--surface2); }
  details summary { cursor: pointer; padding: 8px 12px; font-weight: 600; list-style: none; min-height: 36px; display: flex; align-items: center; }
  details summary::-webkit-details-marker { display: none; }
  details summary::before { content: "\25B8"; display: inline-block; margin-right: 8px; transition: transform .15s; color: var(--muted); }
  details[open] summary::before { transform: rotate(90deg); }
  details .inner { padding: 0 14px 12px; font-size: 12.5px; line-height: 1.6; color: var(--soft); }
  details ol { margin: 0; padding-left: 18px; } details li { padding: 2px 0; }
  .guide { margin-top: 0; background: var(--surface); border-radius: 12px; border-color: var(--line); }
  .guide summary { font-weight: 500; font-size: 12.5px; }
  .guide .gr { margin-left: auto; font-weight: 400; color: var(--muted); font-size: 12px; }

  .stats { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
  .list .item { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 8px 0; border-top: 1px solid var(--line); font-size: 12.5px; }
  .list .item:first-child { border-top: 0; padding-top: 2px; }
  .list .t { color: var(--muted); font-size: 11.5px; font-family: var(--mono); margin-right: 14px; }
  .list .what { flex: 1; min-width: 0; font-weight: 500; color: var(--text); }
  #recent { max-height: 330px; overflow-y: auto; }
  #rejected { max-height: 330px; overflow-y: auto; }
  #rejected .item { display: block; padding: 8px 0; }
  #rejected .top { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  #rejected .why { font-size: 12px; color: var(--muted); line-height: 1.4; margin-top: 2px; }

  /* history */
  .hhead { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px 20px; flex-wrap: wrap; margin-bottom: 12px; }
  .htabs { display: flex; align-items: baseline; gap: 14px; }
  .ht { background: transparent; border: 0; padding: 0; font-size: 12.5px; color: var(--muted); font-weight: 500; }
  .ht[aria-selected="true"] { font-size: 15px; font-weight: 600; color: var(--text); letter-spacing: -.01em; }
  .hstats { text-align: right; font-size: 12.5px; color: var(--muted); }
  .hstats .big { display: flex; gap: 6px 18px; justify-content: flex-end; flex-wrap: wrap; align-items: baseline; }
  .hstats .big span b { font-size: 14px; color: var(--text); font-weight: 600; margin-right: 4px; }
  .hstats .big span b.up { color: var(--green); } .hstats .big span b.down { color: var(--red); }
  .hstats .big .tagx { font-size: 10px; letter-spacing: .08em; text-transform: uppercase; }
  .hstats .line { font-size: 11.5px; margin-top: 3px; }
  .hfilters { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 6px; }
  .chips { display: flex; gap: 4px; flex-wrap: wrap; }
  .chip { background: transparent; border: 0; border-radius: 6px; padding: 5px 12px; min-height: 30px; font-size: 12.5px; color: var(--muted); font-weight: 500; }
  .chip[aria-pressed="true"] { color: var(--accent); background: var(--green-bg); }
  .hrow { display: grid; grid-template-columns: 140px 84px minmax(0, 1fr) 70px 96px 84px; gap: 8px; align-items: center;
          padding: 7px 10px; border-top: 1px solid var(--line); cursor: pointer; font-size: 12.5px; }
  .hrow.hd { background: var(--surface2); cursor: default; border-top: 0; font-size: 10px; letter-spacing: .08em; text-transform: uppercase; color: var(--muted); font-weight: 600; border-radius: 6px; padding: 7px 10px; }
  .hrow:not(.hd):hover { background: var(--surface2); }
  .hrow .when { color: var(--soft); } .hrow .when b { font-weight: 600; color: var(--text); margin-right: 6px; }
  .hrow .r { text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; }
  .hrow .bias { font-weight: 500; }
  .res { display: inline-block; padding: 3px 12px; border-radius: 6px; font-size: 11px; font-weight: 500; text-align: center; background: var(--surface2); color: var(--muted); }
  .res.SUCCESS { background: var(--green-bg); color: var(--green); }
  .res.FAILED { background: var(--red-bg); color: var(--red); }
  .res.TIME { background: var(--amber-bg); color: var(--amber); }
  .hfoot { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-top: 10px; }
  /* Idea history is exactly as tall as Market context beside it; the table scrolls inside it */
  #cardHistory { display: flex; flex-direction: column; contain: size; min-height: 380px; }
  #tabHistory { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; }
  #tabLearned { flex: 1 1 auto; min-height: 0; overflow-y: auto; }
  #histList { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding-right: 4px; }
  #histList, #tabLearned, #recent, #rejected, #newsList, .menu { scrollbar-width: thin; scrollbar-color: var(--line) transparent; }
  #histList::-webkit-scrollbar, #tabLearned::-webkit-scrollbar, #recent::-webkit-scrollbar, #rejected::-webkit-scrollbar, #newsList::-webkit-scrollbar { width: 8px; }
  #histList::-webkit-scrollbar-thumb, #tabLearned::-webkit-scrollbar-thumb, #recent::-webkit-scrollbar-thumb, #rejected::-webkit-scrollbar-thumb, #newsList::-webkit-scrollbar-thumb { background: var(--line); border-radius: 8px; }
  #histList::-webkit-scrollbar-thumb:hover { background: var(--muted); }
  #histList .hrow.hd { position: sticky; top: 0; z-index: 2; }
  body[data-view="history"] #cardHistory { contain: none; min-height: 0; }
  body[data-view="history"] #histList { overflow: visible; }
  .viewall { margin-top: 8px; background: transparent; border: 0; padding: 4px 0; color: var(--accent); font-size: 12.5px; font-weight: 500; }
  .hdetail { padding: 10px; background: var(--surface2); border: 1px solid var(--line); border-radius: 10px; margin: 2px 0 8px;
             display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 12px; }
  .hchart { height: 220px; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
  .learn-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; margin-top: 8px; }
  .learn-grid .card { box-shadow: none; background: var(--surface2); border: 0; }

  /* market context */
  .ctx { display: grid; grid-template-columns: 104px minmax(0, 1fr); gap: 7px 12px; font-size: 12.5px; }
  .ctx .k { color: var(--muted); } .ctx .v { color: var(--text); }
  .ctx .v.up { color: var(--green); } .ctx .v.down { color: var(--red); }
  .ctxfoot { margin-top: 12px; padding-top: 10px; border-top: 1px solid var(--line); font-size: 11.5px; color: var(--muted); line-height: 1.6; }
  .ctxfoot .pv { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 2px 14px; margin-top: 4px; font-variant-numeric: tabular-nums; }
  .ctxfoot b { color: var(--soft); font-weight: 600; }

  /* news */
  .ni { display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: 8px; padding: 8px 0; border-top: 1px solid var(--line); font-size: 12.5px; line-height: 1.35; }
  .ni:first-child { border-top: 0; }
  .ni .nt { font-family: var(--mono); font-size: 11.5px; color: var(--muted); }
  .ni a { color: var(--text); text-decoration: none; font-weight: 500; }
  .ni a:hover { text-decoration: underline; }
  .ni .src { font-size: 11px; color: var(--muted); margin-top: 1px; }
  .ni .tg { display: inline-block; margin-left: 6px; padding: 0 7px; border-radius: 999px; font-size: 10.5px; font-weight: 600; background: var(--amber-bg); color: var(--amber); }
  #newsList { max-height: 330px; overflow-y: auto; }
  .ladder-item { padding: 8px 0; border-top: 1px solid var(--line); font-size: 12.5px; line-height: 1.4; }
  .ladder-item:first-child { border-top: 0; padding-top: 0; }
  .ladder-item .adv { margin-top: 3px; padding: 6px 10px; border-radius: 8px; background: var(--surface2); }
  .ladder-item .adv.moved { background: var(--green-bg); border: 1px solid var(--green-bd); }
  .ladder-note { margin-top: 8px; font-size: 11.5px; color: var(--muted); line-height: 1.4; }
  footer { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 6px 20px; padding: 0 0 20px; color: var(--muted); font-size: 12px; line-height: 1.5; }

  /* ---------- pages (top navigation) ---------- */
  body[data-view="history"] #inst, body[data-view="history"] #decision, body[data-view="history"] #mainGrid, body[data-view="history"] #cardContext,
  body[data-view="history"] #botRow, body[data-view="history"] #detailRow, body[data-view="history"] .guide { display: none; }
  body[data-view="history"] .grid2b { grid-template-columns: 1fr; }
  body[data-view="insights"] #inst, body[data-view="insights"] #decision, body[data-view="insights"] #mainGrid, body[data-view="insights"] #detailRow,
  body[data-view="insights"] .guide { display: none; }

  /* ---------- small screens ---------- */
  @media (max-width: 1100px) {
    #cardHistory { contain: none; max-height: 560px; }
    .grid2, .grid2b { grid-template-columns: 1fr; }
    .grid3 { grid-template-columns: 1fr; }
    .decision { grid-template-columns: 1fr 28px; }
    .decision .steps { grid-column: 1 / -1; grid-row: 2; }
    .decision .chev { grid-column: 2; grid-row: 1; }
    .leanrow { grid-template-columns: 1fr; }
    .inst { grid-template-columns: 1fr; }
    .instright { align-items: flex-start; text-align: left; }
  }
  @media (max-width: 700px) {
    .wrap { padding: 0 12px; }
    .nav { order: 3; width: 100%; }
    .steps { grid-template-columns: 1fr 1fr; }
    .tiles { grid-template-columns: 1fr; }
    .tile { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; }
    .hrow { grid-template-columns: 1fr auto; row-gap: 2px; }
    .hrow.hd { display: none; }
    .hdetail { grid-template-columns: 1fr; }
    .price { font-size: 28px; }
    #chart { min-height: clamp(280px, 48vh, 460px); }
    .zoom { margin-left: 0; }
  }
  @media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body data-view="overview">

<header class="topbar">
  <div class="wrap bar">
    <div class="brand">
      <span class="logo"><svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><line x1="5" y1="2" x2="5" y2="16" stroke="#0f9d84" stroke-width="1.6"/><rect x="3" y="5" width="4" height="7" fill="#0f9d84"/><line x1="13" y1="1" x2="13" y2="14" stroke="#e0524b" stroke-width="1.6"/><rect x="11" y="3" width="4" height="7" fill="#e0524b"/></svg></span>
      <h1>Candle Signal</h1>
      <span class="brandtag">AI workspace</span>
    </div>
    <nav class="nav" id="nav" aria-label="Pages">
      <button type="button" class="navb" data-view="overview">Overview</button>
      <button type="button" class="navb" data-view="history">Idea history</button>
      <button type="button" class="navb" data-view="insights">Insights</button>
    </nav>
    <div class="barright">
      <span class="pill" id="pMarket"><span class="dot"></span><span id="pMarketText">Connecting...</span></span>
      <select id="source" aria-label="Data source">
        <option value="angel">Angel One (free)</option>
        <option value="yahoo">Yahoo (free)</option>
      </select>
      <button class="btn" id="refresh" type="button">Refresh<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/></svg></button>
      <button class="btn icon" id="themeBtn" type="button" aria-label="Switch light or dark theme" title="Switch light / dark">&#x263E;</button>
    </div>
  </div>
</header>

<div class="wrap">
  <div id="error" role="alert"><span id="errorText"></span><button type="button" id="errorClose" aria-label="Dismiss">&times;</button></div>

<main class="page">

  <!-- market, price, market + candle size, data status -->
  <section class="inst" id="inst" aria-label="Market and price">
    <div class="instleft">
      <div class="instname" id="instName">NIFTY 50</div>
      <div class="pricebox"><span class="price" id="price">--</span><span class="change" id="change"></span></div>
    </div>
    <div class="instmid">
      <div class="seg" id="indexSeg" role="group" aria-label="Market">
        <button type="button" data-v="nifty">NIFTY 50</button>
        <button type="button" data-v="sensex">SENSEX</button>
      </div>
      <span class="vsep"></span>
      <div class="seg" id="intervalSeg" role="group" aria-label="Candle size">
        <button type="button" data-v="1m">1m</button>
        <button type="button" data-v="5m">5m</button>
        <button type="button" data-v="15m">15m</button>
      </div>
    </div>
    <div class="instright">
      <span class="pill ok" id="pData" style="display:none"><span class="dot"></span><span id="pDataText"></span></span>
      <div class="small muted" id="updated">Loading...</div>
    </div>
  </section>

  <!-- THE ANSWER + the four steps (click a step, or the arrow, for the full reasons) -->
  <section class="decision none" id="decision" aria-live="polite" aria-label="Trade decision">
    <div class="dleft">
      <span class="dicon" id="dIcon" aria-hidden="true"></span>
      <div class="dtext">
        <div class="kickrow">
          <div class="kicker" id="dKicker">Trade idea</div>
          <div class="tag" id="dTag" style="display:none"></div>
        </div>
        <h2 id="dTitle">Loading latest candles...</h2>
        <div class="sub" id="dSub">Please wait a moment.</div>
      </div>
    </div>
    <div class="steps" id="anSteps"></div>
    <button type="button" class="chev" id="whyBtn" aria-expanded="false" aria-controls="whyPanel" title="Why this decision" aria-label="Show why this decision">&#x25BE;</button>
    <div class="leanrow" id="leanRow" aria-label="Market lean and closest setup">
      <div class="lean" id="leanBox"></div>
      <div class="nearby" id="nearBox"></div>
    </div>
    <div class="tiles-wrap" id="dRight"></div>
    <div class="whypanel" id="whyPanel" hidden>
      <div class="stepcap"><span id="stepNote"></span> <span id="anNext"></span></div>
      <div id="why" class="muted">--</div>
      <div class="dstrip" id="dStrip"></div>
    </div>
  </section>

  <!-- trade details and running ideas: only when there is something to show -->
  <div class="detailrow" id="detailRow" style="display:none">
    <section class="card" id="cardTrade" style="display:none">
      <h3>Trade details</h3>
      <div id="trade"></div>
    </section>
    <section class="card" id="cardOpen" aria-label="Open ideas" style="display:none">
      <h3>Open ideas <span class="hint">stop advice, you place the orders</span></h3>
      <div id="openIdeas"></div>
    </section>
  </div>

  <!-- chart + option chain -->
  <div class="grid2" id="mainGrid">
    <section class="card chartcard" aria-label="Price chart">
      <div class="ch-head">
        <div class="ch-left"><h2 class="ctitle">Price action</h2><span class="csub" id="chartTitle">NIFTY 50 &middot; NSE &middot; 5 min</span></div>
        <div class="legend">
          <span><i class="ld up"></i>CE (up)</span>
          <span><i class="ld down"></i>PE (down)</span>
          <span><i class="ld mute"></i>Wait</span>
          <button class="btn sm" id="resetView" type="button">Reset view</button>
        </div>
      </div>
      <div class="ch-tools">
        <div class="indleg" id="indLegend"></div>
        <div class="menus">
          <div class="menuwrap"><button class="btn sm" id="ovBtn" type="button" aria-haspopup="true" aria-expanded="false">Overlays <b id="ovCount">0</b> &#x25BE;</button><div class="menu" id="ovMenu" hidden></div></div>
          <div class="menuwrap"><button class="btn sm" id="pnBtn" type="button" aria-haspopup="true" aria-expanded="false">Panels <b id="pnCount">0</b> &#x25BE;</button><div class="menu" id="pnMenu" hidden></div></div>
        </div>
        <div class="zoom" id="zoomBox"><span class="zl">Zoom</span></div>
      </div>
      <div id="chart"></div>
      <div id="subPanels"></div>
      <div class="ftiles" id="factTiles"></div>
    </section>

    <aside class="col">
      <section class="card chaincard" id="cardChain" aria-label="Option chain">
        <div class="chead"><h2 class="ctitle">Option chain</h2><span class="cap">Open interest &middot; context only</span></div>
        <div class="chmeta"><span id="oiExpiry">Expiry --</span><span class="muted small" id="oiLive"></span></div>
        <div id="oiBody" class="muted">--</div>
        <div class="pcrbox" id="pcrBox"></div>
        <button type="button" class="more" id="oiMore" aria-expanded="false" hidden>More about this chain &#x25BE;</button>
        <ul class="oi-facts" id="oiFacts" hidden></ul>
        <div class="lcbox">
          <div class="lchead"><span class="cap">Latest finished candle</span><span class="small muted" id="lcTime"></span></div>
          <div class="ohlcrow">
            <span><i>O</i> <b id="lcO">--</b></span><span><i>H</i> <b id="lcH">--</b></span><span><i>L</i> <b id="lcL">--</b></span><span><i>C</i> <b id="lcC">--</b></span>
          </div>
          <div class="lcfoot">
            <span><i class="dotc" id="lcDot"></i><span id="lcColour">--</span></span>
            <span class="muted">Trend before: <b id="lcTrend">--</b></span>
            <button type="button" class="linkb" id="lcPat" aria-expanded="false">No clear pattern</button>
          </div>
          <div id="patterns" hidden></div>
        </div>
      </section>
    </aside>
  </div>

  <!-- idea history + market context -->
  <div class="grid2b" id="histRow">
    <section class="card" id="cardHistory" aria-label="Idea history">
      <div class="hhead">
        <div class="htabs" role="tablist">
          <button class="ht" role="tab" id="tabBtnHistory" aria-selected="true" type="button">Idea history</button>
          <button class="ht" role="tab" id="tabBtnLearned" aria-selected="false" type="button">What the tool learned</button>
        </div>
        <div class="hstats" id="histStats"></div>
      </div>
      <div id="tabHistory">
        <div class="hfilters">
          <div class="chips" id="histChips" role="group" aria-label="Filter ideas">
            <button class="chip" data-f="ALL" type="button">All</button>
            <button class="chip" data-f="SUCCESS" type="button">Success</button>
            <button class="chip" data-f="FAILED" type="button">Failed</button>
            <button class="chip" data-f="TIME EXIT" type="button">Time exit</button>
            <button class="chip" data-f="WAITING" type="button">Waiting</button>
          </div>
          <div class="muted small" id="histCounts"></div>
        </div>
        <div id="histList"></div>
        <div class="hfoot"><span id="histNote" class="muted small"></span><span id="histRisk" class="muted small"></span></div>
      </div>
      <div id="tabLearned" style="display:none">
        <div id="learned" class="muted">Loading...</div>
      </div>
    </section>
    <section class="card" id="cardContext" aria-label="Market context" style="display:none">
      <div class="chead"><h2 class="ctitle">Market context</h2><span class="cap">Information only &middot; no rule uses it</span></div>
      <div id="ctxBody"></div>
    </section>
  </div>

  <!-- recent patterns, news, skipped setups -->
  <div class="grid3" id="botRow">
    <section class="card" aria-label="Recent candle patterns" id="cardRecent">
      <div class="chead"><h2 class="ctitle">Recent patterns</h2></div>
      <div id="recent" class="list muted">--</div>
    </section>
    <section class="card" id="cardNews" aria-label="Market news" style="display:none">
      <div class="chead"><h2 class="ctitle">Market news</h2><span class="cap" id="newsMeta"></span></div>
      <div class="chips" id="newsChips" role="group" aria-label="Filter news">
        <button class="chip" data-f="ALL" type="button">All</button>
        <button class="chip" data-f="IMPORTANT" type="button">Market-moving</button>
      </div>
      <div id="newsList"></div>
      <div class="ladder-note">Publisher RSS feeds &middot; Context only, no rule or alert uses news.</div>
    </section>
    <section class="card" id="cardRejected" aria-label="Recent setups with no idea">
      <div class="chead"><h2 class="ctitle">Skipped setups</h2><span class="cap">A rule said no</span></div>
      <div id="rejected" class="list muted">--</div>
      <div class="ladder-note">Patterns appeared, but did not pass every check.</div>
    </section>
  </div>

  <details class="guide">
    <summary>Quick guide: how to read this page <span class="gr">CE = calls &middot; PE = puts &middot; Waiting is a decision</span></summary>
    <div class="inner">
      <ul>
        <li><b>The banner</b> is the answer. &ldquo;No trade right now&rdquo; is normal and most of the day it is correct. Waiting is a decision. Click a step or the arrow to see every check.</li>
        <li><b>CE</b> means a call option (you gain if the market goes up). <b>PE</b> means a put option (you gain if it goes down).</li>
        <li><b>Overlays</b> and <b>Panels</b> above the chart open lists of what can be drawn: levels, indicators, pattern marks and small charts under the main one.</li>
        <li><b>Stop loss</b> is the price where you accept a small loss and leave. <b>Target</b> is where you take profit. Decide both BEFORE you buy.</li>
        <li><b>Estimate</b> option prices come from India VIX and can be 10 to 20% off. Always check the real price in your broker app first.</li>
        <li>The page refreshes by itself every 15 seconds. Everything here is for learning and paper trading.</li>
      </ul>
    </div>
  </details>

  <footer>
    <span>Analysis uses finished candles only. Candle patterns alone are not a trade signal. Personal use only. Not financial advice.</span>
    <span>Learning &amp; paper trading</span>
  </footer>
</main>
</div>

<script>
const REFRESH_MS = 15000;
const $ = (id) => document.getElementById(id);
const store = {
  get(k, dv) { try { const v = localStorage.getItem(k); return v === null ? dv : v; } catch (e) { return dv; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* storage may be blocked */ } },
};
function h(tag, cls, text, kids) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== null && text !== undefined) e.textContent = text;
  (kids || []).forEach((k) => { if (k) e.appendChild(k); });
  return e;
}
const fmt = (n) => Number(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const rs = (n) => '\u20B9' + fmt(n);
const rs0 = (n) => '\u20B9' + Math.round(n).toLocaleString('en-IN');          // whole rupees, for the per-lot numbers
const rUnit = (v) => (v === null || v === undefined) ? '' : (v >= 0 ? '+' : '') + v.toFixed(2) + 'R';
const clear = (node) => { node.textContent = ''; return node; };

// ---------------- state (remembered between visits) ----------------
const OK = { index: ['nifty', 'sensex'], interval: ['1m', '5m', '15m'], source: ['yahoo', 'angel'] };
const state = {
  index: store.get('cs.index', 'nifty'), interval: store.get('cs.interval', '5m'), source: store.get('cs.source', 'angel'),
};
Object.keys(OK).forEach((k) => { if (OK[k].indexOf(state[k]) < 0) state[k] = OK[k][k === 'interval' ? 1 : 0]; });
const NAMES = { nifty: 'NIFTY 50', sensex: 'SENSEX' };

// ---------------- theme + charts ----------------
const THEMES = {
  dark:  { bg: '#131920', text: '#9aa8b6', grid: '#1a222c', border: '#263140', up: '#2bd4b4', down: '#ff7a70' },
  light: { bg: '#ffffff', text: '#2b3445', grid: '#eceff5', border: '#d5dbe7', up: '#0d8f7d', down: '#d03a37' },
};
let theme = store.get('cs.theme', 'light') === 'dark' ? 'dark' : 'light';
const chartOptions = (c) => ({
  layout: { background: { color: c.bg }, textColor: c.text },
  grid: { vertLines: { color: c.grid }, horzLines: { color: c.grid } },
  timeScale: { timeVisible: true, secondsVisible: false, borderColor: c.border },
  rightPriceScale: { borderColor: c.border, minimumWidth: 72 },
});
const seriesOptions = (c) => ({ upColor: c.up, downColor: c.down, borderVisible: false, wickUpColor: c.up, wickDownColor: c.down });

const chart = LightweightCharts.createChart($('chart'), Object.assign({ autoSize: true, crosshair: { mode: 0 } }, chartOptions(THEMES[theme])));
// shaded bands behind the candles: where the rules say no (time of day, expiry-day afternoon)
const zoneSeries = chart.addHistogramSeries({ priceScaleId: 'zones', priceLineVisible: false, lastValueVisible: false,
  crosshairMarkerVisible: false, autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 1 } }) });
chart.priceScale('zones').applyOptions({ visible: false, scaleMargins: { top: 0, bottom: 0 } });
const series = chart.addCandlestickSeries(seriesOptions(THEMES[theme]));
// indicator lines: VWAP (amber, dashed, one piece per day) and the EMA 9 / EMA 21 the rules use
const LINE_COLORS = { vwap: '#f3b94d', ema9: '#4da3ff', ema21: '#b48bff' };
const lineOpts = (color, width, style) => ({ color: color, lineWidth: width, lineStyle: style, priceLineVisible: false,
  lastValueVisible: false, crosshairMarkerVisible: false });
const ema9Series = chart.addLineSeries(lineOpts(LINE_COLORS.ema9, 1, 0));
const ema21Series = chart.addLineSeries(lineOpts(LINE_COLORS.ema21, 1, 0));
let vwapSeries = [];
// what is drawn on the chart (each can be switched on / off; remembered between visits)
const CHART_OPTS = [
  { key: 'vwap', label: 'VWAP', color: '#f3b94d', on: true },
  { key: 'ema9', label: 'EMA 9', color: '#4da3ff', on: true },
  { key: 'ema21', label: 'EMA 21', color: '#b48bff', on: true },
  { key: 'prev', label: 'Previous day', color: '#9aa8b6', on: false },
  { key: 'orange', label: 'Opening range', color: '#7ee8d6', on: false },
  { key: 'swing', label: 'Swing high / low', color: '#6d8bb0', on: false },
  { key: 'pivots', label: 'Pivot levels', color: '#c9a0ff', on: false },
  { key: 'walls', label: 'OI walls', color: '#ff7a70', on: false },
  { key: 'arrows', label: 'Pattern arrows', color: '#2bd4b4', on: true },
  { key: 'signal', label: 'Signal candle', color: '#f3b94d', on: true },
  { key: 'ideas', label: 'Past ideas', color: '#9aa8b6', on: true },
  { key: 'zones', label: 'No-trade zones', color: '#8794a3', on: true },
  { key: 'news', label: 'News', color: '#f3b94d', on: false },
  { key: 'dayopen', label: 'Day open', color: '#8794a3', on: false },
  { key: 'rr', label: 'Risk / reward zone', color: '#2bd4b4', on: true },
  { key: 'p_adx', label: 'ADX panel', color: '#b48bff', on: false },
  { key: 'p_vix', label: 'VIX panel', color: '#f3b94d', on: false },
  { key: 'p_volx', label: 'Volume panel', color: '#4da3ff', on: false },
  { key: 'p_oipcr', label: 'OI ratio panel', color: '#7ee8d6', on: false },
  { key: 'p_oiflow', label: 'OI build-up panel', color: '#ff7a70', on: false },
  { key: 'p_rsi', label: 'RSI panel', color: '#4da3ff', on: false },
  { key: 'p_macd', label: 'MACD panel', color: '#b48bff', on: false },
];
// small panels under the chart, lined up with it (one chart each, zoom follows the main chart)
const PANELS = [
  { key: 'p_adx', data: 'adx', title: 'ADX (the rules need 20 or more)', kind: 'line', color: '#b48bff', ref: 20, refTitle: '20' },
  { key: 'p_vix', data: 'vix', title: 'India VIX, previous close (the rules need 22 or less)', kind: 'line', color: '#f3b94d', ref: 22, refTitle: '22' },
  { key: 'p_volx', data: 'volx', title: 'Futures volume, times its recent average (optional check: 1 or more)', kind: 'hist', color: '#4da3ff', ref: 1, refTitle: '1x' },
  { key: 'p_oipcr', data: 'oi_pcr', title: 'Put/call OI ratio (saved OI days only)', kind: 'line', color: '#7ee8d6', ref: 1, refTitle: '1' },
  { key: 'p_oiflow', data: 'oi_flow', title: 'OI build-up %, puts minus calls over 30 min (saved OI days only)', kind: 'hist2', color: '#ff7a70', ref: 0, refTitle: '0' },
  { key: 'p_rsi', data: 'rsi', title: 'RSI 14 (information only; 70 and 30 are the usual marks)', kind: 'line', color: '#4da3ff',
    refs: [{ price: 70, title: '70' }, { price: 30, title: '30' }], range: [0, 100] },
  { key: 'p_macd', data: 'macd_hist', title: 'MACD 12/26/9: histogram, MACD line (blue), signal line (amber) (information only)', kind: 'macd', color: '#b48bff', refs: [{ price: 0, title: '0' }] },
];
const subCharts = {};
let rrSeries = [];
const opts = {};
CHART_OPTS.forEach((o) => { opts[o.key] = store.get('cs.opt.' + o.key, o.on ? '1' : '0') === '1'; });
let lastData = null, levelLines = [];
function setIndicatorLines(l) {
  ema9Series.setData(l.ema9); ema21Series.setData(l.ema21);
  while (vwapSeries.length > l.vwap.length) chart.removeSeries(vwapSeries.pop());
  while (vwapSeries.length < l.vwap.length) vwapSeries.push(chart.addLineSeries(lineOpts(LINE_COLORS.vwap, 2, 2)));
  l.vwap.forEach((points, i) => vwapSeries[i].setData(points));
  applyChartOpts();
}
// marks for the idea shown now (signal + confirmation candle) and for the ideas saved in the journal
const chartTime = (iso) => Math.round(Date.parse(iso) / 1000) + 19800;
// market-moving headlines as small markers on the candle they were published in (the last 3 days; only with the News option)
function newsMarkers() {
  const out = [], n = lastData && lastData.news, c = lastData && lastData.candles;
  if (!opts.news || !n || !c || !c.length) return out;
  const by = new Map();
  (n.marks || []).forEach((it) => {
    const t = it.published + 19800;
    if (t < c[0].time || t > c[c.length - 1].time + 3600) return;
    let lo = 0, hi = c.length - 1;                                   // the last candle that started at or before the headline
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (c[mid].time <= t) lo = mid; else hi = mid - 1; }
    const tag = (it.tags.find((x) => !['index', 'big_move'].includes(x)) || it.tags[0] || 'news').toUpperCase();
    const key = c[lo].time;
    if (!by.has(key)) by.set(key, new Set());
    by.get(key).add(tag);
  });
  by.forEach((tags, time) => out.push({ time: time, position: 'aboveBar', shape: 'circle', color: '#f3b94d', size: 1, text: [...tags].slice(0, 2).join(' ') }));
  return out;
}
const IDEA_COLORS = { 'SUCCESS': '#2bd4b4', 'FAILED': '#ff7a70', 'TIME EXIT': '#f3b94d' };
function ideaMarkers() {
  const out = [];
  const p = lastData && lastData.plan;
  if (opts.signal && p && p.signal !== 'NONE' && p.signal_time) {
    out.push({ time: chartTime(p.signal_time), position: 'inBar', shape: 'square', color: '#f3b94d', size: 1, text: 'signal' });
    if (p.mode === 'confirm' && p.decision_time && p.decision_time !== p.signal_time) {
      out.push({ time: chartTime(p.decision_time), position: 'inBar', shape: 'circle', color: '#7ee8d6', size: 1, text: 'confirm' });
    }
  }
  if (opts.ideas && histData) {
    histData.items.forEach((it) => {
      if (it.index !== state.index.toUpperCase() || it.interval !== state.interval || it.label === 'SKIPPED') return;
      out.push({ time: chartTime(it.sort), position: it.side === 'CE' ? 'belowBar' : 'aboveBar', shape: 'square',
        color: IDEA_COLORS[it.label] || '#9aa8b6', size: 1,
        text: it.side + ' ' + (it.r_net === null ? '\u2026' : rUnit(it.r_net)) });
    });
  }
  return out;
}
function applyChartOpts() {
  ema9Series.applyOptions({ visible: opts.ema9 });
  ema21Series.applyOptions({ visible: opts.ema21 });
  vwapSeries.forEach((x) => x.applyOptions({ visible: opts.vwap }));
  const marks = (lastData && opts.arrows ? lastData.markers : []).concat(lastData ? ideaMarkers() : []).concat(newsMarkers());
  series.setMarkers(marks.sort((a, b) => a.time - b.time));
  levelLines.forEach((x) => series.removePriceLine(x));
  levelLines = [];
  drawZones();
  drawRiskReward();
  drawPanels();
  if (!lastData) return;
  const lv = lastData.levels || {}, ch = lastData.chain;
  const add = (price, color, title, style) => {
    if (price === null || price === undefined) return;
    levelLines.push(series.createPriceLine({ price: price, color: color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title: title }));
  };
  if (opts.dayopen && lv.day_open !== undefined && lv.day_open !== null) {
    const gap = (lv.gap_pct === null || lv.gap_pct === undefined) ? '' : ' (gap ' + (lv.gap_pct >= 0 ? '+' : '') + lv.gap_pct.toFixed(2) + '%)';
    add(lv.day_open, '#8794a3', 'Open' + gap, 1);
  }
  if (opts.prev) { add(lv.pdh, '#9aa8b6', 'PD high', 2); add(lv.pdl, '#9aa8b6', 'PD low', 2); add(lv.pdc, '#9aa8b6', 'PD close', 1); }
  if (opts.orange) { add(lv.or_high, '#7ee8d6', 'OR high', 2); add(lv.or_low, '#7ee8d6', 'OR low', 2); }
  if (opts.swing) { add(lv.swing_high, '#6d8bb0', 'Swing high', 1); add(lv.swing_low, '#6d8bb0', 'Swing low', 1); }
  if (opts.pivots && lastData.pivots) {
    const pv = lastData.pivots;
    ['R3', 'R2', 'R1'].forEach((k) => add(pv[k], '#ff7a70', k, 1));
    add(pv.P, '#c9a0ff', 'Pivot', 0);
    ['S1', 'S2', 'S3'].forEach((k) => add(pv[k], '#2bd4b4', k, 1));
    add(pv.cpr_top, '#c9a0ff', 'CPR top', 2);
    add(pv.cpr_bottom, '#c9a0ff', 'CPR bottom', 2);
  }
  if (opts.walls && ch) {
    if (ch.call_wall) add(ch.call_wall.strike, '#ff7a70', 'Call wall', 3);
    if (ch.put_wall) add(ch.put_wall.strike, '#2bd4b4', 'Put wall', 3);
  }
}
const ZONE_COLORS = { time: 'rgba(135,148,163,0.16)', expiry: 'rgba(255,122,112,0.16)' };
function drawZones() {
  const z = lastData && opts.zones ? lastData.zones || [] : [];
  zoneSeries.setData(z.map((p) => ({ time: p.time, value: 1, color: ZONE_COLORS[p.kind] || ZONE_COLORS.time })));
}
function drawRiskReward() {
  const p = lastData && lastData.plan;
  const on = opts.rr && p && p.signal !== 'NONE' && p.decision_time;
  if (!on) { rrSeries.forEach((x) => chart.removeSeries(x)); rrSeries = []; return; }
  const from = chartTime(p.decision_time), times = lastData.candles.map((c) => c.time).filter((t) => t >= from);
  const make = (value, rgba) => {
    const x = chart.addBaselineSeries({ baseValue: { type: 'price', price: p.entry }, lineWidth: 1,
      topLineColor: 'rgba(0,0,0,0)', bottomLineColor: 'rgba(0,0,0,0)', topFillColor1: rgba, topFillColor2: rgba,
      bottomFillColor1: rgba, bottomFillColor2: rgba, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    x.setData(times.map((t) => ({ time: t, value: value })));
    return x;
  };
  rrSeries.forEach((x) => chart.removeSeries(x));
  rrSeries = [make(p.target, 'rgba(43,212,180,0.20)'), make(p.stop, 'rgba(255,122,112,0.20)')];
}
function panelData(def) {
  const m = new Map(((lastData.panels || {})[def.data] || []).map((x) => [x.time, x.value]));
  return lastData.candles.map((c) => {
    if (!m.has(c.time)) return { time: c.time };
    const v = m.get(c.time);
    const out = { time: c.time, value: v };
    if (def.kind === 'hist') out.color = v >= def.ref ? 'rgba(77,163,255,0.75)' : 'rgba(135,148,163,0.6)';
    if (def.kind === 'hist2') out.color = v >= 0 ? 'rgba(43,212,180,0.75)' : 'rgba(255,122,112,0.75)';
    return out;
  });
}
// the three MACD series, one point per candle (an empty point where there is no value yet)
function alignedLine(key) {
  const m = new Map(((lastData.panels || {})[key] || []).map((x) => [x.time, x.value]));
  return lastData.candles.map((c) => (m.has(c.time) ? { time: c.time, value: m.get(c.time) } : { time: c.time }));
}
function macdHistogram() {
  return alignedLine('macd_hist').map((x) => (x.value === undefined ? x
    : Object.assign(x, { color: x.value >= 0 ? 'rgba(43,212,180,0.75)' : 'rgba(255,122,112,0.75)' })));
}
function drawPanels() {
  const host = $('subPanels');
  PANELS.forEach((def) => {
    const entry = subCharts[def.key];
    if (!opts[def.key] || !lastData) {
      if (entry) { entry.chart.remove(); entry.box.remove(); delete subCharts[def.key]; }
      return;
    }
    const data = def.kind === 'macd' ? macdHistogram() : panelData(def), has = data.some((x) => x.value !== undefined);
    let e = entry;
    if (!e) {
      const box = h('div', 'subpanel', null, [h('div', 'subtitle', def.title), h('div', 'subchart')]);
      host.appendChild(box);
      const c = LightweightCharts.createChart(box.lastChild, Object.assign({ autoSize: true, handleScroll: false, handleScale: false,
        crosshair: { mode: 0 } }, chartOptions(THEMES[theme])));
      c.applyOptions({ timeScale: { visible: false } });
      const fixed = def.range ? { autoscaleInfoProvider: () => ({ priceRange: { minValue: def.range[0], maxValue: def.range[1] } }) } : {};
      const ser = def.kind === 'line'
        ? c.addLineSeries(Object.assign({ color: def.color, lineWidth: 2, priceLineVisible: false, lastValueVisible: true }, fixed))
        : c.addHistogramSeries({ color: def.color, priceLineVisible: false, lastValueVisible: false });
      (def.refs || [{ price: def.ref, title: def.refTitle }]).forEach((r) =>
        ser.createPriceLine({ price: r.price, color: '#8794a3', lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: r.title }));
      e = subCharts[def.key] = { chart: c, series: ser, box: box };
      if (def.kind === 'macd') {
        e.line = c.addLineSeries({ color: '#4da3ff', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
        e.sig = c.addLineSeries({ color: '#f3b94d', lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
      }
      const range = chart.timeScale().getVisibleLogicalRange();
      if (range) c.timeScale().setVisibleLogicalRange(range);
    }
    e.series.setData(data);
    if (def.kind === 'macd') {
      e.line.setData(alignedLine('macd'));
      e.sig.setData(alignedLine('macd_signal'));
    }
    let note = e.box.querySelector('.nodata');
    if (!has && !note) { note = h('div', 'nodata', 'No data for the days on screen yet.'); e.box.appendChild(note); }
    if (has && note) note.remove();
  });
}
chart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
  if (!range) return;
  Object.values(subCharts).forEach((e) => e.chart.timeScale().setVisibleLogicalRange(range));
});
// ---- chart options: legend toggles, the Overlays and Panels menus, zoom buttons ----
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const EXCH = { nifty: 'NSE', sensex: 'BSE' };
const niceDate = (iso) => { const p = String(iso).split('-'); return p.length === 3 ? p[2] + ' ' + MON[Number(p[1]) - 1] + ' ' + p[0] : String(iso); };
const todayLabel = () => { const t = new Date(); return String(t.getDate()).padStart(2, '0') + ' ' + MON[t.getMonth()]; };
const intIn = (n) => Math.round(n).toLocaleString('en-IN');
const cap1 = (s) => String(s).charAt(0).toUpperCase() + String(s).slice(1).toLowerCase();
const OVERLAY_OPTS = CHART_OPTS.filter((o) => o.key.indexOf('p_') !== 0);
const PANEL_OPTS = CHART_OPTS.filter((o) => o.key.indexOf('p_') === 0);
const OVERLAY_GROUPS = [
  ['Indicators', ['vwap', 'ema9', 'ema21']],
  ['Key levels', ['prev', 'orange', 'swing', 'pivots', 'walls', 'dayopen']],
  ['Marks', ['arrows', 'signal', 'ideas', 'news']],
  ['Zones', ['zones', 'rr']],
];
const ZOOMS = [['50', 50], ['100', 100], ['All', 0]];
let zoomN = parseInt(store.get('cs.zoom', '100'), 10);
if ([0, 50, 100].indexOf(zoomN) < 0) zoomN = 100;
function applyZoom() {
  if (zoomN === 0) chart.timeScale().fitContent();
  else chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, lastN - zoomN), to: lastN + 5 });
}
function syncZoom() {
  document.querySelectorAll('#zoomBox .zb').forEach((b) => b.setAttribute('aria-pressed', String(Number(b.dataset.n) === zoomN)));
}
function swatch(o) { const i = h('i'); i.style.background = o.color; return i; }
function refreshOptUI() {
  $('ovCount').textContent = String(OVERLAY_OPTS.filter((o) => opts[o.key]).length);
  $('pnCount').textContent = String(PANEL_OPTS.filter((o) => opts[o.key]).length);
  document.querySelectorAll('#indLegend .indb').forEach((b) => b.setAttribute('aria-pressed', String(!!opts[b.dataset.k])));
  document.querySelectorAll('.menu input[data-k]').forEach((c) => { c.checked = !!opts[c.dataset.k]; });
}
function toggleOpt(key) {
  opts[key] = !opts[key];
  store.set('cs.opt.' + key, opts[key] ? '1' : '0');
  refreshOptUI();
  applyChartOpts();
}
function buildMenu(menu, groups) {
  clear(menu);
  groups.forEach((g) => {
    if (g[0]) menu.appendChild(h('div', 'mgroup', g[0]));
    g[1].forEach((k) => {
      const o = CHART_OPTS.find((x) => x.key === k);
      const cb = document.createElement('input');
      cb.type = 'checkbox'; cb.dataset.k = k;
      cb.addEventListener('change', () => toggleOpt(k));
      menu.appendChild(h('label', 'mi', null, [cb, swatch(o), document.createTextNode(o.label)]));
    });
  });
}
function closeMenus() {
  [['ovBtn', 'ovMenu'], ['pnBtn', 'pnMenu']].forEach((p) => { $(p[1]).hidden = true; $(p[0]).setAttribute('aria-expanded', 'false'); });
}
function buildChartOpts() {
  const leg = clear($('indLegend'));
  ['vwap', 'ema9', 'ema21'].forEach((k) => {
    const o = CHART_OPTS.find((x) => x.key === k);
    const b = h('button', 'indb', null, [swatch(o), document.createTextNode(o.label)]);
    b.type = 'button'; b.dataset.k = k;
    b.addEventListener('click', () => toggleOpt(k));
    leg.appendChild(b);
  });
  buildMenu($('ovMenu'), OVERLAY_GROUPS);
  buildMenu($('pnMenu'), [['', PANEL_OPTS.map((o) => o.key)]]);
  [['ovBtn', 'ovMenu'], ['pnBtn', 'pnMenu']].forEach((p) => {
    $(p[0]).addEventListener('click', (e) => {
      e.stopPropagation();
      const willOpen = $(p[1]).hidden;
      closeMenus();
      $(p[1]).hidden = !willOpen;
      $(p[0]).setAttribute('aria-expanded', String(willOpen));
    });
    $(p[1]).addEventListener('click', (e) => e.stopPropagation());
  });
  document.addEventListener('click', closeMenus);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMenus(); });
  const zb = $('zoomBox');
  ZOOMS.forEach((z) => {
    const b = h('button', 'zb', z[0]);
    b.type = 'button'; b.dataset.n = String(z[1]);
    b.addEventListener('click', () => { zoomN = z[1]; store.set('cs.zoom', String(zoomN)); syncZoom(); applyZoom(); });
    zb.appendChild(b);
  });
  syncZoom();
  refreshOptUI();
}
let detailChart = null, detailSeries = null;

buildChartOpts();

function applyTheme(t) {
  theme = t;
  document.documentElement.setAttribute('data-theme', t);
  store.set('cs.theme', t);
  const c = THEMES[t];
  chart.applyOptions(chartOptions(c)); series.applyOptions(seriesOptions(c));
  Object.values(subCharts).forEach((e) => { e.chart.applyOptions(chartOptions(c)); e.chart.applyOptions({ timeScale: { visible: false } }); });
  if (detailChart) { detailChart.applyOptions(chartOptions(c)); detailSeries.applyOptions(seriesOptions(c)); }
  $('themeBtn').textContent = t === 'dark' ? '\u2600' : '\u263E';
  $('themeBtn').title = t === 'dark' ? 'Switch to light theme' : 'Switch to dark theme';
}

let needFit = true, lastN = 0, planLines = [], lastJournalSig = null, nextAt = 0;

// ---------------- controls ----------------
function syncControls() {
  document.querySelectorAll('#indexSeg button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.v === state.index)));
  document.querySelectorAll('#intervalSeg button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.v === state.interval)));
  $('source').value = state.source;
  $('chartTitle').textContent = NAMES[state.index] + ' · ' + EXCH[state.index] + ' · ' + state.interval.replace('m', ' min');
  $('instName').textContent = NAMES[state.index];
}
function setState(key, value) {
  if (state[key] === value) return;
  state[key] = value; store.set('cs.' + key, value);
  needFit = true; syncControls(); load(true);
}
document.querySelectorAll('#indexSeg button').forEach((b) => b.addEventListener('click', () => setState('index', b.dataset.v)));
document.querySelectorAll('#intervalSeg button').forEach((b) => b.addEventListener('click', () => setState('interval', b.dataset.v)));
$('source').addEventListener('change', (e) => setState('source', e.target.value));
$('refresh').addEventListener('click', () => load(true));
$('themeBtn').addEventListener('click', () => applyTheme(theme === 'dark' ? 'light' : 'dark'));
$('errorClose').addEventListener('click', () => $('error').classList.remove('show'));
$('resetView').addEventListener('click', () => { fitRecent(); });

function fitRecent() { applyZoom(); }
function showError(msg) { $('errorText').textContent = msg; $('error').classList.add('show'); }
function hideError() { $('error').classList.remove('show'); }

// ---------------- small builders ----------------
function badge(leans) { return h('span', 'badge ' + leans, leans === 'WAIT' ? 'WAIT' : 'leans ' + leans); }
function addLine(price, color, title) {
  planLines.push(series.createPriceLine({ price: price, color: color, lineWidth: 2, lineStyle: 2, axisLabelVisible: true, title: title }));
}
function kv(parent, k, v, cls) {
  parent.appendChild(h('div', 'row', null, [h('span', 'k', k), h('span', 'v' + (cls ? ' ' + cls : ''), v)]));
}
function checkItem(r) {
  return h('div', 'check ' + (r.ok ? 'ok' : 'no'), null, [h('span', 'ic', r.ok ? '\u2714' : '\u2718'), h('span', 'tx', r.text)]);
}
function tile(cls, label, value, note) {
  return h('div', 'tile ' + cls, null, [h('div', 'lbl', label), h('div', 'val', value), note ? h('div', 'note', note) : null]);
}

// ---------------- decision banner ----------------
const ICONS = {
  none: '<path d="M8 5v14M16 5v14"/>',
  ce: '<path d="M12 19V5M5 12l7-7 7 7"/>',
  pe: '<path d="M12 5v14M5 12l7 7 7-7"/>',
};
function setIcon(kind) {
  $('dIcon').innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICONS[kind] + '</svg>';
}
function renderDecision(d) {
  const p = d.plan;
  const box = $('decision');
  const right = clear($('dRight'));
  const tag = $('dTag');
  const strip = $('dStrip');
  let practice = d.delayed
    ? 'Practice only: data is about ' + d.data_lag_min + ' min old (free Yahoo is delayed). Use Angel One for live data.'
    : (!d.market_open ? 'Practice only: market is closed, this is the last session.' : '');
  if (d.risk && d.risk.reached) practice = (practice ? practice + ' ' : '') + 'Daily limit reached: new ideas are skipped, no alert.';

  if (p.signal === 'NONE') {
    box.className = 'decision none';
    setIcon('none');
    $('dKicker').textContent = 'Trade idea';
    $('dTitle').textContent = 'No trade right now';
    $('dSub').textContent = p.message || d.summary;
    strip.textContent = 'Most of the time there is no good setup, and that is normal. The filters are strict on purpose. ' +
      'Waiting is a decision. The checklist on the right shows what is missing.';
  } else {
    const isCE = p.signal === 'CE';
    box.className = 'decision ' + (isCE ? 'ce' : 'pe');
    setIcon(isCE ? 'ce' : 'pe');
    strip.textContent = '';
    $('dKicker').textContent = 'Trade idea \u00B7 ' + (isCE ? 'bullish' : 'bearish');
    $('dTitle').textContent = (isCE ? 'Buy CE (call)' : 'Buy PE (put)') + ' idea';
    $('dSub').textContent = p.status || 'A setup is confirmed.';
    const o = p.option_levels;
    const wrap = h('div');
    wrap.appendChild(h('div', 'what', null, [
      document.createTextNode(o ? 'What to buy: ' : 'Index levels for '),
      h('b', null, p.option + (o ? '  \u00B7 expiry ' + o.expiry : '')),
    ]));
    const tiles = h('div', 'tiles');
    if (o) {
      tiles.appendChild(tile('buy', 'Buy price', rs(o.entry_price), 'Now ' + rs(o.now_price)));
      const lot = p.lot;
      tiles.appendChild(tile('stop', 'Stop loss', rs(o.stop_price),
        'Loss ' + rs(o.loss_per_unit) + ' / unit' + (lot ? ' \u00B7 ' + rs0(lot.loss) + ' per lot' : '')));
      tiles.appendChild(tile('target', 'Target', rs(o.target_price),
        'Profit ' + rs(o.profit_per_unit) + ' / unit' + (lot ? ' \u00B7 ' + rs0(lot.profit) + ' per lot' : '')));
    } else {
      tiles.appendChild(tile('buy', 'Index buy', fmt(p.entry), p.option + ' (ATM)'));
      tiles.appendChild(tile('stop', 'Index stop', fmt(p.stop), 'Risk ' + p.risk_points.toFixed(1) + ' pts'));
      tiles.appendChild(tile('target', 'Index target', fmt(p.target), 'Reward ' + p.reward_points.toFixed(1) + ' pts'));
    }
    wrap.appendChild(tiles);
    right.appendChild(wrap);
  }
  tag.style.display = practice ? '' : 'none';
  tag.textContent = practice;
}

// ---------------- live analysis (4 steps in the banner, facts under the chart, dropped setups) ----------------
function factTile(label, value, note, cls) {
  const t = h('div', 'ftile', null, [h('span', 'lbl', label), h('span', 'val' + (cls ? ' ' + cls : ''), value)]);
  if (note) t.title = note;
  return t;
}
function toggleWhy() {
  const p = $('whyPanel'), open = p.hidden;
  p.hidden = !open;
  $('whyBtn').setAttribute('aria-expanded', String(open));
}

function factFromText(f) {
  let m;
  if ((m = /^(.*?) ([\d,]+) \(price is (above|below)\)$/.exec(f))) return factTile(m[1], m[2], 'Price is ' + m[3], 'amber');
  if ((m = /^Opening gap ([+-][\d.]+%)$/.exec(f))) return factTile('Opening gap', m[1], 'vs previous close');
  if ((m = /^Volume ([\d.]+)x average$/.exec(f))) return factTile('Volume', m[1] + '\u00D7', 'of average');
  if (/^Volume not available/.test(f)) return factTile('Volume', '--', 'not available for this data');
  return factTile('Fact', f, '');
}
const STEP_MARK = {
  ok: ['Pass', '<path d="M4 12.5l5 5L20 6.5"/>'],
  fail: ['Fail', '<path d="M6 6l12 12M18 6L6 18"/>'],
  wait: ['Waiting', '<path d="M5 12h14"/>'],
};
function renderLean(d) {
  const lb = clear($('leanBox')), nb = clear($('nearBox')), a = d.analysis;
  if (!a || !a.lean) return;
  const L = a.lean;
  const word = L.lean === 'CE' ? 'Leans CE (up)' : L.lean === 'PE' ? 'Leans PE (down)' : 'Mixed';
  lb.appendChild(h('div', 'lh', null, [h('span', 'cap2', 'Market lean'),
    h('span', 'badge ' + (L.lean === 'MIXED' ? 'WAIT' : L.lean), word), h('span', 'lt', L.text)]));
  const chips = h('div', 'vchips');
  L.signals.forEach((s) => chips.appendChild(h('span', 'vchip ' + (s.vote > 0 ? 'up' : s.vote < 0 ? 'down' : ''),
    s.label + ' ' + (s.vote > 0 ? '\u2191' : s.vote < 0 ? '\u2193' : '?'))));
  lb.appendChild(chips);
  lb.appendChild(h('div', 'note2', 'Context only. It has not been shown to predict anything, and no rule uses it.'));

  const c = a.closest;
  nb.appendChild(h('div', 'lh', null, [h('span', 'cap2', 'Closest to an idea \u00B7 last hour')]));
  if (!c || (!c.best && !c.forming)) {
    nb.appendChild(h('div', 'nsub', 'No pattern in the last hour, so nothing is close to an idea.'));
    return;
  }
  if (c.forming) nb.appendChild(h('div', 'nsub', c.forming));
  if (c.best) {
    const b = c.best;
    nb.appendChild(h('div', 'lh', null, [h('span', 'nm', b.setup), h('span', 'badge ' + b.side, b.side),
      h('span', 'lt', b.time + ' \u00B7 ' + (b.is_idea ? 'all checks passed' : b.passed + ' of ' + b.total + ' checks'))]));
    const bar = h('div', 'pbar');
    for (let k = 0; k < b.total; k++) bar.appendChild(h('i', k < b.passed ? 'on' : ''));
    nb.appendChild(bar);
    if (!b.is_idea) nb.appendChild(h('div', 'nsub', 'Blocked by: ' + b.blockers.join(' \u00B7 ')));
  }
}
function renderAnalysis(d) {
  const a = d.analysis, stepsBox = clear($('anSteps')), note = $('stepNote'), rej = clear($('rejected')), ft = clear($('factTiles'));
  if (!a) { note.textContent = 'Analysis is not available right now.'; rej.textContent = '--'; $('anNext').textContent = ''; return; }
  $('anNext').textContent = a.next_candle_closes ? '· next candle closes ' + a.next_candle_closes : '';
  a.steps.forEach((s, n) => {
    const mark = STEP_MARK[s.state] || STEP_MARK.wait;
    const sr = h('span', 'sr');
    sr.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + mark[1] + '</svg>';
    sr.title = mark[0];
    const el = h('div', 'step ' + s.state, null, [
      h('div', 'st', null, [h('span', 'sn', '0' + (n + 1)), h('span', null, s.title), sr]),
      h('div', 'sd', s.detail),
    ]);
    el.title = s.detail + ' (click for every check)';
    el.addEventListener('click', toggleWhy);
    stepsBox.appendChild(el);
  });
  note.textContent = a.headline;
  (a.facts || []).forEach((f) => ft.appendChild(factFromText(f)));
  if (!a.rejected.length) { rej.textContent = 'None in the recent candles.'; return; }
  a.rejected.forEach((r) => {
    const m = / leans (CE|PE)$/.exec(r.setup);
    rej.appendChild(h('div', 'item', null, [
      h('div', 'top', null, [
        h('span', null, null, [h('span', 't', r.time), h('b', null, m ? r.setup.slice(0, m.index) : r.setup)]),
        m ? h('span', 'badge ' + m[1], m[1]) : null,
      ]),
      h('div', 'why', r.why),
    ]));
  });
}

// ---------------- option chain: open interest facts ----------------
function renderChain(d) {
  const c = d.chain, box = clear($('oiBody')), pcr = clear($('pcrBox')), facts = clear($('oiFacts')), more = $('oiMore');
  $('oiLive').textContent = '';
  if (!c) {
    $('oiExpiry').textContent = 'Expiry --';
    box.className = 'muted'; box.textContent = 'No option data yet. Run: python candle_store.py backfill-options';
    more.hidden = true; facts.hidden = true;
    return;
  }
  box.className = '';
  $('oiExpiry').textContent = 'Expiry ' + niceDate(c.expiry);
  $('oiLive').textContent = c.source === 'live' ? 'Live · ' + String(c.as_of).split(' ').pop() : 'Saved ' + c.as_of;
  const oi = (n) => n >= 1e5 ? (n / 1e5).toFixed(1) + 'L' : n >= 1e3 ? (n / 1e3).toFixed(0) + 'k' : String(Math.round(n));
  const sgn = (n) => (n > 0 ? '+' : n < 0 ? '-' : '') + oi(Math.abs(n));
  const ft = $('factTiles');
  ft.appendChild(factTile('Put/Call OI', c.pcr === null ? '--' : c.pcr.toFixed(2),
    c.pcr === null ? '' : (c.pcr > 1 ? 'more puts than calls' : 'more calls than puts')));
  if (c.call_wall) ft.appendChild(factTile('Call wall', intIn(c.call_wall.strike), 'most call OI', 'down'));
  if (c.put_wall) ft.appendChild(factTile('Put wall', intIn(c.put_wall.strike), 'most put OI', 'up'));

  const max = Math.max(1, ...c.rows.map((r) => Math.max(r.ce || 0, r.pe || 0)));
  let near = c.rows[0];
  c.rows.forEach((r) => { if (Math.abs(r.strike - c.spot) < Math.abs(near.strike - c.spot)) near = r; });
  const grid = h('div', 'oi-grid');
  [['dce', 'Δ OI'], ['ce', 'Calls (CE)'], ['stk', 'Strike'], ['pe', 'Puts (PE)'], ['dpe', 'Δ OI']].forEach((x) => grid.appendChild(h('div', 'oi-hd ' + x[0], x[1])));
  c.rows.forEach((r) => {
    const isNear = r === near;
    const chg = (v, side) => h('div', 'oi-c chg ' + (side === 'pe' ? 'dpe' : 'dce'), v === null ? '' : sgn(v));
    const bar = (side) => {
      const v = r[side];
      const fill = h('div', 'fill');
      fill.style.width = (v ? Math.max(4, v / max * 100) : 0) + '%';
      return h('div', 'oi-c bar ' + side, null, [fill, h('span', null, v === null ? '--' : oi(v))]);
    };
    grid.appendChild(chg(r.ce_chg, 'ce'));
    grid.appendChild(bar('ce'));
    grid.appendChild(h('div', 'oi-c stk' + (isNear ? ' near' : ''), String(r.strike)));
    grid.appendChild(bar('pe'));
    grid.appendChild(chg(r.pe_chg, 'pe'));
  });
  box.appendChild(grid);

  pcr.appendChild(h('div', null, null, [
    h('div', null, null, [h('span', 'big', c.pcr === null ? '--' : c.pcr.toFixed(2)), h('span', 'lab', 'Put / Call OI')]),
    h('div', 'sm', c.pcr === null ? '' : (c.pcr > 1 ? 'More put OI than call OI' : 'More call OI than put OI')),
  ]));
  const walls = h('div', 'walls');
  if (c.call_wall) { walls.appendChild(h('span', null, 'Call wall')); walls.appendChild(h('b', 'down', intIn(c.call_wall.strike))); }
  if (c.put_wall) { walls.appendChild(h('span', null, 'Put wall')); walls.appendChild(h('b', 'up', intIn(c.put_wall.strike))); }
  pcr.appendChild(walls);

  (c.facts || []).forEach((f) => facts.appendChild(h('li', null, f)));
  more.hidden = !(c.facts && c.facts.length);
}

// ---------------- why (checklist) ----------------
function renderWhy(d) {
  const p = d.plan, box = clear($('why'));
  box.className = '';
  if (!p.reasons || !p.reasons.length) {
    box.className = 'muted';
    box.textContent = 'No candle pattern to check yet. When one appears, every check will be listed here.';
    return;
  }
  const pips = h('div', 'pips');
  for (let i = 0; i < p.max_score; i++) pips.appendChild(h('span', 'pip' + (i < p.score ? ' on' : '')));
  pips.appendChild(h('span', null, 'Agreement ' + p.score + ' of ' + p.max_score + ' (needs 3)'));
  box.appendChild(pips);
  const req = p.reasons.filter((r) => r.required), bonus = p.reasons.filter((r) => !r.required);
  if (req.length) { box.appendChild(h('div', 'group', 'Must pass')); req.forEach((r) => box.appendChild(checkItem(r))); }
  if (bonus.length) { box.appendChild(h('div', 'group', 'Bonus points')); bonus.forEach((r) => box.appendChild(checkItem(r))); }
}

// ---------------- trade details ----------------
function renderTrade(d) {
  planLines.forEach((l) => series.removePriceLine(l));
  planLines = [];
  const p = d.plan, card = $('cardTrade');
  if (p.signal === 'NONE') { card.style.display = 'none'; return; }
  card.style.display = '';
  const box = clear($('trade'));
  const o = p.option_levels;

  if (o) {
    const head = h('div', 'row', null, [
      h('span', 'k', 'Option price source'),
      h('span', 'badge-src ' + (o.price_source === 'live' ? 'live' : 'est'), o.price_source === 'live' ? 'LIVE price' : 'ESTIMATE'),
    ]);
    box.appendChild(head);
    kv(box, 'Option', p.option + ' \u00B7 ' + o.expiry);
    // buy / stop loss / target prices, the price now and loss / profit per unit are in the banner tiles above
    box.appendChild(h('div', 'muted small', (o.price_source === 'live' ? 'Live option price used. ' : 'ESTIMATE only. The real price in Groww can differ. ') + o.note));
    if (o.warning) box.appendChild(h('div', 'box warn', o.warning));
  } else {
    kv(box, 'Option', p.option + ' (ATM)');
  }
  box.appendChild(h('div', 'group', 'On the index chart'));
  kv(box, 'Buy at', fmt(p.entry));
  kv(box, 'Stop loss at', fmt(p.stop), 'down');
  kv(box, 'Target at', fmt(p.target), 'up');
  kv(box, 'Risk : reward', p.risk_points.toFixed(1) + ' : ' + p.reward_points.toFixed(1) + ' points');
  const rm = p.context && p.context.room;
  if (rm) {
    kv(box, 'Next key level', rm.name + ' ' + fmt(rm.price));
    kv(box, 'Distance to it', rm.points.toFixed(0) + ' points \u00B7 ' + rm.r.toFixed(1) + ' R', rm.r < 2 ? 'down' : 'up');
    box.appendChild(h('div', 'muted small', rm.r < 2
      ? 'It is before the 2 R target: price often stalls or turns at a level like this. Only information, no rule uses it.'
      : 'There is room for the 2 R target before it. Only information, no rule uses it.'));
  } else if (p.context) {
    box.appendChild(h('div', 'muted small', 'No key level (previous day, opening range, recent swing) between the entry and the target.'));
  }

  if (p.lot) {
    box.appendChild(h('div', 'group', 'Per lot (' + p.lot.size + ' units)'));
    kv(box, 'Profit if the target is hit', '+' + rs0(p.lot.profit), 'up');
    kv(box, 'Loss if the stop loss is hit', '-' + rs0(p.lot.loss), 'down');
    box.appendChild(h('div', 'muted small', 'Before brokerage, taxes and the bid-ask gap. Buying more lots multiplies both numbers.'));
  }
  if (p.sizing) {
    const z = p.sizing;
    box.appendChild(h('div', 'group', 'Position size (your risk settings)'));
    kv(box, 'Risk budget', rs(z.budget) + ' (' + z.risk_pct + '% of ' + rs(z.capital) + ')');
    kv(box, 'Lot size', String(z.lot_size));
    kv(box, 'Loss per lot at the stop', rs(z.loss_per_lot), 'down');
    kv(box, 'Lots that fit', String(z.lots), z.lots ? 'up' : 'down');
    box.appendChild(h('div', 'muted small', z.note + '. This is a helper only, no order is placed.'));
  }

  if (p.memory) {
    const icon = p.memory.verdict === 'warns' ? '\u26A0 ' : p.memory.verdict === 'agrees' ? '\u2714 ' : '\u2139 ';
    box.appendChild(h('div', 'box ' + p.memory.verdict, icon + 'Memory: ' + p.memory.text));
  }

  const steps = (p.mode === 'confirm') ? [
    'The signal is already confirmed, so the entry zone is NOW. If you want this trade, act within the next candle.',
    'First check the real option price in Groww. If it is very different from the estimate, do not trade.',
    'Buy, then place a stop-loss order at the STOP LOSS option price and a sell order at the TARGET option price.',
    'If you miss this candle, skip the idea. Do not chase.',
  ] : [
    'Buy this option only when the index reaches the BUY level. Not before.',
    'Check the real price in Groww first. If it is very different from the estimate, do not trade.',
    'After buying, place a stop-loss order at the STOP LOSS option price and a sell order at the TARGET option price.',
    'If the index does not reach the BUY level within the next 2 candles, skip this idea.',
  ];
  const ol = h('ol');
  steps.forEach((s) => ol.appendChild(h('li', null, s)));
  const det = h('details', null, null, [h('summary', null, 'How to place this trade (step by step)'), h('div', 'inner', null, [ol])]);
  det.open = false;      // collapsed by default to keep the page short
  box.appendChild(det);

  addLine(p.entry, '#4da3ff', 'ENTRY');
  addLine(p.stop, '#ff7a70', 'STOP LOSS');
  addLine(p.target, '#2bd4b4', 'TARGET');
  if (rm) addLine(rm.price, '#9aa8b6', 'NEXT LEVEL');
}

// ---------------- market context (daily trend, last week, gap, ...; plain information) ----------------
function renderContext(d) {
  const card = $('cardContext'), box = clear($('ctxBody')), c = d.context;
  if (!c) { card.style.display = 'none'; return; }
  card.style.display = '';
  const sp = (v, dp) => (v === null || v === undefined ? '--' : (v >= 0 ? '+' : '−') + Math.abs(v).toFixed(dp === undefined ? 1 : dp) + '%');
  const grid = h('div', 'ctx');
  const add = (k, v, cls) => { grid.appendChild(h('div', 'k', k)); grid.appendChild(h('div', 'v' + (cls ? ' ' + cls : ''), v)); };
  if (c.trend) {
    const t = c.trend;
    add('Daily trend', t.label + ' · ' + sp(t.vs_ema_pct) + ' ' + (t.vs_ema_pct >= 0 ? 'above' : 'below') + ' 20-day avg. (' + fmt(t.ema20) + ')',
      t.label === 'Up' ? 'up' : t.label === 'Down' ? 'down' : '');
  } else {
    add('Daily trend', 'not enough history');
  }
  if (c.week) {
    const w = c.week;
    add('Last 5 days', fmt(w.low_5d) + ' – ' + fmt(w.high_5d) + (w.position_pct === null ? '' : ' · Price at ' + w.position_pct + '%'));
    if (w.prev_week_high !== undefined) add('Previous week', 'H ' + fmt(w.prev_week_high) + ' · L ' + fmt(w.prev_week_low) + ' · C ' + fmt(w.prev_week_close));
  }
  if (c.gap) {
    const g = c.gap;
    add('Today’s gap', g.label + ' ' + sp(g.pct, 1) + ' · ' + cap1(g.open_vs_prev) +(g.filled === null ? '' : g.filled ? ' · filled' : ' · not filled yet'),
      g.label === 'Gap up' ? 'up' : g.label === 'Gap down' ? 'down' : '');
  }
  if (c.prev_day) {
    const p = c.prev_day;
    add('Yesterday', cap1(p.color) + ' · ' + Math.round(p.range) + ' pts' + (p.close_location_pct === null ? '' : ' · Closed at ' + p.close_location_pct + '% of range'),
      p.color === 'green' ? 'up' : 'down');
  }
  if (c.today) {
    const t = c.today;
    add('Today so far', Math.round(t.range) + ' pts' + (t.range_vs_atr === null ? '' : ' · ' + t.range_vs_atr + '× avg.') + (t.position_pct === null ? '' : ' · Price at ' + t.position_pct + '% of range'));
  }
  if (c.year) add('Saved year', sp(c.year.from_high_pct) + ' from high · ' + sp(c.year.from_low_pct) + ' from low');
  if (c.vix) add('India VIX', c.vix.last.toFixed(1) + ' · ' + cap1(c.vix.label) + ' · 5-day avg. ' + c.vix.avg5.toFixed(1));
  box.appendChild(grid);

  const foot = h('div', 'ctxfoot');
  if (c.trend) foot.appendChild(h('div', null, sp(c.trend.change_5d_pct) + ' in 5 days · ' + sp(c.trend.change_20d_pct) + ' in 20 days · Previous close ' + fmt(c.trend.close)));
  const pv = d.pivots;
  if (pv) {
    foot.appendChild(h('div', null, null, [h('b', null, 'PIVOT '), document.createTextNode(fmt(pv.P) + ' · CPR ' + fmt(pv.cpr_bottom) + ' – ' + fmt(pv.cpr_top) + ' (' + pv.cpr_width_pct + '%)')]));
    foot.appendChild(h('div', 'pv', null, [
      h('span', null, 'R3 ' + fmt(pv.R3) + ' · R2 ' + fmt(pv.R2) + ' · R1 ' + fmt(pv.R1)),
      h('span', null, 'S1 ' + fmt(pv.S1) + ' · S2 ' + fmt(pv.S2) + ' · S3 ' + fmt(pv.S3)),
    ]));
  }
  if (foot.childNodes.length) box.appendChild(foot);
}

// ---------------- market news (stored from the publishers' RSS feeds) ----------------
let newsFilter = store.get('cs.newsFilter', 'ALL') === 'IMPORTANT' ? 'IMPORTANT' : 'ALL';
const IMPORTANT_TAGS = ['rbi', 'fed', 'inflation', 'gdp', 'budget', 'fii', 'geopolitics', 'big_move'];
function renderNews(d) {
  const card = $('cardNews'), box = clear($('newsList')), n = d.news;
  if (!n) { card.style.display = 'none'; return; }
  card.style.display = '';
  $('newsMeta').textContent = n.checked ? n.feeds_ok + ' of ' + n.feeds + ' feeds ok · Checked ' + n.checked : 'not fetched yet';
  document.querySelectorAll('#newsChips .chip').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.f === newsFilter)));
  const list = (n.latest || []).filter((it) => newsFilter === 'ALL' || it.important);
  if (!list.length) { box.appendChild(h('div', 'muted small', newsFilter === 'ALL' ? 'No stories stored yet. They arrive within a few minutes.' : 'No market-moving story among the latest ones.')); return; }
  const today = todayLabel();
  list.forEach((it) => {
    const a = h('a', null, it.title);
    a.href = it.link; a.target = '_blank'; a.rel = 'noopener noreferrer';
    const imp = it.tags.filter((t) => IMPORTANT_TAGS.indexOf(t) >= 0);
    const src = h('div', 'src', it.source + (it.date !== today ? ' · ' + it.date : ''));
    imp.forEach((t) => src.appendChild(h('span', 'tg', t.replace('_', ' '))));
    box.appendChild(h('div', 'ni', null, [h('span', 'nt', it.time), h('div', null, null, [a, src])]));
  });
}
document.querySelectorAll('#newsChips .chip').forEach((b) => b.addEventListener('click', () => {
  newsFilter = b.dataset.f; store.set('cs.newsFilter', newsFilter); if (lastData) renderNews(lastData);
}));

// ---------------- open ideas: where to keep your stop (trailing stop, advice only) ----------------
function renderOpenIdeas(d) {
  const card = $('cardOpen'), box = clear($('openIdeas')), list = d.open_ideas || [];
  card.style.display = list.length ? '' : 'none';
  if (!list.length) return;
  list.forEach((it) => {
    const a = it.advice, moved = !!a.active;
    let advLine, nextLine;
    if (!a.has_prices) {
      advLine = [document.createTextNode('No option prices were saved for this idea, so the trailing stop cannot be worked out.')];
      nextLine = 'Keep your first stop.';
    } else if (moved) {
      advLine = [h('b', null, 'Move your stop to ' + rs(a.stop_option)),
                 document.createTextNode(' \u00B7 highest price so far ' + rs(a.high_option) + ' \u00B7 locks about ' + rs(a.locks) + ' per unit'
                   + (it.lot ? ' (' + rs(a.locks * it.lot.size) + ' per lot)' : ''))];
      nextLine = 'The stop follows the highest price, 15 rupees below it, and never moves down.';
    } else {
      advLine = [document.createTextNode('Keep your first stop at ' + rs(a.first_stop_option))];
      nextLine = 'Trailing starts when the option reaches ' + rs(a.start_option) + ' (buy +20 rupees). Highest so far ' + rs(a.high_option) + '.';
    }
    let lotLine = null;                                  // lot size: loss at the FIRST stop for one lot, and the lots that fit your budget
    if (it.lot) {
      const z = it.sizing;
      lotLine = h('div', 'muted small', 'Lot size ' + it.lot.size + ' · loss at the first stop about ' + rs(it.lot.loss) + ' per lot'
        + (z ? ' · budget ' + rs(z.budget) + ' → ' + (z.lots ? z.lots + ' lot' + (z.lots === 1 ? '' : 's') + ' fit' : 'even 1 lot is more than your budget') : ''));
    }
    box.appendChild(h('div', 'ladder-item', null, [
      h('div', null, null, [h('b', null, it.option), document.createTextNode('  \u00B7 ' + it.index + ' ' + it.interval + ' \u00B7 ' + it.date + ' ' + it.time)]),
      h('div', 'muted small', 'Bought near index ' + fmt(it.fill) + ' \u00B7 best gain so far ' + (a.peak_r >= 0 ? '+' : '') + a.peak_r + ' R'),
      lotLine,
      h('div', 'adv' + (moved ? ' moved' : ''), null, advLine),
      h('div', 'muted small', nextLine),
    ]));
  });
  box.appendChild(h('div', 'ladder-note', 'Trailing stop: the first stop stays until the option is 20 rupees above your buy price; then the stop follows the highest price, 15 rupees below it. '
    + 'In a one-year test it protected gains but did not raise the average result. '
    + 'Advice only. The paper results still use the first stop. Option prices are estimates.'));
}

// ---------------- daily risk limits (only shown when set in .env) ----------------

// ---------------- scoreboard ----------------

// ---------------- latest candle + recent ----------------

function renderCandle(d) {
  const l = d.latest;
  $('lcTime').textContent = l.time;
  $('lcO').textContent = fmt(l.open); $('lcH').textContent = fmt(l.high);
  $('lcL').textContent = fmt(l.low); $('lcC').textContent = fmt(l.close);
  $('lcColour').textContent = cap1(l.colour);
  $('lcDot').className = 'dotc ' + l.colour;
  $('lcTrend').textContent = cap1(l.trend_before);

  const box = clear($('patterns')), pb = $('lcPat');
  if (!l.patterns.length) {
    pb.textContent = 'No clear pattern'; pb.className = 'linkb'; box.hidden = true;
  } else {
    pb.textContent = l.patterns.map((p) => p.name).join(' + '); pb.className = 'linkb has';
    l.patterns.forEach((p) => {
      box.appendChild(h('div', 'pat', null, [
        h('div', null, null, [h('span', 'name', p.name), badge(p.leans)]),
        h('div', null, p.meaning),
        h('div', 'muted small', p.needs),
      ]));
    });
  }

  const rec = clear($('recent'));
  if (!d.recent.length) { rec.textContent = 'None found in the loaded candles.'; return; }
  d.recent.forEach((r) => {
    rec.appendChild(h('div', 'item', null, [
      h('span', 'what', null, [h('span', 't', r.time), document.createTextNode(r.patterns.join(' + '))]),
      h('span', 'badge ' + r.leans, r.leans),
    ]));
  });
}

// ---------------- top-level render ----------------
function syncDetailRow() {
  const vis = ['cardTrade', 'cardOpen'].some((id) => $(id).style.display !== 'none');
  $('detailRow').style.display = vis ? '' : 'none';
}
function render(d) {
  const up = d.prev_price === null || d.last_price >= d.prev_price;
  $('price').textContent = fmt(d.last_price);
  $('price').className = 'price ' + (up ? 'up' : 'down');
  if (d.prev_price !== null) {
    const diff = d.last_price - d.prev_price;
    $('change').textContent = (diff >= 0 ? '▲ ' : '▼ ') + fmt(Math.abs(diff)) + '  (' + (Math.abs(diff) / d.prev_price * 100).toFixed(2) + '%)';
    $('change').className = 'change ' + (diff >= 0 ? 'up' : 'down');
  } else { $('change').textContent = ''; }

  const pm = $('pMarket');
  pm.className = 'pill' + (d.market_open ? ' open' : '');
  $('pMarketText').textContent = d.market_open ? 'Market open' : 'Market closed';
  const pd = $('pData');
  pd.style.display = '';
  if (d.delayed) { pd.className = 'pill warn'; $('pDataText').textContent = 'Data ~' + d.data_lag_min + ' min old'; }
  else if (d.market_open) { pd.className = 'pill ok'; $('pDataText').textContent = 'Data up to date'; }
  else { pd.className = 'pill ok idle'; $('pDataText').textContent = 'Last session ' + d.newest_candle; }
  $('updated').textContent = d.updated + (d.candle_running ? ' · Candle running' : '') + (d.refreshing ? ' · refreshing' : '');

  renderDecision(d);
  renderAnalysis(d);
  renderLean(d);
  renderChain(d);
  renderOpenIdeas(d);
  renderNews(d);
  renderContext(d);
  renderWhy(d);
  renderTrade(d);
  syncDetailRow();
  renderCandle(d);
  renderHistMeta();
}

// ---------------- history + memory ----------------
let histData = null, histFilter = 'ALL', openKey = null, lastHistJson = '';
const resClass = (label) => label === 'TIME EXIT' ? 'TIME' : label;

function closeDetail() { if (detailChart) { detailChart.remove(); detailChart = null; detailSeries = null; } }

async function drawSnapshot(key, box) {
  try {
    const r = await fetch('/api/snapshot?key=' + encodeURIComponent(key));
    const s = await r.json();
    if (!r.ok) { box.textContent = s.error || 'No chart.'; box.className = 'muted'; box.style.height = 'auto'; return; }
    box.textContent = '';
    const c = THEMES[theme];
    detailChart = LightweightCharts.createChart(box, Object.assign({ autoSize: true }, chartOptions(c)));
    const ser = detailSeries = detailChart.addCandlestickSeries(seriesOptions(c));
    ser.setData(s.candles);
    const line = (price, color, title) => { if (price !== null) ser.createPriceLine({
      price: price, color: color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: title }); };
    line(s.entry, '#4da3ff', 'ENTRY'); line(s.stop, '#ff7a70', 'STOP'); line(s.target, '#2bd4b4', 'TARGET');
    const marks = [{ time: s.signal_time, position: s.side === 'CE' ? 'belowBar' : 'aboveBar',
                     color: '#4da3ff', shape: s.side === 'CE' ? 'arrowUp' : 'arrowDown', text: 'signal' }];
    if (s.exit_time) {
      const col = s.status === 'TARGET' ? '#2bd4b4' : s.status === 'STOP' ? '#ff7a70' : '#f3b94d';
      marks.push({ time: s.exit_time, position: 'aboveBar', color: col, shape: 'circle',
                   text: s.status === 'TARGET' ? 'target hit' : s.status === 'STOP' ? 'stop hit' : 'time exit' });
    }
    marks.sort((a, b) => a.time - b.time);
    ser.setMarkers(marks);
    detailChart.timeScale().fitContent();
  } catch (e) { box.textContent = 'Could not load chart.'; }
}

function buildDetail(it) {
  const left = h('div');
  left.appendChild(h('div', null, it.story));
  if (it.setup) { const su = h('div', 'muted small', it.setup); su.style.marginTop = '6px'; left.appendChild(su); }
  const lv = h('div'); lv.style.marginTop = '8px';
  const ol = it.option_levels;
  if (ol) {
    lv.appendChild(h('div', 'group', it.option + ' option price'));
    kv(lv, 'Buy at', rs(ol.entry_price), 'lvl-buy');
    kv(lv, 'Stop loss at', rs(ol.stop_price), 'down');
    kv(lv, 'Target at', rs(ol.target_price), 'up');
    kv(lv, 'Loss / profit per unit', '-' + rs(ol.loss_per_unit) + '  /  +' + rs(ol.profit_per_unit));
    if (it.room) kv(lv, 'Next key level at entry', it.room.name + ' ' + fmt(it.room.price) + ' (' + it.room.r.toFixed(1) + ' R ahead)');
    const lotSize = histData && histData.lot_sizes ? histData.lot_sizes[it.index] : null;
    if (lotSize) kv(lv, 'Per lot of ' + lotSize + ' (today\'s lot size)', '-' + rs0(ol.loss_per_unit * lotSize) + '  /  +' + rs0(ol.profit_per_unit * lotSize));
    const srcText = ol.captured === 'live'
      ? 'LIVE option price, saved at the moment this idea appeared.'
      : ol.captured === 'estimate_now'
        ? 'ESTIMATE, saved when this idea appeared (no live option price was available, so it uses India VIX). The real price in Groww can differ by 10 to 20%.'
        : 'ESTIMATE. This idea has no saved option price, so it is worked out from the index level and the saved India VIX. The real price in Groww can differ by 10 to 20%.';
    lv.appendChild(h('div', 'muted small', srcText));
  } else {
    lv.appendChild(h('div', 'group', it.index + ' index levels'));
    kv(lv, 'Buy at', fmt(it.entry), 'lvl-buy');
    kv(lv, 'Stop loss at', fmt(it.stop), 'down');
    kv(lv, 'Target at', fmt(it.target), 'up');
  }
  if (it.bars) kv(lv, 'Candles held', String(it.bars));
  if (it.peak_r !== null && it.bars) kv(lv, 'Best / worst point', '+' + it.peak_r.toFixed(1) + 'R / -' + it.dd_r.toFixed(1) + 'R');
  left.appendChild(lv);
  const rs2 = h('div'); rs2.style.marginTop = '8px';
  (it.reasons || []).forEach((r) => rs2.appendChild(checkItem(r)));
  left.appendChild(rs2);
  if (it.memory) left.appendChild(h('div', 'box ' + it.memory.verdict, 'Memory said at that time: ' + it.memory.text));

  const box = h('div', 'hchart');
  if (it.has_chart) drawSnapshot(it.key, box);
  else { box.className = 'muted'; box.style.height = 'auto'; box.textContent = 'The chart is saved when the idea finishes (target, stop loss or time exit).'; }
  return h('div', 'hdetail', null, [left, h('div', null, null, [box])]);
}

const VIEWS = ['overview', 'history', 'insights'];
let view = store.get('cs.view', 'overview');
if (VIEWS.indexOf(view) < 0) view = 'overview';
const HIST_ROWS_OVERVIEW = 100;           // the table scrolls inside its card, so the overview can hold many rows
const minus = (s) => String(s).replace('-', '−');

// the numbers above the table: ideas, win rate, net, today, and the counts per outcome; the notes under it
function renderHistMeta() {
  const box = clear($('histStats')), note = $('histNote'), riskBox = $('histRisk');
  if (!histData) { note.textContent = ''; riskBox.textContent = ''; return; }
  const s = histData.summary;
  if (s.ideas > 0) {
    const net = (s.total_r >= 0 ? '+' : '') + s.total_r.toFixed(2) + 'R';
    box.appendChild(h('div', 'big', null, [
      h('span', null, null, [h('b', null, String(s.ideas)), document.createTextNode('ideas')]),
      h('span', null, null, [h('b', null, s.win_rate === null ? '--' : (s.win_rate * 100).toFixed(0) + '%'), document.createTextNode('win rate')]),
      h('span', null, null, [h('b', s.total_r >= 0 ? 'up' : 'down', minus(net)), document.createTextNode('net')]),
      h('span', 'tagx', 'Paper trades'),
    ]));
    const today = todayLabel();
    const mine = histData.items.filter((x) => x.date === today && x.label !== 'SKIPPED');
    const todayR = mine.reduce((a, x) => a + (x.r_net === null ? 0 : x.r_net), 0);
    box.appendChild(h('div', 'line', 'Today: ' + mine.length + ' idea' + (mine.length === 1 ? '' : 's') + ' ' + minus((todayR >= 0 ? '+' : '') + todayR.toFixed(2) + 'R') +
      '   ·   Target ' + s.success + ' · Stop loss ' + s.failed + ' · Time exit ' + s.time_exit + ' · Waiting ' + s.waiting));
  }
  note.textContent = s.ideas > 0 && s.finished < 30 ? 'Fewer than 30 finished ideas: too early to trust the win rate.' : '';
  const r = lastData && lastData.risk;
  riskBox.textContent = (r && r.enabled && r.max_loss_r ? 'Max loss ' + r.max_loss_r + 'R · ' : '') +
    (r && r.enabled && r.max_ideas ? 'Max ' + r.max_ideas + ' ideas · ' : '') + 'Automatic, no real money';
}

function renderHistory() {
  if (!histData) return;
  const s = histData.summary;
  renderHistMeta();
  document.querySelectorAll('#histChips .chip').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.f === histFilter)));

  closeDetail();
  const list = clear($('histList'));
  const r = lastData && lastData.risk;
  if (r && r.enabled && r.reached) list.appendChild(h('div', 'box warn', r.reached + '. New ideas are saved as skipped and no alert is sent.'));
  if (s.ideas === 0) {
    list.appendChild(h('div', 'muted small', 'No ideas saved yet. Every idea shown during market hours is saved here automatically, with its result.'));
    $('histCounts').textContent = '';
    return;
  }
  const all = histData.items.filter((x) => histFilter === 'ALL' || x.label === histFilter || (histFilter === 'WAITING' && x.label === 'RUNNING'));
  $('histCounts').textContent = histFilter === 'ALL' ? '' : all.length + ' of ' + histData.items.length + ' ideas';
  if (all.length === 0) { list.appendChild(h('div', 'muted', 'Nothing in this filter.')); return; }

  list.appendChild(h('div', 'hrow hd', null, ['Time / date', 'Instrument', 'Contract', 'Bias', 'Outcome', 'Result'].map((t) => h('div', t === 'Result' ? 'r' : null, t))));
  const items = view === 'history' ? all : all.slice(0, HIST_ROWS_OVERVIEW);
  items.forEach((it) => {
    const row = h('div', 'hrow', null, [
      h('div', 'when', null, [h('b', null, it.time), document.createTextNode('· ' + it.date)]),
      h('div', null, it.index),
      h('div', null, String(it.option).replace(it.index + ' ', '')),
      h('div', 'bias ' + (it.side === 'CE' ? 'up' : 'down'), (it.side === 'CE' ? '↗ ' : '↘ ') + it.side),
      h('div', null, null, [h('span', 'res ' + resClass(it.label), cap1(it.label))]),
      h('div', 'r ' + (it.r_net === null ? '' : (it.r_net >= 0 ? 'up' : 'down')), minus(rUnit(it.r_net))),
    ]);
    row.tabIndex = 0;
    row.setAttribute('role', 'button');
    row.setAttribute('aria-expanded', String(openKey === it.key));
    list.appendChild(row);
    if (openKey === it.key) list.appendChild(buildDetail(it));
    const toggle = () => { openKey = (openKey === it.key) ? null : it.key; renderHistory(); };
    row.addEventListener('click', toggle);
    row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); } });
  });
  if (all.length > items.length) {
    const more = h('button', 'viewall', 'View all ' + all.length + ' ideas →');
    more.type = 'button';
    more.addEventListener('click', () => setView('history'));
    list.appendChild(more);
  }
}

// the pages in the top navigation
function setView(v) {
  view = v;
  store.set('cs.view', v);
  document.body.dataset.view = v;
  document.querySelectorAll('#nav .navb').forEach((b) => { if (b.dataset.view === v) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current'); });
  if (v === 'insights') showTab('learned');
  else if (v === 'history') showTab('history');
  renderHistory();
  if (v === 'overview') setTimeout(applyZoom, 60);
  window.scrollTo(0, 0);
}
document.querySelectorAll('#nav .navb').forEach((b) => b.addEventListener('click', () => setView(b.dataset.view)));
$('whyBtn').addEventListener('click', toggleWhy);
$('oiMore').addEventListener('click', () => {
  const f = $('oiFacts');
  f.hidden = !f.hidden;
  $('oiMore').setAttribute('aria-expanded', String(!f.hidden));
  $('oiMore').textContent = f.hidden ? 'More about this chain ▾' : 'Less ▴';
});
$('lcPat').addEventListener('click', () => {
  if (!$('lcPat').classList.contains('has')) return;
  const b = $('patterns');
  b.hidden = !b.hidden;
  $('lcPat').setAttribute('aria-expanded', String(!b.hidden));
});

function renderLearned() {
  if (!histData) return;
  const L = histData.lessons, box = clear($('learned'));
  box.className = '';
  box.appendChild(h('div', null, 'The tool keeps a diary of every finished idea (pattern, time of day, trend strength, key level, VIX, and the result). ' +
    'When a new idea appears, it looks up similar past ideas. Below is what the diary says so far.'));
  const counts = h('div', 'muted', 'Experience saved: ' + L.experiences + ' ideas (' + L.live + ' from live journal, ' + L.backtest + ' from backtests). ' +
    'Break-even win rate is about ' + (L.breakeven * 100).toFixed(0) + '%.' +
    (L.overall ? ' Overall: ' + (L.overall.win_rate * 100).toFixed(0) + '% hit target, average ' + L.overall.avg_r.toFixed(2) + 'R.' : ''));
  counts.style.margin = '8px 0';
  box.appendChild(counts);
  const grid = h('div', 'learn-grid');
  const need = 'Not enough experience yet. A lesson needs at least ' + L.min_samples + ' similar ideas.';
  const block = (title, lines, ok) => {
    const c = h('div', 'card', null, [h('h3', null, title)]);
    if (!lines.length) c.appendChild(h('div', 'muted', need));
    lines.forEach((t) => c.appendChild(checkItem({ ok: ok, text: t })));
    return c;
  };
  grid.appendChild(block('What worked best', L.strengths, true));
  grid.appendChild(block('What failed most', L.weaknesses, false));
  box.appendChild(grid);
  const warn = h('div', 'muted small', 'Careful: small numbers can be luck, backtest memory comes from the same past data the rules were tuned on, and markets change. ' +
    'The memory only advises. You decide. To give it a head start, run: python candle_backtest.py --learn');
  warn.style.marginTop = '12px';
  box.appendChild(warn);
}

async function loadHistory() {
  try {
    const r = await fetch('/api/history');
    const d = await r.json();
    const j = JSON.stringify(d);
    if (j === lastHistJson) return;           // nothing changed, do not redraw
    lastHistJson = j; histData = d;
    renderHistory(); renderLearned();
    applyChartOpts();
  } catch (e) { /* the dashboard keeps working without history */ }
}

function showTab(name) {
  const hist = name === 'history';
  $('tabHistory').style.display = hist ? '' : 'none';
  $('tabLearned').style.display = hist ? 'none' : '';
  $('tabBtnHistory').setAttribute('aria-selected', String(hist));
  $('tabBtnLearned').setAttribute('aria-selected', String(!hist));
}
$('tabBtnHistory').addEventListener('click', () => showTab('history'));
$('tabBtnLearned').addEventListener('click', () => showTab('learned'));
document.querySelectorAll('#histChips .chip').forEach((b) => b.addEventListener('click', () => {
  histFilter = b.dataset.f; renderHistory();
}));

// ---------------- loading ----------------
let loading = false;
async function load(manual) {
  if (loading) return;
  loading = true;
  const params = new URLSearchParams({ index: state.index, interval: state.interval, source: state.source });
  if (manual === true) params.set('fresh', '1');
  try {
    const res = await fetch('/api/data?' + params.toString());
    const d = await res.json();
    if (!res.ok) { showError(d.error || 'Could not get data.'); return; }
    hideError();
    series.setData(d.candles);
    lastData = d;
    if (d.lines) setIndicatorLines(d.lines); else applyChartOpts();
    lastN = d.candles.length;
    if (needFit) { fitRecent(); needFit = false; }
    render(d);
    const sig = d.journal ? [d.journal.ideas, d.journal.finished, d.journal.waiting].join('-') : '';
    if (sig !== lastJournalSig) { lastJournalSig = sig; loadHistory(); }
  } catch (e) {
    showError('Cannot reach the dashboard server. Is dashboard.py still running?');
  } finally {
    loading = false;
    nextAt = Date.now() + REFRESH_MS;
  }
}

applyTheme(theme);
syncControls();
setView(view);
load();
loadHistory();
setInterval(() => { if (Date.now() >= nextAt) load(); }, 1000);
setInterval(loadHistory, 60000);

// Auto-refresh: when the server restarts because the code changed, reload this page by itself.
let serverToken = null;
async function watchServer() {
  try {
    const r = await fetch('/api/version', { cache: 'no-store' });
    const j = await r.json();
    if (serverToken === null) serverToken = j.token;
    else if (j.token !== serverToken) location.reload();
  } catch (e) { /* the server may be restarting right now; try again in a moment */ }
}
watchServer();
setInterval(watchServer, 1500);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-reload", action="store_true",
                        help="do not restart automatically when a .py file changes")
    parser.add_argument("--no-alerts", action="store_true",
                        help="do not run the background Telegram alert loop")
    parser.add_argument("--no-news", action="store_true",
                        help="do not fetch market news from the publishers' RSS feeds")
    args = parser.parse_args()

    url = f"http://127.0.0.1:{args.port}"
    # With auto-reload this file runs twice (a watcher and the real server). Print and open the
    # browser only in the first one, so you get one message and one tab.
    restarted_copy = os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    if not restarted_copy:
        reload_note = "" if args.no_reload else "  Code changes reload automatically."
        print(f"Dashboard running at {url}  (press Ctrl + C to stop).{reload_note}")
        print("Telegram alerts: switched off with --no-alerts" if args.no_alerts else _alert_banner())
        if not args.no_browser:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    # Start the alert loop only in the process that really serves (not in the auto-reload watcher),
    # so there is exactly one loop.
    if (restarted_copy or args.no_reload) and not args.no_alerts and tg.is_configured():
        start_alert_loop()
        if default_source() == "angel" or os.environ.get("ALERT_SOURCE", "").strip().lower() == "angel":
            start_live_target_loop()
    if (restarted_copy or args.no_reload) and not args.no_news:
        start_news_loop()
    app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=not args.no_reload)
