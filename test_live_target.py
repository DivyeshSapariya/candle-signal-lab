"""
test_live_target.py
-------------------
Checks the live "target price reached" / "stop loss price reached" messages: sent once, the moment the live OPTION price
or the live INDEX level reaches the idea's target / stop loss (not when the candle closes), for alerted ideas that are
waiting for their first candle or running, only in market hours, and never twice.

Run:   python test_live_target.py
"""

import os
import tempfile
from datetime import datetime

import candle_journal as cj
import dashboard as dash
import telegram_notify as tg


def row(key, status="OPEN", alerts="new", side="CE", target=714.2, stop=569.25, index_target=84622.0, index_stop=84355.0):
    values = {c: "" for c in cj.COLUMNS}
    values.update(key=key, index="sensex", interval="5m", side=side, option="SENSEX 84400 CE", status=status, alerts=alerts,
                  target=str(index_target), stop=str(index_stop),
                  option_levels='{"entry_price": 615.35, "target_price": %s, "stop_price": %s}' % (target, stop))
    return values


def main():
    import pandas as pd
    sent = []
    dash.tg.send_async = lambda text, attempts=2: sent.append(text)
    open_time = datetime(2026, 11, 30, 12, 0, tzinfo=dash.IST)             # a Monday, market open
    mid_option, mid_index = 650.0, 84500.0                                 # between the stop and the target on both scales

    def tick(option=mid_option, index=mid_index, when=open_time):
        return dash._live_target_tick(lambda idea: option, when, lambda idea: index)

    def save(*rows):
        cj._save(pd.DataFrame(list(rows), columns=cj.COLUMNS))

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        cj.JOURNAL_FILE = os.path.join(tmp, "j.csv")
        save(row("a"), row("b", alerts=""), row("c", status="PENDING"), row("d", alerts="new,result"), row("e", status="TARGET"))
        assert sorted(i["key"] for i in cj.live_watch()) == ["a", "c"], "alerted ideas that wait for their first candle or run"

        # option price reaches the target
        save(row("a"))
        assert tick() == 0, "between the levels: nothing is sent"
        assert tick(option=714.2) == 1 and "live_target" in cj._load().iloc[0]["alerts"]
        assert tick(option=780.0) == 0 and tick(index=99999.0) == 0, "never a second message"
        text = sent[-1]
        assert text.startswith("\U0001F3AF TARGET PRICE REACHED - SENSEX 84400 CE") and "Option price now 714.2 (target 714.2)" in text, text

        # the index reaches the target while the (estimated) option price has not
        save(row("a"))
        assert tick(index=84622.0) == 1
        assert "SENSEX now 84622 (target 84622)" in sent[-1] and "Option price now 650 (target 714.2)" in sent[-1], sent[-1]

        # stop loss: option price, then index, then a put (mirrored), and one message ends the watch
        save(row("a"))
        assert tick(option=569.25) == 1 and sent[-1].startswith("\U0001F6D1 STOP LOSS PRICE REACHED") and "stop loss 569.25" in sent[-1]
        assert tick(option=700.0) == 0 and tick(option=500.0) == 0 and "live_stop" in cj._load().iloc[0]["alerts"]
        save(row("a"))
        assert tick(index=84355.0) == 1 and "SENSEX now 84355 (stop loss 84355)" in sent[-1], sent[-1]
        save(row("p", side="PE", index_target=84300.0, index_stop=84600.0))
        assert tick(index=84500.0) == 0, "a put is not stopped or targeted in between"
        assert tick(index=84300.0) == 1 and sent[-1].startswith("\U0001F3AF"), "a put reaches its target when the index FALLS"
        save(row("p", side="PE", index_target=84300.0, index_stop=84600.0))
        assert tick(index=84600.0) == 1 and sent[-1].startswith("\U0001F6D1"), "a put is stopped when the index RISES"

        # a waiting idea (first candle not closed yet) is watched too: the 14:10 case
        save(row("w", status="PENDING"))
        assert tick(index=84300.0) == 1 and sent[-1].startswith("\U0001F6D1")

        # failed reads: one source failing still lets the other one work; both failing waits for the next look
        def broken(idea):
            raise RuntimeError("Access denied because of exceeding access rate")
        save(row("a"))
        assert dash._live_target_tick(broken, open_time, lambda idea: 84700.0) == 1, "index alone is enough"
        save(row("a"))
        assert dash._live_target_tick(broken, open_time, broken) == 0 and len(cj.live_watch()) == 1, "retried at the next look"

        closed = datetime(2026, 11, 30, 16, 0, tzinfo=dash.IST)
        weekend = datetime(2026, 11, 29, 12, 0, tzinfo=dash.IST)
        assert tick(option=999.0, when=closed) == 0 and tick(option=999.0, when=weekend) == 0, "market hours only"
    print("ok  live target / stop loss messages: option price or index level, once, waiting or running ideas, market hours only")


if __name__ == "__main__":
    main()
