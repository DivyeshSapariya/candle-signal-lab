"""
brain_lab.py
------------
Research only: can a LEARNED model find an edge on the saved candles? It changes no live rule and writes nothing
except an optional report line on screen.

HOW IT WORKS (all of this is fixed BEFORE looking at any result, and never tuned afterwards)

  1. Every candle in the trading window is a sample, for both sides (CE = long, PE = short). That is about
     2 x 12,000 samples per market, instead of the few hundred pattern setups.
  2. Features: only what is known at the CLOSE of the decision candle (candle shape, last returns, trend, VWAP /
     EMA distance, ADX, VIX, time of day, distance to key levels, gap, volume). Directional features are multiplied
     by the side (+1 CE, -1 PE) so one model serves both sides.
  3. Label: the net result in R of a plain trade entered at the next open: stop 1 ATR away, target 2 ATR away,
     same simulator, 0.1 R cost, 120-minute / 15:25 exit as every other test here.
  4. Model: a small, strongly limited gradient-boosted tree (sklearn HistGradientBoostingRegressor) that predicts
     the net R of the trade.
  5. Walk-forward: the first 100 days are only for the first training. After that the model is RE-TRAINED every
     5 trading days on everything older than the next day (nothing from the future), and predicts the next 5 days.
     So every prediction used in the test is out-of-sample, like the live tool would work with weekly retraining.
  6. A trade is taken when the predicted net R is at least +0.15 (side with the higher prediction), one trade at a
     time, decided at the candle close, entered at the next open.
  7. The same GATE as everything else: >= 60 trades, average above 0 after cost, positive in >= 3 of 4 blocks,
     95% bootstrap range above 0, beats random entries (same stops, same reward : risk, same count) p < 0.01.

THE CHALLENGERS (written down before running them, never tuned): the same samples, labels, walk-forward and gate, with
a different model
  gbm     the small gradient-boosted trees above (first result: no skill)
  forest  extra-trees (many random trees, a different way to learn, strongly limited)
  mlp     a small neural network on the LAST 30 CANDLES as raw shapes (open / high / low / close relative to the
          decision close, in ATR units, mirrored for PE) plus the same features

THE GLOBAL-CUES EXPERIMENT (python brain_lab.py --global): the same model and gate, with the overnight global markets added
as features (S&P 500, Nasdaq, US VIX, WTI and Brent crude, gold, dollar index, dollar-rupee, US 10-year yield). For an
Indian day the values are the last global close dated BEFORE that day (see global_cues.py), so nothing from the future
is used. Written down before running: gbm, 5m and 15m, NIFTY and SENSEX, compared with the same model without them.

Run:   python brain_lab.py                       (NIFTY + SENSEX, 5m)
       python brain_lab.py --index nifty --runs 500
       python brain_lab.py --model mlp --interval 15m
"""

import argparse
import warnings

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesRegressor, HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.neural_network import MLPRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

import candle_backtest as bt
import candle_research as rs
import candle_signals as cs
import candle_store
import global_cues
import strategy_lab as sl
from data_sources import INTERVAL_MINUTES

warnings.simplefilter("ignore")

RISK_ATR = 1.0            # stop distance of the label trade
RR = 2.0                  # target = 2 x the stop distance
WARMUP_DAYS = 100         # days used only for the first training
RETRAIN_DAYS = 5          # the model is re-trained every 5 trading days
THRESHOLD_R = 0.15        # trade only when the predicted net result is at least this
PURGE = 1                 # trading days kept out of training before the test days (the label looks ahead)
RAW_CANDLES = 30          # the neural network sees the last 30 candles
MODELS = ("gbm", "forest", "mlp")
MODEL_PARAMS = dict(max_depth=3, max_iter=120, learning_rate=0.05, min_samples_leaf=300,
                    l2_regularization=5.0, random_state=0)


