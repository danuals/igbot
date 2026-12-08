"""Pure strategy logic: NAS100 intraday trend following (noise band + ER + EMA + breakout).

Rules (from the public replication of the Algovibes viewer strategy):
- 5-minute candles. Noise band from the last 14 full sessions: for each clock time t,
  m(t) = mean |close(t) / open(09:30) - 1|.  Upper = max(O, P) * (1 + m), lower = min(O, P) * (1 - m)
  where O = today's 09:30 open, P = previous session's 16:00 close.
- ER20 = |close - close 20 bars ago| / sum of 20 abs close-to-close changes, must be > 0.40.
- EMA16: long needs close > EMA and EMA > EMA 3 bars earlier (short mirrored).
- Breakout: close above highest high of prior 8 bars (excl. signal bar) (short mirrored).
- Close above upper band (long) / below lower band (short).
- Initial stop 2 x ATR14 (simple mean TR). Trailing stop 3.5 x ATR14 behind best price, only tightens.
"""
from dataclasses import dataclass


@dataclass
class Params:
    band_lookback: int = 14
    band_mult: float = 1.0
    er_len: int = 20
    er_min: float = 0.40
    ema_len: int = 16
    ema_slope_bars: int = 3
    breakout_bars: int = 8
    atr_len: int = 14
    stop_atr: float = 2.0
    trail_atr: float = 3.5
    use_trail: bool = True

    @property
    def warmup(self) -> int:
        return max(self.er_len + 1, self.breakout_bars + 1, self.atr_len + 1, self.ema_len * 4)


def ema_series(values, n):
    k = 2.0 / (n + 1)
    out, e = [], None
    for v in values:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


def efficiency_ratio(closes, n):
    if len(closes) < n + 1:
        return None
    window = closes[-(n + 1):]
    path = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
    if path == 0:
        return 0.0
    return abs(window[-1] - window[0]) / path


def atr(bars, n):
    """Simple average of true range over the last n bars. bars: list of dicts with h, l, c."""
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(len(bars) - n, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / n


def noise_m(history, time_key, lookback):
    """history: list (oldest->newest) of per-session dicts {"open": float, "closes": {time_key: close}}.
    Returns mean |close(t)/open - 1| over the last `lookback` sessions having that time, or None."""
    vals = []
    for sess in history[-lookback:]:
        c = sess["closes"].get(time_key)
        if c is not None and sess["open"]:
            vals.append(abs(c / sess["open"] - 1.0))
    if len(vals) < max(1, int(lookback * 0.7)):
        return None
    return sum(vals) / len(vals)


def band(O, P, m, mult=1.0):
    return max(O, P) * (1 + m * mult), min(O, P) * (1 - m * mult)


def evaluate(bars, O, P, m, p: Params):
    """bars: contiguous 5-min bars (oldest->newest); last one is the just-closed signal candle.
    Returns dict with 'signal' in {'LONG','SHORT',None}, 'atr', 'inside_band' and the components."""
    res = {"signal": None, "atr": None, "inside_band": None}
    if len(bars) < p.warmup or m is None or O is None or P is None:
        res["reason"] = "not enough data"
        return res
    closes = [b["c"] for b in bars]
    e = ema_series(closes, p.ema_len)
    c = closes[-1]
    er = efficiency_ratio(closes, p.er_len)
    a = atr(bars, p.atr_len)
    prior = bars[-(p.breakout_bars + 1):-1]
    hh, ll = max(b["h"] for b in prior), min(b["l"] for b in prior)
    up, lo = band(O, P, m, p.band_mult)
    res.update(atr=a, er=er, ema=e[-1], upper=up, lower=lo, close=c, hh=hh, ll=ll,
               inside_band=(lo <= c <= up))
    long_ok = (c > e[-1] and e[-1] > e[-1 - p.ema_slope_bars] and c > hh and er > p.er_min and c > up)
    short_ok = (c < e[-1] and e[-1] < e[-1 - p.ema_slope_bars] and c < ll and er > p.er_min and c < lo)
    if long_ok:
        res["signal"] = "LONG"
    elif short_ok:
        res["signal"] = "SHORT"
    return res


def trail_stop(direction, current_stop, best_price, atr_now, p: Params):
    """Return new stop level (only ever tightens)."""
    if not p.use_trail or atr_now is None:
        return current_stop
    if direction == "LONG":
        return max(current_stop, best_price - p.trail_atr * atr_now)
    return min(current_stop, best_price + p.trail_atr * atr_now)
