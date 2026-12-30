"""Live US equities trading bot for predicted-stocks-week-01 (Python 3.13, stdlib only).

Engineered specifically for a single 6.5h regular NYSE session (14:30Z-21:00Z on EST days)
to maximize annualized MPPM(gamma=10) with tight drawdown control, strict stock-only
purity, and automatic profit-banking.

Safety & compliance invariants:
  - Trades ONLY asset_class == "stock" (refuses crypto/fx/option/prediction orders).
  - Hardcodes extended_hours=False and time_in_force="day" on every stock order.
  - Uses position_effect="close" on every reducing/exit order so exits never flip sides.
  - NEVER cancels any order whose client_order_id (stripped, lowercased) starts with "mf1:".
  - Tags every race order mf1.<commit8>.<n> with monotonic seq persisted & recovered from API.
  - Whole integer share rounding for stock entries (respects min_qty and qty_increment).
  - Hard per-position cap <= 24% equity (safely under predicted.gg's 25% cap), <= 4 concurrent
    positions, <= 95% gross exposure.
  - Persists HTTP 422 close_only symbols, blocks new opens when close_failed is active,
    and latches pending_exits across the 500ms stock fill delay.
  - Ignores SIGHUP so terminal disconnects do not terminate the live session.
  - Atomic state persistence via STATE_FILE (default ".bot_state.json").

Environment variables (never commit secrets):
  PREDICTED_API_URL / CT_API_URL  Base API URL (default "https://api.predicted.gg")
  CT_API_KEY                      Agent Bearer API key (required in live mode)
  RACE_COMMIT8                    8 hex chars from submitted git commit SHA (required in live mode)
  STATE_FILE                      State JSON path (default ".bot_state.json")
  TRADE_SYMBOLS                   Comma-separated US equity tickers (default 20 high-beta leaders)
  POLL_INTERVAL_SEC               Seconds between ticks (default "30")
  MAX_POSITION_FRAC               Per-symbol cap, hard-clamped <= 0.24 (default "0.24")
  MAX_GROSS_FRAC                  Max gross exposure fraction (default "0.95")
  MAX_CONCURRENT_POSITIONS        Max simultaneous open positions (default "4")
  PROFIT_BANK_PCT                 Session equity gain to lock profit (default "0.04")
  DAILY_DRAWDOWN_KILL_PCT         Max loss fraction before kill switch (default "0.02")
  MIN_FILLS_TARGET                Target fills before freezing (default "12")
  MAX_SPREAD_BPS                  Max allowed bid-ask spread in bps (default "15.0")
  ALLOW_SHORT                     "1" to allow shorting verified shortable+ETB stocks (default "1")
  PRICE_FEED_URL                  Optional external JSON quote URL (supports "{symbol}")
  REFERENCE_PRICES                Optional JSON map or "SYM=PRICE,..." fallback prices
  REFERENCE_PRICE                 Optional single fallback price
  SESSION_DATE                    Optional YYYY-MM-DD override for UTC session date
  ONCE                            "1" to run one cycle and exit

CLI flags:
  --dry-run                       Simulate a cycle without submitting live orders
  --once                          Run one cycle and exit
  --state-file PATH               Override STATE_FILE
  --now ISO8601                   Override current UTC timestamp (useful for dry-run tests)
  --mock-prices JSON              JSON map of symbol->price or symbol->{price,bid,ask,bars}
  --skip-instrument-check         Skip live GET /v1/instruments calls during --dry-run
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
ASSET_CLASS = "stock"
TIME_IN_FORCE = "day"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
TAGGED_ORDER_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.([1-9][0-9]*)$")
OCC_OPTION_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
FX_PAIR_RE = re.compile(r"^(EUR|GBP|USD|JPY|CHF|AUD|NZD|CAD|CNH|SEK|NOK|MXN|ZAR|TRY|SGD|HKD){2}$")
STOCK_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,6}$")

DEFAULT_SYMBOLS = (
    "NVDA", "TSLA", "AMD", "META", "PLTR",
    "COIN", "MSTR", "SMCI", "AVGO", "AAPL",
    "MSFT", "AMZN", "SPY", "QQQ", "TQQQ",
    "SOXL", "MARA", "RIOT", "HOOD", "NFLX",
)

HIGH_BETA_SYMBOLS = frozenset({
    "TQQQ", "SOXL", "MSTR", "COIN", "MARA", "RIOT", "SMCI", "HOOD", "TSLA",
})

ANCHOR_LIQUID_SYMBOLS = frozenset({
    "SPY", "QQQ", "AAPL", "MSFT", "AMZN", "META", "NVDA", "AMD", "AVGO", "TSLA",
})

# Default estimated spreads (bps) when an external chart feed omits live bid/ask quotes.
# Used only as a conservative fallback; live bid/ask from quote feeds always takes precedence.
ESTIMATED_SPREAD_BPS: dict[str, float] = {
    "SPY": 0.5, "QQQ": 0.8, "AAPL": 1.0, "MSFT": 1.2, "AMZN": 1.5,
    "NVDA": 1.5, "META": 1.8, "AMD": 2.0, "AVGO": 2.2, "TSLA": 2.2,
    "NFLX": 2.5, "PLTR": 2.5, "TQQQ": 2.5, "SOXL": 3.5, "HOOD": 4.0,
    "COIN": 4.5, "MSTR": 5.5, "SMCI": 6.0, "RIOT": 7.0, "MARA": 8.0,
}

# Regular NYSE hours in UTC on EST (winter, UTC-5) dates such as 2026-12-30.
SESSION_OPEN_UTC = dtime(14, 30, 0)
OR_END_UTC = dtime(14, 40, 0)
FLATTEN_START_UTC = dtime(20, 30, 0)
FLATTEN_END_UTC = dtime(20, 55, 0)
SESSION_CLOSE_UTC = dtime(21, 0, 0)

# Phase identifiers
PHASE_PRE_OPEN = "pre_open"
PHASE_OPENING_RANGE = "opening_range"
PHASE_ACTIVE = "active"
PHASE_FLATTEN = "flatten"
PHASE_POST_CLOSE = "post_close"
PHASE_CLOSED = "closed"

# Strategy parameters (tuned for single-session MPPM gamma=10)
DEFAULT_MAX_POS_FRAC = 0.24          # Safely below predicted.gg's 25% hard cap
DEFAULT_MAX_GROSS_FRAC = 0.95        # Keep >= 5% cash buffer
DEFAULT_MAX_CONCURRENT = 4           # Up to 4 leaders simultaneously
DEFAULT_PROFIT_BANK_PCT = 0.04       # +4.0% session lock ($104k on $100k)
DEFAULT_PROFIT_PROTECT_ACTIVATE = 0.03  # Activate equity floor ratchet at +3.0%
DEFAULT_PROFIT_PROTECT_FLOOR = 0.018    # Lock >= +1.8% if we ever pulled back from >= +3.0%
DEFAULT_DD_KILL_PCT = 0.02           # -2.0% hard daily kill switch
DEFAULT_MIN_FILLS_TARGET = 12        # Safely above hard gate min_window_fills >= 10
DEFAULT_MAX_SPREAD_BPS = 15.0        # Reject wide-spread entries
DEFAULT_RISK_PER_TRADE_PCT = 0.0022  # <= 0.22% equity risk per trade
DEFAULT_NORMAL_STOP_PCT = 0.007      # -0.7% stop on normal beta names
DEFAULT_HIGH_BETA_STOP_PCT = 0.009   # -0.9% stop on high-beta names
DEFAULT_SCALP_STOP_PCT = 0.0045      # -0.45% stop on VWAP reversion scalps
DEFAULT_TRAIL_ACTIVATE_PCT = 0.008   # +0.8% favorable move activates trail
DEFAULT_NORMAL_TRAIL_PCT = 0.0045    # 0.45% trailing giveback
DEFAULT_HIGH_BETA_TRAIL_PCT = 0.006  # 0.60% trailing giveback
DEFAULT_SCALP_TRAIL_PCT = 0.0025     # 0.25% trailing giveback on scalps
DEFAULT_NORMAL_TP_PCT = 0.024        # +2.4% take-profit on normal beta
DEFAULT_HIGH_BETA_TP_PCT = 0.038     # +3.8% take-profit on high-beta
DEFAULT_SCALP_TP_PCT = 0.0075        # +0.75% take-profit on scalps
DEFAULT_MAX_HOLD_SEC = 5400          # 90 min time stop if stagnant
DEFAULT_SCALP_MAX_HOLD_SEC = 1200    # 20 min time stop on scalps
DEFAULT_COOLDOWN_SEC = 300           # 5 min re-entry cooldown after exit
DEFAULT_PENDING_EXIT_TTL_SEC = 45    # Latch pending exit while venue fills (500ms delay + buffer)
DEFAULT_MIN_ORDER_NOTIONAL = 250.0   # Skip tiny nuisance orders
DEFAULT_SCALP_NOTIONAL_FRAC = 0.015  # 1.5% equity (~$1,560) for post-bank fill-completion scalps
DEFAULT_FILL_ASSURANCE_UTC = dtime(18, 30, 0)
DEFAULT_FILL_SCALP_INTERVAL_SEC = 180
DEFAULT_STALE_QUOTE_SEC = 240.0
DEFAULT_INSTRUMENTS_TTL_SEC = 180.0
DEFAULT_INSTRUMENTS_MIN_REFRESH_GAP_SEC = 60.0
DEFAULT_HTTP_MAX_RETRIES = 2


class OutOfClassOrderError(ValueError):
    """Raised when an order would violate stock-only asset class purity."""


class BindOrderProtectedError(RuntimeError):
    """Raised if code attempts to cancel a protected mf1: bind order."""


class ApiError(RuntimeError):
    """HTTP API error retaining status code and parsed error JSON."""

    def __init__(self, status: int, path: str, body: str, doc: dict[str, Any] | None = None) -> None:
        self.status = status
        self.path = path
        self.body = body
        self.doc = doc or {}
        details = self.doc.get("details") if isinstance(self.doc.get("details"), dict) else {}
        self.code = str(self.doc.get("code") or "")
        self.reason = str(details.get("reason") or "")
        super().__init__(f"HTTP {status} {path}: {body[:400]}")


# ---------------------------------------------------------------------------
# Pure compliance & safety helpers
# ---------------------------------------------------------------------------

def is_bind_order_id(client_order_id: str | None) -> bool:
    """Return True if client_order_id identifies a protected mf1: bind order."""
    return str(client_order_id or "").strip().lower().startswith("mf1:")


def is_protected_order_record(order: dict[str, Any] | None) -> bool:
    """Check all common identifier fields for a protected mf1: bind order prefix."""
    if not isinstance(order, dict):
        return False
    for key in ("client_order_id", "clientOrderId", "tag", "id", "order_id"):
        if is_bind_order_id(order.get(key)):
            return True
    return False


def ny_session_bounds_utc(session_date_str: str) -> tuple[int, int]:
    """Return (open_ts, close_ts) UTC epoch seconds for regular NYSE hours in America/New_York."""
    sd = date.fromisoformat(session_date_str)
    open_local = datetime(sd.year, sd.month, sd.day, 9, 30, 0, tzinfo=NY_TZ)
    close_local = datetime(sd.year, sd.month, sd.day, 16, 0, 0, tzinfo=NY_TZ)
    return int(open_local.astimezone(timezone.utc).timestamp()), int(close_local.astimezone(timezone.utc).timestamp())


def format_client_order_id(commit8: str, seq: int) -> str:
    """Format and validate a repo-to-tape order tag mf1.<commit8>.<n>."""
    c8 = commit8.strip().lower()
    if not COMMIT8_RE.match(c8):
        raise ValueError(f"Invalid commit8: {commit8!r} (expected 8 hex chars)")
    if seq < 1:
        raise ValueError(f"Order sequence must be >= 1, got {seq}")
    tag = f"mf1.{c8}.{seq}"
    if not TAGGED_ORDER_RE.match(tag):
        raise ValueError(f"Generated invalid client_order_id: {tag!r}")
    return tag


def is_valid_stock_symbol(symbol: str) -> bool:
    """Reject obvious crypto, FX, option, and prediction symbols."""
    sym = symbol.strip().upper()
    if not sym:
        return False
    if "-" in sym or "/" in sym or ":" in sym or "_" in sym:
        return False
    if OCC_OPTION_RE.match(sym):
        return False
    if FX_PAIR_RE.match(sym):
        return False
    if not STOCK_SYMBOL_RE.match(sym):
        return False
    return True


def assert_stock_order(order_request: dict[str, Any], instrument: dict[str, Any] | None = None) -> None:
    """Hard gate: refuse any order that is not unambiguously a regular-hours US stock."""
    if order_request.get("asset_class") != ASSET_CLASS:
        raise OutOfClassOrderError(
            f"Refused non-stock asset_class={order_request.get('asset_class')!r}"
        )
    sym = str(order_request.get("symbol") or "").strip().upper()
    if not is_valid_stock_symbol(sym):
        raise OutOfClassOrderError(f"Refused non-stock symbol={sym!r}")
    if order_request.get("extended_hours"):
        raise OutOfClassOrderError("Refused extended_hours=True stock order")
    if instrument is not None:
        inst_cls = str(instrument.get("asset_class") or "").strip().lower()
        if inst_cls != ASSET_CLASS:
            raise OutOfClassOrderError(
                f"Refused instrument {sym} with asset_class={inst_cls!r} (expected 'stock')"
            )
        inst_sym = str(instrument.get("symbol") or "").strip().upper()
        if inst_sym and inst_sym != sym:
            raise OutOfClassOrderError(f"Instrument mismatch: {inst_sym!r} != {sym!r}")


def is_close_only_error(exc: ApiError) -> bool:
    """Detect HTTP 422 responses indicating an instrument is close-only / non-tradable."""
    if exc.status != 422:
        return False
    haystack = f"{exc.code} {exc.reason} {exc.body}".lower()
    markers = ("close_only", "close-only", "not_tradable", "delisted", "symbol_restricted")
    return any(m in haystack for m in markers)


def is_session_closed_error(exc: ApiError) -> bool:
    """Detect transient session-closed refusals."""
    if exc.status != 422:
        return False
    haystack = f"{exc.code} {exc.reason} {exc.body}".lower()
    return "session_closed" in haystack or "market_closed" in haystack or "outside_session" in haystack


def round_entry_shares(
    notional: float,
    price: float,
    min_qty: float = 1.0,
    qty_increment: float = 1.0,
) -> int:
    """Round stock entry order size down to a whole integer share respecting instrument rules."""
    if not (math.isfinite(notional) and math.isfinite(price)) or notional <= 0.0 or price <= 0.0:
        return 0
    raw = math.floor(notional / price)
    inc = max(1, int(math.ceil(qty_increment))) if qty_increment > 0 else 1
    shares = (raw // inc) * inc
    min_int = max(1, int(math.ceil(min_qty))) if min_qty > 0 else 1
    if shares < min_int:
        return 0
    return int(shares)


def format_close_qty(qty: float) -> str:
    """Format closing share quantity accurately (integer if exact, else trimmed decimal)."""
    q = abs(qty)
    if q <= 0.0:
        return "0"
    if abs(q - round(q)) < 1e-9:
        return str(int(round(q)))
    return f"{q:.6f}".rstrip("0").rstrip(".")


def compute_spread_bps(bid: float | None, ask: float | None, fallback_bps: float | None = None) -> float | None:
    """Return bid-ask spread in basis points."""
    if bid is not None and ask is not None and bid > 0.0 and ask > 0.0:
        if ask < bid:
            return None
        mid = 0.5 * (bid + ask)
        return ((ask - bid) / mid) * 10_000.0
    return fallback_bps


def is_high_beta(symbol: str) -> bool:
    return symbol.upper() in HIGH_BETA_SYMBOLS


def stop_pct_for(symbol: str, engine: str) -> float:
    if engine == "VWAP_REV" or engine == "FILL_SCALP":
        return DEFAULT_SCALP_STOP_PCT
    return DEFAULT_HIGH_BETA_STOP_PCT if is_high_beta(symbol) else DEFAULT_NORMAL_STOP_PCT


def trail_pct_for(symbol: str, engine: str) -> float:
    if engine == "VWAP_REV" or engine == "FILL_SCALP":
        return DEFAULT_SCALP_TRAIL_PCT
    return DEFAULT_HIGH_BETA_TRAIL_PCT if is_high_beta(symbol) else DEFAULT_NORMAL_TRAIL_PCT


def tp_pct_for(symbol: str, engine: str) -> float:
    if engine == "VWAP_REV" or engine == "FILL_SCALP":
        return DEFAULT_SCALP_TP_PCT
    return DEFAULT_HIGH_BETA_TP_PCT if is_high_beta(symbol) else DEFAULT_NORMAL_TP_PCT


# ---------------------------------------------------------------------------
# Session phase timing
# ---------------------------------------------------------------------------

def classify_session_phase(
    now_utc: datetime,
    session_close_override: datetime | None = None,
) -> str:
    """Classify the UTC timestamp into NYSE regular-session phase."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_utc = now_utc.astimezone(timezone.utc)

    if now_utc.weekday() >= 5:
        return PHASE_CLOSED

    t = now_utc.time()
    open_dt = datetime.combine(now_utc.date(), SESSION_OPEN_UTC, tzinfo=timezone.utc)
    or_end_dt = datetime.combine(now_utc.date(), OR_END_UTC, tzinfo=timezone.utc)
    close_dt = datetime.combine(now_utc.date(), SESSION_CLOSE_UTC, tzinfo=timezone.utc)
    if session_close_override is not None:
        sc = session_close_override.astimezone(timezone.utc)
        if sc.date() == now_utc.date() and sc > open_dt:
            close_dt = min(close_dt, sc)
    flatten_start_dt = close_dt - timedelta(minutes=30)
    flatten_end_dt = close_dt - timedelta(minutes=5)

    # Guard edge case for early-close sessions (ensure flatten starts after OR end)
    flatten_start_dt = max(flatten_start_dt, or_end_dt)
    flatten_end_dt = max(flatten_end_dt, flatten_start_dt)

    if now_utc < open_dt:
        return PHASE_PRE_OPEN
    if now_utc < or_end_dt:
        return PHASE_OPENING_RANGE
    if now_utc < flatten_start_dt:
        return PHASE_ACTIVE
    if now_utc < flatten_end_dt:
        return PHASE_FLATTEN
    if now_utc < close_dt:
        # Still inside last 5 minutes: keep post_close idle for entries, allow emergency flatten
        return PHASE_POST_CLOSE
    _ = t
    return PHASE_POST_CLOSE


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class Bar:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class MarketSnapshot:
    symbol: str
    price: float
    previous_close: float
    bid: float | None = None
    ask: float | None = None
    spread_bps: float | None = None
    quote_ts: float | None = None
    bars: list[Bar] = field(default_factory=list)
    day_open: float | None = None
    or_high: float | None = None
    or_low: float | None = None
    vwap: float | None = None
    ema_fast: float | None = None
    ema_slow: float | None = None
    atr_pct: float = 0.0
    rel_vol: float = 1.0
    last_bar_vol_notional: float = 0.0
    vwap_z: float = 0.0
    ret_from_open: float = 0.0