# ---------------------------------------------------------------------------
# Features (known at the close of candle i)
# ---------------------------------------------------------------------------
def build_features(f: pd.DataFrame) -> pd.DataFrame:
    atr = f["atr"].replace(0, np.nan)
    c = f["close"]
    x = pd.DataFrame(index=f.index)
    x["body"] = (f["close"] - f["open"]) / atr                       # directional (signed)
    x["upper_wick"] = f["upper_wick"] / atr
    x["lower_wick"] = f["lower_wick"] / atr
    x["range"] = f["range"] / atr
    x["close_loc"] = (c - f["low"]) / f["range"].replace(0, np.nan) - 0.5          # directional
    for n in (1, 2, 3, 6, 12):
        x[f"ret{n}"] = (c - c.shift(n)) / atr                                      # directional
    x["vs_vwap"] = (c - f["vwap"]) / atr                                           # directional
    x["vs_ema9"] = (c - f["ema9"]) / atr                                           # directional
    x["ema_gap"] = (f["ema9"] - f["ema21"]) / atr                                  # directional
    x["htf15"] = f["htf15"]                                                        # directional
    x["htf60"] = f["htf60"]                                                        # directional
    x["gap"] = f["gap_pct"]                                                        # directional
    x["vs_pdh"] = (c - f["pdh"]) / atr                                             # directional
    x["vs_pdl"] = (c - f["pdl"]) / atr                                             # directional
    x["vs_orh"] = (c - f["or_high"]) / atr                                         # directional
    x["vs_orl"] = (c - f["or_low"]) / atr                                          # directional
    x["vs_swing_hi"] = (c - f["swing_high"]) / atr                                 # directional
    x["vs_swing_lo"] = (c - f["swing_low"]) / atr                                  # directional
    # day position: where price sits in today's range so far (0 = low, 1 = high), directional after centring
    day_hi = f.groupby("day")["high"].cummax()
    day_lo = f.groupby("day")["low"].cummin()
    x["day_pos"] = ((c - day_lo) / (day_hi - day_lo).replace(0, np.nan)) - 0.5     # directional
    # not directional
    x["adx"] = f["adx"]
    x["atr_pct"] = f["atr"] / c * 100
    x["vix"] = f["vix_prev"]
    x["minute"] = f["start_min"]
    x["expiry"] = f["is_expiry"].astype(float)
    # volume is left out on purpose: the index has no volume, and the futures volume exists only for the last days
    return x


IB_END_MIN = 9 * 60 + 15 + 60            # the Initial Balance is the first hour: 9:15 to 10:15


def ib_features(f: pd.DataFrame) -> pd.DataFrame:
    """
    Initial Balance (the high / low of the first hour) features, known at the close of each candle: the running IB
    during the first hour, the final IB afterwards. Directional columns are mirrored for PE like the others.
      vs_ibh, vs_ibl   close against the IB high / low, in ATR
      ib_pos           where the close sits inside the IB (0 = low, 1 = high), centred
      ib_ext           today's extension beyond the IB: upside minus downside, in IB widths (directional)
      ib_ext_total     total extension beyond the IB in IB widths (a trend-day measure, not directional)
      ib_range_atr, ib_range_rel   the IB width in ATR and against the median of the last 10 days' IB widths
      ib_done          1 once the first hour is over
    """
    atr = f["atr"].replace(0, np.nan)
    c, day = f["close"], f["day"]
    in_ib = f["start_min"] < IB_END_MIN
    step = int(round(float(np.median(np.diff(f.index.values).astype("timedelta64[m]").astype(float)))))
    ibh = f["high"].where(in_ib).groupby(day).cummax().groupby(day).ffill()
    ibl = f["low"].where(in_ib).groupby(day).cummin().groupby(day).ffill()
    width = (ibh - ibl).replace(0, np.nan)
    done = (f["start_min"] + step >= IB_END_MIN).astype(float)
    day_hi, day_lo = f.groupby("day")["high"].cummax(), f.groupby("day")["low"].cummin()
    up = (day_hi - ibh).clip(lower=0).where(done > 0, 0.0)
    dn = (ibl - day_lo).clip(lower=0).where(done > 0, 0.0)
    final = (ibh - ibl).groupby(day).last()                                   # the day's finished IB width
    prior = final.shift(1).rolling(10, min_periods=3).median()                # only earlier days
    x = pd.DataFrame(index=f.index)
    x["vs_ibh"] = (c - ibh) / atr
    x["vs_ibl"] = (c - ibl) / atr
    x["ib_pos"] = ((c - ibl) / width) - 0.5
    x["ib_ext"] = (up - dn) / width
    x["ib_ext_total"] = (up + dn) / width
    x["ib_range_atr"] = (ibh - ibl) / atr
    x["ib_range_rel"] = ((ibh - ibl) / day.map(prior)).replace([np.inf, -np.inf], np.nan)
    x["ib_done"] = done
    return x


