"""
TradingStock Paper Trading Bot — Strategy #1: SW-04 (US 20d Donchian Vol Breakout)
Follows Sections 8, 11, 13, 14 of ai-trading-desk operating rules:
- Mandatory MODE announcement (`MODE: PAPER` or `MODE: LIVE`).
- Refuses LIVE mode without explicit written approval phrase `可以上实盘`.
- Hard exchange-side stop-loss attached on EVERY entry (no stop -> no order), valid until cancelled (GTC).
- Every run restores missing stops, then sells on the SW-04 exits: close < SMA10 or 10 trading days held.
- Queued buys count as taken slots and spent cash; one order id per symbol and signal bar.
- Risk-based sizing: 2% equity risk per trade, max 4 slots (25% cap each), 1x cash, long-only.
- Daily -5% loss cap & -15% HWM circuit breaker (halts new entries, keeps stops intact).
- Atomic state persistence (bot/state.json) for crash-restart recovery.
- Exact 22-column trade logging to trades.csv, from the broker's own fills, and incident logging to incidents.md.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import time
from dataclasses import dataclass, asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests
from alpaca.common.enums import Sort
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, OrderType, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest, StopLossRequest, StopOrderRequest
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "bot" / "state.json"
TRADES_CSV = ROOT / "trades.csv"
INCIDENTS_MD = ROOT / "incidents.md"
LOG_PATH = ROOT / "bot" / "paper_bot.log"

US_UNIVERSE = [
    "SPY", "QQQ", "IWM", "SMH", "XLF", "XLE", "XLK", "GLD",
    "NVDA", "AAPL", "MSFT", "AMZN", "META", "TSLA", "AMD", "GOOGL", "JPM", "PLTR",
]

# Risk limits from playbook.md (approved)
RISK_PER_TRADE = 0.02       # 2%
DAILY_LOSS_LIMIT = -0.05    # -5%
CIRCUIT_BREAKER_DD = -0.15  # -15%
MAX_POSITIONS = 4
MAX_SLOT_FRAC = 0.25        # 1 / MAX_POSITIONS (1x cash)
STOP_ATR_MULT = 2.0
MAX_HOLD_DAYS = 10
MIN_STOP_PCT = 0.015
MAX_STOP_PCT = 0.15
BACKTEST_EXPECTED_R = 0.243  # BT-034 average R per trade, see strategies/SW-04_us_donchian_vol.md


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("tradingstock.bot")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)sZ | %(levelname)s | %(message)s")
        fh = logging.FileHandler(LOG_PATH, encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


logger = setup_logger()


def send_telegram(msg: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": msg},
            timeout=5,
        )
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"Telegram send failed: {type(e).__name__}: {e}")
        return False


def log_incident(level: str, module: str, symptom: str, cause: str, fix: str, status: str = "OPEN") -> None:
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    line = f"| {now_utc} | {level} | {module} | {symptom} | {cause} | {fix} | {status} |\n"
    with open(INCIDENTS_MD, "a", encoding="utf-8") as f:
        f.write(line)
    send_telegram(f"[ALERT][{level}] {module}: {symptom} -> {fix}")


def append_trade_csv(row: dict[str, Any]) -> None:
    fields = [
        "trade_id", "strategy", "mode", "market", "side", "entry_time", "entry_price",
        "size", "stop", "target", "exit_time", "exit_price", "fees", "funding",
        "slippage", "pnl", "r_multiple", "reason_in", "reason_out", "regime",
        "backtest_expected_r", "notes",
    ]
    file_exists = TRADES_CSV.exists() and TRADES_CSV.stat().st_size > 0
    with open(TRADES_CSV, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        if not file_exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in fields})


@dataclass
class BotState:
    mode: str = "PAPER"
    high_water_mark: float = 1000.0
    day_utc: str = ""
    day_start_equity: float = 1000.0
    halted_new_entries: bool = False
    circuit_breaker_triggered: bool = False
    halt_reason: str = ""
    last_heartbeat_utc: str = ""
    open_positions: dict[str, dict[str, Any]] = None  # type: ignore

    def __post_init__(self) -> None:
        if self.open_positions is None:
            self.open_positions = {}

    @classmethod
    def load(cls, path: Path = STATE_PATH) -> "BotState":
        if not path.exists():
            return cls()
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return cls(**raw)

    def save(self, path: Path = STATE_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)
        tmp.replace(path)


def enforce_mode_guard(mode: str, approval_phrase: str = "") -> str:
    mode = mode.strip().upper()
    if mode not in ("PAPER", "LIVE"):
        raise ValueError(f"Invalid TRADING_MODE={mode}; must be PAPER or LIVE.")
    if mode == "LIVE" and approval_phrase.strip() != "可以上实盘":
        raise PermissionError(
            "HARD RULE BLOCK: Cannot start MODE: LIVE without explicit user approval phrase '可以上实盘'."
        )
    return mode


def calculate_position_size(
    equity: float,
    available_cash: float,
    entry_price: float,
    stop_price: float,
) -> tuple[int, float]:
    """
    Section 8.4 & 14: Risk-based sizing with 1x cash & 25% slot cap.
    HARD RULE: Refuses order if stop_price is missing or >= entry_price.
    Returns (shares_qty, risk_usd).
    """
    if stop_price is None or stop_price <= 0 or stop_price >= entry_price:
        raise ValueError("HARD RULE BLOCK: Valid exchange stop-loss (< entry_price) is mandatory before opening.")
    stop_dist = entry_price - stop_price
    stop_pct = stop_dist / entry_price
    if stop_pct < MIN_STOP_PCT or stop_pct > MAX_STOP_PCT:
        return 0, 0.0
    risk_budget = equity * RISK_PER_TRADE
    target_alloc = risk_budget / stop_pct
    max_slot_usd = equity * MAX_SLOT_FRAC
    alloc_usd = min(target_alloc, max_slot_usd, available_cash)
    qty = int(alloc_usd // entry_price)
    if qty <= 0:
        return 0, 0.0
    actual_risk = qty * stop_dist
    return qty, round(actual_risk, 2)


def evaluate_risk_guards(state: BotState, current_equity: float, today_utc: str) -> tuple[bool, str]:
    """
    Checks daily -5% loss cap and -15% HWM circuit breaker.
    Updates state in place. Returns (can_open_new, reason).
    """
    if state.day_utc != today_utc:
        state.day_utc = today_utc
        state.day_start_equity = current_equity
        if not state.circuit_breaker_triggered:
            state.halted_new_entries = False
            state.halt_reason = ""

    if current_equity > state.high_water_mark:
        state.high_water_mark = current_equity

    dd_from_hwm = (current_equity / max(state.high_water_mark, 1e-6)) - 1.0
    if dd_from_hwm <= CIRCUIT_BREAKER_DD:
        state.circuit_breaker_triggered = True
        state.halted_new_entries = True
        state.halt_reason = f"CIRCUIT_BREAKER: DD={dd_from_hwm*100:.2f}% <= -15.0%"
        return False, state.halt_reason

    daily_ret = (current_equity / max(state.day_start_equity, 1e-6)) - 1.0
    if daily_ret <= DAILY_LOSS_LIMIT:
        state.halted_new_entries = True
        state.halt_reason = f"DAILY_LOSS_CAP: Daily={daily_ret*100:.2f}% <= -5.0%"
        return False, state.halt_reason

    if state.circuit_breaker_triggered or state.halted_new_entries:
        return False, state.halt_reason or "MANUALLY_HALTED"

    return True, "OK"


def scan_sw04_signals(market_bars: dict[str, pd.DataFrame]) -> list[dict[str, Any]]:
    """
    Evaluates completed daily bars for SW-04:
    Close > SMA200 AND Close >= 20d High (prior 20 bars) AND Volume > 1.2 * VolMA20.
    Returns ranked candidates (highest mom20 first).
    """
    candidates = []
    for sym, df in market_bars.items():
        if len(df) < 205:
            continue
        c = df["close"]
        h = df["high"]
        l = df["low"]
        v = df["volume"]
        sma200 = c.rolling(200).mean().iloc[-1]
        hh20_prev = h.rolling(20).max().iloc[-2]
        vol_ma20 = v.rolling(20).mean().iloc[-1]
        tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
        atr14 = tr.rolling(14).mean().iloc[-1]
        mom20 = float(c.iloc[-1] / c.iloc[-21] - 1.0)

        last_c = float(c.iloc[-1])
        last_v = float(v.iloc[-1])
        if last_c > sma200 and last_c >= hh20_prev and last_v > vol_ma20 * 1.2 and np.isfinite(atr14):
            stop_p = round(last_c - STOP_ATR_MULT * float(atr14), 2)
            candidates.append({
                "symbol": sym,
                "signal_date": df.index[-1].strftime("%Y-%m-%d"),
                "signal_close": round(last_c, 2),
                "atr14": round(float(atr14), 4),
                "suggested_stop": stop_p,
                "mom20": round(mom20, 4),
            })
    candidates.sort(key=lambda x: x["mom20"], reverse=True)
    return candidates


def exit_reason(df: pd.DataFrame, entry_day: date) -> str:
    """SW-04 exit code ("time" or "sma10") on completed daily bars; as in the backtest, the entry day is day 0."""
    days_held = int((df.index.tz_convert("America/New_York").date > entry_day).sum())
    if days_held == 0:
        return ""
    if days_held >= MAX_HOLD_DAYS:
        return "time"
    if df["close"].iloc[-1] < df["close"].iloc[-10:].mean():
        return "sma10"
    return ""


def open_sells(client: TradingClient, sym: str) -> list[Any]:
    return client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, side=OrderSide.SELL, symbols=[sym], limit=500)
    )


def uncovered_shares(client: TradingClient, sym: str) -> float:
    """Held shares without an open sell. Orders are read first, so a stop filling in between is not seen as missing."""
    covered = sum(float(o.qty) - float(o.filled_qty or 0) for o in open_sells(client, sym))
    return sum(float(p.qty) for p in client.get_all_positions() if p.symbol == sym) - covered


def place_missing_stop(client: TradingClient, sym: str, stop_price: float) -> None:
    qty = int(uncovered_shares(client, sym))
    if qty > 0:
        client.submit_order(StopOrderRequest(
            symbol=sym, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC, stop_price=stop_price,
        ))
        logger.warning(f"PLACED MISSING STOP {sym} qty={qty} stop=${stop_price}")


def sell_position(client: TradingClient, sym: str, stop_price: float, reason: str, today: str) -> None:
    """
    Cancel the stop, which reserves the shares, and sell what is still held.
    Nothing is sold until the cancel is confirmed; if any step fails the stop goes back.
    """
    try:
        for stop in open_sells(client, sym):
            client.cancel_order_by_id(stop.id)
            for _ in range(20):
                if client.get_order_by_id(stop.id).status in (
                    OrderStatus.CANCELED, OrderStatus.FILLED, OrderStatus.EXPIRED,
                ):
                    break
                time.sleep(0.5)
            else:
                raise TimeoutError(f"cancel of stop {stop.id} not confirmed")
        qty = int(uncovered_shares(client, sym))
        if qty > 0:
            client.submit_order(MarketOrderRequest(
                symbol=sym, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.DAY,
                client_order_id=f"sw04-exit-{sym}-{today}-{reason}",  # closed_trades reads the reason back
            ))
            logger.info(f"SUBMITTED SELL {sym} qty={qty}: {reason}")
            send_telegram(f"[平] {sym}, 数量 {qty} 股\n原因: {reason}\n策略 SW-04")
    except Exception:
        place_missing_stop(client, sym, stop_price)
        raise


def manage_position(
    client: TradingClient, position: Any, orders: list[Any], df: pd.DataFrame | None,
    saved_stop: float | None, allow_exits: bool, today: str,
) -> None:
    """Restore a missing stop or apply the SW-04 exits. `orders`: the symbol's orders, newest first."""
    sym = position.symbol
    if any(o.type == OrderType.MARKET for o in open_sells(client, sym)):
        return  # already being sold
    uncovered = uncovered_shares(client, sym)

    entry = next((o for o in orders if o.side == OrderSide.BUY and float(o.filled_qty or 0) > 0), None)
    if entry is None or not (entry.client_order_id or "").startswith("sw04-"):
        if uncovered > 0:
            raise RuntimeError("position was not opened by this bot and has no full stop-loss")
        return
    if entry.status == OrderStatus.PARTIALLY_FILLED:
        raise RuntimeError("entry is only partly filled, so its stop-loss is not active yet")
    stop_price = next((float(o.stop_price) for o in orders if o.side == OrderSide.SELL and o.stop_price), saved_stop)
    if stop_price is None:
        raise RuntimeError("no stop price on record")

    reason = ""
    if uncovered > 0 and float(position.current_price or "inf") <= stop_price:
        reason = "missed-stop"  # the stop was gone and the price is already at or below it
    elif allow_exits and df is not None:
        filled = pd.Timestamp(entry.filled_at or entry.submitted_at)
        reason = exit_reason(df, filled.tz_convert("America/New_York").date())
    if reason:
        sell_position(client, sym, stop_price, reason, today)
    elif uncovered > 0:
        place_missing_stop(client, sym, stop_price)
        log_incident("HIGH", "paper_bot", f"{sym} had no full stop-loss", "Stop missing at broker", "Stop placed again")
    if allow_exits and df is None:
        raise RuntimeError("no daily bars, so the exit rules could not be checked")


