"""
Day 5 Deliberate Fault, Stop-Loss, Circuit-Breaker & Crash-Restart Self-Test.
Tests every safety invariant without touching any real broker account or polluting production logs.
"""

from __future__ import annotations

import csv
import os
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pandas as pd

import paper_bot
import health_check

OPEN_STATUSES = ("new", "held", "partially_filled", "pending_cancel")
CANDIDATES = ["SPY", "QQQ", "IWM", "SMH", "XLF", "XLE"]  # more than MAX_POSITIONS


class FakeBroker:
    """In-memory Alpaca account. Market orders stay queued (as after hours) until fill() is called."""

    def __init__(self, equity: float = 1000.0) -> None:
        self.equity = equity
        self.price = 50.0
        self.orders: list[SimpleNamespace] = []
        self.positions: dict[str, float] = {}
        self.orders_down = False        # get_orders raises
        self.hide_open_orders = False   # a second run lists orders before the first run's order shows up
        self.fill_after_listing = False  # queued orders fill between the bot's two listing calls
        self.reject_market_sells = False
        self.messages: list[str] = []   # Telegram messages the bot sent
        self.cancel_result = "canceled"  # status a cancelled order ends up in
        # Two sessions in New York time: one closed 30 hours ago, the next opened 10 hours ago
        now = pd.Timestamp.now(tz="America/New_York").tz_localize(None)
        self.sessions = [(now - pd.Timedelta(hours=a), now - pd.Timedelta(hours=b)) for a, b in ((36, 30), (10, 4))]

    def get_account(self) -> SimpleNamespace:
        return SimpleNamespace(id="fake", status="ACTIVE", equity=str(self.equity), cash=str(self.equity))

    def get_calendar(self, filters) -> list[SimpleNamespace]:
        return [SimpleNamespace(open=o, close=c) for o, c in self.sessions]

    def _listed(self) -> None:
        if self.fill_after_listing:
            self.fill_after_listing = False
            self.fill()

    def get_all_positions(self) -> list[SimpleNamespace]:
        result = [
            SimpleNamespace(symbol=s, qty=str(q), current_price=str(self.price)) for s, q in self.positions.items()
        ]
        self._listed()
        return result

    def get_orders(self, filter) -> list[SimpleNamespace]:
        if self.orders_down:
            raise ConnectionError("orders endpoint down")
        result = [
            o for o in reversed(self.orders)
            if (filter.status == "all" or o.status in OPEN_STATUSES)
            and (filter.side is None or o.side == filter.side)
            and (filter.symbols is None or o.symbol in filter.symbols)
        ][:filter.limit or 50]  # Alpaca returns 50 orders unless asked for more
        if self.hide_open_orders and filter.status == "open":
            result = []
        self._listed()
        return result

    def get_order_by_id(self, order_id) -> SimpleNamespace:
        return self.orders[order_id]

    def cancel_order_by_id(self, order_id) -> None:
        order = self.orders[order_id]
        assert order.status in OPEN_STATUSES
        if self.cancel_result == "filled":  # the stop triggered before the cancel arrived
            self._execute(order, order.stop_price, "2026-07-31")
        else:
            order.status = self.cancel_result

    def submit_order(self, req) -> SimpleNamespace:
        if req.client_order_id and any(o.client_order_id == req.client_order_id for o in self.orders):
            raise RuntimeError("client_order_id must be unique")
        if req.side == "sell":
            if self.reject_market_sells and req.type == "market":
                raise RuntimeError("sell rejected")
            reserved = sum(float(o.qty) for o in self.open_sells(req.symbol))
            if req.qty > self.positions.get(req.symbol, 0) - reserved:
                raise RuntimeError("insufficient qty available for order")
        order = self.add(req.symbol, req.side, req.qty, client_order_id=req.client_order_id, type=req.type,
                         tif=req.time_in_force, stop_price=getattr(req, "stop_price", None))
        if req.stop_loss:  # the attached stop takes the entry's time in force and sleeps until the entry fills
            self.add(req.symbol, "sell", req.qty, type="stop", tif=req.time_in_force,
                     stop_price=req.stop_loss.stop_price, status="held")
        return order

    def add(self, symbol, side, qty, filled_qty=0, client_order_id=None, type="market", tif="day",
            stop_price=None, status="new") -> SimpleNamespace:
        order = SimpleNamespace(
            id=len(self.orders), symbol=symbol, side=side, qty=qty and str(qty), filled_qty=str(filled_qty),
            client_order_id=client_order_id, type=type, time_in_force=tif, stop_price=stop_price, status=status,
            submitted_at=pd.Timestamp("2026-07-29 21:00", tz="UTC") + pd.Timedelta(seconds=len(self.orders)),
            filled_at=None, updated_at=None, filled_avg_price=None,
        )
        self.orders.append(order)
        return order

    def fill(self, day: str = "2026-07-30") -> None:
        """The market opens: queued market orders fill and the stops of filled entries wake up."""
        for o in self.orders:
            if o.status == "new" and o.type == "market":
                self._execute(o, self.price, day)
        for o in self.orders:
            if o.status == "held" and o.symbol in self.positions:
                o.status = "new"

    def trigger_stop(self, symbol: str, price: float, day: str = "2026-07-31") -> None:
        for o in self.open_sells(symbol):
            self._execute(o, price, day)

    def _execute(self, order, price: float, day: str) -> None:
        order.status, order.filled_qty, order.filled_avg_price = "filled", order.qty, str(price)
        order.filled_at = order.updated_at = pd.Timestamp(f"{day} 13:30", tz="UTC") + pd.Timedelta(seconds=order.id)
        if order.side == "buy":
            self.positions[order.symbol] = self.positions.get(order.symbol, 0) + float(order.qty)
            return
        self.positions[order.symbol] -= float(order.qty)
        assert self.positions[order.symbol] >= 0, f"Sold more {order.symbol} than held"
        if not self.positions[order.symbol]:
            del self.positions[order.symbol]

    def close_market(self) -> None:
        for o in self.orders:
            if o.status in OPEN_STATUSES and o.time_in_force == "day":
                o.status = "expired"

    def buys(self) -> list[str]:
        return [o.symbol for o in self.orders if o.side == "buy"]

    def open_sells(self, symbol: str) -> list[SimpleNamespace]:
        return [o for o in self.orders if o.symbol == symbol and o.side == "sell" and o.status in OPEN_STATUSES]

    def sells(self, symbol: str) -> list[tuple]:
        """Open sells as (type, time in force, qty)."""
        return [(o.type, o.time_in_force, float(o.qty)) for o in self.open_sells(symbol)]