IB_DIRECTIONAL = ["vs_ibh", "vs_ibl", "ib_pos", "ib_ext"]


DIRECTIONAL = ["body", "close_loc", "ret1", "ret2", "ret3", "ret6", "ret12", "vs_vwap", "vs_ema9", "ema_gap",
               "htf15", "htf60", "gap", "vs_pdh", "vs_pdl", "vs_orh", "vs_orl", "vs_swing_hi", "vs_swing_lo",
               "day_pos"]


def side_view(x: pd.DataFrame, side: int) -> pd.DataFrame:
    """Features as seen by one side: directional ones are mirrored for PE; swing / wick roles swap."""
    v = x.copy()
    for k in DIRECTIONAL + IB_DIRECTIONAL + [c for c in v.columns if c.startswith("g_") and c != "g_usvix"]:
        if k in v.columns:
            v[k] = v[k] * side
    if side == -1:                                    # the wick on the trade's side stays the "with" wick
        v["upper_wick"], v["lower_wick"] = x["lower_wick"], x["upper_wick"]
    v["side"] = float(side)
    return v


def raw_window(f: pd.DataFrame, side: int) -> pd.DataFrame:
    """Last RAW_CANDLES candles as shapes: (open, high, low, close - decision close) / ATR, mirrored for PE."""
    atr = f["atr"].replace(0, np.nan)
    c0 = f["close"]
    cols = {}
    for k in range(RAW_CANDLES):
        o, h, l, c = (f[n].shift(k) for n in ("open", "high", "low", "close"))
        parts = {"o": (o - c0) / atr, "h": (h - c0) / atr, "l": (l - c0) / atr, "c": (c - c0) / atr}
        if side == -1:                                       # mirror: a fall looks like a rise
            parts = {"o": -parts["o"], "h": -parts["l"], "l": -parts["h"], "c": -parts["c"]}
        for n, v in parts.items():
            cols[f"raw{k}{n}"] = v
    return pd.DataFrame(cols, index=f.index)


def make_model(name: str):
    if name == "gbm":
        return HistGradientBoostingRegressor(**MODEL_PARAMS)
    if name == "forest":
        return make_pipeline(SimpleImputer(strategy="median"),
                             ExtraTreesRegressor(n_estimators=150, max_depth=6, min_samples_leaf=100,
                                                 max_features=0.5, n_jobs=-1, random_state=0))
    if name == "mlp":
        return make_pipeline(SimpleImputer(strategy="median"), StandardScaler(),
                             MLPRegressor(hidden_layer_sizes=(32, 16), alpha=0.05, early_stopping=True,
                                          validation_fraction=0.15, n_iter_no_change=8, max_iter=200,
                                          random_state=0))
    raise ValueError(name)


# ---------------------------------------------------------------------------
# Labels: the plain trade at every candle, both sides
# ---------------------------------------------------------------------------
def label_trades(f: pd.DataFrame, interval_min: int):
    n = len(f)
    atr, close = f["atr"].values, f["close"].values
    ok = sl._window(f, interval_min)
    out = {1: np.full(n, np.nan), -1: np.full(n, np.nan)}
    info = {1: [None] * n, -1: [None] * n}
    for i in np.flatnonzero(ok):
        for side in (1, -1):
            plan = {"signal": "CE" if side == 1 else "PE", "entry": float(close[i]),
                    "risk_points": float(RISK_ATR * atr[i]), "mode": "confirm"}
            res = bt.simulate_trade(f, int(i), plan, interval_min, RR)
            if res["status"] in ("OPEN", "PENDING", "SKIPPED") or res["r"] is None:
                continue
            out[side][i] = res["r"] - bt.COST_R
            info[side][i] = res
    return out, info, ok


