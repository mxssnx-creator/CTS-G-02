#!/usr/bin/env python3
"""Independent core positions.

Every core position (one per lane, several may share a symbol and side) has its own book key and its
own quantity-based stop and target under its own order ids. Nothing here places a close-the-whole-
position order, cancels another position's order, or sends a market close for quantity the exchange
has already closed. A stop or target that fills on the exchange is booked like any other close.

Mixed into pulse_trader.Pulse.
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional, Tuple

ORDER = "/openApi/swap/v2/trade/order"
CHECK_S = 6.0                                   # how often one position's orders are checked
GONE = ("CANCELED", "CANCELLED", "EXPIRED", "FAILED", "REJECTED")


class CorePositions:
    # filled by pulse_trader at import time (the helpers live there)
    _ctrl_payload: Any = None
    _extract_oid: Any = None
    _log: Any = None
    _orphans: set = frozenset()

    # ── book ──────────────────────────────────────────────────────────────────

    @staticmethod
    def key_of(pos: Any) -> str:
        return pos.key or pos.symbol

    def holds(self, symbol: str) -> bool:
        return any(p.symbol == symbol for p in list(self.open.values()))

    def core_slot(self, sig: Dict[str, Any]) -> Optional[str]:
        """Book key for a new core position, or None when this lane already holds one on the symbol
        and side, or that side of the symbol is at its limit. Long and short are counted apart."""
        sym = sig["symbol"]
        side = "LONG" if sig["dir"] > 0 else "SHORT"
        key = f"{sym}#{sig['lane']}#{side}"
        mine = [p for p in list(self.open.values()) if p.symbol == sym and (not p.core_lane or p.side == side)]
        if key in self.open or any(not p.core_lane for p in mine):
            return None
        limit = self.core.cfg.max_per_symbol if self.core_alone() else 1
        return key if len(mine) < limit else None

    # ── orders ────────────────────────────────────────────────────────────────

    def core_order(self, pos: Any, kind: str, price: float) -> str:
        """Place this position's own stop ("sl") or target ("tp") for exactly its quantity."""
        c = self.contracts.get(pos.symbol)
        px = self.round_px(c, self.clamp_ctrl_price(pos, kind, price)) if c else price
        body = self._ctrl_payload(pos.symbol, pos.side, kind, self.fmt_px(c, px), self.fmt_qty(c, pos.qty),
                                  self.cid("u" if kind == "sl" else "v", pos=pos), close_pos=False, with_qty=True)
        body.pop("closePosition", None)
        body["quantity"] = str(self.fmt_qty(c, pos.qty))
        r = self.api.post(ORDER, body)
        self.did_io = True
        if not self.ok(r):
            self.ctrl_skip[self.key_of(pos)] = time.time() + 10.0
            self._log(f"CORE {kind} order failed {pos.symbol} {str(r.get('msg'))[:120]}", every=20.0,
                      key=f"co:{pos.symbol}")
            return ""
        return self._extract_oid(r)

    def core_protect(self, pos: Any) -> None:
        """Place whatever protection this position is missing. Never reads or touches other orders."""
        if time.time() < self.ctrl_skip.get(self.key_of(pos), 0):
            return
        sl_px, tp_px = self.security_prices(pos)
        if not pos.sl_oid:
            pos.sl_oid = pos.sec_sl_oid = self.core_order(pos, "sl", pos.trail or sl_px)
            if pos.sl_oid:
                pos.sl = pos.sec_sl = pos.trail or sl_px
        if not pos.tp_oid:
            pos.tp_oid = pos.sec_tp_oid = self.core_order(pos, "tp", tp_px)
            if pos.tp_oid:
                pos.tp = pos.sec_tp = tp_px
        pos.close_position = False
        pos.ctrl_qty = pos.qty
        pos.controls_ok = pos.ctrl_verified = bool(pos.sl_oid and pos.tp_oid)
        pos.overall = pos.controls_ok

    def core_replace_sl(self, pos: Any, new_sl: float) -> None:
        """Move the stop: the new one goes up first, then our own old one is cancelled."""
        if time.time() < self.ctrl_skip.get(f"sync:{self.key_of(pos)}", 0):
            return
        oid = self.core_order(pos, "sl", new_sl)
        if not oid:
            return
        old, pos.sl_oid = pos.sl_oid, oid
        pos.sec_sl_oid = oid
        pos.sl = pos.sec_sl = new_sl
        self.ctrl_skip[f"sync:{self.key_of(pos)}"] = time.time() + 6.0
        if old and not self.core_cancel(pos, old):
            filled = self.order_state(pos.symbol, old)
            if filled[0] == "FILLED":                  # the old stop fired while we moved it
                pos.sl_oid = old
                self.core_cancel(pos, oid)
                self.core_booked(pos, filled[1], "trail")

    def core_cancel(self, pos: Any, oid: str) -> bool:
        r = self.api.delete(ORDER, {"symbol": pos.symbol, "orderId": oid})
        self.did_io = True
        self._oo_cache.pop("*", None)
        return self.ok(r)

    def order_state(self, symbol: str, oid: str) -> Tuple[str, float]:
        """(status, average fill price) of one of our orders; ("", 0) when the venue does not say."""
        r = self.api.get(ORDER, {"symbol": symbol, "orderId": oid})
        self.did_io = True
        if not self.ok(r):
            msg = str(r.get("msg") or "").lower()
            return ("CANCELED" if "not exist" in msg or "not found" in msg else ""), 0.0
        data = r.get("data") or {}
        o = data.get("order") if isinstance(data, dict) and isinstance(data.get("order"), dict) else data
        return str(o.get("status") or "").upper(), float(o.get("avgPrice") or o.get("stopPrice") or 0)

    # ── closing ───────────────────────────────────────────────────────────────

    def core_booked(self, pos: Any, exit_px: float, reason: str) -> None:
        """The exchange already closed this position with our order: cancel the other one, book it."""
        for oid in (pos.sl_oid, pos.tp_oid):
            if oid:
                self.core_cancel(pos, oid)
        pos.sl_oid = pos.tp_oid = pos.sec_sl_oid = pos.sec_tp_oid = ""
        self.close_pos(pos, exit_px or self.px.get(pos.symbol) or pos.entry, reason, exchange=False)

    def core_filled_exit(self, pos: Any) -> bool:
        """True when our stop or target has filled (and the close is now booked)."""
        for oid, why in ((pos.sl_oid, "trail" if pos.trail else "sl"), (pos.tp_oid, "tp")):
            if not oid:
                continue
            status, px = self.order_state(pos.symbol, oid)
            if status == "FILLED":
                if oid == pos.sl_oid:
                    pos.sl_oid = ""
                else:
                    pos.tp_oid = ""
                self.core_booked(pos, px, why)
                return True
            if status in GONE:                         # removed by someone else: place it again
                if oid == pos.sl_oid:
                    pos.sl_oid = pos.sec_sl_oid = ""
                else:
                    pos.tp_oid = pos.sec_tp_oid = ""
        return False

    def book_gone(self, pos: Any) -> None:
        """A position the exchange no longer holds is always booked, never just forgotten: at the
        fill of our stop or target when one is found, otherwise at the current price."""
        if self.core_filled_exit(pos):
            return
        for oid in (pos.sl_oid, pos.tp_oid):
            if oid:
                self.core_cancel(pos, oid)
        pos.sl_oid = pos.tp_oid = pos.sec_sl_oid = pos.sec_tp_oid = ""
        self.close_pos(pos, self.px.get(pos.symbol) or pos.entry, "exchange-closed", exchange=False)

    def core_release(self, pos: Any) -> bool:
        """Before a market close: take down our own stop and target. False when one of them had
        already filled - the close is booked and no market order may follow."""
        for attr, why in (("sl_oid", "trail" if pos.trail else "sl"), ("tp_oid", "tp")):
            oid = getattr(pos, attr)
            if not oid:
                continue
            if self.core_cancel(pos, oid):
                setattr(pos, attr, "")
                continue
            status, px = self.order_state(pos.symbol, oid)
            if status == "FILLED":
                setattr(pos, attr, "")
                self.core_booked(pos, px, why)
                return False
        return True

    def core_check_fills(self) -> None:
        """Look at the orders of positions whose stop or target is no longer resting."""
        now = time.time()
        if now >= self.ctrl_skip.get("orphans", 0):
            self.ctrl_skip["orphans"] = now + 60.0
            self.core_sweep_orphans()
        held = [p for p in list(self.open.values()) if p.core_lane]
        if not held:
            return
        resting = {str(o.get("orderId") or o.get("orderID") or "") for o in self.list_orders()}
        for pos in held:
            key = f"fill:{self.key_of(pos)}"
            if now < self.ctrl_skip.get(key, 0):
                continue
            if pos.close_position:                     # saved before per-position orders: replace them
                self.ctrl_skip[key] = now + CHECK_S
                if not self.core_filled_exit(pos) and self.core_release(pos):
                    pos.close_position = False
                    pos.sec_sl_oid = pos.sec_tp_oid = ""
                    self.core_protect(pos)
                continue
            if all(o and str(o) in resting for o in (pos.sl_oid, pos.tp_oid)):
                continue
            self.ctrl_skip[key] = now + CHECK_S
            self.core_filled_exit(pos)

    def core_sweep_orphans(self) -> None:
        """Cancel our own stops and targets that no position in the book refers to. A leftover
        order would close part of another position when it fires. Only orders carrying our own id
        count, and only after two looks a minute apart."""
        mine = {str(getattr(p, a, "") or "") for p in list(self.open.values())
                for a in ("sl_oid", "tp_oid", "sec_sl_oid", "sec_tp_oid")}
        found = set()
        for o in self.list_orders():
            oid = str(o.get("orderId") or o.get("orderID") or "")
            kind = str(o.get("type") or "").upper()
            if oid and oid not in mine and self.order_is_ours(o) and ("STOP" in kind or "TAKE_PROFIT" in kind):
                found.add(oid)
                if oid in self._orphans:
                    self._log(f"ORPHAN cancel {o.get('symbol')} {kind} oid={oid}", every=5.0, key=f"orph:{o.get('symbol')}")
                    self.api.delete(ORDER, {"symbol": o.get("symbol"), "orderId": oid})
                    self._oo_cache.pop("*", None)
        self._orphans = found