def manage_positions(
    client: TradingClient, state: BotState, held: dict[str, Any], bars: dict[str, pd.DataFrame], today: str,
) -> bool:
    """Look after every held position; False if any of them could not be confirmed as protected."""
    if not held:
        return True
    orders = client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.ALL, symbols=list(held), limit=500, direction=Sort.DESC)
    )
    all_ok = True
    for sym, position in held.items():
        try:
            manage_position(
                client, position, [o for o in orders if o.symbol == sym], bars.get(sym),
                state.open_positions.get(sym, {}).get("stop"),
                allow_exits=not state.circuit_breaker_triggered,  # playbook: keep stops and wait for instructions
                today=today,
            )
        except Exception as e:
            all_ok = False
            logger.error(f"Position check failed for {sym}: {e}")
            log_incident("CRITICAL", "paper_bot", f"{sym}: {e}", "Stop or exit not confirmed",
                         "No new entries this run; check the position at the broker")
    return all_ok


def fill_time(order: Any) -> pd.Timestamp:
    return pd.Timestamp(order.filled_at or order.updated_at)  # a cancelled partial fill has no filled_at


def closed_trades(orders: list[Any]) -> list[tuple[Any, list[Any]]]:
    """Completed round trips of this bot as (entry order, sell orders), matched from the broker's fills."""
    trades = []
    running: dict[str, tuple[Any, list[Any]]] = {}
    for o in sorted((o for o in orders if float(o.filled_qty or 0) > 0), key=fill_time):
        if o.side == OrderSide.BUY:
            running.pop(o.symbol, None)  # bought more by hand: the result can no longer be split
            if (o.client_order_id or "").startswith("sw04-"):
                running[o.symbol] = (o, [])
        elif o.symbol in running:
            entry, sells = running[o.symbol]
            sells.append(o)
            if sum(float(s.filled_qty) for s in sells) >= float(entry.filled_qty):
                trades.append(running.pop(o.symbol))
    return trades


