#!/usr/bin/env python3
"""Offline tests for bot.py against a mock predicted.gg venue."""

import hashlib
import base64
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import bind
import bot as botmod

MARK = 400.0
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start=NOW):
        self.now = start
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


class MockClient:
    def __init__(self, equity=100000.0, positions=None, mark=MARK):
        self.equity = equity
        self.mark = mark
        self.positions_map = dict(positions or {})  # symbol -> [qty, mark]
        self.orders = []
        self.order_errors = []  # exceptions raised by next place_order calls
        self.account_errors = 0
        self.fills_error = False
        self.state_path = None
        self.seq_at_post = []

    def account(self):
        if self.account_errors:
            self.account_errors -= 1
            raise botmod.ConnectionDropped("account down")
        return {"equity": str(self.equity), "cash": str(self.equity)}

    def positions(self):
        items = []
        for symbol, (qty, mark) in self.positions_map.items():
            if qty != 0:
                items.append({
                    "symbol": symbol,
                    "qty": str(qty),
                    "mark_price": str(mark),
                    "avg_cost": str(mark),
                    "asset_class": "crypto",
                })
        return {"items": items}

    def fills(self):
        if self.fills_error:
            raise botmod.ConnectionDropped("fills down")
        return {"items": [{"id": "f1"}] * len(self.orders), "has_more": False}

    def place_order(self, body):
        if self.state_path and os.path.exists(self.state_path):
            with open(self.state_path) as fh:
                self.seq_at_post.append(json.load(fh).get("seq"))
        if self.order_errors:
            raise self.order_errors.pop(0)
        self.orders.append(body)
        qty = float(body["qty"])
        symbol = body["symbol"]
        current, mark = self.positions_map.get(symbol, [0.0, self.mark])
        current += qty if body["side"] == "buy" else -qty
        self.positions_map[symbol] = [round(current, 8), mark]
        return {"order": {"status": "accepted"}, "receipt": {"signature": "x"}}


class BotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.clock = Clock()

    def tearDown(self):
        self.tmp.cleanup()

    def make_bot(self, client, clock=None, **kwargs):
        clock = clock or self.clock
        client.state_path = self.state_path
        return botmod.Bot(
            client,
            state_path=self.state_path,
            commit8=kwargs.pop("commit8", "abcd1234"),
            now_fn=clock,
            sleep_fn=clock.sleep,
            price_fn=lambda: MARK,
            **kwargs,
        )

    def write_state(self, **fields):
        with open(self.state_path, "w") as fh:
            json.dump(fields, fh)

    def read_state(self):
        with open(self.state_path) as fh:
            return json.load(fh)


class TestSizing(BotTestCase):
    def test_slices_reach_499_within_slice_cap(self):
        client = MockClient()
        report = self.make_bot(client).run_once(live=True)
        self.assertGreaterEqual(len(client.orders), 10)
        for order in client.orders:
            self.assertEqual(order["side"], "buy")
            self.assertLessEqual(float(order["qty"]) * MARK, 0.175 * 100000 + 1e-6)
        self.assertAlmostEqual(report["gross"], 4.99, delta=0.02)
        self.assertEqual(report["target"], 4.99)

    def test_qty_floored_to_venue_step(self):
        quantities = botmod.slice_quantities(17500, 100000, 333.0)
        self.assertTrue(quantities)
        for qty in quantities:
            self.assertAlmostEqual(qty / 0.01, round(qty / 0.01), places=6)
            self.assertLessEqual(qty * 333.0, 17500)

    def test_exact_chunks_sum_and_cap(self):
        chunks = botmod.exact_chunks(1234.56, 100000, MARK)
        self.assertAlmostEqual(sum(chunks), 1234.56, places=6)
        for chunk in chunks:
            self.assertLessEqual(chunk * MARK, 0.175 * 100000 + MARK * 0.01)

    def test_pacing_between_live_orders(self):
        client = MockClient()
        self.make_bot(client).run_once(live=True)
        self.assertTrue(self.clock.sleeps)
        self.assertTrue(all(s >= 34.9 for s in self.clock.sleeps))