def write_bars(root: Path, *after: float) -> None:
    """Every CANDIDATES symbol gives a SW-04 signal on 2026-07-29 (close $50, stop about $46); `after` adds closes."""
    folder = root / "data" / "clean" / "us" / "1d"
    folder.mkdir(parents=True, exist_ok=True)
    close = [40.0] * 209 + [50.0, *after]
    bars = pd.DataFrame(
        {"open": close, "high": [c + 0.6 for c in close], "low": [c - 0.6 for c in close],
         "close": close, "volume": [1000] * 209 + [3000] + [1000] * len(after)},
        index=pd.date_range("2026-01-01 05:00", periods=len(close), tz="UTC", name="timestamp_utc"),
    )
    for sym in CANDIDATES:
        bars.to_parquet(folder / f"{sym}.parquet")


def run_cycle(broker: FakeBroker, tmp: Path, program=paper_bot.run_alpaca_paper_cycle):
    """One run of the bot (or of the patrol) that cannot reach the network, .env, or the production state and log files."""
    state_file = tmp / "state_cycle.json"
    load, save = paper_bot.BotState.load, paper_bot.BotState.save
    with mock.patch.dict(os.environ, {
        "TRADING_MODE": "PAPER", "ALPACA_PAPER_API_KEY": "fake", "ALPACA_PAPER_API_SECRET": "fake",
    }), mock.patch.object(paper_bot, "TradingClient", lambda *a, **k: broker), \
            mock.patch.object(paper_bot, "ROOT", tmp), \
            mock.patch.object(paper_bot, "load_dotenv", lambda *a: None), \
            mock.patch.object(paper_bot, "send_telegram", broker.messages.append), \
            mock.patch.object(health_check, "send_telegram", lambda msg: False), \
            mock.patch.object(health_check, "logger", mock.Mock()), \
            mock.patch.object(paper_bot, "logger", mock.Mock()), \
            mock.patch("time.sleep", lambda s: None), \
            mock.patch.object(paper_bot.BotState, "load", lambda path=state_file: load(path)), \
            mock.patch.object(paper_bot.BotState, "save", lambda self, path=state_file: save(self, path)):
        return program()