def trade_row(entry: Any, sells: list[Any], orders: list[Any], mode: str) -> dict[str, Any]:
    """trades.csv row for one round trip. Columns the broker's orders cannot fill stay empty."""
    size = float(entry.filled_qty)
    entry_price = float(entry.filled_avg_price)
    exit_price = sum(float(s.filled_qty) * float(s.filled_avg_price) for s in sells) / size
    # The first stop placed for this entry is the planned risk, even if a later one replaced it
    stops = [o for o in orders if o.symbol == entry.symbol and o.side == OrderSide.SELL and o.stop_price
             and entry.submitted_at <= o.submitted_at <= fill_time(sells[-1])]
    stop = float(min(stops, key=lambda o: o.submitted_at).stop_price) if stops else None
    reasons = []
    for s in sells:
        exit_id = s.client_order_id or ""
        if exit_id.startswith("sw04-exit-"):
            reasons.append(exit_id.split("-", 6)[-1])  # sw04-exit-SYM-YYYY-MM-DD-reason
        else:
            reasons.append("stop" if s.stop_price else "manual")
    return {
        "trade_id": entry.client_order_id,
        "strategy": "SW-04",
        "mode": mode,
        "market": "US",
        "side": "LONG",
        "entry_time": fill_time(entry).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entry_price": round(entry_price, 4),
        "size": f"{size:g}",
        "stop": "" if stop is None else stop,
        "exit_time": fill_time(sells[-1]).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exit_price": round(exit_price, 4),
        "pnl": round((exit_price - entry_price) * size, 2),
        "r_multiple": "" if stop is None or stop >= entry_price
                      else round((exit_price - entry_price) / (entry_price - stop), 3),
        "reason_in": f"breakout, signal bar {entry.client_order_id[-10:]}",
        "reason_out": "+".join(dict.fromkeys(reasons)),
        "backtest_expected_r": BACKTEST_EXPECTED_R,
        "notes": "pnl before fees",
    }