# ---------------------------------------------------------------------------
# Walk-forward: retrain every few days, predict only the days after
# ---------------------------------------------------------------------------
def walk_forward_predict(f, x, labels, ok, model_name="gbm"):
    days = list(pd.unique(f["day"]))
    dayidx = f["day"].map({d: k for k, d in enumerate(days)}).values
    n = len(f)
    pred = {1: np.full(n, np.nan), -1: np.full(n, np.nan)}
    views = {s: side_view(x, s) for s in (1, -1)}
    if model_name == "mlp":
        views = {s: pd.concat([views[s], raw_window(f, s)], axis=1) for s in (1, -1)}
    cols = list(views[1].columns)
    start = WARMUP_DAYS
    fits = 0
    while start < len(days):
        stop = min(start + RETRAIN_DAYS, len(days))
        train_mask = dayidx < (start - PURGE)
        Xtr, ytr = [], []
        for s in (1, -1):
            m = train_mask & ok & ~np.isnan(labels[s])
            Xtr.append(views[s].values[m])
            ytr.append(labels[s][m])
        Xtr, ytr = np.vstack(Xtr), np.concatenate(ytr)
        if len(ytr) < 500:
            start = stop
            continue
        keep = ~np.isnan(Xtr).all(axis=0)                  # a column with no value at all in the training days is dropped
        model = make_model(model_name).fit(Xtr[:, keep], ytr)
        fits += 1
        test_mask = (dayidx >= start) & (dayidx < stop) & ok
        for s in (1, -1):
            pred[s][test_mask] = model.predict(views[s].values[test_mask][:, keep])
        start = stop
    return pred, fits, days, dayidx


# ---------------------------------------------------------------------------
# Turn predictions into trades (one at a time, like every other test) and judge them
# ---------------------------------------------------------------------------
def trades_from_predictions(f, interval_min, pred, threshold, start_day_idx, dayidx):
    n = len(f)
    atr, close = f["atr"].values, f["close"].values
    best = np.where(np.nan_to_num(pred[1], nan=-9) >= np.nan_to_num(pred[-1], nan=-9), 1, -1)
    val = np.where(best == 1, pred[1], pred[-1])
    trades, i = [], 0
    while i < n - 1:
        if np.isnan(val[i]) or val[i] < threshold or dayidx[i] < start_day_idx:
            i += 1
            continue
        side = int(best[i])
        plan = {"signal": "CE" if side == 1 else "PE", "entry": float(close[i]),
                "risk_points": float(RISK_ATR * atr[i]), "mode": "confirm"}
        res = bt.simulate_trade(f, i, plan, interval_min, RR)
        if res["status"] == "SKIPPED":
            i += 1
            continue
        if res["status"] in ("OPEN", "PENDING"):
            break
        trades.append({"time": f.index[i].isoformat(), "side": plan["signal"], "fill": res["fill"],
                       "stop": res["stop"], "status": res["status"], "r": res["r"],
                       "r_net": round(res["r"] - bt.COST_R, 3), "bars": res["bars"], "rr": RR,
                       "pred": float(val[i]), "context": {"atr": float(atr[i]), "pattern": "brain"}})
        i = res["exit_idx"] + 1
    return trades