@dataclass
class PositionInfo:
    symbol: str
    qty: float
    avg_cost: float = 0.0
    mark_price: float | None = None
    market_value: float = 0.0
    unrealized_pnl: float = 0.0
    asset_class: str = ASSET_CLASS


@dataclass
class SignalCandidate:
    symbol: str
    side: str          # "buy" or "sell"
    engine: str        # "ORB_RS", "PULLBACK", "VWAP_REV", "FILL_SCALP"
    score: float
    price: float
    stop_pct: float
    spread_bps: float
    reason: str
    max_notional_cap: float | None = None


@dataclass
class BotConfig:
    base_url: str = "https://api.predicted.gg"
    api_key: str = ""
    commit8: str = "00000000"
    state_file: Path = Path(".bot_state.json")
    symbols: list[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    poll_interval_sec: int = 30
    max_pos_frac: float = DEFAULT_MAX_POS_FRAC
    max_gross_frac: float = DEFAULT_MAX_GROSS_FRAC
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    profit_bank_pct: float = DEFAULT_PROFIT_BANK_PCT
    profit_protect_activate: float = DEFAULT_PROFIT_PROTECT_ACTIVATE
    profit_protect_floor: float = DEFAULT_PROFIT_PROTECT_FLOOR
    dd_kill_pct: float = DEFAULT_DD_KILL_PCT
    min_fills_target: int = DEFAULT_MIN_FILLS_TARGET
    max_spread_bps: float = DEFAULT_MAX_SPREAD_BPS
    risk_per_trade_pct: float = DEFAULT_RISK_PER_TRADE_PCT
    allow_short: bool = True
    price_feed_url: str = ""
    reference_prices: dict[str, float] = field(default_factory=dict)
    reference_price: float | None = None
    session_date: str = ""
    dry_run: bool = False
    run_once: bool = False
    skip_instrument_check: bool = False


@dataclass
class PersistentState:
    seq: int = 0
    session_date: str = ""
    session_start_equity: float = 0.0
    peak_equity: float = 0.0
    profit_banked: bool = False
    profit_banked_reason: str = ""
    kill_switch: bool = False
    kill_switch_reason: str = ""
    close_only_symbols: dict[str, str] = field(default_factory=dict)
    close_failed_symbols: dict[str, str] = field(default_factory=dict)
    pending_exits: dict[str, dict[str, Any]] = field(default_factory=dict)
    entry_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    opening_ranges: dict[str, dict[str, float]] = field(default_factory=dict)
    cooldowns: dict[str, float] = field(default_factory=dict)
    invalidation_streaks: dict[str, int] = field(default_factory=dict)
    last_fill_scalp_ts: float = 0.0
    local_order_fills: int = 0
    window_fills_authoritative: int = 0
    orders_accepted_count: int = 0
    last_phase: str = ""
    last_equity: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "seq": self.seq,
            "session_date": self.session_date,
            "session_start_equity": self.session_start_equity,
            "peak_equity": self.peak_equity,
            "profit_banked": self.profit_banked,
            "profit_banked_reason": self.profit_banked_reason,
            "kill_switch": self.kill_switch,
            "kill_switch_reason": self.kill_switch_reason,
            "close_only_symbols": self.close_only_symbols,
            "close_failed_symbols": self.close_failed_symbols,
            "pending_exits": self.pending_exits,
            "entry_meta": self.entry_meta,
            "opening_ranges": self.opening_ranges,
            "cooldowns": self.cooldowns,
            "invalidation_streaks": self.invalidation_streaks,
            "last_fill_scalp_ts": self.last_fill_scalp_ts,
            "local_order_fills": self.local_order_fills,
            "window_fills_authoritative": self.window_fills_authoritative,
            "orders_accepted_count": self.orders_accepted_count,
            "last_phase": self.last_phase,
            "last_equity": self.last_equity,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PersistentState":
        return cls(
            seq=int(data.get("seq") or 0),
            session_date=str(data.get("session_date") or ""),
            session_start_equity=float(data.get("session_start_equity") or 0.0),
            peak_equity=float(data.get("peak_equity") or 0.0),
            profit_banked=bool(data.get("profit_banked") or False),
            profit_banked_reason=str(data.get("profit_banked_reason") or ""),
            kill_switch=bool(data.get("kill_switch") or False),
            kill_switch_reason=str(data.get("kill_switch_reason") or ""),
            close_only_symbols=dict(data.get("close_only_symbols") or {}),
            close_failed_symbols=dict(data.get("close_failed_symbols") or {}),
            pending_exits=dict(data.get("pending_exits") or {}),
            entry_meta=dict(data.get("entry_meta") or {}),
            opening_ranges=dict(data.get("opening_ranges") or {}),
            cooldowns={str(k): float(v) for k, v in dict(data.get("cooldowns") or {}).items()},
            invalidation_streaks={str(k): int(v) for k, v in dict(data.get("invalidation_streaks") or {}).items()},
            last_fill_scalp_ts=float(data.get("last_fill_scalp_ts") or 0.0),
            local_order_fills=int(data.get("local_order_fills") or 0),
            window_fills_authoritative=int(data.get("window_fills_authoritative") or 0),
            orders_accepted_count=int(data.get("orders_accepted_count") or 0),
            last_phase=str(data.get("last_phase") or ""),
            last_equity=float(data.get("last_equity") or 0.0),
        )


def load_state(path: Path) -> PersistentState:
    state = PersistentState()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state = PersistentState.from_dict(raw)
        except Exception as exc:
            print(f"[state] warning: failed to read {path}: {exc}; starting fresh", file=sys.stderr)
    # Floor monotonic sequence to Unix epoch seconds so tags never collide even
    # if state is lost, >200 orders exist, or /v1/orders sync fails on startup.
    state.seq = max(state.seq, int(time.time()))
    return state


def save_state_atomic(path: Path, state: PersistentState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    payload = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Indicator computation
# ---------------------------------------------------------------------------

def ema(values: list[float], period: int) -> float | None:
    if not values or period <= 0:
        return None
    alpha = 2.0 / (period + 1.0)
    val = values[0]
    for x in values[1:]:
        val = alpha * x + (1.0 - alpha) * val
    return val


def enrich_snapshot(snap: MarketSnapshot, session_date_str: str, or_cache: dict[str, Any] | None = None) -> MarketSnapshot:
    """Compute opening range, VWAP, EMAs, ATR%, relative volume, and VWAP z-score.

    Bars are strictly filtered to today's regular NYSE session in America/New_York
    so prior-session bars can never poison indicators or opening_ranges.
    """
    valid_bars = [b for b in snap.bars if b.close > 0 and math.isfinite(b.close)]
    try:
        open_ts, close_ts = ny_session_bounds_utc(session_date_str)
        or_end_ts = open_ts + 600
    except ValueError:
        open_ts, close_ts, or_end_ts = 0, 0, 0

    if open_ts and close_ts:
        bars = [b for b in valid_bars if open_ts <= b.ts <= close_ts]
    else:
        bars = valid_bars
    snap.bars = bars

    valid_or_cache = (
        or_cache
        if (
            isinstance(or_cache, dict)
            and float(or_cache.get("or_high") or 0.0) > 0.0
            and float(or_cache.get("or_low") or 0.0) > 0.0
            and (not or_cache.get("session_date") or str(or_cache.get("session_date")) == session_date_str)
        )
        else None
    )

    if bars:
        snap.day_open = bars[0].open if bars[0].open > 0 else bars[0].close
        closes = [b.close for b in bars]
        snap.ema_fast = ema(closes[-20:], 5)
        snap.ema_slow = ema(closes[-40:], 15)

        # VWAP + z-score
        cum_pv = 0.0
        cum_v = 0.0
        typical_prices: list[float] = []
        for b in bars:
            tp = (b.high + b.low + b.close) / 3.0 if (b.high > 0 and b.low > 0) else b.close
            typical_prices.append(tp)
            vol = b.volume if b.volume > 0 else 0.0
            cum_pv += tp * vol
            cum_v += vol
        if cum_v > 0.0:
            snap.vwap = cum_pv / cum_v
            var = sum((b.volume if b.volume > 0 else 0.0) * ((tp - snap.vwap) ** 2) for b, tp in zip(bars, typical_prices)) / cum_v
            std = math.sqrt(max(var, 0.0))
        else:
            snap.vwap = sum(typical_prices) / len(typical_prices)
            var = sum((tp - snap.vwap) ** 2 for tp in typical_prices) / len(typical_prices)
            std = math.sqrt(max(var, 0.0))

        # Opening range: strictly bars from first 10 minutes of TODAY's regular NYSE session.
        # Never fall back to bars[:10] from another date!
        or_bars = [b for b in bars if open_ts <= b.ts < or_end_ts] if (open_ts and or_end_ts) else []
        if or_bars:
            snap.or_high = max(b.high if b.high > 0 else b.close for b in or_bars)
            snap.or_low = min(b.low if b.low > 0 else b.close for b in or_bars)
        elif valid_or_cache is not None:
            snap.or_high = float(valid_or_cache["or_high"])
            snap.or_low = float(valid_or_cache["or_low"])

        # ATR% (up to last 10 bars)
        trs: list[float] = []
        recent = bars[-11:]
        for i in range(1, len(recent)):
            prev_c = recent[i - 1].close
            hi = recent[i].high if recent[i].high > 0 else recent[i].close
            lo = recent[i].low if recent[i].low > 0 else recent[i].close
            trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
        if trs and snap.price > 0:
            snap.atr_pct = (sum(trs) / len(trs)) / snap.price
        elif snap.or_high and snap.or_low and snap.price > 0:
            snap.atr_pct = max(0.001, (snap.or_high - snap.or_low) / (3.0 * snap.price))

        # Relative volume (last 3 bars vs median of earlier bars)
        vols = [b.volume for b in bars if b.volume > 0]
        if len(vols) >= 6:
            recent_v = sum(vols[-3:]) / 3.0
            base_sorted = sorted(vols[:-3])
            med_v = base_sorted[len(base_sorted) // 2]
            snap.rel_vol = (recent_v / med_v) if med_v > 0 else 1.0
            snap.last_bar_vol_notional = max(vols[-1], recent_v) * snap.price
        elif vols:
            snap.last_bar_vol_notional = (sum(vols) / len(vols)) * snap.price

        # VWAP z-score (guard against tiny std creating false spikes)
        min_std = snap.price * max(0.0015, snap.atr_pct)
        denom = max(std, min_std)
        if snap.vwap and denom > 0:
            snap.vwap_z = (snap.price - snap.vwap) / denom

    elif valid_or_cache is not None:
        snap.or_high = float(valid_or_cache["or_high"])
        snap.or_low = float(valid_or_cache["or_low"])
        snap.day_open = float(valid_or_cache.get("day_open") or snap.previous_close or snap.price)
        snap.vwap = float(valid_or_cache.get("vwap") or snap.day_open)

    base_open = snap.day_open or snap.previous_close or snap.price
    if base_open > 0:
        snap.ret_from_open = (snap.price - base_open) / base_open

    if snap.spread_bps is None:
        snap.spread_bps = compute_spread_bps(
            snap.bid,
            snap.ask,
            fallback_bps=ESTIMATED_SPREAD_BPS.get(snap.symbol.upper(), 8.0),
        )
    return snap


# ---------------------------------------------------------------------------
# Strategy engine: ORB+RS Momentum, Pullback Re-entry, VWAP Reversion
# ---------------------------------------------------------------------------

def evaluate_entry_candidates(
    snapshots: dict[str, MarketSnapshot],
    positions: dict[str, PositionInfo],
    instruments: dict[str, dict[str, Any]],
    state: PersistentState,
    config: BotConfig,
    now_ts: float,
    session_date_str: str,
) -> list[SignalCandidate]:
    """Rank entry candidates across the liquid high-beta universe."""
    if state.profit_banked or state.kill_switch or state.close_failed_symbols:
        return []

    spy = snapshots.get("SPY")
    qqq = snapshots.get("QQQ")
    bench_ret = 0.0
    if spy and qqq:
        bench_ret = 0.5 * (spy.ret_from_open + qqq.ret_from_open)
    elif spy:
        bench_ret = spy.ret_from_open
    elif qqq:
        bench_ret = qqq.ret_from_open

    candidates: list[SignalCandidate] = []
    for sym in config.symbols:
        if sym in state.close_only_symbols:
            continue
        if sym in state.pending_exits:
            continue
        pos = positions.get(sym)
        if pos and abs(pos.qty) > 1e-6:
            continue
        if state.cooldowns.get(sym, 0.0) > now_ts:
            continue

        snap = snapshots.get(sym)
        if not snap or snap.price <= 0:
            continue

        # Stale quote guard (only when timestamp is provided)
        if snap.quote_ts is not None and (now_ts - snap.quote_ts) > DEFAULT_STALE_QUOTE_SEC:
            continue

        inst = instruments.get(sym)
        if inst is not None:
            if str(inst.get("asset_class") or "").lower() != ASSET_CLASS:
                continue
            if inst.get("close_only") is True or str(inst.get("status") or "active").lower() != "active":
                state.close_only_symbols[sym] = "instrument_close_only"
                continue
            if inst.get("tradable") is False:
                # Transient non-tradable (e.g. halt or session boundary) — skip without blacklisting.
                continue

        spread_bps = snap.spread_bps if snap.spread_bps is not None else 999.0
        if spread_bps > config.max_spread_bps:
            continue

        can_short = config.allow_short
        if can_short and inst is not None:
            can_short = bool(inst.get("shortable") is True and inst.get("easy_to_borrow") is True)

        rs_vs_bench = snap.ret_from_open - bench_ret
        bars = snap.bars
        last_close = bars[-1].close if bars else snap.price
        prev_close = bars[-2].close if len(bars) >= 2 else last_close
        prev_open = bars[-1].open if bars else snap.price

        # Volume cap estimate (10% of recent 1-min dollar volume per predicted.gg rule)
        vol_cap_notional: float | None = None
        if snap.last_bar_vol_notional > 0:
            vol_cap_notional = max(DEFAULT_MIN_ORDER_NOTIONAL, snap.last_bar_vol_notional * 0.08)

        # --- Engine 1: Opening-Range Breakout + Relative Strength ---
        if snap.or_high and snap.or_low and snap.or_high > snap.or_low and snap.vwap:
            or_range_pct = (snap.or_high - snap.or_low) / snap.or_low
            if 0.0015 <= or_range_pct <= 0.045:
                ema_ok_long = (snap.ema_fast is None or snap.ema_slow is None or snap.ema_fast >= snap.ema_slow)
                ema_ok_short = (snap.ema_fast is None or snap.ema_slow is None or snap.ema_fast <= snap.ema_slow)
                vol_ok = (len(bars) < 12) or (snap.rel_vol >= 1.10)

                ext_above = (snap.price - snap.or_high) / snap.or_high
                ext_below = (snap.or_low - snap.price) / snap.or_low

                if (
                    0.0005 <= ext_above <= 0.022
                    and snap.price > snap.vwap
                    and ema_ok_long
                    and rs_vs_bench > 0.0005
                    and vol_ok
                ):
                    score = 70.0 + min(20.0, rs_vs_bench * 1500.0) + min(10.0, (snap.rel_vol - 1.0) * 10.0)
                    candidates.append(SignalCandidate(
                        symbol=sym,
                        side="buy",
                        engine="ORB_RS",
                        score=score,
                        price=snap.price,
                        stop_pct=stop_pct_for(sym, "ORB_RS"),
                        spread_bps=spread_bps,
                        reason=f"orb_long ext={ext_above:.4f} rs={rs_vs_bench:.4f} rv={snap.rel_vol:.2f}",
                        max_notional_cap=vol_cap_notional,
                    ))
                    continue

                if (
                    can_short
                    and 0.0005 <= ext_below <= 0.022
                    and snap.price < snap.vwap
                    and ema_ok_short
                    and rs_vs_bench < -0.0005
                    and vol_ok
                ):
                    score = 70.0 + min(20.0, abs(rs_vs_bench) * 1500.0) + min(10.0, (snap.rel_vol - 1.0) * 10.0)
                    candidates.append(SignalCandidate(
                        symbol=sym,
                        side="sell",
                        engine="ORB_RS",
                        score=score,
                        price=snap.price,
                        stop_pct=stop_pct_for(sym, "ORB_RS"),
                        spread_bps=spread_bps,
                        reason=f"orb_short ext={ext_below:.4f} rs={rs_vs_bench:.4f} rv={snap.rel_vol:.2f}",
                        max_notional_cap=vol_cap_notional,
                    ))
                    continue

        # --- Engine 2: Trend Pullback Re-entry ---
        if len(bars) >= 15 and snap.vwap and snap.ema_fast:
            day_hi = max(b.high if b.high > 0 else b.close for b in bars)
            day_lo = min(b.low if b.low > 0 else b.close for b in bars)
            vwap_dist = (snap.price - snap.vwap) / snap.vwap
            if (
                snap.ret_from_open >= 0.006
                and snap.day_open
                and (day_hi - snap.day_open) / snap.day_open >= 0.008
                and -0.0015 <= vwap_dist <= 0.0035
                and last_close > prev_close
                and last_close >= snap.ema_fast
                and rs_vs_bench >= -0.001
            ):
                score = 60.0 + min(20.0, snap.ret_from_open * 1000.0)
                candidates.append(SignalCandidate(
                    symbol=sym,
                    side="buy",
                    engine="PULLBACK",
                    score=score,
                    price=snap.price,
                    stop_pct=stop_pct_for(sym, "PULLBACK"),
                    spread_bps=spread_bps,
                    reason=f"pullback_long ret={snap.ret_from_open:.4f} vwd={vwap_dist:.4f}",
                    max_notional_cap=vol_cap_notional,
                ))
                continue

            if (
                can_short
                and snap.ret_from_open <= -0.006
                and snap.day_open
                and (snap.day_open - day_lo) / snap.day_open >= 0.008
                and -0.0035 <= vwap_dist <= 0.0015
                and last_close < prev_close
                and last_close <= snap.ema_fast
                and rs_vs_bench <= 0.001
            ):
                score = 60.0 + min(20.0, abs(snap.ret_from_open) * 1000.0)
                candidates.append(SignalCandidate(
                    symbol=sym,
                    side="sell",
                    engine="PULLBACK",
                    score=score,
                    price=snap.price,
                    stop_pct=stop_pct_for(sym, "PULLBACK"),
                    spread_bps=spread_bps,
                    reason=f"pullback_short ret={snap.ret_from_open:.4f} vwd={vwap_dist:.4f}",
                    max_notional_cap=vol_cap_notional,
                ))
                continue

        # --- Engine 3: VWAP Mean-Reversion Scalp (anchors only) ---
        if len(bars) >= 12 and sym in ANCHOR_LIQUID_SYMBOLS and snap.vwap:
            vwap_gap = (snap.price - snap.vwap) / snap.vwap
            if snap.vwap_z <= -2.1 and vwap_gap <= -0.0045 and last_close > prev_open and last_close > prev_close:
                candidates.append(SignalCandidate(
                    symbol=sym,
                    side="buy",
                    engine="VWAP_REV",
                    score=48.0 + min(15.0, abs(snap.vwap_z) * 4.0),
                    price=snap.price,
                    stop_pct=stop_pct_for(sym, "VWAP_REV"),
                    spread_bps=spread_bps,
                    reason=f"vwap_rev_long z={snap.vwap_z:.2f} gap={vwap_gap:.4f}",
                    max_notional_cap=vol_cap_notional,
                ))
            elif can_short and snap.vwap_z >= 2.1 and vwap_gap >= 0.0045 and last_close < prev_open and last_close < prev_close:
                candidates.append(SignalCandidate(
                    symbol=sym,
                    side="sell",
                    engine="VWAP_REV",
                    score=48.0 + min(15.0, abs(snap.vwap_z) * 4.0),
                    price=snap.price,
                    stop_pct=stop_pct_for(sym, "VWAP_REV"),
                    spread_bps=spread_bps,
                    reason=f"vwap_rev_short z={snap.vwap_z:.2f} gap={vwap_gap:.4f}",
                    max_notional_cap=vol_cap_notional,
                ))

    _ = session_date_str
    candidates.sort(key=lambda c: (-c.score, c.spread_bps, c.symbol))
    return candidates


def evaluate_exit_reason(
    pos: PositionInfo,
    snap: MarketSnapshot | None,
    meta: dict[str, Any],
    now_ts: float,
) -> str | None:
    """Return exit reason string if an open position should be closed right now."""
    if abs(pos.qty) < 1e-9:
        return None
    price = (snap.price if snap and snap.price > 0 else pos.mark_price) or 0.0
    if price <= 0:
        return None

    is_long = pos.qty > 0
    entry_price = float(meta.get("entry_price") or pos.avg_cost or price)
    if entry_price <= 0:
        return None
    engine = str(meta.get("engine") or "ORB_RS")
    stop_pct = float(meta.get("stop_pct") or stop_pct_for(pos.symbol, engine))
    trail_pct = trail_pct_for(pos.symbol, engine)
    tp_pct = tp_pct_for(pos.symbol, engine)

    ret = ((price - entry_price) / entry_price) if is_long else ((entry_price - price) / entry_price)

    # Update favorable extreme inside meta (caller persists state)
    if is_long:
        best_px = max(float(meta.get("best_price") or entry_price), price)
        meta["best_price"] = best_px
        best_ret = (best_px - entry_price) / entry_price
        giveback = (best_px - price) / best_px if best_px > 0 else 0.0
    else:
        best_px = min(float(meta.get("best_price") or entry_price), price)
        meta["best_price"] = best_px
        best_ret = (entry_price - best_px) / entry_price
        giveback = (price - best_px) / best_px if best_px > 0 else 0.0

    # 1. Hard stop-loss
    if ret <= -stop_pct:
        return f"stop_loss ret={ret:.4f} limit={-stop_pct:.4f}"

    # 2. Take-profit (or VWAP touch for mean-reversion scalps)
    if ret >= tp_pct:
        return f"take_profit ret={ret:.4f} target={tp_pct:.4f}"
    if engine == "VWAP_REV" and snap and snap.vwap:
        if (is_long and price >= snap.vwap) or (not is_long and price <= snap.vwap):
            if ret >= 0.002:
                return f"vwap_target ret={ret:.4f}"

    # 3. Trailing profit stop
    if best_ret >= DEFAULT_TRAIL_ACTIVATE_PCT and giveback >= trail_pct:
        return f"trailing_stop ret={ret:.4f} best={best_ret:.4f} gb={giveback:.4f}"

    # 4. Time stop
    opened_at = float(meta.get("opened_at") or now_ts)
    held_sec = max(0.0, now_ts - opened_at)
    if engine == "FILL_SCALP" and held_sec >= 60.0:
        return f"fill_scalp_close held={held_sec:.0f}s ret={ret:.4f}"
    if engine == "VWAP_REV" and held_sec >= DEFAULT_SCALP_MAX_HOLD_SEC:
        return f"scalp_time_stop held={held_sec:.0f}s ret={ret:.4f}"
    if held_sec >= DEFAULT_MAX_HOLD_SEC and -0.003 <= ret <= 0.0025:
        return f"stagnant_time_stop held={held_sec:.0f}s ret={ret:.4f}"

    return None


def compute_entry_notional(
    candidate: SignalCandidate,
    equity: float,
    gross_exposure: float,
    buying_power: float,
    config: BotConfig,
) -> float:
    """Risk-budgeted notional capped by max_pos_frac, gross exposure, buying power, and volume cap."""
    if equity <= 0:
        return 0.0
    max_gross_rem = max(0.0, equity * config.max_gross_frac - gross_exposure)
    if max_gross_rem < DEFAULT_MIN_ORDER_NOTIONAL:
        return 0.0

    if candidate.engine == "FILL_SCALP":
        base = equity * DEFAULT_SCALP_NOTIONAL_FRAC
    elif candidate.engine == "VWAP_REV":
        base = min(equity * 0.12, (equity * config.risk_per_trade_pct) / max(candidate.stop_pct, 0.002))
    else:
        pos_cap = equity * min(config.max_pos_frac, DEFAULT_MAX_POS_FRAC)
        risk_sized = (equity * config.risk_per_trade_pct) / max(candidate.stop_pct, 0.002)
        base = min(pos_cap, risk_sized)

    notional = min(base, max_gross_rem)
    if buying_power > 0:
        notional = min(notional, buying_power * 0.95)
    if candidate.max_notional_cap is not None:
        notional = min(notional, candidate.max_notional_cap)
    return notional if notional >= DEFAULT_MIN_ORDER_NOTIONAL else 0.0


# ---------------------------------------------------------------------------
# HTTP client & external Yahoo Finance / quote feed
# ---------------------------------------------------------------------------

def _parse_retry_after(headers: Any, default_sec: float) -> float:
    if headers is None:
        return default_sec
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return default_sec
    try:
        return min(10.0, max(0.25, float(str(raw).strip())))
    except ValueError:
        return default_sec


def http_json(
    method: str,
    url: str,
    api_key: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
    max_retries: int = DEFAULT_HTTP_MAX_RETRIES,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "predicted-stocks-week-01-bot/1.0",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    m_upper = method.upper()
    attempt = 0
    while True:
        req = Request(url, data=data, method=m_upper, headers=headers)
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            doc: dict[str, Any] | None = None
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    doc = parsed
            except ValueError:
                doc = None
            api_err = ApiError(exc.code, url, body, doc)
            is_signing_503 = (
                exc.code == 503
                and "signing" in f"{api_err.code} {api_err.reason} {body}".lower()
            )
            can_retry = False
            if exc.code == 429:
                can_retry = True
            elif m_upper in ("GET", "DELETE") and 500 <= exc.code < 600:
                can_retry = True
            elif m_upper == "POST" and is_signing_503:
                can_retry = True
            if can_retry and attempt < max_retries:
                backoff = _parse_retry_after(getattr(exc, "headers", None), 0.5 * (2 ** attempt))
                time.sleep(backoff)
                attempt += 1
                continue
            raise api_err from exc
        except (URLError, TimeoutError, OSError) as exc:
            if m_upper in ("GET", "DELETE") and attempt < max_retries:
                time.sleep(0.5 * (2 ** attempt))
                attempt += 1
                continue
            raise RuntimeError(f"Network error {m_upper} {url}: {exc}") from exc


class PredictedClient:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def get_account(self) -> dict[str, Any]:
        return http_json("GET", self._url("/v1/account"), self.api_key)

    def get_positions(self) -> list[PositionInfo]:
        doc = http_json("GET", self._url("/v1/positions"), self.api_key)
        out: list[PositionInfo] = []
        for item in doc.get("items") or []:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym:
                continue
            raw_mark = item.get("mark_price")
            out.append(PositionInfo(
                symbol=sym,
                qty=float(item.get("qty") or 0.0),
                avg_cost=float(item.get("avg_cost") or 0.0),
                mark_price=float(raw_mark) if raw_mark is not None else None,
                market_value=float(item.get("market_value") or 0.0),
                unrealized_pnl=float(item.get("unrealized_pnl") or 0.0),
                asset_class=str(item.get("asset_class") or ASSET_CLASS).lower(),
            ))
        return out

    def get_clock(self) -> dict[str, Any]:
        return http_json("GET", self._url("/v1/clock"), self.api_key)

    def get_instrument(self, symbol: str) -> dict[str, Any]:
        return http_json("GET", self._url(f"/v1/instruments/{quote(symbol, safe='')}"), self.api_key)

    def get_orders(self, status: str = "open", limit: int = 200) -> list[dict[str, Any]]:
        doc = http_json("GET", self._url(f"/v1/orders?status={quote(status)}&limit={limit}"), self.api_key)
        items = doc.get("items") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
        return [it for it in (items or []) if isinstance(it, dict)]

    def get_fills(self, limit: int = 200) -> list[dict[str, Any]]:
        doc = http_json("GET", self._url(f"/v1/fills?limit={limit}"), self.api_key)
        items = doc.get("items") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
        return [it for it in (items or []) if isinstance(it, dict)]

    def place_order(
        self,
        order_request: dict[str, Any],
        instrument: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Mandatory hard asset-class purity gate before ANY HTTP call
        assert_stock_order(order_request, instrument)
        return http_json("POST", self._url("/v1/orders"), self.api_key, payload=order_request)

    def cancel_order(
        self,
        order_id: str,
        client_order_id: str | None,
        order_record: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Hardened mf1: bind order protection gate before ANY HTTP call
        if is_bind_order_id(client_order_id) or is_bind_order_id(order_id) or is_protected_order_record(order_record):
            raise BindOrderProtectedError(
                f"Refused to cancel protected bind order id={order_id} client_order_id={client_order_id}"
            )
        if not str(client_order_id or "").strip():
            raise BindOrderProtectedError(
                f"Refused to cancel order with empty client_order_id id={order_id}"
            )
        if isinstance(order_record, dict):
            ac = str(order_record.get("asset_class") or "").strip().lower()
            if ac and ac != ASSET_CLASS:
                raise OutOfClassOrderError(f"Refused to cancel non-stock order id={order_id} asset_class={ac!r}")
            sym = str(order_record.get("symbol") or "").strip().upper()
            if sym and not is_valid_stock_symbol(sym):
                raise OutOfClassOrderError(f"Refused to cancel non-stock symbol order id={order_id} symbol={sym!r}")
        return http_json("DELETE", self._url(f"/v1/orders/{quote(order_id, safe='')}"), self.api_key)


def fetch_yahoo_snapshot(symbol: str, session_date_str: str) -> MarketSnapshot | None:
    """Fetch 1-minute regular-session OHLCV bars from Yahoo Finance (stdlib only)."""
    hosts = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
    last_err: Exception | None = None
    doc: dict[str, Any] | None = None
    for host in hosts:
        url = f"https://{host}/v8/finance/chart/{quote(symbol, safe='')}?interval=1m&range=1d"
        try:
            doc = http_json("GET", url, api_key=None, timeout=7.0)
            break
        except Exception as exc:
            last_err = exc
    if not doc:
        if last_err:
            print(f"[feed] {symbol} error: {last_err}", file=sys.stderr)
        return None

    results = (doc.get("chart") or {}).get("result") or []
    if not results or not isinstance(results[0], dict):
        return None
    res = results[0]
    meta = res.get("meta") or {}
    price = float(meta.get("regularMarketPrice") or 0.0)
    prev_close = float(meta.get("previousClose") or meta.get("chartPreviousClose") or price)
    if not (math.isfinite(price) and price > 0.0):
        return None

    bid = float(meta["regularMarketBid"]) if meta.get("regularMarketBid") else None
    ask = float(meta["regularMarketAsk"]) if meta.get("regularMarketAsk") else None
    quote_ts = float(meta["regularMarketTime"]) if meta.get("regularMarketTime") else None

    reg_period = ((meta.get("currentTradingPeriod") or {}).get("regular")) or {}
    reg_start = int(reg_period.get("start") or 0)
    reg_end = int(reg_period.get("end") or 0)
    try:
        sess_open_ts, sess_close_ts = ny_session_bounds_utc(session_date_str)
    except ValueError:
        sess_open_ts, sess_close_ts = 0, 0

    timestamps = res.get("timestamp") or []
    quote_ind = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    opens = quote_ind.get("open") or []
    highs = quote_ind.get("high") or []
    lows = quote_ind.get("low") or []
    closes = quote_ind.get("close") or []
    vols = quote_ind.get("volume") or []

    bars: list[Bar] = []
    for i, ts in enumerate(timestamps):
        if ts is None:
            continue
        ts_i = int(ts)
        if sess_open_ts and sess_close_ts and not (sess_open_ts <= ts_i <= sess_close_ts):
            continue
        if reg_start and reg_end and not (reg_start <= ts_i <= reg_end):
            continue
        c = closes[i] if i < len(closes) else None
        if c is None or not math.isfinite(float(c)) or float(c) <= 0:
            continue
        c_f = float(c)
        o_f = float(opens[i]) if (i < len(opens) and opens[i] is not None) else c_f
        h_f = float(highs[i]) if (i < len(highs) and highs[i] is not None) else c_f
        l_f = float(lows[i]) if (i < len(lows) and lows[i] is not None) else c_f
        v_f = float(vols[i]) if (i < len(vols) and vols[i] is not None) else 0.0
        bars.append(Bar(ts=ts_i, open=o_f, high=h_f, low=l_f, close=c_f, volume=v_f))

    snap = MarketSnapshot(
        symbol=symbol.upper(),
        price=price,
        previous_close=prev_close,
        bid=bid,
        ask=ask,
        spread_bps=compute_spread_bps(bid, ask, fallback_bps=ESTIMATED_SPREAD_BPS.get(symbol.upper(), 8.0)),
        quote_ts=quote_ts,
        bars=bars,
    )
    return enrich_snapshot(snap, session_date_str)


def parse_reference_prices(raw: str = "") -> dict[str, float]:
    out: dict[str, float] = {}
    text = (raw or os.environ.get("REFERENCE_PRICES", "")).strip()
    if not text:
        return out
    if text.startswith("{"):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                n = float(v)
                if math.isfinite(n) and n > 0:
                    out[str(k).strip().upper()] = n
        return out
    for pair in text.split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        n = float(v.strip())
        if k.strip() and math.isfinite(n) and n > 0:
            out[k.strip().upper()] = n
    return out


def parse_mock_prices(raw: str | None) -> dict[str, MarketSnapshot]:
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("--mock-prices must be a JSON object")
    out: dict[str, MarketSnapshot] = {}
    for sym, val in parsed.items():
        s = str(sym).strip().upper()
        if isinstance(val, (int, float)):
            px = float(val)
            out[s] = MarketSnapshot(symbol=s, price=px, previous_close=px)
        elif isinstance(val, dict):
            px = float(val.get("price") or val.get("last") or val.get("mid") or 0.0)
            prev = float(val.get("previous_close") or px)
            bid = float(val["bid"]) if val.get("bid") is not None else None
            ask = float(val["ask"]) if val.get("ask") is not None else None
            bars = [
                Bar(
                    ts=int(b.get("ts") or 0),
                    open=float(b.get("open") or b.get("close") or px),
                    high=float(b.get("high") or b.get("close") or px),
                    low=float(b.get("low") or b.get("close") or px),
                    close=float(b.get("close") or px),
                    volume=float(b.get("volume") or 0.0),
                )
                for b in (val.get("bars") or [])
                if isinstance(b, dict)
            ]
            out[s] = MarketSnapshot(
                symbol=s,
                price=px,
                previous_close=prev,
                bid=bid,
                ask=ask,
                spread_bps=compute_spread_bps(bid, ask, fallback_bps=ESTIMATED_SPREAD_BPS.get(s, 5.0)),
                bars=bars,
                or_high=float(val["or_high"]) if val.get("or_high") is not None else None,
                or_low=float(val["or_low"]) if val.get("or_low") is not None else None,
                vwap=float(val["vwap"]) if val.get("vwap") is not None else None,
                ema_fast=float(val["ema_fast"]) if val.get("ema_fast") is not None else None,
                ema_slow=float(val["ema_slow"]) if val.get("ema_slow") is not None else None,
            )
    return out


# ---------------------------------------------------------------------------
# Bot controller
# ---------------------------------------------------------------------------

class StocksBot:
    def __init__(
        self,
        config: BotConfig,
        client: PredictedClient | None = None,
        state: PersistentState | None = None,
        market_fetcher: Callable[[str, str], MarketSnapshot | None] | None = None,
        mock_snapshots: dict[str, MarketSnapshot] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.state = state if state is not None else load_state(config.state_file)
        self.market_fetcher = market_fetcher or fetch_yahoo_snapshot
        self.mock_snapshots = mock_snapshots or {}
        self.instruments_cache: dict[str, dict[str, Any]] = {}
        self._instruments_fetched_ts: float = 0.0
        self._instruments_phase: str = ""
        self._seq_synced = False

    def _log(self, msg: str, now_utc: datetime | None = None) -> None:
        ts = (now_utc or datetime.now(timezone.utc)).isoformat()
        print(f"[{ts}] {msg}")

    def _save(self) -> None:
        if not self.config.dry_run:
            save_state_atomic(self.config.state_file, self.state)

    def _next_client_order_id(self) -> str:
        self.state.seq += 1
        return format_client_order_id(self.config.commit8, self.state.seq)

    def _sync_seq_from_venue(self) -> None:
        if self._seq_synced or self.client is None:
            return
        self._seq_synced = True
        try:
            recent = self.client.get_orders(status="all", limit=200)
        except Exception as exc:
            self._log(f"warn: unable to sync seq from /v1/orders: {exc}")
            return
        max_n = self.state.seq
        prefix_commit = self.config.commit8.lower()
        for o in recent:
            coid = str(o.get("client_order_id") or "").strip().lower()
            m = TAGGED_ORDER_RE.match(coid)
            if m and m.group(1) == prefix_commit:
                max_n = max(max_n, int(m.group(2)))
        if max_n > self.state.seq:
            self.state.seq = max_n
            self._log(f"recovered monotonic order seq={self.state.seq} from venue history")
        epoch_floor = int(time.time())
        if self.state.seq < epoch_floor:
            self.state.seq = epoch_floor
            self._log(f"floored monotonic order seq={self.state.seq} to epoch seconds")

    def _refresh_fills_count(self) -> int:
        if self.client is None:
            return self.state.local_order_fills
        try:
            fills = self.client.get_fills(limit=200)
            stock_fills = [f for f in fills if str(f.get("asset_class") or "").lower() == ASSET_CLASS]
            self.state.window_fills_authoritative = len(stock_fills)
            return self.state.window_fills_authoritative
        except Exception as exc:
            self._log(f"warn: unable to fetch /v1/fills: {exc}")
            return max(self.state.window_fills_authoritative, self.state.local_order_fills)

    def _ensure_instruments(self, now_utc: datetime, phase: str = "") -> None:
        if self.config.skip_instrument_check or self.client is None:
            return
        now_ts = now_utc.timestamp()
        cache_empty = not self.instruments_cache
        phase_changed_into_session = (
            phase in (PHASE_OPENING_RANGE, PHASE_ACTIVE)
            and self._instruments_phase != phase
        )
        ttl_expired = (now_ts - self._instruments_fetched_ts) >= DEFAULT_INSTRUMENTS_TTL_SEC
        has_untradable_in_active = (
            phase == PHASE_ACTIVE
            and any(inst.get("tradable") is False for inst in self.instruments_cache.values())
            and (now_ts - self._instruments_fetched_ts) >= DEFAULT_INSTRUMENTS_MIN_REFRESH_GAP_SEC
        )
        if not (cache_empty or phase_changed_into_session or ttl_expired or has_untradable_in_active):
            return

        if cache_empty or phase_changed_into_session or ttl_expired:
            target_syms = list(self.config.symbols)
        else:
            target_syms = [
                sym for sym, inst in self.instruments_cache.items()
                if inst.get("tradable") is False
            ]

        for sym in target_syms:
            if not is_valid_stock_symbol(sym):
                continue
            try:
                inst = self.client.get_instrument(sym)
                if not isinstance(inst, dict):
                    continue
                if str(inst.get("asset_class") or "").lower() != ASSET_CLASS:
                    self._log(f"skip {sym}: non-stock asset_class={inst.get('asset_class')!r}", now_utc)
                    continue
                self.instruments_cache[sym] = inst
                if inst.get("close_only") is True or str(inst.get("status") or "active").lower() != "active":
                    self.state.close_only_symbols[sym] = "instrument_metadata"
            except ApiError as exc:
                self._log(f"warn: instrument lookup {sym} failed: {exc}", now_utc)
            except Exception as exc:
                self._log(f"warn: instrument lookup {sym} error: {exc}", now_utc)
        self._instruments_fetched_ts = now_ts
        self._instruments_phase = phase

    def _check_venue_stock_session(self) -> tuple[bool, datetime | None]:
        """Return (can_trade_regular_stock_now, next_close_utc)."""
        if self.client is None:
            return True, None
        try:
            clk = self.client.get_clock()
        except Exception as exc:
            self._log(f"warn: /v1/clock unavailable ({exc}); relying on UTC schedule")
            return True, None
        for cls_info in clk.get("classes") or []:
            if str(cls_info.get("asset_class") or "").lower() == ASSET_CLASS:
                is_open = bool(cls_info.get("open"))
                session = str(cls_info.get("session") or "").lower()
                takes_mkt = bool(cls_info.get("takes_market_orders"))
                next_close = parse_iso_utc(cls_info.get("next_close"))
                return (is_open and session == "regular" and takes_mkt), next_close
        return True, None

    def _fetch_snapshot(self, sym: str, session_date_str: str) -> MarketSnapshot | None:
        if sym in self.mock_snapshots:
            return enrich_snapshot(self.mock_snapshots[sym], session_date_str, self.state.opening_ranges.get(sym))
        if self.config.price_feed_url:
            url = (
                self.config.price_feed_url.replace("{symbol}", quote(sym, safe=""))
                if "{symbol}" in self.config.price_feed_url
                else self.config.price_feed_url
            )
            doc = http_json("GET", url, api_key=None, timeout=8.0)
            raw_px = doc.get(sym) or doc.get("mid") or doc.get("last") or doc.get("price") or doc.get("bid")
            if raw_px is not None:
                px = float(raw_px)
                if math.isfinite(px) and px > 0:
                    bid = float(doc["bid"]) if doc.get("bid") else None
                    ask = float(doc["ask"]) if doc.get("ask") else None
                    snap = MarketSnapshot(
                        symbol=sym,
                        price=px,
                        previous_close=px,
                        bid=bid,
                        ask=ask,
                        spread_bps=compute_spread_bps(bid, ask, fallback_bps=ESTIMATED_SPREAD_BPS.get(sym, 5.0)),
                    )
                    return enrich_snapshot(snap, session_date_str, self.state.opening_ranges.get(sym))
        if sym in self.config.reference_prices:
            px = self.config.reference_prices[sym]
            return enrich_snapshot(
                MarketSnapshot(symbol=sym, price=px, previous_close=px),
                session_date_str,
                self.state.opening_ranges.get(sym),
            )
        if self.config.reference_price is not None:
            px = self.config.reference_price
            return enrich_snapshot(
                MarketSnapshot(symbol=sym, price=px, previous_close=px),
                session_date_str,
                self.state.opening_ranges.get(sym),
            )
        return self.market_fetcher(sym, session_date_str)

    def _is_snapshot_fresh_for_session(self, snap: MarketSnapshot, now_ts: float, session_date_str: str) -> bool:
        """Verify quote_ts (when present) belongs to today's regular session and is fresh."""
        if snap.quote_ts is None:
            return True
        try:
            open_ts, _close_ts = ny_session_bounds_utc(session_date_str)
            if snap.quote_ts < open_ts:
                return False
        except ValueError:
            pass
        return (now_ts - snap.quote_ts) <= DEFAULT_STALE_QUOTE_SEC

    def _update_opening_range_cache(
        self,
        snapshots: dict[str, MarketSnapshot],
        now_ts: float,
        session_date_str: str,
    ) -> None:
        for sym, snap in snapshots.items():
            if snap.price <= 0:
                continue
            # Never poison opening_ranges with stale or prior-session quotes/bars
            if not self._is_snapshot_fresh_for_session(snap, now_ts, session_date_str):
                continue
            if not snap.bars and snap.quote_ts is None:
                continue
            if snap.or_high is None or snap.or_low is None or snap.or_high <= 0 or snap.or_low <= 0:
                if not snap.bars:
                    continue
            hi_cand = snap.or_high or snap.price
            lo_cand = snap.or_low or snap.price
            entry = self.state.opening_ranges.get(sym)
            if not isinstance(entry, dict) or entry.get("session_date") != session_date_str:
                entry = {
                    "session_date": session_date_str,
                    "or_high": hi_cand,
                    "or_low": lo_cand,
                    "day_open": snap.day_open or snap.price,
                }
                self.state.opening_ranges[sym] = entry
            if hi_cand > float(entry.get("or_high") or 0.0):
                entry["or_high"] = hi_cand
            cur_lo = float(entry.get("or_low") or 0.0)
            if lo_cand > 0 and (cur_lo <= 0.0 or lo_cand < cur_lo):
                entry["or_low"] = lo_cand
            if snap.vwap:
                entry["vwap"] = snap.vwap
            snap.or_high = float(entry["or_high"])
            snap.or_low = float(entry["or_low"])

    def _reconcile_pending_exits(self, positions: dict[str, PositionInfo], now_ts: float) -> bool:
        """Clear pending_exits when flat or order finished; return open_orders_ok (fail closed on error)."""
        open_by_coid: dict[str, dict[str, Any]] = {}
        open_orders_ok = True
        if self.client is not None:
            try:
                for o in self.client.get_orders(status="open", limit=200):
                    coid = str(o.get("client_order_id") or "")
                    if coid:
                        open_by_coid[coid] = o
            except Exception as exc:
                open_orders_ok = False
                self._log(f"warn: unable to reconcile open orders (fail-closed): {exc}")

        for sym in list(self.state.pending_exits.keys()):
            pos = positions.get(sym)
            if pos is None or abs(pos.qty) < 1e-6:
                self.state.pending_exits.pop(sym, None)
                self.state.entry_meta.pop(sym, None)
                self.state.close_failed_symbols.pop(sym, None)
                self.state.cooldowns[sym] = now_ts + DEFAULT_COOLDOWN_SEC
                continue
            if not open_orders_ok:
                # Fail closed: keep pending_exit latch until open orders can be checked
                continue
            info = self.state.pending_exits[sym]
            coid = str(info.get("client_order_id") or "")
            submitted_at = float(info.get("submitted_at") or 0.0)
            age = now_ts - submitted_at
            if coid not in open_by_coid and age >= DEFAULT_PENDING_EXIT_TTL_SEC:
                # Order is no longer open and position is still held -> allow retry & flag close_failed
                self.state.pending_exits.pop(sym, None)
                self.state.close_failed_symbols[sym] = f"exit_expired_or_unfilled:{coid}"
                self._log(f"WARN close_failed latched for {sym} (position still {pos.qty} after {age:.0f}s)")
        for sym in list(self.state.close_failed_symbols.keys()):
            pos = positions.get(sym)
            if pos is None or abs(pos.qty) < 1e-6:
                self.state.close_failed_symbols.pop(sym, None)
        return open_orders_ok

    def _cancel_non_bind_open_orders(self, now_utc: datetime) -> int:
        """Cancel all open resting stock orders EXCEPT protected mf1: bind orders."""
        if self.client is None or self.config.dry_run:
            return 0
        cancelled = 0
        try:
            open_orders = self.client.get_orders(status="open", limit=200)
        except Exception as exc:
            self._log(f"warn: unable to list open orders for cancel: {exc}", now_utc)
            return 0

        for o in open_orders:
            coid = str(o.get("client_order_id") or "")
            oid = str(o.get("id") or "")
            ac = str(o.get("asset_class") or "").lower()
            sym = str(o.get("symbol") or "").strip().upper()
            if is_protected_order_record(o):
                # HARD INVARIANT: never cancel mf1: bind order!
                continue
            if not coid.strip() or ac != ASSET_CLASS or not coid.lower().startswith("mf1."):
                continue
            if sym and not is_valid_stock_symbol(sym):
                continue
            if not oid:
                continue
            try:
                self.client.cancel_order(oid, coid, order_record=o)
                cancelled += 1
                self._log(f"cancelled open stock order id={oid} coid={coid}", now_utc)
            except (BindOrderProtectedError, OutOfClassOrderError):
                continue
            except ApiError as exc:
                if exc.status != 409:
                    self._log(f"warn: cancel {oid} failed: {exc}", now_utc)
        return cancelled

    def _submit_close_position(self, pos: PositionInfo, reason: str, now_utc: datetime) -> bool:
        """Close an open stock position using position_effect='close'."""
        sym = pos.symbol
        if sym in self.state.pending_exits:
            return False
        if pos.asset_class != ASSET_CLASS or not is_valid_stock_symbol(sym):
            self._log(f"REFUSED close on non-stock position {sym} class={pos.asset_class}", now_utc)
            return False

        close_side = "sell" if pos.qty > 0 else "buy"
        qty_str = format_close_qty(pos.qty)
        # Per OpenAPI docs: if holding worth < $0.01, send qty="0" with position_effect="close"
        est_val = abs(pos.market_value) if pos.market_value else (abs(pos.qty) * (pos.mark_price or pos.avg_cost or 0.0))
        if est_val > 0 and est_val < 0.01:
            qty_str = "0"

        coid = self._next_client_order_id()
        order_request: dict[str, Any] = {
            "client_order_id": coid,
            "symbol": sym,
            "asset_class": ASSET_CLASS,
            "side": close_side,
            "type": "market",
            "qty": qty_str,
            "position_effect": "close",
            "time_in_force": TIME_IN_FORCE,
            "extended_hours": False,
        }
        assert_stock_order(order_request, self.instruments_cache.get(sym))
        # Persist incremented monotonic seq atomically BEFORE POST /v1/orders
        self._save()

        if self.config.dry_run or self.client is None:
            self._log(f"DRY-RUN CLOSE {close_side} {qty_str} {sym} coid={coid} reason={reason}", now_utc)
            self.state.local_order_fills += 1
            return True

        try:
            accepted = self.client.place_order(order_request, self.instruments_cache.get(sym))
            order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
            receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
            oid = str(receipt.get("order_id") or order.get("id") or "")
            self.state.pending_exits[sym] = {
                "client_order_id": coid,
                "order_id": oid,
                "side": close_side,
                "qty": qty_str,
                "submitted_at": now_utc.timestamp(),
                "reason": reason,
            }
            self.state.orders_accepted_count += 1
            self.state.local_order_fills += 1
            self._log(f"CLOSE {close_side} {qty_str} {sym} coid={coid} oid={oid} reason={reason}", now_utc)
            self._save()
            return True
        except ApiError as exc:
            if is_session_closed_error(exc):
                self._log(f"CLOSE deferred (session_closed) {sym}: {exc.message if hasattr(exc, 'message') else exc}", now_utc)
                return False
            self.state.close_failed_symbols[sym] = f"http_{exc.status}:{exc.reason or exc.code}"
            self._log(f"ERROR close_failed {sym}: {exc}", now_utc)
            self._save()
            return False
        except Exception as exc:
            self.state.close_failed_symbols[sym] = str(exc)[:120]
            self._log(f"ERROR close_failed {sym}: {exc}", now_utc)
            self._save()
            return False

    def _submit_entry(self, cand: SignalCandidate, shares: int, now_utc: datetime) -> bool:
        if shares < 1:
            return False
        sym = cand.symbol
        inst = self.instruments_cache.get(sym)
        coid = self._next_client_order_id()
        order_request: dict[str, Any] = {
            "client_order_id": coid,
            "symbol": sym,
            "asset_class": ASSET_CLASS,
            "side": cand.side,
            "type": "market",
            "qty": str(int(shares)),
            "position_effect": "open",
            "time_in_force": TIME_IN_FORCE,
            "extended_hours": False,
        }
        assert_stock_order(order_request, inst)
        # Persist incremented monotonic seq atomically BEFORE POST /v1/orders
        self._save()

        if self.config.dry_run or self.client is None:
            self._log(
                f"DRY-RUN ENTRY {cand.side} {shares} {sym} @~{cand.price:.2f} "
                f"(${shares * cand.price:,.0f}) engine={cand.engine} score={cand.score:.1f} "
                f"coid={coid} ({cand.reason})",
                now_utc,
            )
            self.state.local_order_fills += 1
            return True

        try:
            accepted = self.client.place_order(order_request, inst)
            order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
            receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
            oid = str(receipt.get("order_id") or order.get("id") or "")
            self.state.entry_meta[sym] = {
                "side": cand.side,
                "engine": cand.engine,
                "entry_price": cand.price,
                "best_price": cand.price,
                "stop_pct": cand.stop_pct,
                "opened_at": now_utc.timestamp(),
                "client_order_id": coid,
                "order_id": oid,
                "reason": cand.reason,
            }
            self.state.orders_accepted_count += 1
            self.state.local_order_fills += 1
            self._log(
                f"ENTRY {cand.side} {shares} {sym} @~{cand.price:.2f} "
                f"engine={cand.engine} score={cand.score:.1f} coid={coid} oid={oid} ({cand.reason})",
                now_utc,
            )
            self._save()
            return True
        except ApiError as exc:
            if is_close_only_error(exc):
                self.state.close_only_symbols[sym] = f"http_422:{exc.reason or exc.code or 'close_only'}"
                self._log(f"PERSISTED close_only {sym}: {exc}", now_utc)
                self._save()
                return False
            self._log(f"ENTRY rejected {sym}: {exc}", now_utc)
            self.state.cooldowns[sym] = now_utc.timestamp() + 120.0
            self._save()
            return False
        except Exception as exc:
            self._log(f"ENTRY error {sym}: {exc}", now_utc)
            return False

    def _flatten_all(self, positions: dict[str, PositionInfo], reason: str, now_utc: datetime) -> int:
        self._cancel_non_bind_open_orders(now_utc)
        closed = 0
        for sym, pos in sorted(positions.items()):
            if abs(pos.qty) < 1e-6 or pos.asset_class != ASSET_CLASS:
                continue
            if self._submit_close_position(pos, reason, now_utc):
                closed += 1
        return closed

    def _maybe_run_fill_scalp(
        self,
        equity: float,
        buying_power: float,
        gross_exposure: float,
        positions: dict[str, PositionInfo],
        snapshots: dict[str, MarketSnapshot],
        fills_count: int,
        now_utc: datetime,
        session_date_str: str = "",
    ) -> bool:
        """Execute a tiny tight-spread scalp only when needed to clear min_fills >= 12."""
        if fills_count >= self.config.min_fills_target:
            return False
        if self.state.close_failed_symbols:
            return False
        if positions:
            return False
        now_ts = now_utc.timestamp()
        sd = session_date_str or self.config.session_date or now_utc.date().isoformat()
        if (now_ts - self.state.last_fill_scalp_ts) < DEFAULT_FILL_SCALP_INTERVAL_SEC:
            return False

        # Pick tightest-spread liquid stock available with fresh today-session quote
        best_sym: str | None = None
        best_spread = 999.0
        for sym in ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN"):
            if sym in self.state.close_only_symbols or sym in self.state.pending_exits:
                continue
            snap = snapshots.get(sym)
            if not snap or snap.price <= 0:
                continue
            if not self._is_snapshot_fresh_for_session(snap, now_ts, sd):
                continue
            inst = self.instruments_cache.get(sym)
            if inst is not None and (inst.get("close_only") is True or inst.get("tradable") is False):
                continue
            sp = snap.spread_bps if snap.spread_bps is not None else 999.0
            if sp <= min(10.0, self.config.max_spread_bps) and sp < best_spread:
                best_spread = sp
                best_sym = sym

        if not best_sym:
            return False
        snap = snapshots[best_sym]
        side = "buy"
        if snap.vwap and snap.price < snap.vwap and self.config.allow_short:
            inst = self.instruments_cache.get(best_sym)
            if inst is None or (inst.get("shortable") is True and inst.get("easy_to_borrow") is True):
                side = "sell"

        cand = SignalCandidate(
            symbol=best_sym,
            side=side,
            engine="FILL_SCALP",
            score=1.0,
            price=snap.price,
            stop_pct=DEFAULT_SCALP_STOP_PCT,
            spread_bps=best_spread,
            reason=f"fill_assurance fills={fills_count}/{self.config.min_fills_target}",
        )
        notional = compute_entry_notional(cand, equity, gross_exposure, buying_power, self.config)
        inst = self.instruments_cache.get(best_sym)
        shares = round_entry_shares(
            notional,
            snap.price,
            min_qty=float(inst.get("min_qty") or 1.0) if inst else 1.0,
            qty_increment=float(inst.get("qty_increment") or 1.0) if inst else 1.0,
        )
        if shares < 1:
            return False
        ok = self._submit_entry(cand, shares, now_utc)
        if ok:
            self.state.last_fill_scalp_ts = now_ts
            self._save()
        return ok

    def run_cycle(self, now_utc: datetime | None = None) -> dict[str, Any]:
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_ts = now.timestamp()
        session_date_str = self.config.session_date or now.date().isoformat()

        # Sync monotonic seq once on startup in live mode
        if not self.config.dry_run:
            self._sync_seq_from_venue()

        # Account & positions snapshot (synthetic $100k when dry-run with no client)
        if self.client is not None:
            account = self.client.get_account()
            equity = float(account.get("equity") or 0.0)
            buying_power = float(account.get("buying_power") or equity)
            pos_list = self.client.get_positions()
        else:
            equity = self.state.last_equity or 100_000.0
            buying_power = equity
            pos_list = []

        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError(f"Non-positive or invalid account equity: {equity}")

        # Initialize session tracking on new session date
        if self.state.session_date != session_date_str or self.state.session_start_equity <= 0.0:
            self.state.session_date = session_date_str
            self.state.session_start_equity = equity
            self.state.peak_equity = equity
            self.state.profit_banked = False
            self.state.profit_banked_reason = ""
            self.state.kill_switch = False
            self.state.kill_switch_reason = ""
            self.state.opening_ranges = {}
            self.state.invalidation_streaks = {}
        self.state.last_equity = equity
        if equity > self.state.peak_equity:
            self.state.peak_equity = equity

        positions: dict[str, PositionInfo] = {
            p.symbol: p for p in pos_list if abs(p.qty) > 1e-9 and p.asset_class == ASSET_CLASS
        }
        gross_exposure = sum(abs(p.market_value or (p.qty * (p.mark_price or p.avg_cost or 0.0))) for p in positions.values())
        session_ret = (equity - self.state.session_start_equity) / self.state.session_start_equity
        peak_ret = (self.state.peak_equity - self.state.session_start_equity) / self.state.session_start_equity

        # Check venue clock & determine phase
        venue_open = True
        next_close: datetime | None = None
        if not self.config.dry_run and self.client is not None:
            venue_open, next_close = self._check_venue_stock_session()
        phase = classify_session_phase(now, session_close_override=next_close)
        self.state.last_phase = phase

        # Reconcile pending exits (fail closed if open orders query fails)
        open_orders_ok = self._reconcile_pending_exits(positions, now_ts)
        fills_count = self._refresh_fills_count()

        summary: dict[str, Any] = {
            "time": now.isoformat(),
            "phase": phase,
            "venue_open": venue_open,
            "open_orders_ok": open_orders_ok,
            "equity": round(equity, 2),
            "session_ret_pct": round(session_ret * 100.0, 4),
            "positions": len(positions),
            "fills": fills_count,
            "profit_banked": self.state.profit_banked,
            "kill_switch": self.state.kill_switch,
            "close_failed": list(self.state.close_failed_symbols.keys()),
            "close_only": list(self.state.close_only_symbols.keys()),
            "actions": [],
        }

        # Ensure instruments metadata loaded & refreshed on phase transition / TTL / active untradable
        self._ensure_instruments(now, phase=phase)

        # --- PRE-OPEN / CLOSED: warm up only, zero orders ---
        if phase in (PHASE_PRE_OPEN, PHASE_CLOSED):
            self._log(
                f"phase={phase} equity=${equity:,.2f} ret={session_ret * 100:+.2f}% "
                f"instruments={len(self.instruments_cache)} fills={fills_count} (no orders)",
                now,
            )
            self._save()
            return summary

        # --- POST-CLOSE: idle unless an unexpected stock position remains open and venue allows close ---
        if phase == PHASE_POST_CLOSE:
            if positions and venue_open:
                n = self._flatten_all(positions, "post_close_cleanup", now)
                summary["actions"].append(f"post_close_flatten:{n}")
            else:
                self._log(
                    f"phase={phase} equity=${equity:,.2f} ret={session_ret * 100:+.2f}% "
                    f"positions={len(positions)} fills={fills_count} banked={self.state.profit_banked}",
                    now,
                )
            self._save()
            return summary

        # --- FLATTEN WINDOW (20:30Z-20:55Z): cancel non-mf1: orders and close all stock positions ---
        if phase == PHASE_FLATTEN:
            n = self._flatten_all(positions, "session_flatten_window", now)
            summary["actions"].append(f"flatten:{n}")
            self._log(
                f"phase={phase} FLATTEN equity=${equity:,.2f} ret={session_ret * 100:+.2f}% "
                f"open={len(positions)} submitted_closes={n} fills={fills_count}",
                now,
            )
            self._save()
            return summary

        # --- HARD DAILY DRAWDOWN KILL-SWITCH (-2.0%) ---
        if not self.state.kill_switch and session_ret <= -self.config.dd_kill_pct:
            self.state.kill_switch = True
            self.state.kill_switch_reason = f"drawdown_kill ret={session_ret:.4f}"
            self._log(f"KILL SWITCH TRIGGERED: {self.state.kill_switch_reason}", now)
        if self.state.kill_switch:
            if positions:
                n = self._flatten_all(positions, "kill_switch", now)
                summary["actions"].append(f"kill_flatten:{n}")
            summary["kill_switch"] = True
            self._save()
            return summary

        # --- HARD PROFIT-BANK MODE (+4.0% equity) & PROFIT-PROTECT RATCHET ---
        newly_banked = False
        if not self.state.profit_banked:
            if session_ret >= self.config.profit_bank_pct:
                self.state.profit_banked = True
                self.state.profit_banked_reason = f"profit_bank_target ret={session_ret:.4f}"
                newly_banked = True
                self._log(f"PROFIT BANKED: equity=${equity:,.2f} ({session_ret * 100:+.2f}%)", now)
            elif peak_ret >= self.config.profit_protect_activate and session_ret <= self.config.profit_protect_floor:
                self.state.profit_banked = True
                self.state.profit_banked_reason = f"profit_protect_floor peak={peak_ret:.4f} ret={session_ret:.4f}"
                newly_banked = True
                self._log(f"PROFIT PROTECT LOCKED: equity=${equity:,.2f} ({session_ret * 100:+.2f}%)", now)
        if newly_banked and venue_open:
            self._cancel_non_bind_open_orders(now)

        # Fetch market snapshots
        snapshots: dict[str, MarketSnapshot] = {}
        for sym in self.config.symbols:
            snap = self._fetch_snapshot(sym, session_date_str)
            if snap is not None:
                snapshots[sym] = snap

        # During OPENING_RANGE, accumulate opening range highs/lows (fresh today-only quotes/bars)
        if phase == PHASE_OPENING_RANGE:
            self._update_opening_range_cache(snapshots, now_ts, session_date_str)

        # Fail closed when GET /v1/orders?status=open failed: no new opens & no duplicate closes
        if not open_orders_ok:
            self._log(
                f"phase={phase} fail-closed: open orders unavailable; skipping new opens and duplicate closes",
                now,
            )
            self._save()
            return summary

        # Retry any previously close_failed symbols first (and block ALL new opens below)
        close_failed_active = bool(self.state.close_failed_symbols)
        if close_failed_active:
            for sym in list(self.state.close_failed_symbols.keys()):
                pos = positions.get(sym)
                if pos is None or abs(pos.qty) < 1e-6:
                    self.state.close_failed_symbols.pop(sym, None)
                    continue
                if venue_open:
                    self._submit_close_position(pos, "retry_close_failed", now)
                    summary["actions"].append(f"retry_close:{sym}")
            close_failed_active = bool(self.state.close_failed_symbols)

        # --- Evaluate exits on all open positions (even while close_failed blocks new opens) ---
        for sym, pos in sorted(positions.items()):
            if sym in self.state.pending_exits:
                continue
            snap = snapshots.get(sym)
            meta = self.state.entry_meta.setdefault(sym, {
                "side": "buy" if pos.qty > 0 else "sell",
                "engine": "ORB_RS",
                "entry_price": pos.avg_cost or pos.mark_price or 0.0,
                "best_price": pos.avg_cost or pos.mark_price or 0.0,
                "stop_pct": stop_pct_for(sym, "ORB_RS"),
                "opened_at": now_ts,
            })
            reason = evaluate_exit_reason(pos, snap, meta, now_ts)
            # Signal invalidation exit for ORB_RS (2 consecutive ticks back through VWAP & OR midpoint)
            if reason is None and meta.get("engine") == "ORB_RS" and snap and snap.vwap and snap.or_high and snap.or_low:
                or_mid = 0.5 * (snap.or_high + snap.or_low)
                invalidated = (
                    (pos.qty > 0 and snap.price < snap.vwap and snap.price < or_mid)
                    or (pos.qty < 0 and snap.price > snap.vwap and snap.price > or_mid)
                )
                if invalidated:
                    streak = self.state.invalidation_streaks.get(sym, 0) + 1
                    self.state.invalidation_streaks[sym] = streak
                    if streak >= 2:
                        reason = f"orb_invalidation streak={streak}"
                else:
                    self.state.invalidation_streaks.pop(sym, None)
            if reason is None and self.state.profit_banked:
                reason = self.state.profit_banked_reason or "profit_banked"
            if reason and venue_open:
                if self._submit_close_position(pos, reason, now):
                    self.state.invalidation_streaks.pop(sym, None)
                    summary["actions"].append(f"close:{sym}:{reason}")

        # Hard open-block whenever close_failed is active
        if close_failed_active:
            summary["close_failed"] = list(self.state.close_failed_symbols.keys())
            self._save()
            return summary

        # --- Profit-banked handling (flatten + optional tiny fill-assurance scalps if < min_fills) ---
        if self.state.profit_banked:
            if not positions and phase == PHASE_ACTIVE and venue_open and fills_count < self.config.min_fills_target:
                if self._maybe_run_fill_scalp(
                    equity, buying_power, gross_exposure, positions, snapshots, fills_count, now, session_date_str
                ):
                    summary["actions"].append("fill_assurance_scalp")
            summary["profit_banked"] = True
            self._save()
            return summary

        # --- OPENING_RANGE: observe only (zero new entries) ---
        if phase == PHASE_OPENING_RANGE:
            self._log(
                f"phase={phase} OR-build equity=${equity:,.2f} snaps={len(snapshots)} "
                f"positions={len(positions)} fills={fills_count}",
                now,
            )
            self._save()
            return summary

        # --- ACTIVE: enter ranked signals if venue open & capacity available ---
        if not venue_open:
            self._log(f"phase={phase} venue stock session not regular/open; holding", now)
            self._save()
            return summary

        # Fill-assurance check late in session if under MIN_FILLS_TARGET
        if now.time() >= DEFAULT_FILL_ASSURANCE_UTC and fills_count < self.config.min_fills_target and not positions:
            if self._maybe_run_fill_scalp(
                equity, buying_power, gross_exposure, positions, snapshots, fills_count, now, session_date_str
            ):
                summary["actions"].append("late_fill_assurance_scalp")
                self._save()
                return summary

        occupied = set(positions.keys()) | set(self.state.pending_exits.keys())
        open_slots = max(0, self.config.max_concurrent - len(occupied))
        if open_slots <= 0:
            self._log(
                f"phase={phase} equity=${equity:,.2f} ret={session_ret * 100:+.2f}% "
                f"positions={len(positions)}/{self.config.max_concurrent} fills={fills_count}",
                now,
            )
            self._save()
            return summary

        candidates = evaluate_entry_candidates(
            snapshots=snapshots,
            positions=positions,
            instruments=self.instruments_cache,
            state=self.state,
            config=self.config,
            now_ts=now_ts,
            session_date_str=session_date_str,
        )
        entries_done = 0
        for cand in candidates:
            if entries_done >= open_slots:
                break
            notional = compute_entry_notional(cand, equity, gross_exposure, buying_power, self.config)
            inst = self.instruments_cache.get(cand.symbol)
            shares = round_entry_shares(
                notional,
                cand.price,
                min_qty=float(inst.get("min_qty") or 1.0) if inst else 1.0,
                qty_increment=float(inst.get("qty_increment") or 1.0) if inst else 1.0,
            )
            if shares < 1:
                continue
            if self._submit_entry(cand, shares, now):
                actual_notional = shares * cand.price
                gross_exposure += actual_notional
                buying_power = max(0.0, buying_power - actual_notional)
                entries_done += 1
                summary["actions"].append(f"entry:{cand.side}:{shares}:{cand.symbol}:{cand.engine}")

        self._log(
            f"phase={phase} equity=${equity:,.2f} ret={session_ret * 100:+.2f}% "
            f"snaps={len(snapshots)} cands={len(candidates)} entries={entries_done} "
            f"positions={len(positions)} fills={fills_count}",
            now,
        )
        self._save()
        return summary


# ---------------------------------------------------------------------------
# CLI & main entrypoint
# ---------------------------------------------------------------------------

def build_config_from_env(args: argparse.Namespace) -> BotConfig:
    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        raise RuntimeError("Missing required environment variable: CT_API_KEY")

    raw_commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not raw_commit8 and args.dry_run:
        raw_commit8 = "deadbeef"
    if not COMMIT8_RE.match(raw_commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters from your submitted commit SHA")

    state_file_str = args.state_file or os.environ.get("STATE_FILE", ".bot_state.json").strip() or ".bot_state.json"
    raw_syms = os.environ.get("TRADE_SYMBOLS", "").strip()
    symbols = [s.strip().upper() for s in raw_syms.split(",") if s.strip()] if raw_syms else list(DEFAULT_SYMBOLS)
    symbols = [s for s in symbols if is_valid_stock_symbol(s)]
    if not symbols:
        raise RuntimeError("TRADE_SYMBOLS contains no valid US equity symbols")

    max_pos_frac = min(DEFAULT_MAX_POS_FRAC, max(0.01, float(os.environ.get("MAX_POSITION_FRAC", str(DEFAULT_MAX_POS_FRAC)))))
    max_gross_frac = min(0.98, max(0.05, float(os.environ.get("MAX_GROSS_FRAC", str(DEFAULT_MAX_GROSS_FRAC)))))
    max_concurrent = max(1, min(10, int(os.environ.get("MAX_CONCURRENT_POSITIONS", str(DEFAULT_MAX_CONCURRENT)))))
    profit_bank_pct = max(0.005, float(os.environ.get("PROFIT_BANK_PCT", str(DEFAULT_PROFIT_BANK_PCT))))
    dd_kill_pct = max(0.005, min(0.20, float(os.environ.get("DAILY_DRAWDOWN_KILL_PCT", str(DEFAULT_DD_KILL_PCT)))))
    min_fills_target = max(10, int(os.environ.get("MIN_FILLS_TARGET", str(DEFAULT_MIN_FILLS_TARGET))))
    max_spread_bps = max(1.0, float(os.environ.get("MAX_SPREAD_BPS", str(DEFAULT_MAX_SPREAD_BPS))))
    poll_sec = max(5, int(os.environ.get("POLL_INTERVAL_SEC", "30")))
    allow_short = os.environ.get("ALLOW_SHORT", "1").strip() not in ("0", "false", "False", "no")

    ref_single_raw = os.environ.get("REFERENCE_PRICE", "").strip()
    ref_single = float(ref_single_raw) if ref_single_raw else None
    if ref_single is not None and (not math.isfinite(ref_single) or ref_single <= 0.0):
        raise RuntimeError("REFERENCE_PRICE must be a positive number")

    return BotConfig(
        base_url=base_url,
        api_key=api_key,
        commit8=raw_commit8,
        state_file=Path(state_file_str),
        symbols=symbols,
        poll_interval_sec=poll_sec,
        max_pos_frac=max_pos_frac,
        max_gross_frac=max_gross_frac,
        max_concurrent=max_concurrent,
        profit_bank_pct=profit_bank_pct,
        dd_kill_pct=dd_kill_pct,
        min_fills_target=min_fills_target,
        max_spread_bps=max_spread_bps,
        allow_short=allow_short,
        price_feed_url=os.environ.get("PRICE_FEED_URL", "").strip(),
        reference_prices=parse_reference_prices(),
        reference_price=ref_single,
        session_date=os.environ.get("SESSION_DATE", "").strip(),
        dry_run=bool(args.dry_run),
        run_once=bool(args.once or os.environ.get("ONCE", "") == "1"),
        skip_instrument_check=bool(args.skip_instrument_check or (args.dry_run and not api_key)),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="predicted-stocks-week-01 live US equities bot")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without placing or cancelling live orders")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--state-file", default="", help="Override STATE_FILE path")
    parser.add_argument("--now", default="", help="Override current UTC time (ISO-8601)")
    parser.add_argument("--mock-prices", default="", help="JSON map of mock quotes/bars for dry-run")
    parser.add_argument("--skip-instrument-check", action="store_true", help="Skip /v1/instruments calls")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Ignore SIGHUP so closing an interactive shell does not kill the live bot
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    args = parse_args(argv)
    config = build_config_from_env(args)
    client = PredictedClient(config.base_url, config.api_key) if config.api_key else None
    mock_snaps = parse_mock_prices(args.mock_prices)
    now_override = parse_iso_utc(args.now) if args.now else None

    bot = StocksBot(config=config, client=client, mock_snapshots=mock_snaps)
    print(
        f"Starting predicted-stocks-week-01 bot "
        f"(mode={'dry-run' if config.dry_run else 'live'}, asset_class={ASSET_CLASS}, "
        f"tif={TIME_IN_FORCE}, symbols={len(config.symbols)}, commit8={config.commit8}, "
        f"max_pos={config.max_pos_frac:.2f}, max_gross={config.max_gross_frac:.2f}, "
        f"profit_bank=+{config.profit_bank_pct * 100:.1f}%, dd_kill=-{config.dd_kill_pct * 100:.1f}%, "
        f"min_fills={config.min_fills_target}, state={config.state_file})"
    )

    while True:
        try:
            summary = bot.run_cycle(now_utc=now_override)
            if config.dry_run:
                print(json.dumps(summary, indent=2))
        except KeyboardInterrupt:
            print("Stopped by KeyboardInterrupt")
            break
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if config.run_once or config.dry_run:
            break
        time.sleep(config.poll_interval_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