def record_closed_trades(orders: list[Any], mode: str) -> None:
    """Append round trips that are not in trades.csv yet, whoever or whatever closed them."""
    trades = closed_trades(orders)
    recorded = set()
    if TRADES_CSV.exists():
        with open(TRADES_CSV, newline="", encoding="utf-8") as f:
            recorded = {row["trade_id"] for row in csv.DictReader(f)}
    for entry, sells in trades:
        if entry.client_order_id not in recorded:
            row = trade_row(entry, sells, orders, mode)
            append_trade_csv(row)
            logger.info(f"RECORDED TRADE {row['trade_id']} pnl=${row['pnl']} out={row['reason_out']}")
            send_telegram(f"[平仓] {entry.symbol} | 原因: {row['reason_out']} | 盈亏: ${row['pnl']} ({row['r_multiple']}R)")


def try_record_closed_trades(client: TradingClient, mode: str) -> None:
    """A trade that cannot be written now (trades.csv open in Excel, say) is picked up by the next run."""
    try:
        record_closed_trades(client.get_orders(
            GetOrdersRequest(status=QueryOrderStatus.ALL, limit=500, direction=Sort.DESC)
        ), mode)
    except Exception as e:
        logger.error(f"Recording trades failed: {type(e).__name__}: {e}")
        log_incident("MEDIUM", "paper_bot", f"Recording trades failed: {type(e).__name__}: {e}",
                     "trades.csv or broker not available", "The next run tries again")


