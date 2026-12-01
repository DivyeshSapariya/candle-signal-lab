"""
test_brain_lab.py
-----------------
Checks the learned-model research: the features and labels never use the future, the walk-forward only predicts days
it has not trained on, and a model fed pure noise does not pass the gate.

Run:  python test_brain_lab.py
"""

import numpy as np
import pandas as pd

import brain_lab as bl
import global_cues as gc
import candle_signals as cs


def fake_candles(days=130, seed=3):
    rng = np.random.default_rng(seed)
    rows = []
    price = 20000.0
    for d in pd.bdate_range("2026-01-01", periods=days):
        for k in range(75):                                   # 9:15 .. 15:25, 5-minute candles
            t = pd.Timestamp(d.date()).tz_localize("Asia/Kolkata") + pd.Timedelta(minutes=9 * 60 + 15 + 5 * k)
            o = price
            c = o + rng.normal(0, 8)
            h, l = max(o, c) + abs(rng.normal(0, 3)), min(o, c) - abs(rng.normal(0, 3))
            rows.append((t, o, h, l, c, 0.0))
            price = c
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).set_index("ts")
    return df


def frame(df):
    return cs.compute_features(df, "nifty", 5, None, None)


def test_no_lookahead_in_features():
    df = fake_candles(days=30)
    full = bl.build_features(frame(df))
    cut = len(df) - 400
    part = bl.build_features(frame(df.iloc[:cut]))
    a, b = full.iloc[cut - 50:cut], part.iloc[cut - 50:cut]
    both = a.notna() & b.notna()
    diff = (a.where(both) - b.where(both)).abs().max().max()
    # the day position and trend columns look back only, so cutting later candles must not change the earlier rows
    assert diff < 1e-6, f"features changed when later candles were removed (max difference {diff})"
    raw_full = bl.raw_window(frame(df), 1).iloc[cut - 50:cut]
    raw_part = bl.raw_window(frame(df.iloc[:cut]), 1).iloc[cut - 50:cut]
    assert np.nanmax(np.abs(raw_full.values - raw_part.values)) < 1e-9
    print("ok  features and raw candle shapes use only the past")


def test_mirror():
    f = frame(fake_candles(days=10))
    ce, pe = bl.raw_window(f, 1), bl.raw_window(f, -1)
    i = 400
    assert abs(ce["raw0c"].iloc[i]) < 1e-12 and abs(pe["raw0c"].iloc[i]) < 1e-12      # the decision close is the origin
    assert abs(ce["raw1h"].iloc[i] + pe["raw1l"].iloc[i]) < 1e-9                      # a high for CE is a mirrored low for PE
    print("ok  PE view is the mirror of the CE view")


def test_walk_forward_only_out_of_sample():
    f = frame(fake_candles())
    x = bl.build_features(f)
    labels, _, ok = bl.label_trades(f, 5)
    pred, fits, days, dayidx = bl.walk_forward_predict(f, x, labels, ok, "gbm")
    assert fits > 3
    has = ~np.isnan(pred[1])
    assert not has[dayidx < bl.WARMUP_DAYS].any(), "a prediction was made inside the training warm-up days"
    assert has[dayidx >= bl.WARMUP_DAYS].any()
    print("ok  predictions exist only after the warm-up days")


def test_initial_balance_uses_only_the_past():
    df = fake_candles(days=12)
    full = bl.ib_features(frame(df))
    cut = len(df) - 300
    part = bl.ib_features(frame(df.iloc[:cut]))
    a, b = full.iloc[cut - 100:cut], part.iloc[cut - 100:cut]
    both = a.notna() & b.notna()
    assert (a.where(both) - b.where(both)).abs().max().max() < 1e-9, "IB features changed when later candles were removed"
    f = frame(df)
    day = f["day"].iloc[len(f) // 2]
    rows = f[f["day"] == day]
    first_hour = rows[rows["start_min"] < bl.IB_END_MIN]
    late = bl.ib_features(f).loc[rows.index[-1]]
    assert abs(late["vs_ibh"] - (rows["close"].iloc[-1] - first_hour["high"].max()) / rows["atr"].iloc[-1]) < 1e-9
    assert bl.ib_features(f).loc[first_hour.index[0], "ib_done"] == 0 and late["ib_done"] == 1
    print("ok  Initial Balance features use only the past")


def test_global_cues_use_only_earlier_closes():
    days = pd.bdate_range("2026-03-02", periods=10)
    close = pd.Series([100.0, 101, 103, 102, 104, 108, 107, 109, 110, 112], index=days)
    f = gc.features_for_days({"sp500": close}, days)
    # day 1 (Tue 3 Mar) can only see the close of Mon 2 Mar, which has no earlier close to compare with
    assert np.isnan(f["g_sp500"].iloc[0]) and np.isnan(f["g_sp500"].iloc[1])
    # day 3 sees the close of day 2 against day 1: (103 - 101) / 101
    assert abs(f["g_sp500"].iloc[3] - (103 / 101 - 1) * 100) < 1e-9
    # changing the close OF a day (or later) never changes that day's own value
    altered = close.copy()
    altered.iloc[5:] = 500.0
    f2 = gc.features_for_days({"sp500": altered}, days)
    assert np.allclose(f["g_sp500"].iloc[:6].values, f2["g_sp500"].iloc[:6].values, equal_nan=True)
    # a day with no close (US holiday) uses the last one before it
    gap = close.drop(days[4])
    f3 = gc.features_for_days({"sp500": gap}, days)
    assert abs(f3["g_sp500"].iloc[5] - f3["g_sp500"].iloc[4]) < 1e-9
    print("ok  global cues use only closes dated before the day")


def test_noise_fails_the_gate():
    f = frame(fake_candles(days=130, seed=5))
    res = bl.judge_brain(f, "nifty", "5m", runs=40, model_name="gbm")
    assert not res["passed"], "a model trained on random-walk candles must not pass the gate"
    print("ok  random-walk data does not pass the gate")


if __name__ == "__main__":
    test_no_lookahead_in_features()
    test_mirror()
    test_initial_balance_uses_only_the_past()
    test_walk_forward_only_out_of_sample()
    test_global_cues_use_only_earlier_closes()
    test_noise_fails_the_gate()
    print("all brain_lab tests passed")
