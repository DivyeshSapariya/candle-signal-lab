"""
candle_analysis.py
------------------
Explains HOW the tool reaches its decision. It adds nothing to the rules.

Everything here is built from candle_signals.evaluate(), the same function that produces the
trade ideas, so what the "Live analysis" panel shows can never disagree with the real decision.

  live_analysis()    the 4 steps for the newest candle: pattern, confirmation, filters, points
  rejected_setups()  recent candles where a pattern appeared but NO idea was made, and why
  market_lean()      which way four plain signals lean right now (information only, no rule uses it)
  closest_setup()    the setup of the last hour that came closest to an idea, and what blocked it
"""

from datetime import timedelta

import pandas as pd

from candle_signals import evaluate, MIN_SCORE

LOOKBACK_CANDLES = 150      # about 2 trading days of 5-minute candles
MAX_REJECTED = 8
CLOSEST_CANDLES = 12        # "closest to an idea" looks at the last hour of 5-minute candles


def _step(key: str, title: str, state: str, detail: str) -> dict:
    """state is 'ok', 'fail' or 'wait' (not reached yet)."""
    return {"key": key, "title": title, "state": state, "detail": detail}


def market_facts(row) -> list:
    """Extra facts about the newest candle (information only; the checks for them are off by default)."""
    facts = []
    if pd.notna(row.get("vwap")):
        label = "Day average price" if row.get("vwap_proxy") else "VWAP"
        side = "above" if row["close"] > row["vwap"] else "below"
        facts.append(f"{label} {row['vwap']:,.0f} (price is {side})")
    if pd.notna(row.get("gap_pct")):
        facts.append(f"Opening gap {row['gap_pct']:+.2f}%")
    facts.append(f"Volume {row['vol_ratio']:.1f}x average" if pd.notna(row.get("vol_ratio"))
                 else "Volume not available for this data")
    return facts


def live_analysis(plan: dict, last_candle_start, interval_min: int, market_open: bool,
                  last_row=None) -> dict:
    """
    plan = the decision for the newest finished candle (from build_trade_plan).
    Returns the four steps and one plain sentence saying where the decision stands.
    """
    reasons = plan.get("reasons") or []
    by_key = {r.get("key"): r for r in reasons}
    required = [r for r in reasons if r["required"] and r.get("key") not in ("pattern", "confirm")]

    steps = []
    pattern = by_key.get("pattern")
    if pattern:
        steps.append(_step("pattern", "Pattern", "ok", pattern["text"]))
    else:
        steps.append(_step("pattern", "Pattern", "fail", "No clear CE / PE pattern on the signal candle."))

    confirm = by_key.get("confirm")
    if not pattern:
        steps.append(_step("confirm", "Confirmation", "wait", "Needs a pattern first."))
    elif confirm:
        steps.append(_step("confirm", "Confirmation", "ok" if confirm["ok"] else "fail", confirm["text"]))
    else:
        steps.append(_step("confirm", "Confirmation", "ok", "Not required (confirmation filter is off)."))

    if not pattern:
        steps.append(_step("filters", "Filters", "wait", "Needs a pattern first."))
    else:
        failed = [r for r in required if not r["ok"]]
        passed = len(required) - len(failed)
        if failed:
            steps.append(_step("filters", "Filters", "fail",
                               f"{passed} of {len(required)} passed. Failed: {failed[0]['text']}"))
        else:
            steps.append(_step("filters", "Filters", "ok", f"All {len(required)} must-pass checks passed."))

    if not pattern:
        steps.append(_step("points", "Agreement", "wait", "Needs a pattern first."))
    else:
        score = plan.get("score", 0)
        steps.append(_step("points", "Agreement", "ok" if score >= MIN_SCORE else "fail",
                           f"{score} of {plan.get('max_score', 4)} points (an idea needs {MIN_SCORE})."))

    if plan.get("signal") != "NONE":
        headline = f"Idea ready: {plan['option']}. All steps passed."
    else:
        headline = plan.get("message") or "Waiting for a setup."

    next_close = None
    if market_open and last_candle_start is not None:
        # last_candle_start is the START of the newest FINISHED candle, so the running candle
        # started one candle later and closes one candle after that.
        next_close = (last_candle_start + timedelta(minutes=2 * interval_min)).strftime("%H:%M")

    return {"steps": steps, "headline": headline, "next_candle_closes": next_close,
            "min_score": MIN_SCORE,
            "facts": market_facts(last_row) if last_row is not None else [],
            "lean": market_lean(last_row) if last_row is not None else None}


