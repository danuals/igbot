"""Offline tests: strategy maths + a simulated trading day through the Bot with a fake IG client."""
import math
import random
import tempfile
from datetime import datetime, timedelta, date, timezone

from strategy import Params, ema_series, efficiency_ratio, atr, noise_m, band, evaluate, trail_stop
import main as M

UTC = timezone.utc


def test_maths():
    assert ema_series([1, 1, 1], 3) == [1, 1, 1]
    assert abs(efficiency_ratio(list(range(22)), 20) - 1.0) < 1e-9
    assert efficiency_ratio([0, 1] * 11, 20) == 0.0
    bars = [{"h": 11, "l": 9, "c": 10}] * 15
    assert atr(bars, 14) == 2
    hist = [{"open": 100, "closes": {"10:00": 101}}] * 14
    assert abs(noise_m(hist, "10:00", 14) - 0.01) < 1e-12
    assert band(100, 102, 0.01) == (102 * 1.01, 100 * 0.99)
    assert trail_stop("LONG", 90, 120, 4, Params()) == 106
    assert trail_stop("LONG", 110, 120, 4, Params()) == 110          # never loosens
    assert trail_stop("SHORT", 130, 100, 4, Params()) == 114


def test_evaluate_long():
    p = Params()
    bars, px = [], 100.0
    for i in range(80):
        px += 0.05
        bars.append({"h": px + 0.1, "l": px - 0.1, "c": px, "o": px - 0.05})
    for i in range(10):                                            # strong clean trend up
        px += 1.0
        bars.append({"h": px + 0.1, "l": px - 0.3, "c": px, "o": px - 0.9})
    ev = evaluate(bars, O=100, P=100, m=0.01, p=p)
    assert ev["signal"] == "LONG", ev
    flipped = [{"h": 300 - b["l"], "l": 300 - b["h"], "c": 300 - b["c"], "o": 300 - b["o"]} for b in bars]
    ev2 = evaluate(flipped, O=200, P=200, m=0.01, p=p)
    assert ev2["signal"] == "SHORT", ev2


# ------------------------------------------------------------------ simulated day
class FakeCal:
    def is_full(self, d):
        return d.weekday() < 5

    def previous_full(self, d, n):
        out, cur = [], d - timedelta(days=1)
        while len(out) < n:
            if self.is_full(cur):
                out.append(cur)
            cur -= timedelta(days=1)
        return list(reversed(out))


class FakeIG:
    """Generates deterministic bars: flat-ish noisy history, then a trending afternoon on the test day."""
    def __init__(self, test_day):
        self.test_day = test_day
        self.now = None
        self.calls = []

    def price(self, t):
        ny = t.astimezone(M.NY)
        rnd = random.Random(int(t.timestamp()))
        base = 20000 + 20 * math.sin(t.timestamp() / 3000) + rnd.uniform(-3, 3)
        if ny.date() == self.test_day and ny >= M.ny_dt(self.test_day, 11, 0):
            mins = (ny - M.ny_dt(self.test_day, 11, 0)).total_seconds() / 60
            base += min(mins, 180) * 1.6                           # +288 pts trend, then flat
        return base

    def bar(self, t):
        o, c = self.price(t), self.price(t + timedelta(minutes=5) - timedelta(seconds=1))
        return {"t": t, "o": o, "h": max(o, c) + 2, "l": min(o, c) - 2, "c": c}

    def bars_range(self, epic, start, end):
        out, t = [], start
        while t < end:
            out.append(self.bar(t))
            t += M.FIVE
        return out

    def last_bars(self, epic, n):
        end = self.now.replace(second=0, microsecond=0)
        end -= timedelta(minutes=end.minute % 5)
        return [self.bar(end - M.FIVE * i) for i in range(n, -1, -1)]   # includes forming bar

    def market(self, epic):
        return {"instrument": {"expiry": "DFB", "currencies": [{"code": "GBP", "isDefault": True}]},
                "dealingRules": {"minDealSize": {"value": 0.5},
                                 "minNormalStopOrLimitDistance": {"unit": "POINTS", "value": 4}}}


def test_paper_day():
    day = date(2026, 12, 8)
    ig = FakeIG(day)
    cfg = M.Config()
    cfg.mode, cfg.risk, cfg.tg_token = "paper", 10.0, None
    cfg.data_dir = tempfile.mkdtemp()
    clock_now = {"t": None}
    bot = M.Bot(cfg, ig, M.Store(cfg.data_dir), FakeCal(), clock=lambda: clock_now["t"])
    bot.market = None
    bot.load_market()
    t = M.ny_dt(day, 9, 35).astimezone(UTC)
    end = M.ny_dt(day, 16, 0).astimezone(UTC)
    while t <= end:
        clock_now["t"] = t + timedelta(seconds=8)
        ig.now = clock_now["t"]
        bot.on_boundary(t)
        t += M.FIVE
    trades = bot.store.db.execute("SELECT direction, entry, exit, size, r, reason FROM trades").fetchall()
    print("trades:", trades)
    assert trades, "expected at least one paper trade on a trending day"
    assert trades[0][0] == "LONG"
    assert any(r > 1 for *_, r, _ in trades), "trend trade should be a winner"
    assert bot.pos is None, "flat after 15:55"
    assert bot.store.session_count(day) == 78


if __name__ == "__main__":
    test_maths()
    test_evaluate_long()
    test_paper_day()
    print("all tests passed")
