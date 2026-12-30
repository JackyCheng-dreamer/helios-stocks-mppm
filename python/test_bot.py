"""Comprehensive unit tests for predicted-stocks-week-01 live bot (Python 3.13 stdlib)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from typing import Any

BOT_PY_DIR = Path(__file__).resolve().parent
BOT_ROOT = BOT_PY_DIR.parent
if str(BOT_PY_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_PY_DIR))

import main as bot  # noqa: E402


class FakeClient:
    """In-memory mock predicted.gg API client for deterministic testing."""

    def __init__(
        self,
        equity: float = 100_000.0,
        buying_power: float = 100_000.0,
        positions: list[bot.PositionInfo] | None = None,
        open_orders: list[dict[str, Any]] | None = None,
        all_orders: list[dict[str, Any]] | None = None,
        fills: list[dict[str, Any]] | None = None,
        instruments: dict[str, dict[str, Any]] | None = None,
        clock: dict[str, Any] | None = None,
        place_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.equity = equity
        self.buying_power = buying_power
        self.positions = list(positions or [])
        self.open_orders = list(open_orders or [])
        self.all_orders = list(all_orders or [])
        self.fills = list(fills or [])
        self.instruments = dict(instruments or {})
        self.clock = clock or {
            "time": "2026-12-30T15:00:00Z",
            "classes": [{
                "asset_class": "stock",
                "session": "regular",
                "open": True,
                "licensed_for_display": True,
                "takes_market_orders": True,
                "takes_limit_orders": True,
                "next_close": "2026-12-30T21:00:00Z",
            }],
        }
        self.place_errors = dict(place_errors or {})
        self.placed_orders: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []

    def get_account(self) -> dict[str, Any]:
        return {"equity": str(self.equity), "buying_power": str(self.buying_power), "currency": "USD"}

    def get_positions(self) -> list[bot.PositionInfo]:
        return list(self.positions)

    def get_clock(self) -> dict[str, Any]:
        return self.clock

    def get_instrument(self, symbol: str) -> dict[str, Any]:
        if symbol in self.instruments:
            return self.instruments[symbol]
        return {
            "symbol": symbol,
            "asset_class": "stock",
            "status": "active",
            "close_only": False,
            "tradable": True,
            "shortable": True,
            "easy_to_borrow": True,
            "min_qty": "1",
            "qty_increment": "1",
            "price_increment": "0.01",
        }

    def get_orders(self, status: str = "open", limit: int = 200) -> list[dict[str, Any]]:
        if status == "open":
            return list(self.open_orders)
        return list(self.all_orders)

    def get_fills(self, limit: int = 200) -> list[dict[str, Any]]:
        return list(self.fills)

    def place_order(self, order_request: dict[str, Any], instrument: dict[str, Any] | None = None) -> dict[str, Any]:
        bot.assert_stock_order(order_request, instrument)
        sym = order_request["symbol"]
        if sym in self.place_errors:
            raise self.place_errors[sym]
        self.placed_orders.append(dict(order_request))
        oid = f"ord_{len(self.placed_orders)}"
        return {
            "order": {"id": oid, "status": "accepted", **order_request},
            "receipt": {"order_id": oid, "signature": "mock_sig"},
        }

    def cancel_order(
        self,
        order_id: str,
        client_order_id: str | None,
        order_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if bot.is_bind_order_id(client_order_id) or bot.is_bind_order_id(order_id) or bot.is_protected_order_record(order_record):
            raise bot.BindOrderProtectedError(f"blocked bind cancel: {client_order_id}")
        self.cancelled_ids.append(order_id)
        return {"id": order_id, "status": "cancelled"}


def make_orb_bars(
    base_ts: int,
    or_high: float = 101.0,
    or_low: float = 99.0,
    breakout_close: float = 102.0,
    n_post: int = 8,
    vol_or: float = 100_000.0,
    vol_post: float = 150_000.0,
) -> list[bot.Bar]:
    bars: list[bot.Bar] = []
    # 10 opening-range bars [14:30Z, 14:40Z)
    for i in range(10):
        c = 100.0 + (i % 3 - 1) * 0.3
        bars.append(bot.Bar(
            ts=base_ts + i * 60,
            open=100.0,
            high=or_high if i == 4 else max(c, 100.4),
            low=or_low if i == 6 else min(c, 99.6),
            close=c,
            volume=vol_or,
        ))
    # Breakout bars trending steadily above OR high & VWAP
    for j in range(n_post):
        step = (j + 1) / n_post
        c = or_high + (breakout_close - or_high) * step
        bars.append(bot.Bar(
            ts=base_ts + (10 + j) * 60,
            open=c - 0.1,
            high=c + 0.15,
            low=c - 0.2,
            close=c,
            volume=vol_post,
        ))
    return bars


def make_short_orb_bars(
    base_ts: int,
    or_high: float = 101.0,
    or_low: float = 99.0,
    breakdown_close: float = 98.0,
    n_post: int = 8,
) -> list[bot.Bar]:
    bars: list[bot.Bar] = []
    for i in range(10):
        c = 100.0 - (i % 3 - 1) * 0.3
        bars.append(bot.Bar(
            ts=base_ts + i * 60,
            open=100.0,
            high=or_high if i == 2 else max(c, 100.4),
            low=or_low if i == 7 else min(c, 99.6),
            close=c,
            volume=100_000.0,
        ))
    for j in range(n_post):
        step = (j + 1) / n_post
        c = or_low - (or_low - breakdown_close) * step
        bars.append(bot.Bar(
            ts=base_ts + (10 + j) * 60,
            open=c + 0.1,
            high=c + 0.2,
            low=c - 0.15,
            close=c,
            volume=150_000.0,
        ))
    return bars


def make_fills(count: int, asset_class: str = "stock") -> list[dict[str, Any]]:
    return [{"id": f"f{i}", "asset_class": asset_class, "symbol": "NVDA"} for i in range(count)]


class TestSessionPhases(unittest.TestCase):
    def test_regular_session_phases(self) -> None:
        cases = [
            ("2026-12-30T14:29:59Z", bot.PHASE_PRE_OPEN),
            ("2026-12-30T14:30:00Z", bot.PHASE_OPENING_RANGE),
            ("2026-12-30T14:39:59Z", bot.PHASE_OPENING_RANGE),
            ("2026-12-30T14:40:00Z", bot.PHASE_ACTIVE),
            ("2026-12-30T20:29:59Z", bot.PHASE_ACTIVE),
            ("2026-12-30T20:30:00Z", bot.PHASE_FLATTEN),
            ("2026-12-30T20:54:59Z", bot.PHASE_FLATTEN),
            ("2026-12-30T20:55:00Z", bot.PHASE_POST_CLOSE),
            ("2026-12-30T21:15:00Z", bot.PHASE_POST_CLOSE),
            ("2026-12-27T16:00:00Z", bot.PHASE_CLOSED),  # Sunday
        ]
        for iso, expected in cases:
            dt = bot.parse_iso_utc(iso)
            assert dt is not None
            self.assertEqual(bot.classify_session_phase(dt), expected, iso)

    def test_early_close_override(self) -> None:
        early_close = bot.parse_iso_utc("2026-12-24T18:00:00Z")
        self.assertEqual(
            bot.classify_session_phase(bot.parse_iso_utc("2026-12-24T17:29:00Z"), early_close),
            bot.PHASE_ACTIVE,
        )
        self.assertEqual(
            bot.classify_session_phase(bot.parse_iso_utc("2026-12-24T17:35:00Z"), early_close),
            bot.PHASE_FLATTEN,
        )
        self.assertEqual(
            bot.classify_session_phase(bot.parse_iso_utc("2026-12-24T17:56:00Z"), early_close),
            bot.PHASE_POST_CLOSE,
        )


class TestComplianceGuards(unittest.TestCase):
    def test_out_of_class_refusal(self) -> None:
        for bad_cls in ("crypto", "fx", "option", "prediction", ""):
            with self.assertRaises(bot.OutOfClassOrderError):
                bot.assert_stock_order({"symbol": "SPY", "asset_class": bad_cls, "extended_hours": False})
        for bad_sym in ("BTC-USD", "ETH-PERP", "EURUSD", "NVDA261231C00140000", "FED/YES"):
            with self.assertRaises(bot.OutOfClassOrderError):
                bot.assert_stock_order({"symbol": bad_sym, "asset_class": "stock", "extended_hours": False})
        with self.assertRaises(bot.OutOfClassOrderError):
            bot.assert_stock_order({"symbol": "NVDA", "asset_class": "stock", "extended_hours": True})
        with self.assertRaises(bot.OutOfClassOrderError):
            bot.assert_stock_order(
                {"symbol": "NVDA", "asset_class": "stock", "extended_hours": False},
                instrument={"symbol": "NVDA", "asset_class": "crypto"},
            )
        # Valid stock passes
        bot.assert_stock_order(
            {"symbol": "NVDA", "asset_class": "stock", "extended_hours": False},
            instrument={"symbol": "NVDA", "asset_class": "stock"},
        )

    def test_bind_order_never_cancelled(self) -> None:
        self.assertTrue(bot.is_bind_order_id("mf1:3wtuibv3h5fc4vsnm2fe3oiobfo3fye4l77cj3gs"))
        self.assertTrue(bot.is_bind_order_id("  MF1:abcdef  "))
        self.assertFalse(bot.is_bind_order_id("mf1.deadbeef.1"))
        self.assertFalse(bot.is_bind_order_id("other-order"))

        real_client = bot.PredictedClient("https://api.predicted.gg", "fake_key")
        with self.assertRaises(bot.BindOrderProtectedError):
            real_client.cancel_order("ord_bind", "  MF1:3wtuibv3h5fc4vsnm2fe3oiobfo3fye4l77cj3gs ")

        fake = FakeClient(open_orders=[
            {"id": "ord_bind", "client_order_id": "mf1:3wtuibv3h5fc", "asset_class": "crypto"},
            {"id": "ord_bind2", "client_order_id": "  MF1:upper ", "asset_class": "stock"},
            {"id": "ord_race", "client_order_id": "mf1.deadbeef.5", "asset_class": "stock"},
            {"id": "ord_other", "client_order_id": "manual-1", "asset_class": "stock"},
        ])
        with tempfile.TemporaryDirectory() as td:
            cfg = bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "state.json", dry_run=False)
            sb = bot.StocksBot(cfg, client=fake, state=bot.PersistentState())
            cancelled = sb._cancel_non_bind_open_orders(datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc))
            self.assertEqual(cancelled, 1)
            self.assertEqual(fake.cancelled_ids, ["ord_race"])

    def test_order_tag_formatting_and_seq_recovery(self) -> None:
        self.assertEqual(bot.format_client_order_id("DEADBeEF", 1), "mf1.deadbeef.1")
        self.assertEqual(bot.format_client_order_id("a1b2c3d4", 42), "mf1.a1b2c3d4.42")
        with self.assertRaises(ValueError):
            bot.format_client_order_id("short", 1)
        with self.assertRaises(ValueError):
            bot.format_client_order_id("deadbeef", 0)

        fake = FakeClient(all_orders=[
            {"client_order_id": "mf1:bindnonce"},
            {"client_order_id": "mf1.deadbeef.7"},
            {"client_order_id": "mf1.deadbeef.19"},
            {"client_order_id": "mf1.deadbeef.9999999999"},
            {"client_order_id": "mf1.cafebabe.99999999999"},
        ])
        sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef"), client=fake, state=bot.PersistentState(seq=2))
        sb._sync_seq_from_venue()
        self.assertEqual(sb.state.seq, 9999999999)
        self.assertEqual(sb._next_client_order_id(), "mf1.deadbeef.10000000000")

        # When venue history has only small seqs, epoch floor kicks in to prevent collisions
        fake_low = FakeClient(all_orders=[{"client_order_id": "mf1.deadbeef.19"}])
        sb_low = bot.StocksBot(bot.BotConfig(commit8="deadbeef"), client=fake_low, state=bot.PersistentState(seq=2))
        sb_low._sync_seq_from_venue()
        self.assertGreaterEqual(sb_low.state.seq, int(bot.time.time()) - 2)

    def test_integer_share_rounding(self) -> None:
        self.assertEqual(bot.round_entry_shares(10_000.0, 140.50), 71)
        self.assertEqual(bot.round_entry_shares(100.0, 140.50), 0)
        self.assertEqual(bot.round_entry_shares(10_000.0, 100.0, min_qty=5, qty_increment=10), 100)
        self.assertEqual(bot.round_entry_shares(950.0, 100.0, min_qty=1, qty_increment=5), 5)
        self.assertEqual(bot.round_entry_shares(400.0, 100.0, min_qty=5, qty_increment=1), 0)
        self.assertEqual(bot.format_close_qty(15.0), "15")
        self.assertEqual(bot.format_close_qty(-12.345), "12.345")


class TestProfitBankAndRiskControls(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="stocks_bot_test_"))
        self.state_file = self.tmpdir / ".bot_state.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_profit_bank_flattens_and_idles_when_min_fills_met(self) -> None:
        fake = FakeClient(
            equity=104_100.0,
            positions=[bot.PositionInfo(symbol="NVDA", qty=100, avg_cost=140.0, mark_price=145.0, market_value=14500.0)],
            open_orders=[
                {"id": "bind1", "client_order_id": "mf1:bindnonce", "asset_class": "crypto"},
                {"id": "rest1", "client_order_id": "mf1.deadbeef.3", "asset_class": "stock"},
            ],
            fills=make_fills(12),
        )
        state = bot.PersistentState(session_date="2026-12-30", session_start_equity=100_000.0, peak_equity=104_100.0)
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["NVDA", "SPY"], min_fills_target=12)
        sb = bot.StocksBot(cfg, client=fake, state=state, mock_snapshots={
            "NVDA": bot.MarketSnapshot(symbol="NVDA", price=145.0, previous_close=140.0, bid=144.98, ask=145.02),
            "SPY": bot.MarketSnapshot(symbol="SPY", price=736.0, previous_close=736.0, bid=735.99, ask=736.01),
        })
        res = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T16:30:00Z"))
        self.assertTrue(res["profit_banked"])
        self.assertEqual(fake.cancelled_ids, ["rest1"])
        self.assertEqual(len(fake.placed_orders), 1)
        self.assertEqual(fake.placed_orders[0]["side"], "sell")
        self.assertEqual(fake.placed_orders[0]["position_effect"], "close")
        self.assertEqual(fake.placed_orders[0]["qty"], "100")

        # Next cycle once flat with >= 12 fills: complete idle (zero orders)
        fake.positions = []
        fake.placed_orders.clear()
        res2 = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T16:35:00Z"))
        self.assertTrue(res2["profit_banked"])
        self.assertEqual(fake.placed_orders, [])

    def test_profit_bank_min_fills_assurance_scalp(self) -> None:
        fake = FakeClient(equity=104_500.0, positions=[], fills=make_fills(6))
        state = bot.PersistentState(
            session_date="2026-12-30",
            session_start_equity=100_000.0,
            peak_equity=104_500.0,
            profit_banked=True,
        )
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["SPY", "QQQ"], min_fills_target=12)
        sb = bot.StocksBot(cfg, client=fake, state=state, mock_snapshots={
            "SPY": bot.MarketSnapshot(symbol="SPY", price=500.0, previous_close=500.0, bid=499.99, ask=500.01),
            "QQQ": bot.MarketSnapshot(symbol="QQQ", price=450.0, previous_close=450.0, bid=449.95, ask=450.05),
        })
        res = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T17:00:00Z"))
        self.assertIn("fill_assurance_scalp", res["actions"])
        self.assertEqual(len(fake.placed_orders), 1)
        ord0 = fake.placed_orders[0]
        self.assertEqual(ord0["symbol"], "SPY")
        # 1.5% of $104,500 = $1,567.50 -> 3 shares at $500
        self.assertEqual(ord0["qty"], "3")
        self.assertEqual(ord0["asset_class"], "stock")

    def test_profit_protect_ratchet(self) -> None:
        fake = FakeClient(equity=101_700.0, positions=[], fills=make_fills(14))
        state = bot.PersistentState(
            session_date="2026-12-30",
            session_start_equity=100_000.0,
            peak_equity=103_200.0,
        )
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["NVDA"])
        sb = bot.StocksBot(cfg, client=fake, state=state, mock_snapshots={
            "NVDA": bot.MarketSnapshot(symbol="NVDA", price=140.0, previous_close=140.0),
        })
        res = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T18:00:00Z"))
        self.assertTrue(res["profit_banked"])
        self.assertIn("profit_protect_floor", sb.state.profit_banked_reason)

    def test_daily_drawdown_kill_switch(self) -> None:
        fake = FakeClient(
            equity=97_900.0,
            positions=[bot.PositionInfo(symbol="AMD", qty=50, avg_cost=150.0, mark_price=145.0, market_value=7250.0)],
        )
        state = bot.PersistentState(session_date="2026-12-30", session_start_equity=100_000.0, peak_equity=100_000.0)
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["AMD"])
        sb = bot.StocksBot(cfg, client=fake, state=state, mock_snapshots={})
        res = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T15:30:00Z"))
        self.assertTrue(res["kill_switch"])
        self.assertEqual(len(fake.placed_orders), 1)
        self.assertEqual(fake.placed_orders[0]["position_effect"], "close")

    def test_close_only_persistence_and_transient_tradable_false(self) -> None:
        base_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
        nvda_bars = make_orb_bars(base_ts, breakout_close=102.0)
        spy_bars = make_orb_bars(base_ts, or_high=100.3, or_low=99.7, breakout_close=100.4)
        err422 = bot.ApiError(422, "/v1/orders", '{"code":"order_refused","details":{"reason":"close_only"}}',
                              {"code": "order_refused", "details": {"reason": "close_only"}})
        fake = FakeClient(
            place_errors={"NVDA": err422},
            instruments={
                "AMD": {
                    "symbol": "AMD", "asset_class": "stock", "status": "active",
                    "close_only": False, "tradable": False, "shortable": True, "easy_to_borrow": True,
                }
            },
        )
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["NVDA", "AMD", "SPY"])
        sb = bot.StocksBot(cfg, client=fake, mock_snapshots={
            "NVDA": bot.MarketSnapshot(symbol="NVDA", price=102.0, previous_close=100.0, bid=101.99, ask=102.01, bars=nvda_bars),
            "AMD": bot.MarketSnapshot(symbol="AMD", price=102.0, previous_close=100.0, bid=101.99, ask=102.01, bars=nvda_bars),
            "SPY": bot.MarketSnapshot(symbol="SPY", price=100.4, previous_close=100.0, bid=100.39, ask=100.41, bars=spy_bars),
        })
        sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T15:00:00Z"))
        self.assertIn("NVDA", sb.state.close_only_symbols)
        # Transient tradable=False MUST NOT blacklist AMD permanently
        self.assertNotIn("AMD", sb.state.close_only_symbols)

        # Reload from disk and verify close_only persisted
        reloaded = bot.load_state(self.state_file)
        self.assertIn("NVDA", reloaded.close_only_symbols)

    def test_close_failed_blocks_new_opens_and_still_exits_others(self) -> None:
        base_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
        pltr_bars = make_orb_bars(base_ts, breakout_close=102.2)
        spy_bars = make_orb_bars(base_ts, or_high=100.2, or_low=99.8, breakout_close=100.3)
        fake = FakeClient(
            positions=[
                bot.PositionInfo(symbol="TSLA", qty=20, avg_cost=400.0, mark_price=395.0, market_value=7900.0),
                bot.PositionInfo(symbol="META", qty=20, avg_cost=500.0, mark_price=495.0, market_value=9900.0),
            ],
            place_errors={"TSLA": bot.ApiError(500, "/v1/orders", "internal_error")},
        )
        state = bot.PersistentState(
            session_date="2026-12-30",
            session_start_equity=100_000.0,
            entry_meta={
                "TSLA": {"side": "buy", "engine": "ORB_RS", "entry_price": 400.0, "best_price": 400.0, "stop_pct": 0.009},
                "META": {"side": "buy", "engine": "ORB_RS", "entry_price": 500.0, "best_price": 500.0, "stop_pct": 0.007},
            },
        )
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["TSLA", "META", "PLTR", "SPY"])
        sb = bot.StocksBot(cfg, client=fake, state=state, mock_snapshots={
            "TSLA": bot.MarketSnapshot(symbol="TSLA", price=395.0, previous_close=400.0),
            "META": bot.MarketSnapshot(symbol="META", price=495.0, previous_close=500.0),
            "PLTR": bot.MarketSnapshot(symbol="PLTR", price=102.2, previous_close=100.0, bid=102.19, ask=102.21, bars=pltr_bars),
            "SPY": bot.MarketSnapshot(symbol="SPY", price=100.3, previous_close=100.0, bid=100.29, ask=100.31, bars=spy_bars),
        })
        sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T15:00:00Z"))
        self.assertIn("TSLA", sb.state.close_failed_symbols)
        # META must still be closed on stop-loss!
        meta_closes = [o for o in fake.placed_orders if o["symbol"] == "META" and o["position_effect"] == "close"]
        self.assertEqual(len(meta_closes), 1)
        # PLTR MUST NOT be opened while close_failed is active!
        pltr_opens = [o for o in fake.placed_orders if o["symbol"] == "PLTR"]
        self.assertEqual(pltr_opens, [])

    def test_pending_exits_latching(self) -> None:
        fake = FakeClient(
            positions=[bot.PositionInfo(symbol="NVDA", qty=50, avg_cost=140.0, mark_price=138.0, market_value=6900.0)],
        )
        state = bot.PersistentState(
            session_date="2026-12-30",
            session_start_equity=100_000.0,
            entry_meta={"NVDA": {"side": "buy", "engine": "ORB_RS", "entry_price": 140.0, "best_price": 140.0, "stop_pct": 0.007}},
        )
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["NVDA"])
        sb = bot.StocksBot(cfg, client=fake, state=state, mock_snapshots={
            "NVDA": bot.MarketSnapshot(symbol="NVDA", price=138.0, previous_close=140.0),
        })
        t0 = bot.parse_iso_utc("2026-12-30T15:00:00Z")
        sb.run_cycle(now_utc=t0)
        self.assertIn("NVDA", sb.state.pending_exits)
        self.assertEqual(len(fake.placed_orders), 1)

        # 5 seconds later position still shows open (fill delay) -> MUST NOT duplicate close
        t1 = bot.parse_iso_utc("2026-12-30T15:00:05Z")
        sb.run_cycle(now_utc=t1)
        self.assertEqual(len(fake.placed_orders), 1)

        # Once flat -> latch clears & cooldown set
        fake.positions = []
        t2 = bot.parse_iso_utc("2026-12-30T15:00:10Z")
        sb.run_cycle(now_utc=t2)
        self.assertNotIn("NVDA", sb.state.pending_exits)
        self.assertGreater(sb.state.cooldowns.get("NVDA", 0.0), t2.timestamp())

    def test_pre_open_and_flatten_windows(self) -> None:
        fake = FakeClient(
            positions=[bot.PositionInfo(symbol="AAPL", qty=25, avg_cost=200.0, mark_price=202.0, market_value=5050.0)],
            open_orders=[{"id": "bind_id", "client_order_id": "mf1:keepme", "asset_class": "crypto"}],
        )
        cfg = bot.BotConfig(commit8="deadbeef", state_file=self.state_file, symbols=["AAPL"])
        sb = bot.StocksBot(cfg, client=fake, mock_snapshots={})
        sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T13:00:00Z"))
        self.assertEqual(fake.placed_orders, [])

        sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T20:35:00Z"))
        self.assertEqual(len(fake.placed_orders), 1)
        self.assertEqual(fake.placed_orders[0]["position_effect"], "close")
        self.assertEqual(fake.placed_orders[0]["qty"], "25")
        self.assertEqual(fake.cancelled_ids, [])  # mf1: preserved!


class TestStrategyAndStops(unittest.TestCase):
    def test_orb_long_short_and_spread_filter(self) -> None:
        base_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
        snaps = {
            "SPY": bot.enrich_snapshot(bot.MarketSnapshot(
                symbol="SPY", price=100.3, previous_close=100.0, bid=100.29, ask=100.31,
                bars=make_orb_bars(base_ts, or_high=100.2, or_low=99.8, breakout_close=100.3),
            ), "2026-12-30"),
            "NVDA": bot.enrich_snapshot(bot.MarketSnapshot(
                symbol="NVDA", price=102.0, previous_close=100.0, bid=101.99, ask=102.01,
                bars=make_orb_bars(base_ts, breakout_close=102.0),
            ), "2026-12-30"),
            "SOXL": bot.enrich_snapshot(bot.MarketSnapshot(
                symbol="SOXL", price=98.0, previous_close=100.0, bid=97.99, ask=98.01,
                bars=make_short_orb_bars(base_ts, breakdown_close=98.0),
            ), "2026-12-30"),
            "WIDE": bot.enrich_snapshot(bot.MarketSnapshot(
                symbol="WIDE", price=102.0, previous_close=100.0, bid=101.5, ask=102.5,  # ~98 bps spread
                bars=make_orb_bars(base_ts, breakout_close=102.0),
            ), "2026-12-30"),
        }
        instruments = {
            "SOXL": {"symbol": "SOXL", "asset_class": "stock", "status": "active", "close_only": False, "tradable": True, "shortable": True, "easy_to_borrow": True},
        }
        cfg = bot.BotConfig(symbols=["SPY", "NVDA", "SOXL", "WIDE"], max_spread_bps=15.0, allow_short=True)
        cands = bot.evaluate_entry_candidates(snaps, {}, instruments, bot.PersistentState(), cfg, base_ts + 1200, "2026-12-30")
        by_sym = {c.symbol: c for c in cands}
        self.assertIn("NVDA", by_sym)
        self.assertEqual(by_sym["NVDA"].side, "buy")
        self.assertIn("SOXL", by_sym)
        self.assertEqual(by_sym["SOXL"].side, "sell")
        self.assertNotIn("WIDE", by_sym)  # Blocked by spread filter!

        # Non-shortable stock must NOT emit sell
        instruments["SOXL"]["shortable"] = False
        cands2 = bot.evaluate_entry_candidates(snaps, {}, instruments, bot.PersistentState(), cfg, base_ts + 1200, "2026-12-30")
        self.assertNotIn("SOXL", {c.symbol for c in cands2})

    def test_stop_loss_and_trailing_stop(self) -> None:
        pos = bot.PositionInfo(symbol="NVDA", qty=100, avg_cost=100.0, mark_price=99.2, market_value=9920.0)
        meta = {"side": "buy", "engine": "ORB_RS", "entry_price": 100.0, "best_price": 100.0, "stop_pct": 0.007, "opened_at": 1000.0}
        r_stop = bot.evaluate_exit_reason(pos, bot.MarketSnapshot(symbol="NVDA", price=99.2, previous_close=100.0), meta, 1100.0)
        self.assertIsNotNone(r_stop)
        self.assertTrue(r_stop.startswith("stop_loss"))

        # Trailing stop: rally to 101.2 (+1.2%), pull back to 100.6 (0.59% giveback >= 0.45%)
        meta_t = {"side": "buy", "engine": "ORB_RS", "entry_price": 100.0, "best_price": 101.2, "stop_pct": 0.007, "opened_at": 1000.0}
        r_trail = bot.evaluate_exit_reason(pos, bot.MarketSnapshot(symbol="NVDA", price=100.6, previous_close=100.0), meta_t, 1500.0)
        self.assertIsNotNone(r_trail)
        self.assertTrue(r_trail.startswith("trailing_stop"))

    def test_atomic_state_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / ".bot_state.json"
            s = bot.PersistentState(
                seq=42,
                session_date="2026-12-30",
                session_start_equity=100_000.0,
                peak_equity=104_200.0,
                profit_banked=True,
                profit_banked_reason="profit_bank_target",
                close_only_symbols={"XYZ": "http_422:close_only"},
                close_failed_symbols={"ABC": "exit_failed"},
                pending_exits={"DEF": {"client_order_id": "mf1.deadbeef.41", "submitted_at": 1234.0}},
            )
            bot.save_state_atomic(p, s)
            r = bot.load_state(p)
            self.assertGreaterEqual(r.seq, max(42, int(bot.time.time()) - 2))
            self.assertTrue(r.profit_banked)
            self.assertEqual(r.close_only_symbols, {"XYZ": "http_422:close_only"})
            self.assertEqual(r.close_failed_symbols, {"ABC": "exit_failed"})
            self.assertIn("DEF", r.pending_exits)

            # High monotonic seq above epoch is preserved verbatim
            s.seq = 9_999_999_999
            bot.save_state_atomic(p, s)
            self.assertEqual(bot.load_state(p).seq, 9_999_999_999)

    def test_crumb_close_qty_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient(
                positions=[bot.PositionInfo(symbol="NVDA", qty=0.00001, avg_cost=140.0, mark_price=140.0, market_value=0.0014)],
            )
            sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "state.json"), client=fake)
            sb._submit_close_position(fake.positions[0], "flatten", bot.parse_iso_utc("2026-12-30T20:35:00Z"))
            self.assertEqual(fake.placed_orders[0]["qty"], "0")
            self.assertEqual(fake.placed_orders[0]["position_effect"], "close")

    def test_position_sizing_caps(self) -> None:
        cfg = bot.BotConfig(max_pos_frac=0.24, max_gross_frac=0.95)
        cand = bot.SignalCandidate(
            symbol="NVDA", side="buy", engine="ORB_RS", score=80.0, price=140.0, stop_pct=0.007, spread_bps=1.5, reason="t"
        )
        n = bot.compute_entry_notional(cand, equity=100_000.0, gross_exposure=0.0, buying_power=100_000.0, config=cfg)
        self.assertLessEqual(n, 24_000.0)
        n_rem = bot.compute_entry_notional(cand, equity=100_000.0, gross_exposure=80_000.0, buying_power=20_000.0, config=cfg)
        self.assertLessEqual(n_rem, 15_000.0)

    def test_pullback_vwap_rev_and_orb_invalidation(self) -> None:
        base_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
        # Pullback long: rallies +1.4% then pulls back near VWAP (~100.8) and bounces
        pb_bars: list[bot.Bar] = []
        closes = [100.0, 100.2, 100.4, 100.7, 101.0, 101.3, 101.4, 101.2, 101.0, 100.9, 100.8, 100.7, 100.6, 100.55, 100.72, 100.85]
        for i, c in enumerate(closes):
            pb_bars.append(bot.Bar(ts=base_ts + i * 60, open=c - 0.05, high=c + 0.1, low=c - 0.1, close=c, volume=100_000.0))
        pb_snap = bot.enrich_snapshot(bot.MarketSnapshot(
            symbol="META", price=100.85, previous_close=100.0, bid=100.84, ask=100.86, bars=pb_bars,
        ), "2026-12-30")
        spy_flat = bot.enrich_snapshot(bot.MarketSnapshot(
            symbol="SPY", price=100.0, previous_close=100.0, bid=99.99, ask=100.01,
            bars=[bot.Bar(ts=base_ts + i * 60, open=100.0, high=100.05, low=99.95, close=100.0, volume=100_000.0) for i in range(16)],
        ), "2026-12-30")
        # Override OR high above price so PULLBACK engine evaluates (not ORB_RS)
        pb_snap.or_high = 102.0
        pb_snap.or_low = 99.5
        cfg = bot.BotConfig(symbols=["SPY", "META"], allow_short=True)
        cands = bot.evaluate_entry_candidates({"SPY": spy_flat, "META": pb_snap}, {}, {}, bot.PersistentState(), cfg, base_ts + 1200, "2026-12-30")
        self.assertEqual([c.engine for c in cands if c.symbol == "META"], ["PULLBACK"])

        # VWAP mean-reversion long on anchor AAPL: deep drop below VWAP then bullish reversal candle
        rv_closes = [100.0] * 12 + [99.6, 99.2, 99.0, 99.25]
        rv_bars = [
            bot.Bar(ts=base_ts + i * 60, open=(c - 0.18 if i == 15 else c + 0.02), high=c + 0.08, low=c - 0.08, close=c, volume=100_000.0)
            for i, c in enumerate(rv_closes)
        ]
        rv_snap = bot.enrich_snapshot(bot.MarketSnapshot(
            symbol="AAPL", price=99.25, previous_close=100.0, bid=99.24, ask=99.26, bars=rv_bars,
        ), "2026-12-30")
        rv_snap.or_high = 101.0
        rv_snap.or_low = 98.5
        rv_snap.vwap_z = -2.4
        cands_rv = bot.evaluate_entry_candidates({"SPY": spy_flat, "AAPL": rv_snap}, {}, {}, bot.PersistentState(), bot.BotConfig(symbols=["SPY", "AAPL"]), base_ts + 1200, "2026-12-30")
        self.assertEqual([c.engine for c in cands_rv if c.symbol == "AAPL"], ["VWAP_REV"])

        # ORB 2-tick invalidation exit closes after 2nd tick below VWAP & OR midpoint
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient(positions=[bot.PositionInfo(symbol="NVDA", qty=10, avg_cost=101.5, mark_price=99.8, market_value=998.0)])
            st = bot.PersistentState(
                session_date="2026-12-30",
                session_start_equity=100_000.0,
                entry_meta={"NVDA": {"side": "buy", "engine": "ORB_RS", "entry_price": 101.5, "best_price": 101.5, "stop_pct": 0.03}},
            )
            inv_snap = bot.MarketSnapshot(symbol="NVDA", price=99.8, previous_close=100.0, bid=99.79, ask=99.81, or_high=101.0, or_low=99.0, vwap=100.2)
            # Clear bars so enrich_snapshot keeps explicit vwap/or_high/or_low
            sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json", symbols=["NVDA"]), client=fake, state=st, mock_snapshots={"NVDA": inv_snap})
            # Seed opening_ranges cache so enrich_snapshot preserves OR
            sb.state.opening_ranges["NVDA"] = {"or_high": 101.0, "or_low": 99.0, "day_open": 100.0, "vwap": 100.2}
            sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T15:00:00Z"))
            self.assertEqual(fake.placed_orders, [])  # 1st tick only increments streak
            sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T15:00:30Z"))
            self.assertEqual(len(fake.placed_orders), 1)
            self.assertEqual(fake.placed_orders[0]["position_effect"], "close")


class TestSandboxEntrypoint(unittest.TestCase):
    def test_root_main_copies_predicted_json_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            env = {**os.environ, "MAKEFUN_BOT_DIR": str(BOT_ROOT), "MAKEFUN_OUTPUT_DIR": str(out_dir)}
            proc = subprocess.run(
                [sys.executable, "-P", "-s", str(BOT_ROOT / "main.py")],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            src = (BOT_ROOT / "PREDICTED.json").read_bytes()
            dst = (out_dir / "PREDICTED.json").read_bytes()
            self.assertEqual(src, dst)


class TestV2AuditRegressions(unittest.TestCase):
    def test_instruments_refresh_on_phase_transition_ttl_and_active_untradable(self) -> None:
        calls: list[str] = []

        class CountingClient(FakeClient):
            def __init__(self) -> None:
                super().__init__()
                self.tradable_now = False

            def get_instrument(self, symbol: str) -> dict[str, Any]:
                calls.append(symbol)
                return {
                    "symbol": symbol, "asset_class": "stock", "status": "active",
                    "close_only": False, "tradable": self.tradable_now,
                    "shortable": True, "easy_to_borrow": True,
                }

        fc = CountingClient()
        with tempfile.TemporaryDirectory() as td:
            sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json", symbols=["NVDA"]), client=fc)
            # 1) Pre-open caches tradable=False
            sb._ensure_instruments(bot.parse_iso_utc("2026-12-30T14:20:00Z"), phase=bot.PHASE_PRE_OPEN)
            self.assertFalse(sb.instruments_cache["NVDA"]["tradable"])
            self.assertEqual(len(calls), 1)
            # 2) Transition into OPENING_RANGE MUST refresh
            sb._ensure_instruments(bot.parse_iso_utc("2026-12-30T14:31:00Z"), phase=bot.PHASE_OPENING_RANGE)
            self.assertEqual(len(calls), 2)
            # 3) Transition into ACTIVE MUST refresh (even within TTL)
            fc.tradable_now = False
            sb._ensure_instruments(bot.parse_iso_utc("2026-12-30T14:40:05Z"), phase=bot.PHASE_ACTIVE)
            self.assertEqual(len(calls), 3)
            # 4) Within ACTIVE, tradable=False triggers re-check after min gap (60s)
            fc.tradable_now = True
            sb._ensure_instruments(bot.parse_iso_utc("2026-12-30T14:41:10Z"), phase=bot.PHASE_ACTIVE)
            self.assertEqual(len(calls), 4)
            self.assertTrue(sb.instruments_cache["NVDA"]["tradable"])
            # 5) TTL expiry (180s) triggers refresh even when tradable=True
            sb._ensure_instruments(bot.parse_iso_utc("2026-12-30T14:45:00Z"), phase=bot.PHASE_ACTIVE)
            self.assertEqual(len(calls), 5)

    def test_yesterday_bars_rejected_and_opening_ranges_not_poisoned(self) -> None:
        # Bars from yesterday (2026-12-29) MUST be dropped when enriching for 2026-12-30
        yday_ts = int(bot.parse_iso_utc("2026-12-29T14:30:00Z").timestamp())
        yday_bars = make_orb_bars(yday_ts, or_high=143.0, or_low=139.0, breakout_close=140.0)
        snap = bot.MarketSnapshot(symbol="NVDA", price=140.0, previous_close=141.85, quote_ts=yday_ts + 3600, bars=yday_bars)
        enriched = bot.enrich_snapshot(snap, "2026-12-30")
        self.assertEqual(enriched.bars, [])
        self.assertIsNone(enriched.or_high)
        self.assertIsNone(enriched.or_low)

        # _update_opening_range_cache MUST NOT poison state.opening_ranges with stale/yesterday snapshot
        with tempfile.TemporaryDirectory() as td:
            sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json", symbols=["NVDA"]))
            sb._update_opening_range_cache(
                {"NVDA": enriched},
                now_ts=bot.parse_iso_utc("2026-12-30T14:35:00Z").timestamp(),
                session_date_str="2026-12-30",
            )
            self.assertNotIn("NVDA", sb.state.opening_ranges)

            # Fresh today bars DO populate opening_ranges tagged with today's session_date
            today_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
            today_bars = [bot.Bar(ts=today_ts + i * 60, open=140.0, high=141.5, low=139.5, close=140.5, volume=100_000.0) for i in range(5)]
            fresh_snap = bot.enrich_snapshot(
                bot.MarketSnapshot(symbol="NVDA", price=140.5, previous_close=140.1, quote_ts=today_ts + 290, bars=today_bars),
                "2026-12-30",
            )
            sb._update_opening_range_cache({"NVDA": fresh_snap}, now_ts=today_ts + 300, session_date_str="2026-12-30")
            self.assertEqual(sb.state.opening_ranges["NVDA"]["session_date"], "2026-12-30")
            self.assertEqual(sb.state.opening_ranges["NVDA"]["or_high"], 141.5)

    def test_fill_scalp_rejects_stale_or_prior_day_quote_ts(self) -> None:
        now = bot.parse_iso_utc("2026-12-30T17:00:00Z")
        yday_close = bot.parse_iso_utc("2026-12-29T21:00:00Z").timestamp()
        stale_today = now.timestamp() - 600.0
        fake = FakeClient(equity=104_500.0, fills=make_fills(4))
        with tempfile.TemporaryDirectory() as td:
            sb = bot.StocksBot(
                bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json", symbols=["SPY", "QQQ"]),
                client=fake,
                state=bot.PersistentState(profit_banked=True, session_date="2026-12-30", session_start_equity=100_000.0),
            )
            snaps = {
                "SPY": bot.MarketSnapshot(symbol="SPY", price=500.0, previous_close=500.0, bid=499.99, ask=500.01, spread_bps=0.4, quote_ts=yday_close),
                "QQQ": bot.MarketSnapshot(symbol="QQQ", price=450.0, previous_close=450.0, bid=449.99, ask=450.01, spread_bps=0.4, quote_ts=stale_today),
            }
            self.assertFalse(sb._maybe_run_fill_scalp(104_500.0, 104_500.0, 0.0, {}, snaps, 4, now, "2026-12-30"))
            self.assertEqual(fake.placed_orders, [])

            # Fresh quote succeeds
            snaps["SPY"].quote_ts = now.timestamp() - 10.0
            self.assertTrue(sb._maybe_run_fill_scalp(104_500.0, 104_500.0, 0.0, {}, snaps, 4, now, "2026-12-30"))
            self.assertEqual(len(fake.placed_orders), 1)

    def test_authoritative_fills_overrides_inflated_local_fills(self) -> None:
        fake = FakeClient(fills=make_fills(5, asset_class="stock") + make_fills(3, asset_class="crypto"))
        with tempfile.TemporaryDirectory() as td:
            st = bot.PersistentState(local_order_fills=20, window_fills_authoritative=18)
            sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json"), client=fake, state=st)
            self.assertEqual(sb._refresh_fills_count(), 5)
            self.assertEqual(sb.state.window_fills_authoritative, 5)

            # On exception, falls back cleanly
            def boom(limit: int = 200) -> list[dict[str, Any]]:
                raise RuntimeError("fills down")

            fake.get_fills = boom  # type: ignore[method-assign]
            self.assertEqual(sb._refresh_fills_count(), 20)

    def test_seq_persisted_atomically_before_post_even_on_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / ".bot_state.json"
            seq_on_disk_during_post: list[int] = []

            class CrashOnPostClient(FakeClient):
                def place_order(self, order_request: dict[str, Any], instrument: dict[str, Any] | None = None) -> dict[str, Any]:
                    raw = json.loads(sf.read_text(encoding="utf-8"))
                    seq_on_disk_during_post.append(int(raw["seq"]))
                    raise RuntimeError("simulated socket drop after send")

            start_seq = int(bot.time.time()) + 500
            sb = bot.StocksBot(
                bot.BotConfig(commit8="deadbeef", state_file=sf, symbols=["NVDA"]),
                client=CrashOnPostClient(),
                state=bot.PersistentState(seq=start_seq),
            )
            cand = bot.SignalCandidate("NVDA", "buy", "ORB_RS", 90.0, 140.0, 0.007, 1.5, "test")
            ok = sb._submit_entry(cand, 10, bot.parse_iso_utc("2026-12-30T15:00:00Z"))
            self.assertFalse(ok)
            self.assertEqual(seq_on_disk_during_post, [start_seq + 1])
            self.assertEqual(bot.load_state(sf).seq, start_seq + 1)

    def test_http_json_retries_429_503_signing_and_get_5xx(self) -> None:
        from email.message import Message
        from io import BytesIO
        from unittest.mock import patch
        from urllib.error import HTTPError

        class FakeResp:
            def __init__(self, payload: str) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload.encode("utf-8")

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        def make_http_err(code: int, body: str, retry_after: str | None = None) -> HTTPError:
            hdrs = Message()
            if retry_after:
                hdrs["Retry-After"] = retry_after
            return HTTPError("https://api.predicted.gg/test", code, "err", hdrs, BytesIO(body.encode("utf-8")))

        # POST retries on 429 and 503 signing_unavailable
        seq = [
            make_http_err(429, '{"code":"rate_limited"}', retry_after="0.25"),
            make_http_err(503, '{"code":"signing_unavailable","details":{"reason":"signing_key_retired"}}'),
            FakeResp('{"ok": true}'),
        ]
        with patch.object(bot, "urlopen", side_effect=seq) as m_open, patch.object(bot.time, "sleep") as m_sleep:
            out = bot.http_json("POST", "https://api.predicted.gg/v1/orders", "k", payload={"a": 1})
            self.assertEqual(out, {"ok": True})
            self.assertEqual(m_open.call_count, 3)
            self.assertEqual(m_sleep.call_count, 2)

        # GET retries on 502
        seq_get = [make_http_err(502, "bad gateway"), FakeResp('{"equity": "100000"}')]
        with patch.object(bot, "urlopen", side_effect=seq_get) as m_open, patch.object(bot.time, "sleep"):
            out2 = bot.http_json("GET", "https://api.predicted.gg/v1/account", "k")
            self.assertEqual(out2["equity"], "100000")
            self.assertEqual(m_open.call_count, 2)

    def test_open_slots_deduplicates_positions_and_pending_exits(self) -> None:
        base_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
        nvda_bars = make_orb_bars(base_ts, breakout_close=102.0)
        spy_bars = make_orb_bars(base_ts, or_high=100.2, or_low=99.8, breakout_close=100.3)
        # 2 positions held, 1 of which is ALSO in pending_exits -> occupied=2 (NOT 3!), so 1 slot left when max_concurrent=3
        fake = FakeClient(
            positions=[
                bot.PositionInfo(symbol="AAPL", qty=10, avg_cost=100.0, mark_price=100.0, market_value=1000.0),
                bot.PositionInfo(symbol="MSFT", qty=10, avg_cost=100.0, mark_price=100.0, market_value=1000.0),
            ],
            open_orders=[{"id": "o1", "client_order_id": "mf1.deadbeef.10", "asset_class": "stock"}],
        )
        st = bot.PersistentState(
            session_date="2026-12-30",
            session_start_equity=100_000.0,
            pending_exits={"AAPL": {"client_order_id": "mf1.deadbeef.10", "submitted_at": base_ts + 1195}},
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json", symbols=["SPY", "NVDA"], max_concurrent=3)
            sb = bot.StocksBot(cfg, client=fake, state=st, mock_snapshots={
                "SPY": bot.MarketSnapshot(symbol="SPY", price=100.3, previous_close=100.0, bid=100.29, ask=100.31, bars=spy_bars),
                "NVDA": bot.MarketSnapshot(symbol="NVDA", price=102.0, previous_close=100.0, bid=101.99, ask=102.01, bars=nvda_bars),
            })
            res = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T14:50:00Z"))
            self.assertTrue(any(a.startswith("entry:buy:") and ":NVDA:" in a for a in res["actions"]))

    def test_hardened_bind_guard_all_fields_empty_coid_and_non_stock(self) -> None:
        real_client = bot.PredictedClient("https://api.predicted.gg", "fake_key")
        for field_name in ("client_order_id", "clientOrderId", "tag", "id", "order_id"):
            with self.assertRaises(bot.BindOrderProtectedError):
                real_client.cancel_order("ord_x", "mf1.deadbeef.1", order_record={field_name: " MF1:secret "})
        # Empty client_order_id refused
        with self.assertRaises(bot.BindOrderProtectedError):
            real_client.cancel_order("ord_x", "   ")
        # Non-stock symbol / class refused
        with self.assertRaises(bot.OutOfClassOrderError):
            real_client.cancel_order("ord_x", "mf1.deadbeef.1", order_record={"asset_class": "crypto", "symbol": "BTC-USD"})

    def test_fail_closed_on_open_orders_error(self) -> None:
        base_ts = int(bot.parse_iso_utc("2026-12-30T14:30:00Z").timestamp())
        nvda_bars = make_orb_bars(base_ts, breakout_close=102.0)

        class BrokenOrdersClient(FakeClient):
            def get_orders(self, status: str = "open", limit: int = 200) -> list[dict[str, Any]]:
                if status == "open":
                    raise RuntimeError("venue timeout")
                return []

        fc = BrokenOrdersClient(positions=[bot.PositionInfo(symbol="TSLA", qty=10, avg_cost=400.0, mark_price=390.0, market_value=3900.0)])
        with tempfile.TemporaryDirectory() as td:
            sb = bot.StocksBot(
                bot.BotConfig(commit8="deadbeef", state_file=Path(td) / "s.json", symbols=["NVDA", "TSLA"]),
                client=fc,
                state=bot.PersistentState(session_date="2026-12-30", session_start_equity=100_000.0),
                mock_snapshots={"NVDA": bot.MarketSnapshot(symbol="NVDA", price=102.0, previous_close=100.0, bid=101.99, ask=102.01, bars=nvda_bars)},
            )
            res = sb.run_cycle(now_utc=bot.parse_iso_utc("2026-12-30T15:00:00Z"))
            self.assertFalse(res["open_orders_ok"])
            self.assertEqual(fc.placed_orders, [])

    def test_carbon_close_failed_pruned_when_flat_in_reconcile(self) -> None:
        st = bot.PersistentState(close_failed_symbols={"NVDA": "http_500", "AMD": "http_500"})
        sb = bot.StocksBot(bot.BotConfig(commit8="deadbeef"), client=FakeClient(), state=st)
        ok = sb._reconcile_pending_exits(
            {"AMD": bot.PositionInfo(symbol="AMD", qty=5.0, avg_cost=100.0, mark_price=100.0, market_value=500.0)},
            now_ts=1000.0,
        )
        self.assertTrue(ok)
        self.assertNotIn("NVDA", sb.state.close_failed_symbols)
        self.assertIn("AMD", sb.state.close_failed_symbols)


if __name__ == "__main__":
    unittest.main()
