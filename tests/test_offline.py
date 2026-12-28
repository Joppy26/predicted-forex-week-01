#!/usr/bin/env python3
"""Offline tests: no network, no orders, no credentials.

Run from the repository root:  python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bind  # noqa: E402
import bot  # noqa: E402

UTC = timezone.utc
EURUSD = bot.Instrument("EUR-USD.KRAKEN", Decimal("10"),
                        Decimal("10"), Decimal("0.00001"))
USDJPY = bot.Instrument("USD-JPY.MASSIVE_FX", Decimal("10"),
                        Decimal("10"), Decimal("0.001"))


class BindNonceTests(unittest.TestCase):
    def test_nonce_shape_and_determinism(self):
        nonce = bind.bind_nonce("predicted-forex-week-01", "acct-1", "agent-1")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, bind.bind_nonce(
            "predicted-forex-week-01", "acct-1", "agent-1"))

    def test_nonce_depends_on_every_input(self):
        base = bind.bind_nonce("predicted-forex-week-01", "acct-1", "agent-1")
        self.assertNotEqual(base, bind.bind_nonce(
            "predicted-options-all-week-01", "acct-1", "agent-1"))
        self.assertNotEqual(base, bind.bind_nonce(
            "predicted-forex-week-01", "acct-2", "agent-1"))
        self.assertNotEqual(base, bind.bind_nonce(
            "predicted-forex-week-01", "acct-1", "agent-2"))

    def test_bind_order_body_is_resting_btc_limit(self):
        body = bind.bind_order_body("mf1:" + "a" * 40)
        self.assertEqual(body["symbol"], "BTC-USD")
        self.assertEqual(body["asset_class"], "crypto")
        self.assertEqual(body["qty"], "0.0001")
        self.assertEqual(body["limit_price"], "1")
        self.assertEqual(body["time_in_force"], "gtc")
        self.assertEqual(body["client_order_id"], "mf1:" + "a" * 40)


class CalendarTests(unittest.TestCase):
    def test_rollover_pause_blocks_orders(self):
        # 28 Dec 2026 17:00 New York = 22:00 UTC.
        self.assertFalse(bot.market_open(datetime(2026, 12, 28, 22, 0, tzinfo=UTC)))
        self.assertTrue(bot.market_open(datetime(2026, 12, 28, 20, 0, tzinfo=UTC)))

    def test_new_year_closure(self):
        self.assertFalse(bot.market_open(datetime(2027, 1, 1, 15, 0, tzinfo=UTC)))
        self.assertFalse(bot.market_open(datetime(2026, 12, 31, 23, 0, tzinfo=UTC)))
        # Reopens Sun 3 Jan 17:00 NY = 22:00 UTC; an hour later is open
        # (outside the 16:55-17:15 NY pause by then? 18:00 NY, yes open).
        self.assertTrue(bot.market_open(datetime(2027, 1, 3, 23, 0, tzinfo=UTC)))

    def test_flatten_and_deadline(self):
        self.assertTrue(bot.should_flatten(bot.DEADLINE - timedelta(minutes=30)))
        self.assertFalse(bot.should_flatten(bot.DEADLINE - timedelta(hours=2)))
        self.assertFalse(bot.market_open(bot.DEADLINE))


class InstrumentAndPriceTests(unittest.TestCase):
    def test_parse_instruments_keeps_fx_only(self):
        payload = {"instruments": [
            {"symbol": "EUR-USD.KRAKEN", "asset_class": "fx",
             "min_qty": "10", "qty_increment": "10", "price_increment": "0.00001"},
            {"symbol": "BTC-USD", "asset_class": "crypto",
             "min_qty": "0.0001", "qty_increment": "0.0001", "price_increment": "1"},
            {"symbol": "USD-JPY.MASSIVE_FX", "asset_class": "fx",
             "min_qty": "10", "qty_increment": "10", "price_increment": "0.001"},
        ]}
        parsed = bot.parse_instruments(payload)
        self.assertEqual([i.symbol for i in parsed],
                         ["EUR-USD.KRAKEN", "USD-JPY.MASSIVE_FX"])
        self.assertEqual(parsed[0].pair, "EUR-USD")
        self.assertEqual(parsed[1].base, "USD")

    def test_kraken_pair_mapping(self):
        self.assertEqual(bot.kraken_pair("EUR-USD.KRAKEN"), "EURUSD")
        self.assertEqual(bot.kraken_pair("USD-JPY.MASSIVE_FX"), "USDJPY")


class SizingAndSignalTests(unittest.TestCase):
    def test_tranche_is_tiny_fraction_of_equity(self):
        # $10k equity, EUR-USD at 1.10: 0.5% tranche = $50 ~= 45 units,
        # rounded down to the 10-unit step.
        qty = bot.tranche_qty(10_000, EURUSD, 1.10)
        self.assertEqual(qty, Decimal("40"))
        self.assertLessEqual(float(qty) * 1.10, 10_000 * bot.MAX_ORDER_FRAC)

    def test_tranche_respects_min_qty(self):
        self.assertEqual(bot.tranche_qty(100, EURUSD, 1.10), Decimal("0"))

    def test_usd_base_pair_units_are_dollars(self):
        qty = bot.tranche_qty(10_000, USDJPY, 155.0)
        self.assertEqual(qty, Decimal("50"))  # $50 of USD base, step 10

    def test_signal_needs_history_and_trend(self):
        self.assertEqual(bot.signal([1.10] * 20), 0)
        rising = [1.10 + i * 0.0004 for i in range(20)]
        falling = [1.10 - i * 0.0004 for i in range(20)]
        self.assertEqual(bot.signal(rising), 1)
        self.assertEqual(bot.signal(falling), -1)
        self.assertEqual(bot.signal([1.10, 1.11]), 0)

    def test_vol_scale_shrinks_in_storms(self):
        calm = [1.10 + (0.00001 if i % 2 else -0.00001) for i in range(30)]
        wild = [1.10 + (0.004 if i % 2 else -0.004) for i in range(30)]
        self.assertEqual(bot.vol_scale(calm), 1.0)
        self.assertLess(bot.vol_scale(wild), 0.5)

    def test_staged_tranche_rules(self):
        opened = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
        leg = {"kind": "trend", "direction": 1, "tranches": 1,
               "opened_at": opened.isoformat(),
               "last_tranche_at": opened.isoformat()}
        self.assertFalse(bot.can_add_tranche(
            leg, 1, opened + timedelta(minutes=10)))       # too soon
        self.assertTrue(bot.can_add_tranche(
            leg, 1, opened + timedelta(minutes=45)))       # spaced, same side
        self.assertFalse(bot.can_add_tranche(
            leg, -1, opened + timedelta(hours=2)))         # never flip
        leg["tranches"] = bot.MAX_TRANCHES
        self.assertFalse(bot.can_add_tranche(
            leg, 1, opened + timedelta(hours=2)))          # cap reached
        leg.update(kind="qualification", tranches=1)
        self.assertFalse(bot.can_add_tranche(
            leg, 1, opened + timedelta(hours=2)))          # qual legs stay tiny

    def test_exit_reason_tp_sl_and_time(self):
        opened = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
        now = opened + timedelta(hours=2)
        self.assertEqual(bot.exit_reason(1, 1.10, 1.105, opened, now),
                         "take-profit")
        self.assertEqual(bot.exit_reason(1, 1.10, 1.097, opened, now),
                         "stop-loss")
        self.assertEqual(bot.exit_reason(-1, 1.10, 1.095, opened, now),
                         "take-profit")
        self.assertIsNone(bot.exit_reason(1, 1.10, 1.1005, opened, now))
        late = opened + bot.MAX_HOLD + timedelta(minutes=1)
        self.assertEqual(bot.exit_reason(1, 1.10, 1.1005, opened, late),
                         "max-hold")


class StateAndQualificationTests(unittest.TestCase):
    def test_counter_is_monotonic_and_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = bot.BotState.load(path)
            first = state.next_client_order_id("0123abcd")
            second = state.next_client_order_id("0123abcd")
            self.assertEqual(first, "mf1.0123abcd.1")
            self.assertEqual(second, "mf1.0123abcd.2")
            reloaded = bot.BotState.load(path)
            self.assertEqual(reloaded.next_client_order_id("0123abcd"),
                             "mf1.0123abcd.3")
            with self.assertRaises(ValueError):
                state.next_client_order_id("not-hex!")

    def test_qual_leg_spacing_and_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = bot.BotState.load(Path(tmp) / "state.json")
            now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)  # Mon 10:00 NY
            self.assertTrue(bot.qual_leg_due(state, now))
            state.last_qual_open = now.isoformat()
            self.assertFalse(bot.qual_leg_due(state, now + timedelta(hours=1)))
            self.assertTrue(bot.qual_leg_due(state, now + timedelta(hours=3)))
            state.fills = bot.MIN_FILLS_TARGET
            self.assertFalse(bot.qual_leg_due(state, now + timedelta(hours=5)))

    def test_qual_rotation_skips_held_symbols(self):
        instruments = [EURUSD, USDJPY,
                       bot.Instrument("GBP-USD.KRAKEN", Decimal("10"),
                                      Decimal("10"), Decimal("0.00001"))]
        with tempfile.TemporaryDirectory() as tmp:
            state = bot.BotState.load(Path(tmp) / "state.json")
            picked = bot.pick_qual_instrument(state, instruments, {"EUR-USD.KRAKEN"})
            self.assertEqual(picked.symbol, "GBP-USD.KRAKEN")


class RepoShapeTests(unittest.TestCase):
    def test_owner_file_and_readme_badges(self):
        root = Path(__file__).resolve().parent.parent
        owner = json.loads((root / ".makefun" / "owner.json").read_text())
        self.assertTrue(re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}",
                                     owner["wallet"]))
        readme = (root / "README.md").read_text()
        for badge in (
            "https://make.fun/badge/predicted-forex-week-01.svg",
            "https://make.fun/badge/predicted-forex-week-01/Joppy26/predicted-forex-week-01/rank.svg",
            "https://make.fun/badge/predicted-forex-week-01/Joppy26/predicted-forex-week-01/reward.svg",
        ):
            self.assertIn(badge, readme)
        self.assertIn("SPDX-License-Identifier: MIT",
                      (root / "LICENSE").read_text())


if __name__ == "__main__":
    unittest.main()
