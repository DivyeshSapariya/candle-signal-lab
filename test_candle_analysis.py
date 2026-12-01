"""
test_candle_analysis.py
-----------------------
Checks that the "Live analysis" panel always agrees with the real decision.

Run:   python test_candle_analysis.py
"""

from datetime import timedelta

import candle_signals as cs
import pandas as pd

from candle_analysis import CLOSEST_CANDLES, closest_setup, live_analysis, market_lean, rejected_setups
from test_no_lookahead import make_candles


def main():
    df = make_candles(seed=5, days=20)
    f = cs.compute_features(df, "nifty", 5, None)
    loose = {k: False for k in cs.DEFAULT_FILTERS}
    loose["confirm"] = True

    # 1) rejected setups: every one is a real NONE decision that had a pattern, and it says why
    for filters in (None, loose):
        rej = rejected_setups(f, "nifty", 5, filters, lookback=len(f), limit=10 ** 6)
        times = {r["time"] for r in rej}
        assert len(times) == len(rej), "duplicate rejected rows"
        for i in range(30, len(f)):
            res = cs.evaluate(f, i, "nifty", 5, filters)
            listed = f.index[i].strftime("%d %b %H:%M") in times
            expected = res["signal"] == "NONE" and bool(res.get("reasons"))
            assert listed == expected, f"candle {i}: listed={listed} but expected={expected}"
        assert all(r["why"] and r["setup"] for r in rej), "a rejected row has no reason"
        print(f"OK: {len(rej)} rejected setups match evaluate() (filters={'loose' if filters else 'default'})")

    # 2) the 4 steps agree with the decision for every candle
    ideas = blocked = nopattern = 0
    for i in range(30, len(f)):
        plan = cs.evaluate(f, i, "nifty", 5, None)
        a = live_analysis(plan, f.index[i], 5, True)
        assert [s["key"] for s in a["steps"]] == ["pattern", "confirm", "filters", "points"]
        states = [s["state"] for s in a["steps"]]
        if plan["signal"] != "NONE":
            assert states == ["ok"] * 4, f"candle {i}: idea made but steps are {states}"
            ideas += 1
        else:
            assert "fail" in states or states[0] == "fail", f"candle {i}: no idea but no step failed {states}"
            if not plan.get("reasons"):
                assert states == ["fail", "wait", "wait", "wait"], states
                nopattern += 1
            else:
                blocked += 1
    print(f"OK: steps match decisions ({ideas} ideas, {blocked} blocked setups, {nopattern} no-pattern candles)")

    # 3) next-candle time: running candle closes two candle-lengths after the last finished start
    a = live_analysis(cs.evaluate(f, len(f) - 1, "nifty", 5, None), f.index[-1], 5, True)
    expect = (f.index[-1] + timedelta(minutes=10)).strftime("%H:%M")
    assert a["next_candle_closes"] == expect, (a["next_candle_closes"], expect)
    a = live_analysis(cs.evaluate(f, len(f) - 1, "nifty", 5, None), f.index[-1], 5, False)
    assert a["next_candle_closes"] is None
    print("OK: next-candle time shown only while the market is open")

    # 4) market lean: four votes, a fixed rule, and it never changes a decision
    def row(h15, h60, close, vwap, e9, e21, proxy=False):
        return pd.Series({"htf15": h15, "htf60": h60, "close": close, "vwap": vwap, "ema9": e9, "ema21": e21, "vwap_proxy": proxy})
    m = market_lean(row(1, 1, 101, 100, 5, 4))
    assert m["lean"] == "CE" and (m["up"], m["down"]) == (4, 0) and "4 of 4 signals point up" == m["text"], m
    m = market_lean(row(-1, -1, 99, 100, 4, 5))
    assert m["lean"] == "PE" and (m["up"], m["down"]) == (0, 4), m
    m = market_lean(row(1, 1, 101, 100, 4, 5))                      # 3 up, 1 down: still a CE lean (difference 2)
    assert m["lean"] == "CE" and (m["up"], m["down"]) == (3, 1), m
    m = market_lean(row(1, -1, 101, 100, 4, 5))                     # 2 up, 2 down
    assert m["lean"] == "MIXED" and m["text"] == "The signals are mixed", m
    m = market_lean(row(1, 0, float("nan"), float("nan"), 5, 4))    # unknown signals do not vote
    assert (m["up"], m["down"]) == (2, 0) and m["lean"] == "CE" and m["signals"][1]["word"] == "unknown", m
    assert market_lean(row(1, 1, 101, 100, 5, 4, proxy=True))["signals"][2]["label"] == "Price vs Day average"
    for i in range(30, len(f), 7):                                     # reading it never changes the decision
        a = cs.evaluate(f, i, "nifty", 5, None)
        b = cs.evaluate(f, i, "nifty", 5, None)
        market_lean(f.iloc[i])
        assert a["signal"] == b["signal"] and a["score"] == b["score"]
    print("OK: market lean votes, labels and unknown signals")

    # 5) closest setup: the same evaluate() results, most checks passed, newest when tied
    seen = ideas_close = 0
    for end in range(60, len(f), 5):
        sub = f.iloc[:end]
        got = closest_setup(sub, "nifty", 5, None)
        best = None
        for i in range(len(sub) - 1, max(len(sub) - 1 - CLOSEST_CANDLES, 29), -1):
            res = cs.evaluate(sub, i, "nifty", 5, None)
            if not res.get("reasons"):
                continue
            req = [r for r in res["reasons"] if r["required"]]
            passed = sum(1 for r in req if r["ok"]) + (1 if res["score"] >= cs.MIN_SCORE else 0)
            key = (passed / (len(req) + 1), i)
            if best is None or key > best[0]:
                best = (key, passed, len(req) + 1, sub.index[i].strftime("%H:%M"), res["signal"] != "NONE")
        if best is None:
            assert got is None or got["best"] is None, got
            continue
        seen += 1
        b = got["best"]
        assert (b["passed"], b["total"], b["time"], b["is_idea"]) == best[1:], (b, best)
        assert 0 <= b["passed"] <= b["total"] and (b["is_idea"] == (b["passed"] == b["total"])), b
        assert b["is_idea"] or b["blockers"], "a setup that is not an idea must say what blocked it"
        ideas_close += b["is_idea"]
    assert got is None or got["minutes"] == CLOSEST_CANDLES * 5
    print(f"OK: closest setup matches evaluate() on {seen} checks ({ideas_close} were full ideas)")


if __name__ == "__main__":
    main()
