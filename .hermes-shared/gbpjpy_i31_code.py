import numpy as np
import pandas as pd
def generate_signals(df, params):
    scale_out_mult = float(params['scale_out_mult'])
    trail_mult = float(params['trail_mult'])
    time_stop_bars = int(params['time_stop_bars'])

    close = df['close']
    high = df['high']
    low = df['low']

    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low - close.shift(1)).abs()
    ], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()
    sma10 = close.rolling(10).mean()

    regime = (close - sma10).abs() > 0.5 * atr

    prev_close = close.shift(1)
    entry_long = (close > prev_close) & regime
    entry_short = (close < prev_close) & regime

    raw = np.where(entry_long.fillna(False), 1, np.where(entry_short.fillna(False), -1, 0))

    pos = np.zeros(len(df), dtype=int)
    n = len(df)
    abs_chg = close.diff().abs().values
    c_arr = close.values
    h_arr = high.values
    l_arr = low.values

    for i in np.flatnonzero(raw):
        d = raw[i]
        entry_price = c_arr[i]
        entry_range = h_arr[i] - l_arr[i]
        target = entry_price + d * scale_out_mult * entry_range
        realized = 0.0
        pos[i] = d
        end = min(i + time_stop_bars, n)
        for j in range(i + 1, end):
            realized += abs_chg[j]
            trail_stop = entry_price + d * (c_arr[j] - entry_price) - d * trail_mult * realized
            # scale-out check: open profit reaches target
            if d == 1 and h_arr[j] >= target:
                break
            if d == -1 and l_arr[j] <= target:
                break
            # trail stop hit
            if d == 1 and l_arr[j] <= trail_stop:
                break
            if d == -1 and h_arr[j] >= trail_stop:
                break
            pos[j] = d

    return pd.Series(pos, index=df.index)