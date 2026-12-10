"""IG bot for the NAS100 intraday trend-following strategy.

Usage:
  python main.py check                 # log in, show market rules, latest bars, today's band
  python main.py find-epic "US Tech"   # search IG markets for the right epic
  python main.py run                   # run the bot (systemd runs this)

Config comes from environment variables (see .env.example). MODE=paper simulates trades and
only sends notifications; MODE=live places real orders on the IG account set by IG_ACC_TYPE.
"""
import json
import logging
import math
import os
import sqlite3
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo

import requests

from ig_client import IG, IGError
from strategy import Params, evaluate, noise_m, trail_stop, atr

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
FIVE = timedelta(minutes=5)
HERE = os.path.dirname(os.path.abspath(__file__))

log = logging.getLogger("bot")


# ---------------------------------------------------------------------------------- config
def load_env(path=os.path.join(HERE, ".env")):
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def env(name, default=None, cast=str):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    if cast is bool:
        return v.lower() in ("1", "true", "yes", "on")
    return cast(v)


class Config:
    def __init__(self):
        self.api_key = env("IG_API_KEY")
        self.username = env("IG_USERNAME")
        self.password = env("IG_PASSWORD")
        self.acc_type = env("IG_ACC_TYPE", "DEMO")
        self.account_id = env("IG_ACCOUNT_ID")
        self.epic = env("IG_EPIC", "IX.D.NASDAQ.IFD.IP")
        self.mode = env("MODE", "paper").lower()          # paper | live
        self.risk = env("RISK_PER_TRADE", 10.0, float)    # account currency per trade (1R)
        self.point_value = env("POINT_VALUE", 1.0, float) # currency per point per 1.0 size
        self.size_step = env("SIZE_STEP", 0.01, float)
        self.tg_token = env("TELEGRAM_BOT_TOKEN")
        self.tg_chat = env("TELEGRAM_CHAT_ID")
        self.data_dir = env("DATA_DIR", os.path.join(HERE, "data"))
        self.params = Params(use_trail=env("USE_TRAIL", True, bool))


# ---------------------------------------------------------------------------------- helpers
def notify(cfg, text):
    log.info("NOTIFY: %s", text)
    if cfg.tg_token and cfg.tg_chat:
        try:
            requests.post(f"https://api.telegram.org/bot{cfg.tg_token}/sendMessage",
                          json={"chat_id": cfg.tg_chat, "text": text}, timeout=10)
        except requests.RequestException as e:
            log.warning("telegram failed: %s", e)


class Calendar:
    """NYSE full sessions (09:30-16:00 NY). Early-close days and holidays are skipped."""
    def __init__(self):
        import pandas_market_calendars as mcal
        self.cal = mcal.get_calendar("XNYS")
        self._cache = {}

    def _load(self, year):
        if year not in self._cache:
            sched = self.cal.schedule(start_date=f"{year}-01-01", end_date=f"{year}-12-31")
            full = set()
            for idx, row in sched.iterrows():
                close_ny = row["market_close"].tz_convert(NY)
                if close_ny.hour == 16 and close_ny.minute == 0:
                    full.add(idx.date())
            self._cache[year] = full
        return self._cache[year]

    def is_full(self, d):
        return d in self._load(d.year)

    def previous_full(self, d, n):
        out, cur = [], d - timedelta(days=1)
        while len(out) < n:
            if self.is_full(cur):
                out.append(cur)
            cur -= timedelta(days=1)
        return list(reversed(out))


def tkey(t_utc):
    return t_utc.astimezone(NY).strftime("%H:%M")


def ny_dt(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=NY)


# ---------------------------------------------------------------------------------- storage
class Store:
    def __init__(self, data_dir):
        os.makedirs(data_dir, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(data_dir, "bars.sqlite"))
        self.db.execute("CREATE TABLE IF NOT EXISTS rth (d TEXT, k TEXT, o REAL, h REAL, l REAL, c REAL,"
                        " PRIMARY KEY (d, k))")
        self.db.execute("CREATE TABLE IF NOT EXISTS trades (ts TEXT, d TEXT, direction TEXT, entry REAL,"
                        " exit REAL, size REAL, r REAL, reason TEXT, mode TEXT)")
        self.state_path = os.path.join(data_dir, "state.json")

    def put_rth(self, d, bar):
        k = tkey(bar["t"])
        self.db.execute("INSERT OR REPLACE INTO rth VALUES (?,?,?,?,?,?)",
                        (d.isoformat(), k, bar["o"], bar["h"], bar["l"], bar["c"]))
        self.db.commit()

    def session_count(self, d):
        return self.db.execute("SELECT COUNT(*) FROM rth WHERE d=?", (d.isoformat(),)).fetchone()[0]

    def session(self, d):
        rows = self.db.execute("SELECT k, o, c FROM rth WHERE d=?", (d.isoformat(),)).fetchall()
        opens = {k: o for k, o, _ in rows}
        return {"open": opens.get("09:30"), "closes": {k: c for k, _, c in rows}}

    def log_trade(self, d, direction, entry, exit_, size, r, reason, mode):
        self.db.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?)",
                        (datetime.now(UTC).isoformat(), d.isoformat(), direction, entry, exit_, size, r,
                         reason, mode))
        self.db.commit()

    def load_state(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_state(self, st):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, indent=1)
        os.replace(tmp, self.state_path)


