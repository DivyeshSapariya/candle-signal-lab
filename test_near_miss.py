"""
test_near_miss.py
-----------------
Checks the "watch only" heads-up for a setup that was ONE check short of a trade idea: it agrees with evaluate(),
never fires for a real idea or a safety block, is sent once per candle, and stops at the daily limit.

Run:   python test_near_miss.py
"""

import os
import tempfile
from datetime import date

import candle_signals as cs
import dashboard as dash
import telegram_notify as tg
from candle_analysis import NEAR_MISS_SKIP, near_miss
from test_no_lookahead import make_candles


def main():
    f = cs.compute_features(make_candles(seed=5, days=40), "nifty", 5, None)

    # 1) it agrees with the real decision on every candle
    hits = 0
    for n in range(31, len(f) + 1):
        part = f.iloc[:n]
        res = cs.evaluate(part, n - 1, "nifty", 5)
        miss = near_miss(part, "nifty", 5)
        failed = [r for r in res.get("reasons", []) if r["required"] and not r["ok"]]
        expected = (res["signal"] == "NONE" and bool(res.get("reasons")) and res.get("score", 0) >= cs.MIN_SCORE
                    and len(failed) == 1 and failed[0]["key"] not in NEAR_MISS_SKIP)
        assert (miss is not None) == expected, f"candle {n}: near_miss={miss} expected={expected}"
        if miss:
            hits += 1
            assert miss["blocker"] == failed[0]["text"] and miss["side"] in ("CE", "PE") and miss["setup"]
    assert hits > 0, "the test data never produced a near miss"

    # 2) the message says it is not a trade idea and names the blocker
    text = tg.format_near_miss({"index": "nifty", "interval": "5m", "time": "01 Dec 11:00", "setup": "Bearish Engulfing",
                                "side": "PE", "score": 3, "max_score": 4, "blocker": "ADX weak", "price": 25900.5})
    assert "NOT A TRADE IDEA" in text and "Blocked by: ADX weak" in text and "NIFTY 5m" in text, text

    # 3) once per candle, a daily limit, and a new day starts again
    sent = []
    info = {"time": "01 Dec 11:00", "setup": "Hammer", "side": "CE", "score": 3, "max_score": 4, "blocker": "x", "price": 1.0}
    old_dir = os.getcwd()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        os.chdir(tmp)
        try:
            os.environ["NEAR_MISS_MAX"] = "2"
            today = date(2026, 12, 1)
            assert dash._near_miss_alert("nifty", "5m", info, today, sent.append) is True
            assert dash._near_miss_alert("nifty", "5m", info, today, sent.append) is False, "same candle twice"
            assert dash._near_miss_alert("sensex", "5m", info, today, sent.append) is True
            assert dash._near_miss_alert("sensex", "5m", {**info, "time": "01 Dec 11:05"}, today, sent.append) is False, "daily limit"
            assert dash._near_miss_alert("nifty", "5m", info, date(2026, 12, 2), sent.append) is True, "a new day"
            os.environ["NEAR_MISS_ALERTS"] = "0"
            assert dash._near_miss_alert("sensex", "5m", {**info, "time": "02 Dec 10:00"}, date(2026, 12, 2), sent.append) is False, "switched off"
        finally:
            os.chdir(old_dir)
            os.environ.pop("NEAR_MISS_MAX", None)
            os.environ.pop("NEAR_MISS_ALERTS", None)
    assert len(sent) == 3
    print(f"ok  near-miss heads-up: matches evaluate() ({hits} cases), once per candle, daily limit, can be switched off")


if __name__ == "__main__":
    main()