def held_position(tmp: Path) -> FakeBroker:
    """SPY, QQQ, IWM and SMH bought by the bot on 2026-07-30, 5 shares each at $50."""
    (tmp / "state_cycle.json").unlink(missing_ok=True)
    write_bars(tmp)
    broker = FakeBroker()
    run_cycle(broker, tmp)
    broker.fill()
    return broker


def test_no_duplicate_orders(tmp: Path) -> None:
    write_bars(tmp)

    # 8a: second run while the first run's orders are still queued
    broker = FakeBroker()
    run_cycle(broker, tmp)
    assert broker.buys() == CANDIDATES[:4], f"First run should fill 4 slots: {broker.buys()}"
    run_cycle(broker, tmp)
    assert broker.buys() == CANDIDATES[:4], f"Second run bought again: {broker.buys()}"

    # 8b: orders fill while the bot is listing positions and orders (no order ids, so only the listing protects)
    broker = FakeBroker()
    for sym in CANDIDATES[:4]:
        broker.add(sym, "buy", 1)
    broker.fill_after_listing = True
    run_cycle(broker, tmp)
    assert broker.buys() == CANDIDATES[:4], f"Fill between listings caused a re-buy: {broker.buys()}"

    # 8c: a partial fill is one slot; stop-loss sells take no slot, even when there are many of them
    broker = FakeBroker()
    broker.positions = {"SPY": 2.0}
    broker.add("SPY", "buy", 5, filled_qty=2)
    for _ in range(60):
        broker.add("SPY", "sell", 1)
    run_cycle(broker, tmp)
    assert broker.buys() == ["SPY", "QQQ", "IWM", "SMH"], f"Slot count wrong: {broker.buys()}"

    # 8d: small queued buys fill all 4 slots even though plenty of cash is left
    broker = FakeBroker()
    for sym in CANDIDATES[:4]:
        broker.add(sym, "buy", 1)
    run_cycle(broker, tmp)
    assert broker.buys() == CANDIDATES[:4], f"Queued buys did not take slots: {broker.buys()}"

    # 8e: cash promised to queued buys is not spent twice ($1000 cash, $750 queued -> one $250 slot left)
    broker = FakeBroker()
    broker.add("SPY", "buy", 15)
    run_cycle(broker, tmp)
    assert broker.buys() == ["SPY", "QQQ"], f"Queued cash was spent twice: {broker.buys()}"

    # 8f: only the unfilled part of a queued buy reserves cash ($500 of $750 -> two $250 slots left)
    broker = FakeBroker()
    broker.add("SPY", "buy", 15, filled_qty=5)
    run_cycle(broker, tmp)
    assert broker.buys() == ["SPY", "QQQ", "IWM"], f"Partial fill reserved wrong cash: {broker.buys()}"

    # 8g: a queued buy that cannot be priced still reserves a full slot of cash
    broker = FakeBroker()
    broker.add("SPY", "buy", 10)
    broker.add("UNKNOWN", "buy", None)
    run_cycle(broker, tmp)
    assert broker.buys() == ["SPY", "UNKNOWN", "QQQ"], f"Unpriced order ignored: {broker.buys()}"

    # 8h: if open orders cannot be read, nothing is bought
    broker = FakeBroker()
    broker.orders_down = True
    try:
        run_cycle(broker, tmp)
        raise AssertionError("Unreadable open orders should stop the run")
    except ConnectionError:
        assert broker.buys() == []

    # 8i: overlapping runs, where the listing misses the first run's orders, send the same order id
    broker = FakeBroker()
    broker.hide_open_orders = True
    run_cycle(broker, tmp)
    run_cycle(broker, tmp)
    assert broker.buys() == CANDIDATES[:4], f"Overlapping run bought again: {broker.buys()}"

    print("[PASS] Test 8: Queued buys block repeat orders, take slots and reserve cash")