# ---------------------------------------------------------------------------------- bot
class Bot:
    def __init__(self, cfg, ig, store, cal, clock=lambda: datetime.now(UTC)):
        self.cfg, self.ig, self.store, self.cal, self.clock = cfg, ig, store, cal, clock
        self.p = cfg.params
        self.bars = []            # contiguous recent 5-min bars incl. overnight (completed only)
        self.market = None
        st = store.load_state()
        self.day = date.fromisoformat(st["day"]) if st.get("day") else None
        self.armed = st.get("armed", True)
        self.pos = st.get("pos")
        self.day_r = st.get("day_r", 0.0)

    # -- persistence
    def save(self):
        self.store.save_state({"day": self.day.isoformat() if self.day else None, "armed": self.armed,
                               "pos": self.pos, "day_r": self.day_r})

    # -- data
    def load_market(self):
        m = self.ig.market(self.cfg.epic)
        inst, rules = m["instrument"], m["dealingRules"]
        cur = next((c["code"] for c in inst.get("currencies", []) if c.get("isDefault")),
                   (inst.get("currencies") or [{"code": "GBP"}])[0]["code"])
        min_stop = rules.get("minNormalStopOrLimitDistance", {}) or {}
        self.market = {
            "expiry": inst.get("expiry", "-"), "currency": cur,
            "min_size": float((rules.get("minDealSize") or {}).get("value", 0) or 0),
            "min_stop": float(min_stop.get("value", 0) or 0), "min_stop_unit": min_stop.get("unit", "POINTS"),
            "name": inst.get("name"),
        }
        return self.market

    def backfill(self, today):
        need = self.cal.previous_full(today, self.p.band_lookback + 1)
        for d in need:
            if self.store.session_count(d) >= 70:
                continue
            start = ny_dt(d, 9, 30).astimezone(UTC) - timedelta(hours=1)
            end = ny_dt(d, 16, 0).astimezone(UTC) + timedelta(hours=1)
            bars = self.ig.bars_range(self.cfg.epic, start, end)
            n = 0
            for b in bars:
                bn = b["t"].astimezone(NY)
                if bn.date() == d and ny_dt(d, 9, 30) <= bn < ny_dt(d, 16, 0):
                    self.store.put_rth(d, b)
                    n += 1
            log.info("backfilled %s: %d bars", d, n)
            time.sleep(0.5)

    def refresh_bars(self, boundary_utc):
        n = self.p.warmup + 10 if len(self.bars) < self.p.warmup else 4
        fresh = [b for b in self.ig.last_bars(self.cfg.epic, n) if b["t"] + FIVE <= boundary_utc]
        merged = {b["t"]: b for b in self.bars}
        for b in fresh:
            merged[b["t"]] = b
        self.bars = sorted(merged.values(), key=lambda b: b["t"])[-(self.p.warmup + 60):]

    def history(self, today):
        days = self.cal.previous_full(today, self.p.band_lookback)
        return [self.store.session(d) for d in days]

    # -- sizing
    def size_for(self, stop_dist):
        raw = self.cfg.risk / (stop_dist * self.cfg.point_value)
        step = self.cfg.size_step
        size = math.floor(raw / step) * step
        size = round(size, 4)
        min_size = self.market["min_size"] if self.market else 0
        if size < min_size:
            if min_size * stop_dist * self.cfg.point_value > self.cfg.risk * 1.5:
                return None
            size = min_size
        return size

    # -- main step, called at each 5-minute boundary (bar close)
    def on_boundary(self, boundary_utc):
        T = boundary_utc.astimezone(NY)
        d = T.date()
        if not self.cal.is_full(d):
            return
        if not (ny_dt(d, 9, 35) <= T <= ny_dt(d, 16, 0)):
            return
        if self.day != d:
            self.new_day(d)

        self.refresh_bars(boundary_utc)
        sig_start = boundary_utc - FIVE
        if not self.bars or self.bars[-1]["t"] != sig_start:
            log.warning("signal bar %s missing (latest %s)", tkey(sig_start),
                        tkey(self.bars[-1]["t"]) if self.bars else None)
            if self.pos and T >= ny_dt(d, 15, 55):
                self.exit_position(None, "time exit (15:55 NY)")
            return
        bar = self.bars[-1]
        self.store.put_rth(d, bar)

        today = self.store.session(d)
        O = today["open"]
        prev = self.cal.previous_full(d, 1)[0]
        P = self.store.session(prev)["closes"].get("15:55")
        m = noise_m(self.history(d), tkey(sig_start), self.p.band_lookback)
        ev = evaluate(self.bars, O, P, m, self.p)
        delay = (self.clock() - boundary_utc).total_seconds()

        if self.pos:
            self.manage_position(bar, ev, T)
        if self.pos:
            self.save()
            return

        if not self.armed:
            if ev.get("inside_band"):
                self.armed = True
                log.info("%s re-armed (close back inside band)", T.strftime("%H:%M"))
        elif ev["signal"] and ny_dt(d, 9, 40) <= T < ny_dt(d, 15, 0):
            if delay > 60:
                log.warning("signal %s skipped: %.0fs late", ev["signal"], delay)
            else:
                self.enter(ev, T)
        log.info("%s c=%.1f band=[%s,%s] er=%s sig=%s armed=%s", T.strftime("%H:%M"), bar["c"],
                 f"{ev.get('lower', 0):.1f}", f"{ev.get('upper', 0):.1f}",
                 f"{ev['er']:.2f}" if ev.get("er") is not None else None, ev["signal"], self.armed)
        if T >= ny_dt(d, 16, 0):
            notify(self.cfg, f"Day done {d}: {self.day_r:+.2f}R ({self.cfg.mode})")
        self.save()

    def new_day(self, d):
        self.day, self.armed, self.day_r = d, True, 0.0
        if self.pos and self.cfg.mode == "paper":
            self.pos = None   # paper position can't survive overnight (time exit always happens)
        try:
            self.backfill(d)
        except IGError as e:
            log.error("backfill failed: %s", e)
        self.save()

    def enter(self, ev, T):
        a = ev["atr"]
        stop_dist = self.p.stop_atr * a
        if self.market and self.market["min_stop_unit"] == "POINTS":
            stop_dist = max(stop_dist, self.market["min_stop"])
        size = self.size_for(stop_dist)
        if size is None:
            notify(self.cfg, f"{ev['signal']} signal skipped: min size would risk > 1.5x RISK_PER_TRADE")
            return
        direction = ev["signal"]
        if self.cfg.mode == "live":
            try:
                conf = self.ig.open_market(self.cfg.epic, self.market["expiry"], direction, size,
                                           self.market["currency"], stop_dist)
            except IGError as e:
                notify(self.cfg, f"ORDER FAILED {direction}: {e}")
                return
            entry, deal_id = float(conf["level"]), conf["dealId"]
        else:
            entry, deal_id = ev["close"], "paper"
        stop = entry - stop_dist if direction == "LONG" else entry + stop_dist
        self.pos = {"deal_id": deal_id, "direction": direction, "size": size, "entry": entry,
                    "stop": stop, "best": entry, "risk_pts": stop_dist}
        notify(self.cfg, f"{'📈' if direction == 'LONG' else '📉'} {direction} {size} @ {entry:.1f}, "
                         f"stop {stop:.1f} ({stop_dist:.1f} pts) at {T:%H:%M} NY [{self.cfg.mode}]")

    def manage_position(self, bar, ev, T):
        pos, d = self.pos, T.date()
        long_ = pos["direction"] == "LONG"
        # 1) was the stop hit?
        if self.cfg.mode == "live":
            try:
                open_ids = {p["position"]["dealId"] for p in self.ig.positions()}
            except IGError as e:
                log.error("positions check failed: %s", e)
                return
            if pos["deal_id"] not in open_ids:
                self.finish(pos["stop"], "stopped out")
                return
        else:
            if (long_ and bar["l"] <= pos["stop"]) or (not long_ and bar["h"] >= pos["stop"]):
                self.finish(pos["stop"], "stopped out")
                return
        # 2) time exit
        if T >= ny_dt(d, 15, 55):
            self.exit_position(bar["c"], "time exit (15:55 NY)")
            return
        # 3) trail
        pos["best"] = max(pos["best"], bar["h"]) if long_ else min(pos["best"], bar["l"])
        a = atr(self.bars, self.p.atr_len)
        new_stop = trail_stop(pos["direction"], pos["stop"], pos["best"], a, self.p)
        if abs(new_stop - pos["stop"]) >= 0.5:
            if self.cfg.mode == "live":
                try:
                    self.ig.amend_stop(pos["deal_id"], new_stop)
                except IGError as e:
                    log.error("stop amend failed: %s", e)
                    return
            log.info("trail stop %.1f -> %.1f", pos["stop"], new_stop)
            pos["stop"] = new_stop

    def exit_position(self, price, reason):
        pos = self.pos
        if self.cfg.mode == "live":
            try:
                conf = self.ig.close(pos["deal_id"], pos["direction"], pos["size"])
                price = float(conf.get("level") or price or pos["stop"])
            except IGError as e:
                notify(self.cfg, f"CLOSE FAILED, check IG now: {e}")
                return
        self.finish(price if price is not None else pos["stop"], reason)

    def finish(self, price, reason):
        pos = self.pos
        sign = 1 if pos["direction"] == "LONG" else -1
        r = sign * (price - pos["entry"]) / pos["risk_pts"]
        self.day_r += r
        self.store.log_trade(self.day, pos["direction"], pos["entry"], price, pos["size"], r, reason,
                             self.cfg.mode)
        notify(self.cfg, f"Closed {pos['direction']} @ {price:.1f} ({reason}): {r:+.2f}R. "
                         f"Today {self.day_r:+.2f}R [{self.cfg.mode}]")
        self.pos = None
        self.armed = False

    def sync_on_start(self):
        if self.pos and self.cfg.mode == "live":
            ids = {p["position"]["dealId"] for p in self.ig.positions()}
            if self.pos["deal_id"] not in ids:
                log.info("saved position %s no longer open; clearing", self.pos["deal_id"])
                self.pos = None
                self.save()

    def run(self):
        self.ig.login()
        self.load_market()
        log.info("market %s %s, min size %s, mode=%s", self.cfg.epic, self.market, self.market["min_size"],
                 self.cfg.mode)
        self.sync_on_start()
        notify(self.cfg, f"IG bot started ({self.cfg.mode}, {self.cfg.acc_type}, {self.cfg.epic})")
        last_login = time.time()
        while True:
            now = self.clock()
            nxt = (now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 5)) + FIVE
            time.sleep(max(0.0, (nxt - now).total_seconds()) + 8)   # let IG finalise the bar
            try:
                if time.time() - last_login > 6 * 3600:
                    self.ig.login()
                    last_login = time.time()
                self.on_boundary(nxt)
            except Exception as e:  # keep running; IG is protecting any open position with its stop
                log.exception("error at %s", nxt)
                notify(self.cfg, f"Bot error at {tkey(nxt)} NY: {e}")