class TestGuards(BotTestCase):
    def _guard_setup(self, equity, day_anchor, peak):
        qty = 1200.0
        client = MockClient(
            equity=equity, positions={botmod.SYMBOL: [qty, MARK]})
        self.write_state(seq=0, day=NOW.date().isoformat(),
                         day_anchor=day_anchor, peak_equity=peak)
        return client

    def test_day_stop_flattens_and_auto_reopens(self):
        client = self._guard_setup(96900, day_anchor=100000, peak=100000)
        report = self.make_bot(client).run_once(live=True)
        sells = [o for o in client.orders if o["side"] == "sell"]
        buys = [o for o in client.orders if o["side"] == "buy"]
        self.assertAlmostEqual(sum(float(o["qty"]) for o in sells), 1200.0)
        self.assertTrue(buys, "must auto-reopen after the stop-loss flatten")
        self.assertAlmostEqual(report["gross"], 4.99, delta=0.02)
        state = self.read_state()
        self.assertFalse(state["auto_reopen_pending"])
        self.assertEqual(state["day_anchor"], 96900)
        self.assertEqual(state["peak_equity"], 96900)
        self.assertIn("day_stop", report["guard"])

    def test_peak_stop_flattens_and_auto_reopens(self):
        client = self._guard_setup(96000, day_anchor=96000, peak=100000)
        report = self.make_bot(client).run_once(live=True)
        self.assertIn("peak_stop", report["guard"])
        self.assertAlmostEqual(report["gross"], 4.99, delta=0.02)
        self.assertEqual(self.read_state()["peak_equity"], 96000)

    def test_no_automatic_take_profit(self):
        equity = 115000.0
        qty = round(4.99 * equity / MARK, 2)
        client = MockClient(equity=equity, positions={botmod.SYMBOL: [qty, MARK]})
        self.write_state(seq=0, day=NOW.date().isoformat(),
                         day_anchor=100000, peak_equity=100000)
        self.make_bot(client).run_once(live=True)
        self.assertEqual(client.orders, [], "profit is banked manually, never by bot")

    def test_interrupted_flatten_resumes_next_cycle(self):
        client = self._guard_setup(96900, day_anchor=100000, peak=100000)
        client.order_errors = [botmod.ConnectionDropped("drop")]
        report = self.make_bot(client).run_once(live=True)
        self.assertTrue(report["auto_reopen_pending"])
        self.assertTrue(self.read_state()["auto_reopen_pending"])
        report = self.make_bot(client).run_once(live=True)
        self.assertFalse(report["auto_reopen_pending"])
        self.assertAlmostEqual(report["gross"], 4.99, delta=0.02)


class TestTimeline(BotTestCase):
    def test_timeline_targets(self):
        deadline = botmod.DEADLINE
        self.assertEqual(
            botmod.timeline_target(deadline - timedelta(hours=13), 0.0), 4.99)
        self.assertEqual(
            botmod.timeline_target(deadline - timedelta(hours=11), 0.0), 0.0)
        self.assertEqual(
            botmod.timeline_target(deadline - timedelta(hours=11), 4.99), 4.99)
        self.assertAlmostEqual(
            botmod.timeline_target(deadline - timedelta(hours=5), 4.99), 2.495)
        self.assertEqual(
            botmod.timeline_target(deadline - timedelta(hours=1), 4.99), 0.0)

    def test_no_new_opens_inside_t12(self):
        clock = Clock(botmod.DEADLINE - timedelta(hours=11))
        client = MockClient()
        self.make_bot(client, clock=clock).run_once(live=True)
        self.assertEqual(client.orders, [])

    def test_halve_inside_t6(self):
        clock = Clock(botmod.DEADLINE - timedelta(hours=5))
        qty = round(4.99 * 100000 / MARK, 2)
        client = MockClient(positions={botmod.SYMBOL: [qty, MARK]})
        report = self.make_bot(client, clock=clock).run_once(live=True)
        self.assertTrue(all(o["side"] == "sell" for o in client.orders))
        self.assertAlmostEqual(report["gross"], 2.495, delta=0.02)

    def test_flat_inside_t2(self):
        clock = Clock(botmod.DEADLINE - timedelta(hours=1))
        client = MockClient(positions={botmod.SYMBOL: [500.0, MARK]})
        report = self.make_bot(client, clock=clock).run_once(live=True)
        self.assertAlmostEqual(report["qty"], 0.0)
        self.assertEqual(report["target"], 0.0)