def test_positions_keep_stops_and_exit(tmp: Path) -> None:
    incidents = paper_bot.INCIDENTS_MD

    stop, exit_order = ("stop", "gtc", 5.0), ("market", "day", 5.0)

    # 9a: the attached stop survives the close
    broker = held_position(tmp)
    broker.close_market()
    assert broker.sells("SPY") == [stop], f"Stop did not survive the close: {broker.sells('SPY')}"

    # 9b: a stop that disappeared is put back once, at its original price, for all shares
    lost = broker.open_sells("SPY")[0]
    lost.status = "canceled"
    write_bars(tmp, 50)
    run_cycle(broker, tmp)
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [stop], f"Lost stop was not restored: {broker.sells('SPY')}"
    assert broker.open_sells("SPY")[0].stop_price == lost.stop_price

    # 9c: a stop for only some of the shares is topped up
    broker.open_sells("SPY")[0].qty = "3"
    run_cycle(broker, tmp)
    assert sum(q for _, _, q in broker.sells("SPY")) == 5, f"Shares without a stop: {broker.sells('SPY')}"

    # 9d: if the price is already at or below the lost stop, the shares are sold instead
    broker = held_position(tmp)
    broker.open_sells("SPY")[0].status = "canceled"
    broker.price = 45.0
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [exit_order], f"Stop was passed but not sold: {broker.sells('SPY')}"
    assert broker.sells("QQQ") == [stop]

    # 9e: nine trading days after the entry day it is still held, after ten it is sold, exactly once
    broker = held_position(tmp)
    write_bars(tmp, *[50] * 10)  # entry day + 9
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [stop], f"Sold too early: {broker.sells('SPY')}"
    write_bars(tmp, *[50] * 11)  # entry day + 10
    run_cycle(broker, tmp)
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [exit_order], f"10-day exit wrong: {broker.sells('SPY')}"
    broker.fill("2026-08-10")
    assert broker.positions == {} and not broker.open_sells("SPY")
    run_cycle(broker, tmp)
    assert paper_bot.BotState.load(tmp / "state_cycle.json").open_positions == {}, "Sold positions left in state"

    # 9f: a close below SMA10 sells, but not on the entry day itself (same as the backtest)
    broker = held_position(tmp)
    write_bars(tmp, 41)
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [stop], f"Sold on the entry day's close: {broker.sells('SPY')}"
    write_bars(tmp, 41, 41)
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [exit_order], f"SMA10 exit wrong: {broker.sells('SPY')}"

    # 9g: an exit that did not fill leaves no stop, so the next day's run must sell again or restore the stop
    broker.close_market()
    write_bars(tmp, 41, 41, 50)  # back above SMA10
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [stop], f"No stop after an unfilled exit: {broker.sells('SPY')}"

    # 9h: if the sell is rejected, the stop goes back and no new position is opened
    broker = held_position(tmp)
    broker.reject_market_sells = True
    write_bars(tmp, 50, 41)
    run_cycle(broker, tmp)
    assert broker.sells("SPY") == [stop], f"No stop after a rejected sell: {broker.sells('SPY')}"
    assert "sell rejected" in incidents.read_text(encoding="utf-8")

    # 9i: the stop triggers, or its cancel hangs, while the bot is closing the position: never sell twice
    for result, remaining in (("filled", []), ("pending_cancel", [stop])):
        broker = held_position(tmp)
        broker.cancel_result = result
        write_bars(tmp, 50, 41)
        run_cycle(broker, tmp)
        assert broker.sells("SPY") == remaining, f"Cancel ended as {result}: {broker.sells('SPY')}"
    assert "cancel of stop" in incidents.read_text(encoding="utf-8")

    # 9j: the circuit breaker keeps and restores stops but does not sell; the daily cap still allows exits
    for equity, expected in ((840.0, stop), (940.0, exit_order)):
        broker = held_position(tmp)
        broker.open_sells("SPY")[0].status = "canceled"
        state = paper_bot.BotState.load(tmp / "state_cycle.json")
        assert state.day_start_equity == 1000.0
        broker.equity = equity
        write_bars(tmp, 50, 41)
        run_cycle(broker, tmp)
        assert broker.sells("SPY") == [expected], f"Equity {equity}: {broker.sells('SPY')}"

    # ... and neither limit lets a new position open, even with free slots and fresh signals
    for equity in (840.0, 940.0):
        (tmp / "state_cycle.json").unlink()
        paper_bot.BotState(day_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d")).save(tmp / "state_cycle.json")
        broker = FakeBroker(equity=equity)
        write_bars(tmp)
        run_cycle(broker, tmp)
        assert broker.buys() == [], f"Bought while halted at equity {equity}: {broker.buys()}"

    # 9k: positions the bot did not open are never sold; without a stop they block new entries and are reported
    (tmp / "state_cycle.json").unlink()
    broker = FakeBroker()
    broker.add("XLE", "buy", 5)
    broker.fill()
    write_bars(tmp)
    run_cycle(broker, tmp)
    assert broker.sells("XLE") == [] and broker.buys() == ["XLE"]
    assert "XLE" in incidents.read_text(encoding="utf-8")

    broker.add("XLE", "sell", 5, type="stop", tif="gtc", stop_price=30.0)
    write_bars(tmp, *[41] * 11)  # both exit rules would apply to a position of the bot
    run_cycle(broker, tmp)
    assert broker.sells("XLE") == [stop], f"Sold a position the bot did not open: {broker.sells('XLE')}"

    # 9l: a half-filled entry, whose stop still sleeps, and a symbol without price data are reported
    broker = held_position(tmp)
    entry = next(o for o in broker.orders if o.symbol == "SPY" and o.side == "buy")
    entry.status = "partially_filled"
    (tmp / "data" / "clean" / "us" / "1d" / "QQQ.parquet").unlink()
    run_cycle(broker, tmp)
    report = incidents.read_text(encoding="utf-8")
    assert "SPY: entry is only partly filled" in report and "QQQ: no daily bars" in report

    # 9m: an entry that is still unfilled after a newer daily bar is cancelled instead of waiting for weeks
    (tmp / "state_cycle.json").unlink()
    write_bars(tmp)
    broker = FakeBroker()
    run_cycle(broker, tmp)
    run_cycle(broker, tmp)
    assert broker.buys() == CANDIDATES[:4]
    assert all(o.status == "new" for o in broker.orders if o.side == "buy"), "Fresh entry was cancelled"
    write_bars(tmp, 50)
    run_cycle(broker, tmp)
    assert all(o.status == "canceled" for o in broker.orders if o.side == "buy"), "Stale entry still open"

    print("[PASS] Test 9: Stops outlive the close, are restored when missing, and SW-04 exits sell once")


def test_patrol(tmp: Path) -> None:
    state_file, incidents = tmp / "state_cycle.json", paper_bot.INCIDENTS_MD
    now = datetime.now(timezone.utc)

    def patrol(broker: FakeBroker) -> tuple[bool, str]:
        """Runs the patrol; returns (all fine, newly logged incidents)."""
        orders_before = [(o.id, o.status) for o in broker.orders]
        size = len(incidents.read_text(encoding="utf-8")) if incidents.exists() else 0
        ok = run_cycle(broker, tmp, health_check.main) == 0
        assert [(o.id, o.status) for o in broker.orders] == orders_before, "Patrol touched orders"
        return ok, incidents.read_text(encoding="utf-8")[size:] if incidents.exists() else ""

    def state() -> paper_bot.BotState:
        return paper_bot.BotState.load(state_file)

    def edit_state(**changes) -> None:
        st = state()
        for name, value in changes.items():
            setattr(st, name, value)
        st.save(state_file)

    long_ago = (now - timedelta(hours=40)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 10a: everyday situations raise no alarm: queued entries, protected positions, a queued exit sale, a stop-out
    state_file.unlink(missing_ok=True)
    write_bars(tmp)
    broker = FakeBroker()
    run_cycle(broker, tmp)
    assert patrol(broker) == (True, ""), "False alarm for queued entries"
    broker.fill()
    assert patrol(broker) == (True, ""), "False alarm for protected positions"
    broker.trigger_stop("QQQ", 46.0)
    assert patrol(broker) == (True, ""), "False alarm after a stop-out"
    write_bars(tmp, 50, 41)
    run_cycle(broker, tmp)
    assert broker.sells("SPY")[0][0] == "market"
    assert patrol(broker) == (True, ""), "False alarm for a queued exit sale"
    assert not state().halted_new_entries

    # 10b: a missing or too small stop halts new entries
    for change in ({"status": "canceled"}, {"qty": "3"}):
        broker = held_position(tmp)
        vars(broker.open_sells("SPY")[0]).update(change)
        ok, logged = patrol(broker)
        assert not ok and "Open position SPY has NO active" in logged and "QQQ" not in logged, logged
        assert state().halted_new_entries

    # 10c: while an entry is still filling, its stop is not active yet
    broker = held_position(tmp)
    next(o for o in broker.orders if o.symbol == "SPY" and o.side == "buy").status = "partially_filled"
    assert "Open position SPY has NO active" in patrol(broker)[1]

    # 10d: an unknown position halts; a position of the bot does not, even if the local state was lost
    broker = held_position(tmp)
    edit_state(open_positions={})
    assert patrol(broker) == (True, ""), "False alarm after losing the local state"
    broker.add("XLE", "buy", 5, client_order_id="by-hand")
    broker.fill("2026-07-31")
    broker.add("XLE", "sell", 5, type="stop", stop_price=40.0)
    assert "Position mismatch" in patrol(broker)[1] and state().halted_new_entries

    # 10e: a position that vanished without a matching sale is a mismatch
    broker = held_position(tmp)
    del broker.positions["SPY"]
    assert "Position mismatch" in patrol(broker)[1]

    # 10f: a missed bot run is reported without a halt, so running the bot fixes it; without positions it is ignored
    broker = held_position(tmp)
    edit_state(last_heartbeat_utc=long_ago)
    ok, logged = patrol(broker)
    assert not ok and "Stale heartbeat" in logged and not state().halted_new_entries
    run_cycle(broker, tmp)
    assert patrol(broker) == (True, "")
    broker.sessions = broker.sessions[:1] + [(o + pd.Timedelta(days=1), c + pd.Timedelta(days=1)) for o, c in
                                             broker.sessions[1:]]  # next session has not opened: nothing is due yet
    broker.sessions.insert(0, tuple(t - pd.Timedelta(days=1) for t in broker.sessions[0]))
    edit_state(last_heartbeat_utc=long_ago)
    assert patrol(broker) == (True, ""), "Heartbeat reported before the next open"
    edit_state(last_heartbeat_utc=long_ago, open_positions={})
    assert patrol(FakeBroker()) == (True, ""), "Heartbeat reported with nothing to look after"

    # 10g: a -15% drawdown seen by the patrol stays latched on the next day
    broker = held_position(tmp)
    broker.equity = 840.0
    assert "Circuit breaker breached" in patrol(broker)[1]
    st = state()
    assert st.circuit_breaker_triggered
    assert not paper_bot.evaluate_risk_guards(st, 990.0, "2999-01-01")[0]

    # 10h: yesterday's starting equity is not used for today's loss
    broker = held_position(tmp)
    broker.equity = 940.0
    edit_state(day_utc="2026-01-01")
    assert patrol(broker) == (True, ""), "Loss of several days taken for a daily loss"
    broker.equity = 880.0
    assert "Daily loss limit" in patrol(broker)[1]

    # 10i: an order filling between two listing calls is looked at again before raising an alarm
    state_file.unlink()
    write_bars(tmp)
    broker = FakeBroker()
    run_cycle(broker, tmp)
    broker.fill_after_listing = True
    assert run_cycle(broker, tmp, health_check.main) == 0 and broker.positions

    # 10j: what the bot saved while the alert was being sent is kept
    broker = held_position(tmp)
    broker.open_sells("SPY")[0].status = "canceled"
    with mock.patch.object(health_check, "log_incident", lambda *a: edit_state(last_heartbeat_utc="2999-01-01T00:00:00Z")):
        run_cycle(broker, tmp, health_check.main)
    assert state().last_heartbeat_utc.startswith("2999") and state().halted_new_entries

    # 10k: if the broker cannot be asked, the patrol fails loudly but does not halt
    broker = held_position(tmp)
    broker.orders_down = True
    ok, logged = patrol(broker)
    assert not ok and "could not finish" in logged and not state().halted_new_entries

    print("[PASS] Test 10: Patrol finds real problems, raises no everyday false alarms and never touches orders")


def test_trade_log(tmp: Path) -> None:
    trades_csv = paper_bot.TRADES_CSV

    def rows() -> list[dict]:
        if not trades_csv.exists():
            return []
        with open(trades_csv, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    # 11a: open positions are not trades; a stop-out between bot runs is recorded by the patrol, once
    trades_csv.unlink(missing_ok=True)
    broker = held_position(tmp)
    run_cycle(broker, tmp, health_check.main)
    assert rows() == [], rows()
    stop = float(broker.open_sells("SPY")[0].stop_price)
    broker.trigger_stop("SPY", stop - 1)  # gap below the stop
    run_cycle(broker, tmp, health_check.main)
    run_cycle(broker, tmp, health_check.main)
    write_bars(tmp, 50)
    run_cycle(broker, tmp)
    assert len(rows()) == 1, f"Expected one trade: {rows()}"
    assert len([m for m in broker.messages if m.startswith("[平仓] SPY")]) == 1, broker.messages
    row = rows()[0]
    expected = {
        "trade_id": "sw04-SPY-2026-07-29", "strategy": "SW-04", "mode": "PAPER", "side": "LONG",
        "entry_time": "2026-07-30T13:30:00Z", "entry_price": "50.0", "size": "5", "stop": str(stop),
        "exit_price": str(round(stop - 1, 4)), "pnl": str(round((stop - 51) * 5, 2)),
        "r_multiple": str(round((stop - 51) / (50 - stop), 3)), "reason_out": "stop", "fees": "", "slippage": "",
    }
    assert {k: row[k] for k in expected} == expected, row

    # 11b: SW-04 exits are recorded with their reason, and each round trip of a symbol counts separately
    broker.price = 55.0
    write_bars(tmp, *[50] * 11)
    run_cycle(broker, tmp)
    broker.fill("2026-08-10")
    run_cycle(broker, tmp)
    assert [(r["trade_id"][5:8], r["reason_out"], r["pnl"]) for r in rows()[1:]] == [
        (sym, "time", "25.0") for sym in ("QQQ", "IWM", "SMH")
    ], rows()
    broker.add("SPY", "buy", 2, client_order_id="sw04-SPY-2026-08-20")
    broker.fill("2026-08-21")
    broker.add("SPY", "sell", 2, client_order_id="sw04-exit-SPY-2026-08-24-sma10")
    broker.price = 54.0
    broker.fill("2026-08-25")
    run_cycle(broker, tmp)
    assert len(rows()) == 5
    assert (rows()[4]["trade_id"], rows()[4]["pnl"], rows()[4]["reason_out"]) == ("sw04-SPY-2026-08-20", "-2.0", "sma10")
    assert rows()[4]["stop"] == rows()[4]["r_multiple"] == "", "Stop of an earlier trade was used"

    # 11c: a sale in two parts is one trade at the average price, recorded only when it is complete
    trades_csv.unlink()
    broker = held_position(tmp)
    broker.open_sells("SPY")[0].qty = "3"
    broker.trigger_stop("SPY", 45.0)
    run_cycle(broker, tmp, health_check.main)
    assert rows() == [], rows()
    broker.add("SPY", "sell", 2)
    broker.price = 40.0
    broker.fill("2026-08-01")
    run_cycle(broker, tmp, health_check.main)
    assert [(r["exit_price"], r["pnl"], r["reason_out"]) for r in rows()] == [("43.0", "-35.0", "stop+manual")], rows()

    # 11d: positions not opened by the bot, or enlarged by hand, are not logged as SW-04 trades
    trades_csv.unlink()
    broker = held_position(tmp)
    broker.add("SPY", "buy", 1, client_order_id="by-hand-1")
    broker.add("XLE", "buy", 1, client_order_id="by-hand-2")
    broker.fill("2026-07-31")
    broker.trigger_stop("SPY", 45.0, "2026-08-01")
    broker.add("XLE", "sell", 1)
    broker.fill("2026-08-03")
    run_cycle(broker, tmp, health_check.main)
    assert rows() == [], rows()

    # 11e: if trades.csv is locked (open in Excel), the bot goes on and the next run records the trade
    broker = held_position(tmp)
    broker.trigger_stop("SPY", 45.0)
    with mock.patch.object(paper_bot, "append_trade_csv", side_effect=PermissionError("locked")):
        run_cycle(broker, tmp)
    assert rows() == [] and "PermissionError: locked" in paper_bot.INCIDENTS_MD.read_text(encoding="utf-8")
    run_cycle(broker, tmp)
    assert len(rows()) == 1

    print("[PASS] Test 11: Every closed SW-04 trade is recorded once from the broker's fills")


def run_all_tests() -> None:
    # Redirect incidents.md and trades.csv to temp files so the production files stay clean
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        paper_bot.INCIDENTS_MD = tmp / "incidents_test.md"
        paper_bot.TRADES_CSV = tmp / "trades_test.csv"
        state_file = tmp / "state_test.json"

        # TEST 1: Live-mode guard blocks without exact phrase
        try:
            paper_bot.enforce_mode_guard("LIVE", "")
            raise AssertionError("Should have blocked LIVE mode without approval!")
        except PermissionError:
            print("[PASS] Test 1: MODE=LIVE blocked without '可以上实盘'")
        assert paper_bot.enforce_mode_guard("PAPER") == "PAPER"
        assert paper_bot.enforce_mode_guard("LIVE", "可以上实盘") == "LIVE"

        # TEST 2: Hard rule — No stop-loss -> No position
        for bad_stop in (None, 0.0, 100.0, 105.0):
            try:
                paper_bot.calculate_position_size(1000.0, 1000.0, 100.0, bad_stop)  # type: ignore
                raise AssertionError(f"Should have blocked stop={bad_stop}")
            except ValueError:
                pass
        print("[PASS] Test 2: Missing/invalid stop-loss strictly blocked")

        # TEST 3: Risk-based sizing (2% risk = $20, 25% max slot = $250 on $1000)
        qty, risk = paper_bot.calculate_position_size(1000.0, 1000.0, 50.0, 45.0)
        # stop_dist = $5 (10% stop), 2% risk = $20 -> target_alloc = $200 -> 4 shares ($200 <= $250 slot)
        assert qty == 4 and risk == 20.0, f"Unexpected sizing: qty={qty}, risk={risk}"
        qty2, risk2 = paper_bot.calculate_position_size(1000.0, 1000.0, 50.0, 48.0)
        # stop_dist = $2 (4% stop), 2% risk -> $500 target, capped by 25% slot ($250) -> 5 shares
        assert qty2 == 5 and risk2 == 10.0, f"Slot cap failed: qty={qty2}, risk={risk2}"
        print(f"[PASS] Test 3: Risk sizing & 25% slot cap verified (qty={qty}/$20 risk, capped qty={qty2}/$10 risk)")

        # TEST 4: Daily -5% loss cap halts new entries
        st = paper_bot.BotState(high_water_mark=1000.0, day_utc="2026-11-21", day_start_equity=1000.0)
        ok, reason = paper_bot.evaluate_risk_guards(st, 949.0, "2026-11-21")
        assert not ok and "DAILY_LOSS_CAP" in reason and st.halted_new_entries
        print(f"[PASS] Test 4: Daily -5% loss cap triggered halt ({reason})")

        # TEST 5: -15% Circuit Breaker halts permanently until manual reset
        st2 = paper_bot.BotState(high_water_mark=1000.0, day_utc="2026-11-21", day_start_equity=920.0)
        ok2, reason2 = paper_bot.evaluate_risk_guards(st2, 845.0, "2026-11-21")
        assert not ok2 and st2.circuit_breaker_triggered
        # Even on next day, circuit breaker MUST remain latched!
        ok_next, _ = paper_bot.evaluate_risk_guards(st2, 845.0, "2026-11-22")
        assert not ok_next and st2.circuit_breaker_triggered
        print(f"[PASS] Test 5: -15% Circuit Breaker latched across days ({reason2})")

        # TEST 6: Crash-Restart atomic state persistence
        st2.open_positions["NVDA"] = {"qty": 2, "stop": 118.50}
        st2.save(state_file)
        recovered = paper_bot.BotState.load(state_file)
        assert recovered.circuit_breaker_triggered is True
        assert recovered.high_water_mark == 1000.0
        assert recovered.open_positions["NVDA"]["stop"] == 118.50
        print("[PASS] Test 6: Crash-restart state recovery verified")

        # TEST 7: Hourly Health Check catches missing exchange stop-loss & stale heartbeat
        now = datetime.now(timezone.utc)
        st3 = paper_bot.BotState(
            high_water_mark=1000.0,
            day_utc="2026-11-21",
            day_start_equity=1000.0,
            last_heartbeat_utc=(now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            open_positions={"NVDA": {"qty": 2, "stop": 118.50}},
        )
        ok_hc, issues = health_check.run_health_check(
            state=st3,
            broker_positions={"NVDA": {"qty": 2}},
            protected=set(),  # Simulate missing stop on exchange!
            current_equity=1000.0,
            heartbeat_due=now - timedelta(minutes=2),
        )
        assert not ok_hc and len(issues) == 2 and st3.halted_new_entries
        assert paper_bot.INCIDENTS_MD.exists()
        print(f"[PASS] Test 7: Hourly Health Check caught missing stop + stale heartbeat ({issues})")

        # TEST 8: Running the bot again before orders fill must not buy twice
        test_no_duplicate_orders(tmp)

        # TEST 9: Every held position keeps a stop until it is sold by the SW-04 exit rules
        test_positions_keep_stops_and_exit(tmp)

        # TEST 10: The hourly patrol
        test_patrol(tmp)

        # TEST 11: The trade log needed for the 30-trade rule
        test_trade_log(tmp)

    print("\nALL 11 DAY-5 FAULT TESTS PASSED!")


if __name__ == "__main__":
    run_all_tests()