def judge_brain(f, index, interval, runs, seed=11, model_name="gbm", use_global=False, db=candle_store.DB_FILE, use_ib=False):
    interval_min = INTERVAL_MINUTES[interval]
    x = build_features(f)
    if use_global:
        g = global_cues.features_for_days(global_cues.load(db), pd.unique(f["day"]))
        mapped = g.reindex(pd.to_datetime(f["day"].values).astype("datetime64[ns]")).reset_index(drop=True)
        mapped.index = f.index
        x = pd.concat([x, mapped], axis=1)
    if use_ib:
        x = pd.concat([x, ib_features(f)], axis=1)
    labels, _, ok = label_trades(f, interval_min)
    pred, fits, days, dayidx = walk_forward_predict(f, x, labels, ok, model_name)
    trades = trades_from_predictions(f, interval_min, pred, THRESHOLD_R, WARMUP_DAYS, dayidx)

    # how good are the predictions themselves, on days the model never trained on?
    stats = {}
    for s in (1, -1):
        m = ~np.isnan(pred[s]) & ~np.isnan(labels[s])
        stats[s] = float(np.corrcoef(pred[s][m], labels[s][m])[0, 1]) if m.sum() > 50 else float("nan")
    allm = {s: (~np.isnan(pred[s]) & ~np.isnan(labels[s])) for s in (1, -1)}
    base_avg = float(np.mean(np.concatenate([labels[s][allm[s]] for s in (1, -1)])))

    res = {"market": f"{index.upper()} {interval}", "model": model_name + ("+global" if use_global else "") + ("+ib" if use_ib else ""), "fits": fits, "trades": len(trades),
           "corr_ce": stats[1], "corr_pe": stats[-1], "plain_avg": base_avg,
           "test_days": len(days) - WARMUP_DAYS}
    if not trades:
        res.update(avg=None, passed=False, why="no trades")
        return res
    net = np.array([t["r_net"] for t in trades])
    res["avg"] = float(net.mean())
    res["win"] = sum(1 for t in trades if t["status"] == "TARGET") / len(trades)
    res["ci"] = rs.bootstrap_avg_r(trades)

    # 4 equal blocks of the out-of-sample days
    edges = np.linspace(WARMUP_DAYS, len(days), 5).astype(int)
    blocks = []
    for b in range(4):
        sel = [t for t in trades
               if edges[b] <= dayidx[f.index.get_loc(pd.Timestamp(t["time"]))] < edges[b + 1]]
        blocks.append((len(sel), float(np.mean([t["r_net"] for t in sel])) if sel else 0.0))
    res["blocks"] = blocks
    res["blocks_pos"] = sum(1 for n_, a in blocks if n_ and a > 0)

    dist = sl.random_baseline(f, interval_min, trades, RR, runs, seed)
    res["p"] = None if dist is None else float((dist >= net.mean()).mean())
    res["random_avg"] = None if dist is None else float(dist.mean())

    fails = []
    if len(trades) < sl.MIN_TRADES:
        fails.append(f"only {len(trades)} trades")
    if net.mean() <= 0:
        fails.append("average not above 0")
    if res["blocks_pos"] < sl.GATE_BLOCKS_POSITIVE:
        fails.append(f"positive in {res['blocks_pos']} of 4 blocks")
    if res["ci"] is None or res["ci"][0] <= 0:
        fails.append("95% range includes 0")
    if res["p"] is None or res["p"] >= sl.GATE_P_VALUE:
        fails.append("does not beat random entries")
    res["passed"], res["why"] = not fails, "; ".join(fails)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", choices=["nifty", "sensex"])
    ap.add_argument("--interval", choices=["5m", "15m"], default="5m")
    ap.add_argument("--model", choices=list(MODELS), default="gbm")
    ap.add_argument("--global", dest="use_global", action="store_true", help="add the overnight global markets as features")
    ap.add_argument("--ib", dest="use_ib", action="store_true", help="add the Initial Balance (first hour range) features")
    ap.add_argument("--runs", type=int, default=300)
    ap.add_argument("--db", default=candle_store.DB_FILE)
    a = ap.parse_args()
    results = []
    for index in ([a.index] if a.index else ["nifty", "sensex"]):
        df = candle_store.load_candles(index, a.interval, a.db)
        fut = candle_store.load_futures(index, a.interval, a.db)
        f = cs.compute_features(df, index, INTERVAL_MINUTES[a.interval], candle_store.load_vix(a.db),
                                fut if len(fut) else None)
        r = judge_brain(f, index, a.interval, a.runs, model_name=a.model, use_global=a.use_global, db=a.db, use_ib=a.use_ib)
        results.append(r)
        print(f"\n{'=' * 96}\n{r['market']} [{r['model']}]: {r['test_days']} out-of-sample days, {r['fits']} weekly re-trainings")
        print(f"  Do the predictions track reality? correlation with the real result: CE {r['corr_ce']:+.3f}, "
              f"PE {r['corr_pe']:+.3f}   (0 = no skill; a plain trade at every candle averages {r['plain_avg']:+.3f}R)")
        if r["avg"] is None:
            print("  no trades above the threshold")
            continue
        lo, hi = r["ci"] if r["ci"] else (float("nan"), float("nan"))
        bl = " ".join(f"{n_}:{a_:+.2f}" for n_, a_ in r["blocks"])
        print(f"  trades {r['trades']} | win {r['win'] * 100:.0f}% | avg {r['avg']:+.3f}R (95%: {lo:+.2f}..{hi:+.2f}) | "
              f"blocks [{bl}] | random entries avg {r['random_avg']:+.3f}R, p {r['p']:.3f}")
        print(f"  GATE: {'PASS' if r['passed'] else 'fail'}{'' if r['passed'] else ' - ' + r['why']}")
    done = [r for r in results if r.get("avg") is not None]
    print(f"\n{'=' * 96}\nSUMMARY: {len(done)} markets tested, {sum(1 for r in done if r['passed'])} passed the gate.")


if __name__ == "__main__":
    main()
