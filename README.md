# helios-stocks-mppm — `predicted-stocks-week-01`

[![Competition](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![Rank](https://make.fun/badge/predicted-stocks-week-01/JackyCheng-dreamer/helios-stocks-mppm/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01)
[![Reward](https://make.fun/badge/predicted-stocks-week-01/JackyCheng-dreamer/helios-stocks-mppm/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01)

Live US equities trading bot (`asset_class: "stock"`, Python 3.13 stdlib only, zero third-party dependencies) built for **predicted-stocks-week-01** (`MPPM(gamma=10)` over regular NYSE sessions).

## Architecture

- **`main.py`** — Offline sandbox entrypoint (`python3 -P -s /bot/main.py`): copies `PREDICTED.json` to `/output/PREDICTED.json` (no network, `env_secrets: false`).
- **`python/main.py`** — Live trading bot running against `https://api.predicted.gg` with `CT_API_KEY` and `RACE_COMMIT8`.
- **`python/bind.py`** — One-time bind-by-receipt helper that produced `PREDICTED.json`.
- **`python/test_bot.py`** — Unit and regression test suite (`python3.13 -m unittest discover -s python -p 'test_*.py' -v`).

## Strategy Summary

- **Universe:** 20 liquid, high-beta US equities and ETFs (`NVDA`, `TSLA`, `AMD`, `META`, `PLTR`, `COIN`, `MSTR`, `SMCI`, `AVGO`, `AAPL`, `MSFT`, `AMZN`, `SPY`, `QQQ`, `TQQQ`, `SOXL`, `MARA`, `RIOT`, `HOOD`, `NFLX`), verified dynamically via `GET /v1/instruments/{symbol}`.
- **Market Data:** Real-time 1-minute regular-session OHLCV bars from Yahoo Finance (`America/New_York` session filtering — prior-session bars are strictly excluded), plus optional `PRICE_FEED_URL` / `REFERENCE_PRICES`.
- **Session Phases (UTC, plus `/v1/clock` early-close override):**
  - `pre_open` (`< 14:30Z`): health & instrument warm-up only (zero orders).
  - `opening_range` (`14:30Z–14:40Z`): builds today's opening range & VWAP anchor (zero new entries).
  - `active` (`14:40Z–20:30Z`): ranked entries across three complementary engines:
    1. `ORB_RS` — 10-minute opening-range breakout/breakdown aligned with VWAP, `EMA(5)/EMA(15)`, relative strength vs `SPY`/`QQQ`, and relative volume (long & verified `shortable + easy_to_borrow` short).
    2. `PULLBACK` — intraday trend pullback/bounce re-entry toward VWAP.
    3. `VWAP_REV` — liquid-anchor exhaustion mean-reversion scalp.
  - `flatten` (`20:30Z–20:55Z`): cancels non-`mf1:` resting stock orders and closes all stock positions with `position_effect="close"`.
  - `post_close` (`>= 20:55Z`): idle (emergency cleanup if any position remains while open).
- **Profit-Bank & Risk Controls (tuned for `MPPM(gamma=10)`):**
  - Per-position cap `<= 24%` equity (safely below the venue's `25%` cap), max `4` concurrent positions, gross exposure `<= 95%`, risk budget `<= 0.22%` equity per trade, spread filter `<= 15 bps`.
  - Stops & trailing stops (`-0.7%` normal / `-0.9%` high-beta / `-0.45%` scalp; trailing profit stop activates at `+0.8%`), take-profit targets, time stops, and 2-tick `ORB_RS` invalidation.
  - Hard profit-bank lock at `+4.0%` session return (plus `+3.0% -> +1.8%` profit-protect ratchet) with tiny tight-spread fill-assurance scalps only if authoritative `/v1/fills` `< 12`.
  - Daily drawdown kill-switch at `-2.0%`.

## Compliance & Operational Safety

- Hard `asset_class == "stock"`, `extended_hours=False`, and `position_effect="close"` enforcement.
- Never cancels any order matching `mf1:` across `client_order_id`, `clientOrderId`, `tag`, `id`, or `order_id`.
- Monotonic `mf1.<commit8>.<n>` order tagging persisted atomically **before** every `POST /v1/orders`, floored to Unix epoch seconds and synced from `/v1/orders?status=all`.
- Authoritative `/v1/fills` counting, fail-closed handling when `GET /v1/orders?status=open` fails, `HTTP 422 close_only` persistence, `close_failed` open-block, `pending_exits` latching, `HTTP 429`/`5xx`/`503 signing_unavailable` retries, integer share rounding, and `SIGHUP` ignore.

## Quick Run

```bash
# Run unit tests
python3.13 -m unittest discover -s python -p 'test_*.py' -v

# Dry-run (no live orders)
python3.13 python/main.py --dry-run --once --skip-instrument-check

# Live execution (never commit CT_API_KEY)
CT_API_KEY=... RACE_COMMIT8=<8-hex-sha> python3.13 python/main.py
```