def cancel_stale_entries(client: TradingClient, queued_buys: list[Any], bars: dict[str, pd.DataFrame]) -> None:
    """GTC entries never expire by themselves: cancel one that a newer daily bar has overtaken."""
    for o in queued_buys:
        if (o.client_order_id or "").startswith("sw04-") and o.symbol in bars:
            if o.client_order_id[-10:] < bars[o.symbol].index[-1].strftime("%Y-%m-%d"):
                logger.warning(f"Cancelling unfilled entry {o.client_order_id}: a newer daily bar exists.")
                client.cancel_order_by_id(o.id)


def cash_reserved_by(order: Any, bars: dict[str, pd.DataFrame], equity: float) -> float:
    """Estimated cash an unfilled buy will still use; a full slot if it cannot be priced."""
    if order.qty is None or order.symbol not in bars:
        return equity * MAX_SLOT_FRAC
    remaining = float(order.qty) - float(order.filled_qty or 0)
    return remaining * float(bars[order.symbol]["close"].iloc[-1])


def connect(program: str) -> tuple[str, TradingClient]:
    """Announce the mode, enforce the LIVE guard and log in. Returns (mode, client)."""
    load_dotenv(ROOT / ".env")
    mode = enforce_mode_guard(
        os.getenv("TRADING_MODE", "PAPER"),
        os.getenv("LIVE_APPROVAL_PHRASE", ""),
    )
    api_key = os.getenv("ALPACA_PAPER_API_KEY", "").strip()
    api_secret = os.getenv("ALPACA_PAPER_API_SECRET", "").strip()

    startup_msg = f"MODE: {mode} | {program} starting..."
    logger.info(startup_msg)
    send_telegram(startup_msg)

    if not api_key or not api_secret:
        raise RuntimeError(
            "Missing ALPACA_PAPER_API_KEY / ALPACA_PAPER_API_SECRET in .env. "
            "Fill .env locally (never paste keys in chat)."
        )

    return mode, TradingClient(api_key, api_secret, paper=(mode == "PAPER"))