# ---------------------------------------------------------------------------------- CLI
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_env()
    cfg = Config()
    if not (cfg.api_key and cfg.username and cfg.password):
        sys.exit("Set IG_API_KEY, IG_USERNAME and IG_PASSWORD in .env first.")
    ig = IG(cfg.api_key, cfg.username, cfg.password, cfg.acc_type, cfg.account_id)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd != "run" and shutil.which("systemctl") and subprocess.run(
            ["systemctl", "is-active", "--quiet", "igbot"]).returncode == 0:
        sys.exit("The igbot service is running, and a second login would log it out.\n"
                 "Stop it first:  systemctl stop igbot   (start again: systemctl start igbot)")

    if cmd == "accounts":
        ig.login()
        for a in ig.accounts():
            print(f"{a['accountId']:10} {a.get('accountType', ''):10} {a.get('accountName', '')}"
                  f"{'  (default)' if a.get('preferred') else ''}")
        return

    if cmd == "find-epic":
        ig.login()
        term = " ".join(sys.argv[2:]) or "US Tech 100"
        for m in ig.search(term):
            print(f"{m['epic']:28} {m.get('expiry', ''):6} {m.get('instrumentType', ''):10} {m['instrumentName']}")
        return

    store, cal = Store(cfg.data_dir), Calendar()
    bot = Bot(cfg, ig, store, cal)
    if cmd == "check":
        ig.login()
        print("market:", bot.load_market())
        today = datetime.now(NY).date()
        bot.backfill(today)
        hist = bot.history(today)
        print("sessions in history:", sum(1 for h in hist if h["open"]))
        bars = ig.last_bars(cfg.epic, 5)
        for b in bars:
            print(b["t"].astimezone(NY).strftime("%Y-%m-%d %H:%M NY"), b)
        prev = cal.previous_full(today, 1)[0]
        print("previous full session", prev, "15:55 close:", store.session(prev)["closes"].get("15:55"))
        notify(cfg, "IG bot check OK ✅")
        return
    if cmd == "run":
        bot.run()
        return
    sys.exit(f"unknown command {cmd}")


if __name__ == "__main__":
    main()
