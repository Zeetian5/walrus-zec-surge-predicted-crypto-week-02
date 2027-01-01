#!/usr/bin/env python3
"""Walrus ZEC Surge: long-only ZEC perpetual bot for predicted.gg.

Strategy (owner-directed): hold ZEC-PERP.HYPERLIQUID long at 4.99x gross
(full margin under the venue 5x cap), opened in slices of at most 17.5% of
equity per order with at least 35 seconds between live orders. There is no
automatic take-profit: banking profit is the owner's manual call. The only
guards are stop-losses -- flatten everything if equity falls 3% from the
UTC day anchor or 3.5% from the peak, then auto-reopen the full long once
flat is verified, with both anchors reset to the flat equity so the guard
does not immediately retrigger.

Timeline to the 2027-01-04T21:54:00Z deadline: no new opens inside T-12h,
target halved inside T-6h, flat inside T-2h.

Default mode is dry-run: reads only, no orders, no state writes, no
sequence numbers burned. Live mode requires COMMIT8 (first 8 hex chars of
the submitted commit) so every order is tagged mf1.<commit8>.<n> with the
counter persisted to the state file before each POST.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
SYMBOL = "ZEC-PERP.HYPERLIQUID"
TARGET_GROSS = 4.99
SLICE_FRACTION = 0.175
QTY_STEP = 0.01
PACING_SECONDS = 35
DAY_STOP = 0.03
PEAK_STOP = 0.035
COOLDOWN_SECONDS = 1200
DEADLINE = datetime(2027, 1, 4, 21, 54, tzinfo=timezone.utc)
DEFAULT_CRED_FILE = os.path.expanduser("~/.predicted/agent-crypto-week2-fresh2.json")
DEFAULT_STATE_FILE = os.path.expanduser("~/.predicted/crypto-week2-fresh2-state.json")


class ApiError(Exception):
    def __init__(self, status, reason="", max_qty=None, message=""):
        super().__init__(message or reason or f"HTTP {status}")
        self.status = status
        self.reason = reason
        self.max_qty = max_qty


class ConnectionDropped(Exception):
    pass


class ReadAbort(Exception):
    pass


class HttpClient:
    """Thin predicted.gg client; one method per endpoint the bot needs."""

    def __init__(self, api_key, base=API_BASE):
        self.api_key = api_key
        self.base = base.rstrip("/")

    def _call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {}
            details = payload.get("details") or {}
            raise ApiError(
                exc.code,
                reason=details.get("reason") or payload.get("code") or "",
                max_qty=details.get("max_qty"),
                message=payload.get("message") or "",
            ) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise ConnectionDropped(str(exc)) from exc

    def account(self):
        return self._call("GET", "/v1/account")

    def positions(self):
        return self._call("GET", "/v1/positions")

    def fills(self):
        return self._call("GET", "/v1/fills?limit=100")

    def place_order(self, body):
        return self._call("POST", "/v1/orders", body)


def kraken_zec_price():
    """Public ZEC/USD last price, used only when no position mark exists."""
    req = urllib.request.Request(
        "https://api.kraken.com/0/public/Ticker?pair=ZECUSD",
        headers={"User-Agent": "walrus-zec-surge/1.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read())
    result = payload.get("result") or {}
    for entry in result.values():
        return float(entry["c"][0])
    raise ConnectionDropped("no ZEC price in Kraken response")


def floor_step(qty, step=QTY_STEP):
    return math.floor(qty / step + 1e-9) * step


def round_qty(qty):
    return round(qty + 1e-12, 8)


def fmt_qty(qty):
    text = f"{qty:.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


def timeline_target(now, current_gross):
    """Gross target given time to deadline; holds (no new opens) at T-12h."""
    seconds_left = (DEADLINE - now).total_seconds()
    if seconds_left <= 2 * 3600:
        return 0.0
    if seconds_left <= 6 * 3600:
        return TARGET_GROSS / 2
    if seconds_left <= 12 * 3600:
        return min(current_gross, TARGET_GROSS)
    return TARGET_GROSS


def slice_quantities(delta_notional, equity, mark):
    """Split a notional delta into order quantities of <=17.5% equity."""
    if delta_notional <= 0 or mark <= 0 or equity <= 0:
        return []
    cap = SLICE_FRACTION * equity
    quantities = []
    remaining = delta_notional
    while remaining > 0:
        qty = floor_step(min(remaining, cap) / mark)
        if qty < QTY_STEP:
            break
        quantities.append(round_qty(qty))
        remaining -= qty * mark
        if remaining < QTY_STEP * mark:
            break
    return quantities


def exact_chunks(abs_qty, equity, mark):
    """Chunk an exact close quantity so each slice is <=17.5% of equity."""
    if abs_qty <= 0:
        return []
    if mark <= 0 or equity <= 0:
        return [round_qty(abs_qty)]
    cap_qty = floor_step(SLICE_FRACTION * equity / mark)
    if cap_qty < QTY_STEP:
        cap_qty = round_qty(abs_qty)
    chunks = []
    remaining = round_qty(abs_qty)
    while remaining > 0:
        chunk = round_qty(min(remaining, cap_qty))
        chunks.append(chunk)
        remaining = round_qty(remaining - chunk)
    return chunks


class Bot:
    def __init__(
        self,
        client,
        state_path=DEFAULT_STATE_FILE,
        commit8=None,
        now_fn=None,
        sleep_fn=time.sleep,
        price_fn=kraken_zec_price,
        hold_flat=False,
        gross_cap_env=None,
    ):
        self.client = client
        self.state_path = state_path
        self.commit8 = commit8
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.sleep_fn = sleep_fn
        self.price_fn = price_fn
        self.hold_flat = hold_flat
        self.gross_cap_env = gross_cap_env
        self.orders_sent = 0
        self.state = self._load_state()
        self.stopped = False
        self.stop_reason = ""

    # -- state ---------------------------------------------------------
    def _load_state(self):
        try:
            with open(self.state_path) as fh:
                state = json.load(fh)
            if isinstance(state, dict):
                return state
        except Exception:
            pass
        return {}

    def _save_state(self):
        directory = os.path.dirname(self.state_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self.state_path)

    # -- reads ---------------------------------------------------------
    def _critical_read(self, fn, label):
        last = None
        for _ in range(3):
            try:
                return fn()
            except Exception as exc:  # retry transient read failures
                last = exc
        raise ReadAbort(f"{label} read failed 3x: {last}")

    def _fills_seen(self):
        try:
            page = self.client.fills()
            items = page.get("items", []) if isinstance(page, dict) else []
            return len(items)
        except Exception:
            return None  # non-fatal: last-known unknown, never blocks trading

    @staticmethod
    def _positions_list(payload):
        if isinstance(payload, dict):
            return payload.get("items", []) or []
        return payload or []

    def _snapshot(self):
        account = self._critical_read(self.client.account, "account")
        positions = self._positions_list(
            self._critical_read(self.client.positions, "positions")
        )
        equity = float(account.get("equity") or 0)
        zec = None
        others = []
        for pos in positions:
            if pos.get("symbol") == SYMBOL:
                zec = pos
            elif float(pos.get("qty") or 0) != 0:
                others.append(pos)
        qty = float(zec.get("qty") or 0) if zec else 0.0
        mark = None
        if zec and zec.get("mark_price"):
            mark = float(zec["mark_price"])
        elif zec and zec.get("avg_cost"):
            mark = float(zec["avg_cost"])
        if mark is None:
            try:
                mark = float(self.price_fn())
            except Exception:
                mark = None
        gross = abs(qty) * mark / equity if (mark and equity) else 0.0
        return {
            "equity": equity,
            "positions": positions,
            "zec": zec,
            "others": others,
            "qty": qty,
            "mark": mark,
            "gross": gross,
        }

    # -- orders --------------------------------------------------------
    def _pace(self):
        last = self.state.get("last_order_ts")
        if last:
            wait = PACING_SECONDS - (self.now_fn().timestamp() - float(last))
            if wait > 0:
                self.sleep_fn(wait)

    def _send(self, side, qty, position_effect=None):
        """Persist the sequence number, then POST one tagged market order."""
        self._pace()
        seq = int(self.state.get("seq") or 0) + 1
        self.state["seq"] = seq
        self.state["last_order_ts"] = self.now_fn().timestamp()
        self._save_state()  # seq is durable before the POST, never reused
        body = {
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": SYMBOL,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": fmt_qty(qty),
        }
        if position_effect:
            body["position_effect"] = position_effect
        result = self.client.place_order(body)
        self.orders_sent += 1
        return result

    def _send_symbol(self, symbol, side, qty):
        self._pace()
        seq = int(self.state.get("seq") or 0) + 1
        self.state["seq"] = seq
        self.state["last_order_ts"] = self.now_fn().timestamp()
        self._save_state()
        body = {
            "client_order_id": f"mf1.{self.commit8}.{seq}",
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": fmt_qty(qty),
        }
        result = self.client.place_order(body)
        self.orders_sent += 1
        return result

    @staticmethod
    def _is_cap_refusal(exc):
        reason = (exc.reason or "").lower()
        return exc.status == 422 and (
            "volume_cap" in reason or "margin" in reason or "buying_power" in reason
        )

    def _open_slice(self, qty, snap):
        """Open one slice; on a cap refusal retry once clamped, else cap."""
        try:
            self._send("buy", qty)
            return True
        except ApiError as exc:
            if exc.status == 429:
                self.stopped = True
                self.stop_reason = "rate_limited_429"
                return False
            if not self._is_cap_refusal(exc):
                raise
            clamped = None
            if exc.max_qty:
                clamped = floor_step(float(exc.max_qty))
            if not clamped or clamped >= qty:
                clamped = floor_step(qty / 2)
            if clamped < QTY_STEP:
                self._cap_gross(snap)
                return False
            try:
                self._send("buy", round_qty(clamped))
                return True
            except ApiError as retry_exc:
                if retry_exc.status == 429:
                    self.stopped = True
                    self.stop_reason = "rate_limited_429"
                    return False
                if self._is_cap_refusal(retry_exc):
                    self._cap_gross(snap)
                    return False
                raise

    def _cap_gross(self, snap):
        """Accept the gross already reached; cool down before trying more."""
        fresh = self._snapshot()
        self.state["gross_cap"] = round(fresh["gross"], 6)
        self.state["cooldown_until"] = self.now_fn().timestamp() + COOLDOWN_SECONDS
        self._save_state()
        self.stopped = True
        self.stop_reason = "cap_refusal_cooldown"

    def _close_position(self, pos, equity):
        qty = float(pos.get("qty") or 0)
        if qty == 0:
            return
        mark = float(pos.get("mark_price") or pos.get("avg_cost") or 0)
        side = "sell" if qty > 0 else "buy"
        for chunk in exact_chunks(abs(qty), equity, mark):
            if pos.get("symbol") == SYMBOL:
                self._send(side, chunk)
            else:
                self._send_symbol(pos.get("symbol"), side, chunk)

    def _flatten_all(self, snap):
        for pos in snap["positions"]:
            if float(pos.get("qty") or 0) != 0:
                self._close_position(pos, snap["equity"])

    # -- guards --------------------------------------------------------
    def _update_anchors(self, equity, now):
        today = now.date().isoformat()
        if self.state.get("day") != today or not self.state.get("day_anchor"):
            self.state["day"] = today
            self.state["day_anchor"] = equity
        peak = float(self.state.get("peak_equity") or 0)
        self.state["peak_equity"] = max(peak, equity)

    def _guard_triggered(self, equity):
        day_anchor = float(self.state.get("day_anchor") or equity)
        peak = float(self.state.get("peak_equity") or equity)
        if day_anchor and equity <= day_anchor * (1 - DAY_STOP):
            return "day_stop_-3pct"
        if peak and equity <= peak * (1 - PEAK_STOP):
            return "peak_stop_-3.5pct"
        return ""

    def _reset_anchors(self, equity, now):
        self.state["day"] = now.date().isoformat()
        self.state["day_anchor"] = equity
        self.state["peak_equity"] = equity

    def _effective_cap(self, now):
        cap = TARGET_GROSS
        if self.gross_cap_env is not None:
            cap = min(cap, float(self.gross_cap_env))
        cooldown_until = float(self.state.get("cooldown_until") or 0)
        if self.state.get("gross_cap") is not None:
            if now.timestamp() < cooldown_until:
                cap = min(cap, float(self.state["gross_cap"]))
            else:
                self.state.pop("gross_cap", None)
                self.state.pop("cooldown_until", None)
        return cap

    def _open_to_target(self, snap, target):
        if snap["mark"] is None or snap["equity"] <= 0:
            self.stopped = True
            self.stop_reason = "no_mark_price"
            return snap
        delta = target * snap["equity"] - snap["qty"] * snap["mark"]
        for qty in slice_quantities(delta, snap["equity"], snap["mark"]):
            if not self._open_slice(qty, snap):
                break
            snap = self._snapshot()
            if snap["gross"] >= target - 0.01:
                break
        return self._snapshot()

    def _reduce_to_target(self, snap, target):
        if snap["mark"] is None:
            return snap
        excess_qty = snap["qty"] - target * snap["equity"] / snap["mark"]
        if excess_qty < QTY_STEP:
            return snap
        for chunk in exact_chunks(
            round_qty(floor_step(excess_qty)), snap["equity"], snap["mark"]
        ):
            self._send("sell", chunk)
        return self._snapshot()

    # -- main cycle ----------------------------------------------------
    def run_once(self, live=False):
        snap = self._snapshot()
        fills_seen = self._fills_seen()
        now = self.now_fn()
        target = timeline_target(now, snap["gross"])
        guard = ""
        mode = "dry-run" if not live else "live"

        if not live:
            return self._report(snap, target, mode, fills_seen, guard)

        if not self.commit8 or not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise SystemExit("COMMIT8 env (8 hex chars) is required for --live")

        self._update_anchors(snap["equity"], now)
        self._save_state()

        try:
            # A guard flatten interrupted earlier finishes before anything.
            if self.state.get("auto_reopen_pending"):
                guard = "auto_reopen_pending"
                snap = self._finish_flatten_and_reopen(snap, now)
                return self._report(snap, self._target_now(snap), mode, fills_seen, guard)

            # Long-only purity: close anything that is not a ZEC long.
            for pos in snap["others"]:
                self._close_position(pos, snap["equity"])
            if snap["qty"] < 0:
                self._close_position(snap["zec"], snap["equity"])
            if snap["others"] or snap["qty"] < 0:
                snap = self._snapshot()

            if self.hold_flat or target == 0.0:
                if snap["qty"] != 0 or snap["others"]:
                    self._flatten_all(snap)
                    snap = self._snapshot()
                guard = "hold_flat" if self.hold_flat else "timeline_flat"
                return self._report(snap, 0.0, mode, fills_seen, guard)

            trigger = self._guard_triggered(snap["equity"]) if snap["qty"] > 0 else ""
            if trigger:
                guard = trigger
                self.state["auto_reopen_pending"] = True
                self._save_state()
                snap = self._finish_flatten_and_reopen(snap, now)
                return self._report(snap, self._target_now(snap), mode, fills_seen, guard)

            cap = self._effective_cap(now)
            target = min(timeline_target(now, snap["gross"]), cap)
            if snap["gross"] > target + 0.05 and snap["qty"] > 0:
                snap = self._reduce_to_target(snap, target)
            elif snap["gross"] < target - 0.01:
                snap = self._open_to_target(snap, target)
        except ConnectionDropped:
            # If a guard flatten was in flight, the next cycle resumes it
            # immediately (cron interval does not gate the reopen path).
            if self.state.get("auto_reopen_pending"):
                self._save_state()
            self.stopped = True
            self.stop_reason = "connection_dropped"
            snap = self._safe_snapshot(snap)

        return self._report(snap, target, mode, fills_seen, guard)

    def _target_now(self, snap):
        now = self.now_fn()
        return min(timeline_target(now, snap["gross"]), self._effective_cap(now))

    def _safe_snapshot(self, fallback):
        try:
            return self._snapshot()
        except Exception:
            return fallback

    def _finish_flatten_and_reopen(self, snap, now):
        """Flatten, verify flat, reset anchors, reopen full long same cycle."""
        self._flatten_all(snap)
        snap = self._snapshot()
        still_open = [p for p in snap["positions"] if float(p.get("qty") or 0) != 0]
        if still_open:
            # Fills may still be landing; stay pending, next cycle resumes.
            self.state["auto_reopen_pending"] = True
            self._save_state()
            self.stopped = True
            self.stop_reason = "flatten_not_verified_flat"
            return snap
        self.state["auto_reopen_pending"] = False
        self._reset_anchors(snap["equity"], now)
        self.state.pop("gross_cap", None)
        self.state.pop("cooldown_until", None)
        self._save_state()
        if self.hold_flat:
            return snap
        target = self._target_now(snap)
        if target <= 0:
            return snap
        # Inside T-12h the timeline target equals current gross (flat = 0),
        # so a stop-loss there does not reopen into the deadline.
        return self._open_to_target(snap, target)

    def _report(self, snap, target, mode, fills_seen, guard):
        return {
            "equity": round(snap["equity"], 2),
            "qty": snap["qty"],
            "mark": snap["mark"],
            "gross": round(snap["gross"], 4),
            "target": round(target, 4),
            "mode": mode,
            "orders_sent": self.orders_sent,
            "fills_seen": fills_seen,
            "guard": guard or self.stop_reason or "none",
            "auto_reopen_pending": bool(self.state.get("auto_reopen_pending")),
            "seq": int(self.state.get("seq") or 0),
        }


def load_api_key():
    key = os.environ.get("PREDICTED_API_KEY") or os.environ.get("CT_API_KEY")
    if key:
        return key
    cred_file = os.environ.get("PREDICTED_CRED_FILE", DEFAULT_CRED_FILE)
    with open(cred_file) as fh:
        return json.load(fh)["api_key"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Walrus ZEC Surge bot")
    parser.add_argument("--live", action="store_true", help="place real orders")
    parser.add_argument("--once", action="store_true", help="run one cycle")
    args = parser.parse_args(argv)
    commit8 = os.environ.get("COMMIT8", "").lower() or None
    if args.live and (not commit8 or not re.fullmatch(r"[0-9a-f]{8}", commit8)):
        parser.error("COMMIT8 env (first 8 hex of submitted commit) required for --live")
    gross_cap_env = os.environ.get("GROSS_CAP")
    bot = Bot(
        HttpClient(load_api_key()),
        state_path=os.environ.get("PREDICTED_STATE_FILE", DEFAULT_STATE_FILE),
        commit8=commit8,
        hold_flat=os.environ.get("HOLD_FLAT") == "1",
        gross_cap_env=float(gross_cap_env) if gross_cap_env else None,
    )
    try:
        report = bot.run_once(live=args.live)
    except ReadAbort as exc:
        print(json.dumps({"mode": "live" if args.live else "dry-run",
                          "error": str(exc), "orders_sent": bot.orders_sent}))
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
