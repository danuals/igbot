"""Minimal IG REST API client (https://labs.ig.com/rest-trading-api-reference)."""
import time
import logging
from datetime import datetime, timezone

import requests

log = logging.getLogger("ig")


class IGError(Exception):
    pass


class IG:
    def __init__(self, api_key, username, password, acc_type="DEMO", account_id=None):
        self.base = ("https://demo-api.ig.com/gateway/deal" if acc_type.upper() == "DEMO"
                     else "https://api.ig.com/gateway/deal")
        self.username, self.password, self.account_id = username, password, account_id
        self._last_login = 0.0
        self.s = requests.Session()
        self.s.headers.update({
            "X-IG-API-KEY": api_key,
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json; charset=UTF-8",
        })

    # ---- session -------------------------------------------------------------------
    def login(self):
        self._last_login = time.time()
        self.s.headers.pop("CST", None)
        self.s.headers.pop("X-SECURITY-TOKEN", None)
        r = self.s.post(self.base + "/session", headers={"Version": "2"}, timeout=20,
                        json={"identifier": self.username, "password": self.password})
        if r.status_code != 200:
            raise IGError(f"login failed {r.status_code}: {r.text}")
        self.s.headers["CST"] = r.headers["CST"]
        self.s.headers["X-SECURITY-TOKEN"] = r.headers["X-SECURITY-TOKEN"]
        info = r.json()
        current = info.get("currentAccountId")
        ids = [a.get("accountId") for a in info.get("accounts", [])]
        if self.account_id and current != self.account_id:
            if ids and self.account_id not in ids:
                raise IGError(f"IG_ACCOUNT_ID {self.account_id} not found; your accounts: {', '.join(ids)}")
            self._req("PUT", "/session", 1, retry=False,
                      json={"accountId": self.account_id, "defaultAccount": False})
            # switching account issues new tokens
        log.info("logged in to IG (%s), account %s (was %s)", self.base, self.account_id or current, current)

    def _req(self, method, path, version, retry=True, headers=None, **kw):
        h = {"Version": str(version)}
        if headers:
            h.update(headers)
        for attempt in range(3):
            try:
                r = self.s.request(method, self.base + path, headers=h, timeout=20, **kw)
            except requests.RequestException as e:
                log.warning("network error %s %s: %s", method, path, e)
                time.sleep(2 + attempt * 3)
                continue
            if r.status_code == 401 and retry and "token" in r.text.lower():
                if time.time() - self._last_login < 600:
                    # tokens rejected again soon after logging in: almost always another login
                    # (a second copy of the bot, or `main.py check` while the service runs).
                    # Re-logging in here would just kick the other one out, back and forth.
                    raise IGError(f"{method} {path} -> 401: {r.text} (session replaced by another "
                                  "login - is the igbot service running at the same time?)")
                log.info("session expired (%s), logging in again", r.text)
                self.login()
                return self._req(method, path, version, retry=False, headers=headers, **kw)
            if r.status_code >= 500:
                time.sleep(2 + attempt * 3)
                continue
            if r.status_code >= 400:
                raise IGError(f"{method} {path} -> {r.status_code}: {r.text}")
            for hdr in ("CST", "X-SECURITY-TOKEN"):
                if r.headers.get(hdr):
                    self.s.headers[hdr] = r.headers[hdr]
            return r.json() if r.content else {}
        raise IGError(f"{method} {path} failed after retries")

    def accounts(self):
        return self._req("GET", "/accounts", 1).get("accounts", [])

    # ---- market data ---------------------------------------------------------------
    def search(self, term):
        return self._req("GET", "/markets", 1, params={"searchTerm": term}).get("markets", [])

    def market(self, epic):
        return self._req("GET", f"/markets/{epic}", 3)

    @staticmethod
    def _parse_prices(data):
        out = []
        for p in data.get("prices", []):
            def mid(x):
                b, a = x.get("bid"), x.get("ask")
                if b is None or a is None:
                    return b if a is None else a
                return (b + a) / 2.0
            t = datetime.fromisoformat(p["snapshotTimeUTC"]).replace(tzinfo=timezone.utc)
            o, h, l, c = (mid(p["openPrice"]), mid(p["highPrice"]), mid(p["lowPrice"]), mid(p["closePrice"]))
            if None in (o, h, l, c):
                continue
            out.append({"t": t, "o": o, "h": h, "l": l, "c": c})
        out.sort(key=lambda b: b["t"])
        return out

    def last_bars(self, epic, n):
        """Most recent n 5-minute bars (may include the still-forming one; caller filters)."""
        data = self._req("GET", f"/prices/{epic}", 3,
                         params={"resolution": "MINUTE_5", "max": n, "pageSize": 0})
        return self._parse_prices(data)

    def bars_range(self, epic, start_utc, end_utc):
        fmt = "%Y-%m-%dT%H:%M:%S"
        data = self._req("GET", f"/prices/{epic}", 3, params={
            "resolution": "MINUTE_5", "from": start_utc.strftime(fmt), "to": end_utc.strftime(fmt),
            "pageSize": 0})
        return self._parse_prices(data)

    # ---- trading -------------------------------------------------------------------
    def positions(self):
        return self._req("GET", "/positions", 2).get("positions", [])

    def confirm(self, deal_ref):
        for _ in range(10):
            try:
                return self._req("GET", f"/confirms/{deal_ref}", 1)
            except IGError:
                time.sleep(1)
        raise IGError(f"no confirmation for {deal_ref}")

    def open_market(self, epic, expiry, direction, size, currency, stop_distance):
        body = {
            "epic": epic, "expiry": expiry, "direction": "BUY" if direction == "LONG" else "SELL",
            "size": size, "orderType": "MARKET", "currencyCode": currency, "forceOpen": True,
            "guaranteedStop": False, "trailingStop": False, "stopDistance": round(stop_distance, 1),
        }
        ref = self._req("POST", "/positions/otc", 2, json=body)["dealReference"]
        conf = self.confirm(ref)
        if conf.get("dealStatus") != "ACCEPTED":
            raise IGError(f"order rejected: {conf.get('reason')} {conf}")
        return conf

    def amend_stop(self, deal_id, stop_level):
        body = {"stopLevel": round(stop_level, 1), "limitLevel": None,
                "trailingStop": False, "guaranteedStop": False}
        ref = self._req("PUT", f"/positions/otc/{deal_id}", 2, json=body)["dealReference"]
        return self.confirm(ref)

    def close(self, deal_id, direction, size):
        body = {"dealId": deal_id, "direction": "SELL" if direction == "LONG" else "BUY",
                "size": size, "orderType": "MARKET"}
        ref = self._req("POST", "/positions/otc", 1, json=body, headers={"_method": "DELETE"})["dealReference"]
        return self.confirm(ref)