def market_lean(row) -> dict:
    """
    Which way the market leans on the newest finished candle. Four plain signals each vote up (+1), down (-1) or
    unknown (0): the 15-minute trend, the 60-minute trend, price against VWAP, and EMA 9 against EMA 21.
    Up minus down of 2 or more = "CE" lean, -2 or less = "PE" lean, otherwise "MIXED".
    INFORMATION ONLY: no rule or alert uses it, and it has not been shown to predict anything.
    """
    def vote(value):
        return 0 if value is None or pd.isna(value) else (1 if value > 0 else -1 if value < 0 else 0)

    vwap_label = "Day average" if row.get("vwap_proxy") else "VWAP"
    votes = [
        ("trend15", "15 min trend", vote(row.get("htf15"))),
        ("trend60", "60 min trend", vote(row.get("htf60"))),
        ("vwap", f"Price vs {vwap_label}",
         0 if pd.isna(row.get("vwap")) else vote(row["close"] - row["vwap"])),
        ("ema", "EMA 9 vs 21", vote(row["ema9"] - row["ema21"]) if pd.notna(row.get("ema9")) and pd.notna(row.get("ema21")) else 0),
    ]
    signals = [{"key": k, "label": label, "vote": v,
                "word": "up" if v > 0 else "down" if v < 0 else "unknown"} for k, label, v in votes]
    up = sum(1 for s in signals if s["vote"] > 0)
    down = sum(1 for s in signals if s["vote"] < 0)
    diff = up - down
    lean = "CE" if diff >= 2 else "PE" if diff <= -2 else "MIXED"
    agree = max(up, down)
    if lean == "MIXED":
        text = "The signals are mixed"
    else:
        text = f"{agree} of 4 signals point {'up' if lean == 'CE' else 'down'}"
    return {"lean": lean, "up": up, "down": down, "text": text, "signals": signals}


def _closeness(res: dict) -> dict:
    """How many of the must-pass checks (plus the points check) one evaluate() result passed."""
    reasons = res.get("reasons") or []
    required = [r for r in reasons if r["required"]]
    passed = sum(1 for r in required if r["ok"]) + (1 if res.get("score", 0) >= MIN_SCORE else 0)
    blockers = [r["text"] for r in required if not r["ok"]]
    if res.get("score", 0) < MIN_SCORE:
        blockers.append(f"Only {res.get('score', 0)} of {res.get('max_score', 4)} points (needs {MIN_SCORE})")
    return {"passed": passed, "total": len(required) + 1, "blockers": blockers}


def closest_setup(features, index: str, interval_min: int, filters: dict = None,
                  candles: int = CLOSEST_CANDLES) -> dict:
    """
    Of the last `candles` candles (default: one hour), the setup that came closest to becoming an idea, from the SAME
    evaluate(): the most checks passed, the newest one when tied. Also says when a pattern has just formed on the newest
    candle and only waits for the next candle to confirm it. Returns None when nothing came close to anything.
    """
    n = len(features)
    best = None
    for i in range(n - 1, max(n - 1 - candles, 29), -1):
        res = evaluate(features, i, index, interval_min, filters)
        if not res.get("reasons"):
            continue
        c = _closeness(res)
        key = (c["passed"] / c["total"], i)
        if best is None or key > best[0]:
            first = res["reasons"][0]["text"]
            side = res["signal"] if res["signal"] != "NONE" else ("CE" if first.endswith("leans CE") else "PE")
            best = (key, {"time": features.index[i].strftime("%H:%M"), "setup": first.rsplit(" leans ", 1)[0],
                          "side": side, "is_idea": res["signal"] != "NONE", **c})
    forming = None
    if n >= 31:
        newest = evaluate(features, n - 1, index, interval_min, filters)
        if not newest.get("reasons") and str(newest.get("message", "")).startswith("Possible setup"):
            forming = newest["message"]
    if best is None and forming is None:
        return None
    return {"best": best[1] if best else None, "forming": forming, "minutes": candles * interval_min}


NEAR_MISS_SKIP = {"time", "expiry_afternoon", "vix"}      # safety blocks: never worth a heads-up


def near_miss(features, index: str, interval_min: int, filters: dict = None):
    """
    The newest finished candle when it was ONE check short of becoming an idea: a pattern, at least MIN_SCORE points and
    exactly one failed must-pass check (not a time-of-day, expiry or VIX safety block). Uses the SAME evaluate(), so it
    never disagrees with the real decision. Returns None otherwise. This is a heads-up only: no idea, no paper trade.
    """
    n = len(features)
    if n < 31:
        return None
    res = evaluate(features, n - 1, index, interval_min, filters)
    if res["signal"] != "NONE" or not res.get("reasons") or res.get("score", 0) < MIN_SCORE:
        return None
    failed = [r for r in res["reasons"] if r["required"] and not r["ok"]]
    if len(failed) != 1 or failed[0]["key"] in NEAR_MISS_SKIP:
        return None
    setup, _, side = res["reasons"][0]["text"].rpartition(" leans ")
    return {"time": features.index[-1].strftime("%d %b %H:%M"), "setup": setup, "side": side,
            "score": res["score"], "max_score": res.get("max_score", 4), "blocker": failed[0]["text"],
            "blocker_key": failed[0]["key"], "price": float(features["close"].iloc[-1])}


def rejected_setups(features, index: str, interval_min: int, filters: dict = None,
                    lookback: int = LOOKBACK_CANDLES, limit: int = MAX_REJECTED) -> list:
    """
    Walk the most recent candles with the SAME evaluate() and list the ones where a pattern was
    found but no idea came out, newest first, with the first reason it was dropped.
    """
    out = []
    n = len(features)
    for i in range(n - 1, max(n - 1 - lookback, 29), -1):
        res = evaluate(features, i, index, interval_min, filters)
        if res["signal"] != "NONE" or not res.get("reasons"):
            continue
        reasons = res["reasons"]
        failed = [r for r in reasons if r["required"] and not r["ok"]]
        if failed:
            why = failed[0]["text"]
        else:
            why = f"Only {res['score']} of {res['max_score']} points (needs {MIN_SCORE})."
        out.append({
            "time": features.index[i].strftime("%d %b %H:%M"),
            "setup": reasons[0]["text"],
            "why": why,
            "score": res["score"],
        })
        if len(out) >= limit:
            break
    return out