def run_alpaca_paper_cycle() -> None:
    mode, client = connect("TradingStock SW-04 Bot")
    acct = client.get_account()
    equity = float(acct.equity)
    cash = float(acct.cash)
    logger.info(f"Account verified | ID={acct.id} | Status={acct.status} | Equity=${equity:.2f} | Cash=${cash:.2f}")

    state = BotState.load()
    state.mode = mode
    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")
    state.last_heartbeat_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    can_trade, reason = evaluate_risk_guards(state, equity, today_str)
    state.save()
    if not can_trade:
        logger.warning(f"NEW ENTRIES HALTED: {reason}")
        log_incident("HIGH", "paper_bot", reason, "Risk limit triggered", "Halted new entries; stops preserved")

    # Load clean local daily bars for signal scan (or refresh via alpaca_intraday_downloader)
    bars = {}
    for sym in US_UNIVERSE:
        p = ROOT / "data" / "clean" / "us" / "1d" / f"{sym}.parquet"
        if p.exists():
            bars[sym] = pd.read_parquet(p)

    # Orders before positions: a buy that fills in between then shows up in both, never in neither.
    # If either call fails the run stops here, before any order is sent.
    queued_buys = client.get_orders(
        GetOrdersRequest(status=QueryOrderStatus.OPEN, side=OrderSide.BUY, limit=500)
    )
    held = {p.symbol: p for p in client.get_all_positions()}
    taken = held.keys() | {o.symbol for o in queued_buys}
    state.open_positions = {s: v for s, v in state.open_positions.items() if s in taken}
    state.save()

    positions_ok = manage_positions(client, state, held, bars, today_str)
    cancel_stale_entries(client, queued_buys, bars)
    try_record_closed_trades(client, mode)
    if not positions_ok or not can_trade:
        return

    open_slots = MAX_POSITIONS - len(taken)
    if open_slots <= 0:
        logger.info(
            f"Max slots full ({len(taken)}/{MAX_POSITIONS}: {len(held)} held, "
            f"{len(taken) - len(held)} queued). No new entries."
        )
        return
    cash -= sum(cash_reserved_by(o, bars, equity) for o in queued_buys)

    cands = [c for c in scan_sw04_signals(bars) if c["symbol"] not in taken]
    logger.info(f"SW-04 scan complete: {len(cands)} candidate(s) found.")

    for cand in cands[:open_slots]:
        sym = cand["symbol"]
        entry_est = cand["signal_close"]
        stop_p = cand["suggested_stop"]
        qty, risk_usd = calculate_position_size(equity, cash, entry_est, stop_p)
        if qty <= 0:
            logger.info(f"Skipping {sym}: qty=0 under 2% risk / 25% slot / cash constraints.")
            continue

        # OTO order: Entry + mandatory exchange-side Stop-Loss attached atomically
        req = MarketOrderRequest(
            symbol=sym,
            qty=qty,
            side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC,  # the attached stop takes this too; DAY would drop it at the close
            order_class=OrderClass.OTO,
            stop_loss=StopLossRequest(stop_price=stop_p),
            # Same id for the same signal, so an overlapping run or an automatic resend
            # (alpaca-py resends on HTTP 504) cannot become a second order.
            client_order_id=f"sw04-{sym}-{cand['signal_date']}",
        )
        try:
            order = client.submit_order(req)
            logger.info(f"SUBMITTED OTO BUY {sym} qty={qty} stop=${stop_p} order_id={order.id}")
            state.open_positions[sym] = {
                "order_id": str(order.id),
                "qty": qty,
                "entry_est": entry_est,
                "stop": stop_p,
                "risk_usd": risk_usd,
                "entry_date": today_str,
            }
            cash -= qty * entry_est
            state.save()
            send_telegram(f"[多] {sym}, 预估价 ${entry_est}\n止损 ${stop_p}, 数量 {qty} 股 (风险 ${risk_usd})\n策略 SW-04 ({mode})")
        except Exception as e:
            logger.error(f"Order failed for {sym}: {e}")
            log_incident("HIGH", "paper_bot", f"Order submit failed for {sym}: {e}", "Broker API error", "No infinite retry; alerted user")


if __name__ == "__main__":
    run_alpaca_paper_cycle()