class TestOrderMechanics(BotTestCase):
    def test_tag_and_seq_persisted_before_post(self):
        client = MockClient()
        self.make_bot(client).run_once(live=True)
        for index, order in enumerate(client.orders, start=1):
            self.assertEqual(order["client_order_id"], f"mf1.abcd1234.{index}")
            self.assertEqual(client.seq_at_post[index - 1], index)

    def test_live_requires_commit8(self):
        client = MockClient()
        bot = self.make_bot(client, commit8=None)
        with self.assertRaises(SystemExit):
            bot.run_once(live=True)
        self.assertEqual(client.orders, [])

    def test_dry_run_burns_nothing(self):
        client = MockClient()
        report = self.make_bot(client).run_once(live=False)
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["orders_sent"], 0)
        self.assertEqual(report["equity"], 100000)
        self.assertEqual(report["gross"], 0)
        self.assertEqual(report["target"], 4.99)
        self.assertFalse(os.path.exists(self.state_path))

    def test_429_stops_cycle(self):
        client = MockClient()
        client.order_errors = [botmod.ApiError(429, reason="rate_limited")] * 5
        report = self.make_bot(client).run_once(live=True)
        self.assertEqual(report["orders_sent"], 0)
        self.assertEqual(report["guard"], "rate_limited_429")
        self.assertEqual(len(client.order_errors), 4, "exactly one attempt")

    def test_volume_cap_clamped_retry_with_max_qty(self):
        client = MockClient()
        client.order_errors = [
            botmod.ApiError(422, reason="volume_cap", max_qty="10")]
        self.make_bot(client).run_once(live=True)
        self.assertEqual(float(client.orders[0]["qty"]), 10.0)

    def test_margin_refusal_retries_at_half(self):
        client = MockClient()
        first_qty = botmod.slice_quantities(0.175 * 100000, 100000, MARK)[0]
        client.order_errors = [botmod.ApiError(422, reason="insufficient_margin")]
        self.make_bot(client).run_once(live=True)
        self.assertAlmostEqual(
            float(client.orders[0]["qty"]),
            botmod.floor_step(first_qty / 2), places=6)

    def test_persistent_cap_refusal_caps_gross_with_cooldown(self):
        client = MockClient()
        client.order_errors = [
            botmod.ApiError(422, reason="volume_cap", max_qty="0")] * 5
        report = self.make_bot(client).run_once(live=True)
        self.assertEqual(report["guard"], "cap_refusal_cooldown")
        state = self.read_state()
        self.assertEqual(state["gross_cap"], 0)
        self.assertGreater(state["cooldown_until"], NOW.timestamp())
        attempts = 5 - len(client.order_errors)
        self.make_bot(client).run_once(live=True)
        self.assertEqual(5 - len(client.order_errors), attempts,
                         "cooldown must not force more orders")

    def test_critical_read_failure_aborts(self):
        client = MockClient()
        client.account_errors = 10
        with self.assertRaises(botmod.ReadAbort):
            self.make_bot(client).run_once(live=True)
        self.assertEqual(client.orders, [])

    def test_fills_read_failure_is_non_fatal(self):
        client = MockClient()
        client.fills_error = True
        report = self.make_bot(client).run_once(live=True)
        self.assertIsNone(report["fills_seen"])
        self.assertGreater(report["orders_sent"], 0)

    def test_non_zec_position_closed_exactly(self):
        qty = round(4.99 * 100000 / MARK, 2)
        client = MockClient(positions={
            botmod.SYMBOL: [qty, MARK],
            "BTC-USD": [2.0, 90000.0],
        })
        self.make_bot(client).run_once(live=True)
        btc = [o for o in client.orders if o["symbol"] == "BTC-USD"]
        self.assertTrue(btc)
        self.assertAlmostEqual(sum(float(o["qty"]) for o in btc), 2.0)
        self.assertTrue(all(o["side"] == "sell" for o in btc))

    def test_zec_short_closed_then_long_opened(self):
        client = MockClient(positions={botmod.SYMBOL: [-100.0, MARK]})
        report = self.make_bot(client).run_once(live=True)
        self.assertAlmostEqual(report["gross"], 4.99, delta=0.02)
        self.assertGreater(report["qty"], 0)


class TestBindNonce(unittest.TestCase):
    def test_nonce_formula_and_format(self):
        nonce = bind.bind_nonce("predicted-crypto-week-02", "acct-1", "agt_x")
        digest = hashlib.sha256(
            b"makefun predicted bind v1\npredicted-crypto-week-02\nacct-1\nagt_x"
        ).digest()
        expected = "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]
        self.assertEqual(nonce, expected)
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")


if __name__ == "__main__":
    unittest.main()
