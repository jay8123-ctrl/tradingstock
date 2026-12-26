"""
Section 11: Hourly Auto-Patrol Health Check (bot/health_check.py)
Run it with `python bot/health_check.py`; exit code 0 = all fine, 1 = something needs attention.
Checks:
1. The bot ran between the last market close and the following open (only while there is something to look after).
2. Position reconciliation (broker positions == local state).
3. Mandatory exchange-side stop-loss check on EVERY open position.
4. Daily P&L vs -5% cap & HWM drawdown vs -15% circuit breaker.
If check 2, 3 or 4 fails: halts new entries, leaves stops intact, logs incident, alerts Telegram.
A missed bot run (check 1) is reported without a halt, because running the bot is the cure.
The patrol never places or cancels orders. It also records closed trades in trades.csv.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
from alpaca.common.enums import Sort
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, OrderStatus, OrderType, QueryOrderStatus
from alpaca.trading.requests import GetCalendarRequest, GetOrdersRequest

from paper_bot import (
    CIRCUIT_BREAKER_DD, DAILY_LOSS_LIMIT, BotState, closed_trades, connect, evaluate_risk_guards, log_incident,
    logger, send_telegram, try_record_closed_trades,
)

STOP_TYPES = (OrderType.STOP, OrderType.STOP_LIMIT, OrderType.TRAILING_STOP)


def find_issues(
    state: BotState,
    broker_positions: dict[str, Any],
    protected: set[str],
    current_equity: float,
    heartbeat_due: datetime | None = None,
    explained: frozenset[str] | set[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """
    Returns (issues that halt new entries, warnings that do not).
    protected: symbols whose whole position has an active stop or is already being sold.
    heartbeat_due: the bot must have run at or after this time; None skips the check.
    explained: symbols that may differ between local state and broker, e.g. entries still queued.
    """
    issues: list[str] = []
    warnings: list[str] = []

    # 1. Heartbeat check
    if heartbeat_due is not None:
        if not state.last_heartbeat_utc:
            warnings.append("Missing heartbeat timestamp")
        elif datetime.fromisoformat(state.last_heartbeat_utc.replace("Z", "+00:00")) < heartbeat_due:
            warnings.append(f"Stale heartbeat (bot last ran {state.last_heartbeat_utc}, due {heartbeat_due:%Y-%m-%d %H:%MZ})")

    # 2. Position reconciliation
    local_syms = set(state.open_positions)
    broker_syms = set(broker_positions)
    if (local_syms ^ broker_syms) - explained:
        issues.append(f"Position mismatch: local={sorted(local_syms)} vs broker={sorted(broker_syms)}")

    # 3. Mandatory exchange-side stop-loss on EVERY open position
    for sym in sorted(broker_syms - protected):
        issues.append(f"CRITICAL: Open position {sym} has NO active exchange stop-loss!")

    # 4. Risk limits check
    if state.day_start_equity > 0:
        daily_ret = (current_equity / state.day_start_equity) - 1.0
        if daily_ret <= DAILY_LOSS_LIMIT:
            issues.append(f"Daily loss limit breached ({daily_ret*100:.2f}% <= -5%)")
    if state.high_water_mark > 0:
        dd = (current_equity / state.high_water_mark) - 1.0
        if dd <= CIRCUIT_BREAKER_DD:
            issues.append(f"Circuit breaker breached ({dd*100:.2f}% <= -15%)")
    return issues, warnings


def run_health_check(state: BotState, *args: Any, **kwargs: Any) -> tuple[bool, list[str]]:
    """Arguments as for find_issues. Halts new entries in `state` if needed, logs and alerts."""
    issues, warnings = find_issues(state, *args, **kwargs)
    if not issues and not warnings:
        return True, []
    text = "; ".join(warnings + issues)
    if issues:
        state.halted_new_entries = True
        state.halt_reason = text
    log_incident(
        "CRITICAL" if issues else "HIGH",
        "health_check",
        text,
        "Hourly patrol failed" if issues else "Bot not run since the last close",
        "Halted new entries; kept existing stops; notified user" if issues else "Run bot/paper_bot.py",
    )
    send_telegram(f"[HEALTH CHECK FAIL] {text}")
    return False, warnings + issues


def last_run_due(client: TradingClient, now_utc: datetime) -> datetime:
    """Signals and exits of one session are acted on at the next open: the bot must run after the close in between."""
    days = client.get_calendar(GetCalendarRequest(start=(now_utc - timedelta(days=14)).date(), end=now_utc.date()))
    now_et = pd.Timestamp(now_utc).tz_convert("America/New_York").tz_localize(None)
    opened = [d for d in days if d.open <= now_et]
    return pd.Timestamp(opened[-2].close).tz_localize("America/New_York").tz_convert("UTC").to_pydatetime()


def broker_view(client: TradingClient, state: BotState, now_utc: datetime) -> dict[str, Any]:
    """What the broker says now, as arguments for find_issues."""
    # Orders before positions, as in the bot
    open_orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
    history = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, limit=500, direction=Sort.DESC))
    positions = {p.symbol: p for p in client.get_all_positions()}

    queued = {o.symbol for o in open_orders if o.side == OrderSide.BUY}
    protected = set()
    for sym, position in positions.items():
        sells = [o for o in open_orders if o.symbol == sym and o.side == OrderSide.SELL]
        covered = sum(
            float(o.qty) - float(o.filled_qty or 0) for o in sells if o.type in STOP_TYPES or o.type == OrderType.MARKET
        )
        # While an entry is still filling, its stop is listed but not active yet
        if covered >= float(position.qty) and sym not in queued:
            protected.add(sym)

    # Sold or never filled since the bot last ran, or opened by the bot although the local state was lost
    finished = {str(entry.id) for entry, _ in closed_trades(history)} | {
        str(o.id) for o in history
        if o.status in (OrderStatus.CANCELED, OrderStatus.EXPIRED, OrderStatus.REJECTED) and not float(o.filled_qty or 0)
    }
    gone = {s for s, saved in state.open_positions.items() if s not in positions and saved.get("order_id") in finished}
    last_buy = {o.symbol: o for o in reversed(history) if o.side == OrderSide.BUY and float(o.filled_qty or 0) > 0}
    own = {s for s in positions if s in last_buy and (last_buy[s].client_order_id or "").startswith("sw04-")}

    return {
        "broker_positions": positions,
        "protected": protected,
        "heartbeat_due": last_run_due(client, now_utc) if positions or queued else None,
        "explained": queued | gone | own,
    }


def run_patrol() -> bool:
    mode, client = connect("TradingStock Patrol")
    now_utc = datetime.now(timezone.utc)
    equity = float(client.get_account().equity)

    # Same guard as the bot, so a breach seen here latches the circuit breaker and stamps the day's starting equity
    state = BotState.load()
    evaluate_risk_guards(state, equity, now_utc.strftime("%Y-%m-%d"))
    state.save()

    view = broker_view(client, state, now_utc)
    if any(find_issues(state, current_equity=equity, **view)):
        time.sleep(5)  # an order may have filled between two of the listing calls: look again before raising an alarm
        state = BotState.load()
        view = broker_view(client, state, now_utc)
    ok, issues = run_health_check(state, current_equity=equity, **view)
    if state.halted_new_entries and not ok:
        latest = BotState.load()  # alerts take seconds; do not overwrite what the bot saved meanwhile
        latest.halted_new_entries, latest.halt_reason = True, state.halt_reason
        latest.save()

    try_record_closed_trades(client, mode)
    if ok:
        logger.info(f"PATROL OK | Equity=${equity:.2f} | Positions={sorted(view['broker_positions'])}")
    else:
        logger.warning(f"PATROL FOUND: {'; '.join(issues)}")
    return ok


def main() -> int:
    try:
        return 0 if run_patrol() else 1
    except Exception as e:  # no answer from the broker is not a reason to halt, but nobody should assume all is well
        logger.error(f"Patrol could not finish: {type(e).__name__}: {e}")
        log_incident("HIGH", "health_check", f"Patrol could not finish: {type(e).__name__}: {e}",
                     "Broker, network or setup error", "Positions NOT checked; the next patrol tries again")
        return 1


if __name__ == "__main__":
    sys.exit(main())
