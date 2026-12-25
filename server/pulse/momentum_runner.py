#!/usr/bin/env python3
"""Cross-sectional momentum on the BingX DEMO account (VST) as tested by scripts/research_sources.py:
long the 20% strongest symbols of the last 14 days, short the 20% weakest, rebalanced once a day.

Demo only: the order host is fixed to the VST host and the key is the x02 demo key.
The runner keeps its own book (momentum_book.json) and only ever opens or closes what is in it.
No stop loss: the tested strategy has none; each position is small and the next rebalance closes it.

  python3 server/pulse/momentum_runner.py plan        # what would change, no orders
  python3 server/pulse/momentum_runner.py rebalance   # trade the changes
  python3 server/pulse/momentum_runner.py status      # open book and result so far
  python3 server/pulse/momentum_runner.py close       # close the runner's own positions, nothing else
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Tuple

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bingx_fast import ErrorLog, FastBingX  # noqa: E402

VST = "https://open-api-vst.bingx.com"
LIVE_DATA = "https://open-api.bingx.com"          # public market data only
DIR = os.environ.get("MOMENTUM_DIR", "/opt/grok-x01-pulse/momentum_x02")
LOOKBACK_H, FRAC, MIN_HISTORY_H, UNIVERSE = 336, 0.2, 24 * 90, 150
ORDER = "/openApi/swap/v2/trade/order"
TAG = "mom"                                        # client order id prefix: these orders are the runner's
FIRST_DAY_MS = 1798156800000                       # 2026-12-25 00:00 UTC, the first day it traded


def select(closes: Dict[str, np.ndarray], dollar_week: Dict[str, float]) -> Tuple[List[str], List[str]]:
    """(longs, shorts) from closed hourly closes: the same ranking as the backtest."""
    names = sorted(closes)
    if not names:
        return [], []
    floor = np.percentile([dollar_week[s] for s in names], 20)
    pool = [s for s in names if dollar_week[s] >= floor]
    mom = np.array([closes[s][-1] / closes[s][-1 - LOOKBACK_H] - 1.0 for s in pool])
    order = np.argsort(mom, kind="stable")
    k = int(len(pool) * FRAC)
    if k < 3:
        return [], []
    return [pool[i] for i in order[-k:]], [pool[i] for i in order[:k]]


class Runner:
    def __init__(self, gross: float):
        os.makedirs(DIR, exist_ok=True)
        self.gross = gross
        err = ErrorLog(os.path.join(DIR, "errors.jsonl"))
        self.api = FastBingX(os.environ["BINGX_X02_KEY"], os.environ["BINGX_X02_SECRET"], err, base=VST)
        self.data = FastBingX("", "", err, base=LIVE_DATA)
        self.book_path = os.path.join(DIR, "momentum_book.json")
        self.book: Dict[str, Any] = {"positions": {}, "realized": 0.0, "fees": 0.0, "rebalances": []}
        if os.path.exists(self.book_path):
            with open(self.book_path) as f:
                self.book = json.load(f)
        self.contracts = {c["symbol"]: c for c in self._ok(self.api.public("/openApi/swap/v2/quote/contracts"))}

    def _ok(self, r: Dict[str, Any]) -> Any:
        if r.get("code") != 0:
            raise RuntimeError(f"BingX: {r.get('code')} {r.get('msg')}")
        return r.get("data")

    def save(self) -> None:
        tmp = self.book_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.book, f, indent=1)
        os.replace(tmp, self.book_path)

    def exchange(self) -> Dict[Tuple[str, str], float]:
        """Every open quantity on the account by (symbol, side), ours or not."""
        rows = self._ok(self.api.get("/openApi/swap/v2/user/positions")) or []
        return {(p["symbol"], p["positionSide"]): float(p.get("positionAmt") or 0) for p in rows
                if float(p.get("positionAmt") or 0) > 0}

    def recover(self) -> None:
        """No book (new container): rebuild it from the runner's own filled orders (client id "mom...") only,
        never from whatever happens to be open on the account."""
        if os.path.exists(self.book_path):
            return
        now, step = int(time.time() * 1000), 3_600_000
        seen: Dict[str, Dict[str, Any]] = {}
        spans = [(t, min(now, t + step - 1)) for t in range(FIRST_DAY_MS, now, step)]
        while spans:                                   # a full page means orders are missing: halve the span
            start, end = spans.pop()
            data = self._ok(self.api.get("/openApi/swap/v2/trade/allOrders",
                                         {"startTime": start, "endTime": end, "limit": 1000})) or {}
            got = data.get("orders") or []
            if len(got) >= 1000 and end - start > 1000:
                mid = (start + end) // 2
                spans += [(start, mid), (mid + 1, end)]
                continue
            seen.update({str(o.get("orderId")): o for o in got})
            time.sleep(0.25)
        orders = list(seen.values())
        own: Dict[Tuple[str, str], List[float]] = {}                       # (qty, entry)
        for o in sorted(orders, key=lambda o: int(o.get("time") or 0)):
            qty, px = float(o.get("executedQty") or 0), float(o.get("avgPrice") or 0)
            if not str(o.get("clientOrderId") or o.get("clientOrderID") or "").lower().startswith(TAG) or qty <= 0:
                continue
            side = o["positionSide"]
            have = own.setdefault((o["symbol"], side), [0.0, 0.0])
            if (o["side"] == "BUY") == (side == "LONG"):
                have[1] = (have[0] * have[1] + qty * px) / (have[0] + qty)
                have[0] += qty
            else:
                have[0] = max(0.0, have[0] - qty)
        live = self.exchange()
        for (sym, side), (qty, entry) in own.items():
            qty = min(qty, live.get((sym, side), 0.0))
            if qty > 0:
                self.book["positions"][sym] = {"side": side, "qty": qty, "entry": entry, "t": time.time()}
        if self.book["positions"]:
            print(f"no book found: rebuilt {len(self.book['positions'])} positions from the runner's own orders")

    def history(self) -> Tuple[Dict[str, np.ndarray], Dict[str, float], Dict[str, float]]:
        tickers = self._ok(self.data.public("/openApi/swap/v2/quote/ticker"))
        rows = [t for t in tickers if t["symbol"].endswith("-USDT") and t["symbol"] in self.contracts
                and str(self.contracts[t["symbol"]].get("apiStateOpen")) == "true"
                and not re.match(r"^(NC|USDC|FDUSD|TUSD|DAI|EUR)", t["symbol"])]
        rows.sort(key=lambda t: -float(t.get("quoteVolume") or 0))
        hour = int(time.time() // 3600 * 3600) * 1000
        closes, week, last = {}, {}, {}
        for t in rows[:UNIVERSE]:
            sym = t["symbol"]
            got: Dict[int, Tuple[float, float]] = {}
            end = hour
            for _page in range(3):                                  # up to 1000 bars a page: 90 days need three
                r = self.data.public("/openApi/swap/v3/quote/klines",
                                     {"symbol": sym, "interval": "1h", "limit": 1440, "endTime": end})
                data = r.get("data") or []
                if not data:
                    break
                for k in data:
                    got[int(k["time"])] = (float(k["close"]), float(k["volume"]))
                end = min(int(k["time"]) for k in data) - 1
                time.sleep(0.1)
            keys = sorted(k for k in got if k < hour)                # closed hours only
            if len(keys) < MIN_HISTORY_H or hour - keys[-1] > 2 * 3_600_000:
                continue
            c = np.array([got[k][0] for k in keys])
            v = np.array([got[k][1] for k in keys])
            closes[sym], week[sym], last[sym] = c, float((c[-168:] * v[-168:]).mean()), float(c[-1])
        return closes, week, last

    def prices(self) -> Dict[str, float]:
        data = self._ok(self.api.public("/openApi/swap/v2/quote/price"))
        return {d["symbol"]: float(d["price"]) for d in data}

    def quantity(self, sym: str, notional: float, price: float) -> float:
        c = self.contracts[sym]
        prec = int(c.get("quantityPrecision") or 0)
        qty = round(notional / price, prec)
        if qty < float(c.get("tradeMinQuantity") or 0) or qty * price < float(c.get("tradeMinUSDT") or 0):
            return 0.0
        return qty

    def order(self, sym: str, side: str, qty: float, opening: bool) -> Tuple[float, float]:
        """Market order for one side of one symbol: (filled quantity, average price)."""
        buy = (side == "LONG") == opening
        body = {"symbol": sym, "side": "BUY" if buy else "SELL", "positionSide": side, "type": "MARKET",
                "quantity": str(qty), "clientOrderID": f"{TAG}{int(time.time() * 1000)}{sym.split('-')[0]}"[:40]}
        r = self.api.post(ORDER, body)
        if r.get("code") != 0:
            print(f"  {sym} {side} {'open' if opening else 'close'} refused: {r.get('code')} {str(r.get('msg'))[:120]}")
            return 0.0, 0.0
        oid = str((r.get("data") or {}).get("order", {}).get("orderId") or "")
        for _try in range(5):
            time.sleep(0.5)
            o = ((self.api.get(ORDER, {"symbol": sym, "orderId": oid}).get("data") or {}).get("order")) or {}
            if str(o.get("status")) == "FILLED":
                self.book["fees"] += abs(float(o.get("commission") or 0))
                return float(o.get("executedQty") or 0), float(o.get("avgPrice") or 0)
        print(f"  {sym} {side}: order {oid} not confirmed as filled")
        return 0.0, 0.0

    def set_leverage(self, sym: str, side: str) -> None:
        """Cross margin first: at maximum leverage an isolated position would be liquidated by a move of a few
        percent, which the tested strategy never does. Cross margin backs it with the whole demo balance."""
        self.api.post("/openApi/swap/v2/trade/marginType", {"symbol": sym, "marginType": "CROSSED"})
        r = self.api.get("/openApi/swap/v2/trade/leverage", {"symbol": sym})
        d = r.get("data") or {}
        top = int(d.get("maxLongLeverage" if side == "LONG" else "maxShortLeverage") or 0)
        if top:
            self.api.post("/openApi/swap/v2/trade/leverage", {"symbol": sym, "side": side, "leverage": top})

    def plan(self) -> Tuple[List[str], List[Tuple[str, str]], Dict[str, float]]:
        closes, week, last = self.history()
        longs, shorts = select(closes, week)
        if not longs:
            raise RuntimeError(f"only {len(closes)} symbols with enough history: nothing is changed")
        want = {**{s: "LONG" for s in longs}, **{s: "SHORT" for s in shorts}}
        have = self.book["positions"]
        closing = [s for s, p in have.items() if want.get(s) != p["side"]]
        opening = [(s, side) for s, side in want.items() if s not in have or have[s]["side"] != side]
        print(f"universe {len(closes)} symbols, target {len(longs)} long / {len(shorts)} short, "
              f"close {len(closing)}, open {len(opening)}, keep {len(have) - len(closing)}")
        return closing, opening, last

    def close(self, sym: str) -> None:
        p = self.book["positions"][sym]
        held = self.exchange().get((sym, p["side"]), 0.0)
        if held <= 0:
            print(f"  {sym} {p['side']}: no longer on the exchange, dropped from the book")
            del self.book["positions"][sym]
            return
        qty, px = self.order(sym, p["side"], min(p["qty"], held), opening=False)      # never more than our own
        if qty <= 0:
            return
        sign = 1 if p["side"] == "LONG" else -1
        self.book["realized"] += sign * (px - p["entry"]) * min(qty, p["qty"])
        if qty >= p["qty"] * 0.999:
            del self.book["positions"][sym]
        else:
            p["qty"] -= qty

    def rebalance(self) -> None:
        self.recover()
        held = self.exchange()
        gone = [s for s, p in self.book["positions"].items() if (s, p["side"]) not in held]
        if gone and len(gone) * 2 >= len(self.book["positions"]):
            raise RuntimeError(f"{len(gone)} of the runner's {len(self.book['positions'])} positions were closed "
                               "from outside: nothing is changed")
        closing, opening, _last = self.plan()
        for sym in closing:
            self.close(sym)
            self.save()
        n = max(1, int(round(UNIVERSE * 0.8 * FRAC)) * 2)
        each = self.gross / n
        px = self.prices()
        opened = 0
        own = {(s, p["side"]): p["qty"] for s, p in self.book["positions"].items()}
        # a symbol someone else holds is left alone: leverage and margin type would change their position too
        foreign = {s for (s, side), q in self.exchange().items() if q > own.get((s, side), 0.0) * 1.000001}
        for sym, side in opening:
            if sym in foreign:
                print(f"  {sym}: the account holds a position that is not the runner's, not touched")
                continue
            if sym in self.book["positions"] or sym not in px:
                continue                                              # still open (close failed) or no price
            qty = self.quantity(sym, each, px[sym])
            if qty <= 0:
                print(f"  {sym}: {each:.0f} VST is below the exchange minimum")
                continue
            self.set_leverage(sym, side)
            m = (self.api.get("/openApi/swap/v2/trade/marginType", {"symbol": sym}).get("data") or {})
            if str(m.get("marginType")).upper() != "CROSSED":
                print(f"  {sym}: margin could not be set to cross, not opened")
                continue
            got, avg = self.order(sym, side, qty, opening=True)
            if got > 0:
                self.book["positions"][sym] = {"side": side, "qty": got, "entry": avg, "t": time.time()}
                opened += 1
                self.save()
        self.book["rebalances"].append({"t": time.time(), "closed": len(closing), "opened": opened, **self.result()})
        self.save()
        self.status()

    def result(self) -> Dict[str, float]:
        px = self.prices()
        unreal = sum((1 if p["side"] == "LONG" else -1) * (px.get(s, p["entry"]) - p["entry"]) * p["qty"]
                     for s, p in self.book["positions"].items())
        gross = sum(px.get(s, p["entry"]) * p["qty"] for s, p in self.book["positions"].items())
        net = self.book["realized"] + unreal - self.book["fees"]
        return {"realized": round(self.book["realized"], 2), "unrealized": round(unreal, 2),
                "fees": round(self.book["fees"], 2), "net": round(net, 2), "grossOpen": round(gross, 2)}

    def status(self) -> None:
        r = self.result()
        sides = [p["side"] for p in self.book["positions"].values()]
        print(f"open {sides.count('LONG')} long / {sides.count('SHORT')} short, gross {r['grossOpen']:,.0f} VST | "
              f"realized {r['realized']:+,.2f}, open {r['unrealized']:+,.2f}, fees {r['fees']:,.2f}, "
              f"net {r['net']:+,.2f} VST ({r['net'] / self.gross:+.2%} of {self.gross:,.0f})")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("plan", "rebalance", "status", "close"))
    ap.add_argument("--gross", type=float, default=10000.0, help="total position value, long plus short, in VST")
    a = ap.parse_args()
    run = Runner(a.gross)
    if a.command == "plan":
        closing, opening, _ = run.plan()
        print("close:", closing)
        print("open:", opening)
    elif a.command == "rebalance":
        run.rebalance()
    elif a.command == "status":
        run.recover()
        run.status()
    else:
        run.recover()
        for sym in list(run.book["positions"]):
            run.close(sym)
            run.save()
        run.status()


if __name__ == "__main__":
    main()
