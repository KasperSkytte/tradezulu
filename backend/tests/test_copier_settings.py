"""Every copy setting, exercised through the API a terminal actually calls.

The rules themselves are covered in ``test_copier_sizing`` and
``test_copier_risk``, as pure functions with their dataclasses handed to them
directly. That leaves a gap this file fills: whether a value the user typed
into the web form still means anything by the time an order is placed.

The path here is the real one, end to end -- ``PUT /api/accounts/{id}`` to save
the setting exactly as the form does, ``POST /api/agent/poll`` as the master's
terminal to publish a position, then ``POST /api/agent/poll`` as the slave's to
see what it is told to do. Nothing is mocked and no dataclass is built by hand,
so a setting that is saved under one name and read under another, or dropped in
the round trip, fails here and only here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import Account, CopyEvent, CopyLink, Trade

MASTER = ("5000", "Master-Server")
SLAVE = ("9001", "Slave-Server")


def symbol_spec(symbol="EURUSD", value_per_unit=100_000.0, volume_min=0.01,
                volume_step=0.01, volume_max=100.0):
    return {
        "symbol": symbol,
        "volume_min": volume_min,
        "volume_max": volume_max,
        "volume_step": volume_step,
        "value_per_unit": value_per_unit,
        "digits": 5,
    }


def poll_body(login, server, balance, equity, positions=(), symbols=None, results=()):
    return {
        "login": login,
        "server": server,
        "name": "Terminal",
        "currency": "USD",
        "balance": balance,
        "equity": equity,
        "positions": list(positions),
        "symbols": list(symbols if symbols is not None else [symbol_spec()]),
        "results": list(results),
    }


def position(position_id=1, ticket=1, symbol="EURUSD", direction="long",
             volume=1.0, price=1.1000, sl=1.0900, tp=0.0, profit=0.0,
             open_time=0, comment=""):
    return {
        "position_id": position_id,
        "ticket": ticket,
        "symbol": symbol,
        "direction": direction,
        "volume": volume,
        "open_price": price,
        "stop_loss": sl,
        "take_profit": tp,
        "profit": profit,
        "open_time": open_time,
        "comment": comment,
    }


@pytest.fixture()
def master(db):
    account = db.scalar(select(Account).where(Account.role == "master"))
    account.login, account.server = MASTER
    account.balance = account.equity = 100_000.0
    db.commit()
    return account


@pytest.fixture()
def slave(db, auth_client):
    created = auth_client.post(
        "/api/accounts",
        json={"login": SLAVE[0], "server": SLAVE[1], "name": "Slave",
              "password": "trade-password"},
    ).json()
    return db.get(Account, created["id"])


class Pair:
    """The two terminals, driven the way MetaTrader drives them."""

    def __init__(self, client, db, master, slave):
        self.client, self.db, self.master, self.slave = client, db, master, slave
        self.balance = self.equity = 10_000.0
        self.symbols = [symbol_spec()]
        self.held: list[dict] = []

    # -- configuration -----------------------------------------------------

    def configure(self, **settings):
        """Save settings through the form's own endpoint."""
        current = self.client.get("/api/accounts").json()
        row = next(a for a in current if a["id"] == self.slave.id)
        merged = {**row["settings"], **settings}
        response = self.client.put(
            f"/api/accounts/{self.slave.id}",
            json={
                "name": row["name"], "server": row["server"], "login": row["login"],
                "symbol_prefix": settings.pop("symbol_prefix", row["symbol_prefix"]),
                "symbol_suffix": settings.pop("symbol_suffix", row["symbol_suffix"]),
                "symbol_map": settings.pop("symbol_map", row["symbol_map"]),
                "settings": merged,
            },
        )
        assert response.status_code == 200, response.text
        self.db.expire_all()
        return response.json()

    def arm(self, dry_run=False):
        response = self.client.post(
            f"/api/accounts/{self.slave.id}/arm", json={"enabled": True, "dry_run": dry_run}
        )
        assert response.status_code == 200, response.text
        self.db.expire_all()

    # -- the terminals -----------------------------------------------------

    def master_holds(self, *positions):
        # Twice when it holds nothing. A snapshot that retracts everything is
        # only believed on the second telling, because "the master is flat" and
        # "this terminal cannot see the broker" arrive as the same message and
        # acting on the wrong one flattens every slave for good. In a live
        # terminal the confirmation is half a second away; here it is a second
        # call, and saying it once is what a test of that rule does.
        for _ in range(1 if positions else 2):
            response = self.client.post(
                "/api/agent/poll",
                json=poll_body(*MASTER, 100_000.0, 100_000.0, positions=positions),
            )
            assert response.status_code == 200, response.text
        self.db.expire_all()

    def slave_polls(self, results=(), positions=None):
        """One slave heartbeat. Returns the commands it was given."""
        response = self.client.post(
            "/api/agent/poll",
            json=poll_body(
                *SLAVE, self.balance, self.equity,
                positions=self.held if positions is None else positions,
                symbols=self.symbols, results=results,
            ),
        )
        assert response.status_code == 200, response.text
        self.db.expire_all()
        return response.json()["commands"]

    def fill(self, commands, ticket=500):
        """Report every open command as filled, as a terminal would next poll."""
        results = []
        for index, command in enumerate(commands):
            if command["action"] != "open":
                continue
            got = ticket + index
            results.append({
                "id": command["id"], "ok": True, "action": "open",
                "master_position_id": command["master_position_id"],
                "ticket": got, "symbol": command["symbol"],
                "direction": command["direction"], "volume": command["volume"],
                "price": 1.1000, "message": "filled",
            })
            self.held.append(position(
                position_id=got, ticket=got, symbol=command["symbol"],
                direction=command["direction"], volume=command["volume"],
                sl=command["stop_loss"], tp=command["take_profit"],
            ))
        return self.slave_polls(results=results)

    # -- what happened -----------------------------------------------------

    def skips(self):
        return self.db.scalars(
            select(CopyEvent).where(
                CopyEvent.slave_account_id == self.slave.id,
                CopyEvent.outcome == "skipped",
            ).order_by(CopyEvent.id)
        ).all()

    def last_skip(self):
        rows = self.skips()
        assert rows, "expected the trade to be skipped, but nothing was"
        return rows[-1]

    def banked(self, net_pnl, days_ago=0):
        """A closed trade in the slave's journal, which is where the rules that
        care about realised profit read from."""
        day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
        when = datetime.combine(day, datetime.min.time())
        self._banked = getattr(self, "_banked", 0) + 1
        self.db.add(Trade(
            account_id=self.slave.id, position_id=90_000 + self._banked,
            symbol="EURUSD", direction="long",
            opened_at=when, closed_at=when, trade_date=day,
            volume=0.1, closed_volume=0.1, entry_price=1.1, exit_price=1.11,
            net_pnl=net_pnl, gross_profit=net_pnl,
        ))
        self.db.commit()

    def halt_reason(self):
        self.db.refresh(self.slave)
        return self.slave.copy_halt_reason

    # -- time ---------------------------------------------------------------

    def master_held_since(self, seconds):
        """Backdate what the master is holding, as if it had been open a while.

        The snapshot on the master account is where a position's age lives, so
        this is the same state the server would be in after the master had sat
        in a trade for that long.
        """
        settings = dict(self.master.copy_settings or {})
        when = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        settings["_positions"] = [
            {**entry, "opened_at": when.isoformat()}
            for entry in (settings.get("_positions") or [])
        ]
        self.master.copy_settings = settings
        self.db.commit()
        self.db.expire_all()

    def clear_halt(self):
        response = self.client.post(f"/api/accounts/{self.slave.id}/resume")
        assert response.status_code == 200, response.text
        self.db.expire_all()


@pytest.fixture()
def pair(auth_client, db, master, slave):
    pair = Pair(auth_client, db, master, slave)
    # A new slave starts with a 2% cap on single-trade risk, which is the right
    # default and would quietly decide most of the tests below -- a 0.25 lot
    # trade on a 100 pip stop risks 2.5% of this account and never reaches the
    # sizing being tested. Each test turns on the one limit it is about.
    pair.configure(max_risk_percent_per_trade=0.0)
    return pair


def only_open(commands):
    opens = [c for c in commands if c["action"] == "open"]
    assert len(opens) == 1, f"expected exactly one open, got {commands}"
    return opens[0]


# --------------------------------------------------------------------------
# Sizing
# --------------------------------------------------------------------------


class TestSizingMode:
    """Each mode reaches the planner and decides the volume it claims to."""

    def test_fixed_lot_ignores_the_master_size(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.25)
        pair.arm()
        pair.master_holds(position(volume=4.0))
        assert only_open(pair.slave_polls())["volume"] == 0.25

    def test_multiplier_scales_the_master_size(self, pair):
        pair.configure(mode="multiplier", multiplier=0.5)
        pair.arm()
        pair.master_holds(position(volume=3.0))
        assert only_open(pair.slave_polls())["volume"] == 1.5

    def test_balance_ratio_scales_by_the_balances(self, pair):
        # Slave 10,000 against master 100,000: a tenth.
        pair.configure(mode="balance_ratio")
        pair.arm()
        pair.master_holds(position(volume=2.0))
        assert only_open(pair.slave_polls())["volume"] == 0.2

    def test_equity_ratio_uses_equity_not_balance(self, pair):
        pair.configure(mode="equity_ratio")
        pair.arm()
        pair.equity = 5_000.0  # half the balance, so half the balance-ratio size
        pair.master_holds(position(volume=2.0))
        assert only_open(pair.slave_polls())["volume"] == 0.1

    def test_risk_percent_sizes_from_the_stop(self, pair):
        # 1% of 10,000 is 100; a 100 pip stop at 100,000 per unit is 10 per lot.
        pair.configure(mode="risk_percent", risk_percent=1.0)
        pair.arm()
        pair.master_holds(position(volume=9.0, price=1.1000, sl=1.0900))
        assert only_open(pair.slave_polls())["volume"] == 0.1

    def test_risk_percent_refuses_a_trade_with_no_stop(self, pair):
        """The mode cannot size without one, so it declines to guess."""
        pair.configure(mode="risk_percent", risk_percent=1.0)
        pair.arm()
        pair.master_holds(position(volume=2.0, sl=0.0))
        assert pair.slave_polls() == []
        assert pair.last_skip().rule == "require_stop_loss"

    def test_a_fixed_amount_sizes_from_the_stop(self, pair):
        # A 100 pip stop at 100,000 per unit is 1,000 a lot, so 50 of risk is
        # 0.05 lots -- whatever the master traded and whatever this is worth.
        pair.configure(mode="risk_amount", risk_amount=50.0)
        pair.arm()
        pair.master_holds(position(volume=9.0, price=1.1000, sl=1.0900))
        assert only_open(pair.slave_polls())["volume"] == 0.05

    def test_a_fixed_amount_refuses_a_trade_with_no_stop(self, pair):
        pair.configure(mode="risk_amount", risk_amount=50.0)
        pair.arm()
        pair.master_holds(position(volume=2.0, sl=0.0))
        assert pair.slave_polls() == []
        assert pair.last_skip().rule == "require_stop_loss"

    def test_a_fixed_amount_of_nothing_copies_nothing(self, pair):
        """The default, so an account switched to this mode and left alone
        trades nothing rather than trading a guess."""
        pair.configure(mode="risk_amount", risk_amount=0.0)
        pair.arm()
        pair.master_holds(position(volume=2.0))
        assert pair.slave_polls() == []
        assert "no risk per trade is set" in pair.last_skip().message


class TestSizingLimits:
    def test_max_lot_clamps_the_result(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=5.0, max_lot=0.75)
        pair.arm()
        pair.master_holds(position())
        assert only_open(pair.slave_polls())["volume"] == 0.75

    def test_a_size_below_the_brokers_minimum_is_refused_not_rounded_up(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.004)
        pair.arm()
        pair.master_holds(position())
        assert pair.slave_polls() == []
        assert pair.last_skip().rule == "below_minimum"

    def test_min_lot_lifts_a_result_that_is_close(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.0999, min_lot=0.1)
        pair.arm()
        pair.master_holds(position())
        assert only_open(pair.slave_polls())["volume"] == 0.1


# --------------------------------------------------------------------------
# Per-trade risk
# --------------------------------------------------------------------------


class TestPerTradeRisk:
    def test_max_risk_percent_per_trade_refuses_an_oversized_stop(self, pair):
        # 1 lot with a 100 pip stop risks 1,000 -- 10% of a 10,000 account.
        pair.configure(mode="fixed_lot", fixed_lot=1.0, max_risk_percent_per_trade=2.0)
        pair.arm()
        pair.master_holds(position(sl=1.0900))
        assert pair.slave_polls() == []
        assert "risk" in pair.last_skip().rule

    def test_within_the_risk_cap_is_allowed(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_risk_percent_per_trade=2.0)
        pair.arm()
        pair.master_holds(position(sl=1.0900))
        assert only_open(pair.slave_polls())["volume"] == 0.1

    def test_the_lot_limit_refuses_rather_than_shrinking_when_told_to(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=2.0, max_lot=1.0, max_lot_refuses=True)
        pair.arm()
        pair.master_holds(position())
        assert pair.slave_polls() == []
        assert "lot" in pair.last_skip().rule

    def test_require_stop_loss_refuses_a_naked_trade(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, require_stop_loss=True)
        pair.arm()
        pair.master_holds(position(sl=0.0))
        assert pair.slave_polls() == []
        assert "stop" in pair.last_skip().rule

    def test_require_stop_loss_permits_one_that_has_a_stop(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, require_stop_loss=True)
        pair.arm()
        pair.master_holds(position(sl=1.0900))
        assert only_open(pair.slave_polls())


# --------------------------------------------------------------------------
# Exposure limits, which need a position already open to bite
# --------------------------------------------------------------------------


class TestExposureLimits:
    def _open_one(self, pair, **settings):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, **settings)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())

    def test_max_open_positions_blocks_the_second(self, pair):
        self._open_one(pair, max_open_positions=1)
        pair.master_holds(position(position_id=1, ticket=1),
                          position(position_id=2, ticket=2, symbol="EURUSD"))
        assert pair.slave_polls() == []
        assert "open" in pair.last_skip().rule

    def test_max_same_direction_blocks_another_long(self, pair):
        self._open_one(pair, max_same_direction=1)
        pair.master_holds(position(position_id=1, ticket=1),
                          position(position_id=2, ticket=2, direction="long"))
        assert pair.slave_polls() == []
        assert "direction" in pair.last_skip().rule

    def test_max_same_direction_still_allows_the_other_way(self, pair):
        self._open_one(pair, max_same_direction=1)
        pair.master_holds(position(position_id=1, ticket=1),
                          position(position_id=2, ticket=2, direction="short"))
        assert only_open(pair.slave_polls())["direction"] == "short"

    def test_max_positions_per_symbol_blocks_a_second_in_the_same_market(self, pair):
        self._open_one(pair, max_positions_per_symbol=1)
        pair.master_holds(position(position_id=1, ticket=1),
                          position(position_id=2, ticket=2, symbol="EURUSD"))
        assert pair.slave_polls() == []
        assert "symbol" in pair.last_skip().rule

    def test_max_total_lots_counts_the_incoming_trade(self, pair):
        self._open_one(pair, max_total_lots=0.15)
        pair.master_holds(position(position_id=1, ticket=1),
                          position(position_id=2, ticket=2))
        assert pair.slave_polls() == []
        assert "lots" in pair.last_skip().rule


# --------------------------------------------------------------------------
# Symbol filters
# --------------------------------------------------------------------------


class TestSymbolFilters:
    def test_a_blocked_symbol_is_not_copied(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, blocked_symbols=["EURUSD"])
        pair.arm()
        pair.master_holds(position())
        assert pair.slave_polls() == []
        assert "blocked" in pair.last_skip().rule

    def test_an_allowed_list_excludes_everything_else(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, allowed_symbols=["GBPUSD"])
        pair.arm()
        pair.master_holds(position(symbol="EURUSD"))
        assert pair.slave_polls() == []

    def test_an_allowed_list_permits_its_own_members(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, allowed_symbols=["EURUSD"])
        pair.arm()
        pair.master_holds(position())
        assert only_open(pair.slave_polls())

    def test_a_suffix_is_applied_to_the_slaves_symbol(self, pair):
        pair.symbols = [symbol_spec(symbol="EURUSD.r")]
        pair.configure(mode="fixed_lot", fixed_lot=0.1, symbol_suffix=".r")
        pair.arm()
        pair.master_holds(position(symbol="EURUSD"))
        assert only_open(pair.slave_polls())["symbol"] == "EURUSD.r"

    def test_an_explicit_map_wins(self, pair):
        pair.symbols = [symbol_spec(symbol="GOLD")]
        pair.configure(mode="fixed_lot", fixed_lot=0.1, symbol_map={"XAUUSD": "GOLD"})
        pair.arm()
        pair.master_holds(position(symbol="XAUUSD"))
        assert only_open(pair.slave_polls())["symbol"] == "GOLD"


# --------------------------------------------------------------------------
# Account-level limits: these halt rather than skip
# --------------------------------------------------------------------------


class TestAccountLimits:
    def test_equity_stop_percent_halts_and_flattens(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, equity_stop_percent=5.0)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())

        pair.equity = 9_000.0  # 10% below the day's open
        commands = pair.slave_polls()

        assert pair.halt_reason(), "the account should have halted"
        assert [c["action"] for c in commands] == ["close"]

    def test_equity_stop_amount_is_a_floor_not_a_loss(self, pair):
        """The setting is the equity to stop *at*, not the loss to stop after."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1, equity_stop_amount=9_500.0)
        pair.arm()
        pair.master_holds(position())
        pair.slave_polls()

        pair.equity = 9_600.0
        pair.slave_polls()
        assert not pair.halt_reason(), "still above the floor"

        pair.equity = 9_400.0
        pair.slave_polls()
        assert pair.halt_reason()

    def test_max_daily_drawdown_percent_halts(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0)
        pair.arm()
        pair.master_holds(position())
        pair.slave_polls()

        pair.equity = 9_600.0
        pair.slave_polls()
        assert pair.halt_reason()

    def test_stop_opening_halts_without_closing_anything(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0,
                       breach_action="stop_opening")
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())

        pair.equity = 9_600.0
        commands = pair.slave_polls()

        assert pair.halt_reason()
        assert [c for c in commands if c["action"] == "close"] == []

    def test_flatten_on_equity_stop_ignores_the_softer_limit(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0,
                       equity_stop_percent=20.0, breach_action="flatten_on_equity_stop")
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())

        pair.equity = 9_600.0  # past the daily limit, nowhere near the equity stop
        commands = pair.slave_polls()

        assert pair.halt_reason()
        assert [c for c in commands if c["action"] == "close"] == []

    def test_a_halted_account_opens_nothing_further(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0)
        pair.arm()
        pair.master_holds(position())
        pair.slave_polls()
        pair.equity = 9_600.0
        pair.slave_polls()

        pair.master_holds(position(position_id=2, ticket=2))
        assert [c for c in pair.slave_polls() if c["action"] == "open"] == []

    def test_resuming_clears_the_halt(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0)
        pair.arm()
        pair.master_holds(position())
        pair.slave_polls()
        pair.equity = 9_600.0
        pair.slave_polls()
        assert pair.halt_reason()

        pair.client.post(f"/api/accounts/{pair.slave.id}/resume")
        pair.db.expire_all()
        assert not pair.halt_reason()


# --------------------------------------------------------------------------
# Taking profit off the table
# --------------------------------------------------------------------------


class TestProfitRules:
    def _running_winner(self, pair, profit, **settings):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, **settings)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1, sl=1.0900))
        pair.fill(pair.slave_polls())
        pair.held[0]["profit"] = profit
        return pair.slave_polls()

    def test_take_profit_at_amount_closes_a_big_winner(self, pair):
        commands = self._running_winner(pair, 250.0, take_profit_at_amount=200.0)
        assert [c["action"] for c in commands] == ["close"]

    def test_a_smaller_winner_is_left_alone(self, pair):
        commands = self._running_winner(pair, 150.0, take_profit_at_amount=200.0)
        assert [c for c in commands if c["action"] == "close"] == []

    def test_take_profit_at_r_closes_at_the_multiple(self, pair):
        # 0.1 lots with a 100 pip stop risks 100, so 3R is 300.
        commands = self._running_winner(pair, 320.0, take_profit_at_r=3.0)
        assert [c["action"] for c in commands] == ["close"]

    def test_below_the_r_multiple_keeps_running(self, pair):
        commands = self._running_winner(pair, 180.0, take_profit_at_r=3.0)
        assert [c for c in commands if c["action"] == "close"] == []

    def test_a_daily_profit_target_stops_opening(self, pair):
        """Measured on profit actually banked, not on equity.

        A position running at +300 has been banked by nobody -- it can still be
        given back -- so the target reads the account's closed trades.
        """
        pair.configure(mode="fixed_lot", fixed_lot=0.1, daily_profit_target_percent=2.0)
        pair.arm()
        pair.master_holds(position())
        assert only_open(pair.slave_polls())

        pair.banked(300.0)  # 3% of a 10,000 account, taken today
        assert [c for c in pair.slave_polls() if c["action"] == "open"] == []
        assert pair.halt_reason()

    def test_below_the_daily_target_keeps_trading(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, daily_profit_target_percent=2.0)
        pair.arm()
        pair.banked(150.0)
        pair.master_holds(position())
        assert only_open(pair.slave_polls())

    def test_one_day_dominating_the_profit_trips_the_consistency_cap(self, pair):
        """A prop-firm rule: no single day may be most of the total profit."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1,
                       max_day_share_of_profit_percent=50.0)
        pair.arm()
        pair.banked(100.0, days_ago=3)
        pair.banked(100.0, days_ago=2)
        pair.banked(400.0)  # today is two thirds of the total

        pair.master_holds(position())
        assert [c for c in pair.slave_polls() if c["action"] == "open"] == []
        assert pair.halt_reason()

    def test_an_evenly_spread_week_is_fine(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1,
                       max_day_share_of_profit_percent=50.0)
        pair.arm()
        pair.banked(300.0, days_ago=3)
        pair.banked(300.0, days_ago=2)
        pair.banked(100.0)

        pair.master_holds(position())
        assert only_open(pair.slave_polls())


# --------------------------------------------------------------------------
# Mirroring and the lifecycle
# --------------------------------------------------------------------------


class TestMirroring:
    def test_a_moved_stop_is_pushed_to_the_slave(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, mirror_stops=True)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1, sl=1.0900))
        pair.fill(pair.slave_polls())

        pair.master_holds(position(position_id=1, ticket=1, sl=1.0950, tp=1.1200))
        commands = pair.slave_polls()

        modify = [c for c in commands if c["action"] == "modify"]
        assert len(modify) == 1
        assert modify[0]["stop_loss"] == pytest.approx(1.0950)
        assert modify[0]["take_profit"] == pytest.approx(1.1200)

    def test_mirroring_can_be_switched_off(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, mirror_stops=False)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1, sl=1.0900))
        pair.fill(pair.slave_polls())

        pair.master_holds(position(position_id=1, ticket=1, sl=1.0950))
        assert [c for c in pair.slave_polls() if c["action"] == "modify"] == []

    def test_the_masters_close_closes_the_copy(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())

        pair.master_holds()
        commands = pair.slave_polls()
        assert [c["action"] for c in commands] == ["close"]
        assert commands[0]["ticket"] == 500

    def test_one_master_trade_produces_exactly_one_order(self, pair):
        """The duplicate-order bug, from the terminal's side of the wire.

        A closed link for the same master position used to swallow the fill,
        so the planner re-opened on every poll. Ten polls, one order.
        """
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm(dry_run=True)
        pair.master_holds(position(position_id=1, ticket=1))
        pair.slave_polls()          # dry run records a link it never opened
        pair.arm(dry_run=False)     # going live must clear it

        opened = pair.fill(pair.slave_polls())
        for _ in range(10):
            opened += pair.slave_polls()

        assert [c for c in opened if c["action"] == "open"] == []
        links = pair.db.scalars(
            select(CopyLink).where(
                CopyLink.slave_account_id == pair.slave.id, CopyLink.status == "open"
            )
        ).all()
        assert len(links) == 1


class TestTheCopyDeadline:
    """How long a master trade stays worth copying.

    The bug this is about: an account halted at the daily profit target, then
    cleared hours later, opened everything the master had been holding all
    along -- each of them filled at a price that had moved on, and the first
    thing the account did on being let off its leash was lose money.
    """

    def test_clearing_a_halt_does_not_open_what_the_master_took_hours_ago(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=1_000)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))

        pair.slave.copy_halted = True
        pair.slave.copy_halt_reason = "the daily profit target was reached"
        pair.db.commit()
        assert pair.slave_polls() == []

        pair.master_held_since(seconds=3 * 3600)
        pair.clear_halt()

        assert [c for c in pair.slave_polls() if c["action"] == "open"] == []
        assert pair.last_skip().rule == "too_late"

    def test_clearing_a_halt_still_copies_what_the_master_takes_next(self, pair):
        """The refusal is about that one position's age, not about the account.

        Nothing latches: the trade the master takes after the halt is cleared
        is copied like any other, which is the whole point of clearing it.
        """
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=1_000)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.slave.copy_halted = True
        pair.db.commit()
        pair.slave_polls()
        pair.master_held_since(seconds=3 * 3600)
        pair.clear_halt()
        pair.slave_polls()

        pair.master_holds(
            position(position_id=1, ticket=1),
            position(position_id=2, ticket=2, symbol="EURUSD"),
        )
        opens = [c for c in pair.slave_polls() if c["action"] == "open"]
        assert [c["master_position_id"] for c in opens] == [2]

    def test_a_late_trade_is_logged_once(self, pair):
        """A skipped trade is a skipped trade. The age in the message grows on
        every poll, which used to make each one look like news."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=1_000)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.master_held_since(seconds=43)

        for _ in range(10):
            pair.slave_polls()

        late = [e for e in pair.skips() if e.rule == "too_late"]
        assert len(late) == 1
        link = pair.db.scalar(
            select(CopyLink).where(CopyLink.slave_account_id == pair.slave.id)
        )
        assert link.status == "expired"

    def test_the_deadline_is_adjustable(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=60_000)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.master_held_since(seconds=30)

        assert only_open(pair.slave_polls())["volume"] == pytest.approx(0.1)

    def test_zero_switches_it_off(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=0)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.master_held_since(seconds=5 * 86_400)

        assert only_open(pair.slave_polls())["volume"] == pytest.approx(0.1)

    def test_a_position_already_old_when_first_seen_is_not_copied(self, pair):
        """Nothing here was ever seen fresh: the master's terminal reports a
        position it has been holding for an hour, which is what happens when a
        master is added, or reconnects, mid-trade."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=1_000)
        pair.arm()
        now = 1_800_000_000
        body = poll_body(
            *MASTER, 100_000.0, 100_000.0,
            positions=[position(position_id=1, ticket=1, open_time=now - 3_600)],
        )
        body["server_time"] = now
        assert pair.client.post("/api/agent/poll", json=body).status_code == 200
        pair.db.expire_all()

        assert [c for c in pair.slave_polls() if c["action"] == "open"] == []
        assert pair.last_skip().rule == "too_late"

    def test_a_fill_a_fraction_of_a_second_old_is_still_copied(self, pair):
        """The broker reports whole seconds, so a fill 100ms back can read as a
        second old. That rounding must not eat a one-second deadline."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=1_000)
        pair.arm()
        now = 1_800_000_000
        body = poll_body(
            *MASTER, 100_000.0, 100_000.0,
            positions=[position(position_id=1, ticket=1, open_time=now - 1)],
        )
        body["server_time"] = now
        pair.client.post("/api/agent/poll", json=body)
        pair.db.expire_all()

        assert only_open(pair.slave_polls())["volume"] == pytest.approx(0.1)

    def test_the_terminal_is_told_what_is_left_of_the_deadline(self, pair):
        """The order still has to reach the broker. The terminal refuses it if
        the budget has run out on the way, so it is handed the remainder rather
        than the whole second."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=1_000)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.master_held_since(seconds=0.4)

        command = only_open(pair.slave_polls())
        assert 0 < command["max_age_ms"] <= 700


class TestATerminalThatHasNotSyncedYet:
    """A terminal just launched knows its login and nothing else.

    Its heartbeat is recognised, and it reports a balance and an equity of
    zero until it has synced. With an equity floor set, that zero used to halt
    the account on the spot -- and again after every clear, because clearing
    re-measures the day from the same zero -- while the account itself traded
    perfectly well from anywhere else.
    """

    def test_its_zero_does_not_trip_the_equity_floor(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, equity_stop_amount=100.0)
        pair.slave.balance = pair.slave.equity = 0.0
        pair.slave.day_start_equity = pair.slave.peak_equity = 0.0
        pair.db.commit()
        pair.arm()
        pair.balance = pair.equity = 0.0

        pair.master_holds(position(position_id=1, ticket=1))
        assert pair.slave_polls() == []
        assert not pair.halt_reason()
        assert pair.last_skip().rule == "equity_unknown"

    def test_it_copies_once_it_has_synced(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, equity_stop_amount=100.0)
        pair.slave.balance = pair.slave.equity = 0.0
        pair.slave.day_start_equity = pair.slave.peak_equity = 0.0
        pair.db.commit()
        pair.arm()
        pair.balance = pair.equity = 0.0
        pair.master_holds(position(position_id=1, ticket=1))
        pair.slave_polls()

        pair.balance = pair.equity = 10_000.0
        pair.master_holds(
            position(position_id=1, ticket=1), position(position_id=2, ticket=2)
        )
        opens = [c for c in pair.slave_polls() if c["action"] == "open"]
        assert opens
        assert not pair.halt_reason()


class TestDryRun:
    def test_nothing_is_sent_to_the_terminal(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm(dry_run=True)
        pair.master_holds(position())
        assert pair.slave_polls() == []

    def test_but_it_still_records_what_it_would_have_done(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm(dry_run=True)
        pair.master_holds(position())
        pair.slave_polls()

        events = pair.db.scalars(
            select(CopyEvent).where(
                CopyEvent.slave_account_id == pair.slave.id,
                CopyEvent.outcome == "dry_run",
            )
        ).all()
        assert len(events) == 1
        assert events[0].volume == 0.1

    def test_disarming_stops_everything(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm()
        pair.client.post(
            f"/api/accounts/{pair.slave.id}/arm", json={"enabled": False, "dry_run": True}
        )
        pair.master_holds(position())
        assert pair.slave_polls() == []


class TestTheOneLotLimit:
    """One number, one decision -- and settings written before that still work.

    There were two: ``max_lot`` cut the order down and ``max_lot_per_trade``
    threw it away. Both could hold different numbers, only the smaller ever
    spoke, and the form gave no clue which was in charge.
    """

    def test_an_old_refusal_setting_still_refuses(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=2.0, max_lot_per_trade=1.0)
        pair.arm()
        pair.master_holds(position())

        assert pair.slave_polls() == []
        assert pair.last_skip().rule == "max_lot"

    def test_an_old_cap_still_caps(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=5.0, max_lot=0.75)
        pair.arm()
        pair.master_holds(position())

        assert only_open(pair.slave_polls())["volume"] == 0.75

    def test_with_both_set_the_stricter_behaviour_is_kept(self, pair):
        """Refusing outranks capping: it is what the account was already doing."""
        pair.configure(mode="fixed_lot", fixed_lot=2.0, max_lot=1.5, max_lot_per_trade=1.0)
        pair.arm()
        pair.master_holds(position())

        assert pair.slave_polls() == []
        assert pair.last_skip().rule == "max_lot"

    def test_the_old_key_is_gone_once_the_settings_are_saved(self, pair, db):
        """Rewritten once, rather than reinterpreted on every read."""
        pair.configure(mode="fixed_lot", fixed_lot=2.0, max_lot_per_trade=1.0)

        db.expire_all()
        stored = db.get(Account, pair.slave.id).copy_settings

        assert "max_lot_per_trade" not in stored
        assert (stored["max_lot"], stored["max_lot_refuses"]) == (1.0, True)

    def test_choosing_cap_afterwards_sticks(self, pair):
        """The account edited once must not go back to refusing on the next save."""
        pair.configure(mode="fixed_lot", fixed_lot=5.0, max_lot_per_trade=1.0)
        pair.configure(max_lot=0.75, max_lot_refuses=False)
        pair.arm()
        pair.master_holds(position())

        assert only_open(pair.slave_polls())["volume"] == 0.75


# --------------------------------------------------------------------------
# What must keep working when something else has gone wrong
# --------------------------------------------------------------------------


class TestAHaltedSlaveIsStillManaged:
    """A halt stops new trades. It must not abandon the ones already open."""

    def _halted_with_a_copy(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0,
                       breach_action="stop_opening")
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())
        pair.equity = 9_600.0
        pair.slave_polls()
        assert pair.halt_reason()

    def test_the_masters_close_is_still_copied(self, pair):
        self._halted_with_a_copy(pair)
        pair.master_holds()
        assert [c["action"] for c in pair.slave_polls()] == ["close"]

    def test_a_moved_stop_is_still_copied(self, pair):
        self._halted_with_a_copy(pair)
        pair.master_holds(position(position_id=1, ticket=1, sl=1.0990))
        assert [c["action"] for c in pair.slave_polls()] == ["modify"]

    def test_a_flatten_the_broker_refused_is_tried_again(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_daily_drawdown_percent=3.0)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())
        pair.equity = 9_600.0
        close = pair.slave_polls()[0]

        assert [c["action"] for c in pair.slave_polls(results=[refused(close)])] == ["close"]

    def test_the_halt_is_logged_once(self, pair):
        self._halted_with_a_copy(pair)
        for _ in range(5):
            pair.slave_polls()
        halts = pair.db.scalars(select(CopyEvent).where(CopyEvent.outcome == "halted")).all()
        assert len(halts) == 1


def refused(command, message="close rejected (10018) Market closed"):
    return {
        "id": command["id"], "ok": False, "action": command["action"],
        "master_position_id": command["master_position_id"], "ticket": 0,
        "symbol": command["symbol"], "volume": command["volume"], "message": message,
    }


class TestATerminalThatCannotSeeItsPositions:
    """An empty report from a slave is as untrustworthy as one from the master."""

    def _an_old_copy(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())
        link = pair.db.scalar(select(CopyLink).where(CopyLink.slave_account_id == pair.slave.id))
        link.opened_at = datetime.now(timezone.utc) - timedelta(hours=1)
        pair.db.commit()

    def _poll(self, pair, positions, **extra):
        body = poll_body(*SLAVE, pair.balance, pair.equity, positions=positions,
                         symbols=pair.symbols)
        response = pair.client.post("/api/agent/poll", json={**body, **extra})
        assert response.status_code == 200, response.text
        pair.db.expire_all()
        return response.json()["commands"]

    def test_losing_the_broker_does_not_close_the_books(self, pair):
        self._an_old_copy(pair)
        assert self._poll(pair, [], connected=False) == []
        link = pair.db.scalar(select(CopyLink).where(CopyLink.slave_account_id == pair.slave.id))
        assert link.status == "open"

    def test_a_copy_that_comes_back_is_managed_again(self, pair):
        # Connected but not synchronised yet: the state every terminal passes
        # through in the first second after a restart.
        self._an_old_copy(pair)
        assert self._poll(pair, [], connected=True) == []
        pair.slave_polls()
        pair.master_holds()
        assert [c["action"] for c in pair.slave_polls()] == ["close"]

    def test_a_fill_not_in_the_list_yet_is_not_opened_twice(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1, max_copy_delay_ms=0)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        command = pair.slave_polls()[0]
        done = {**refused(command, "filled"), "ok": True, "ticket": 500, "price": 1.1}
        assert pair.slave_polls(results=[done], positions=[]) == []


class TestWhatTheBrokerKeepsRefusing:
    def test_a_refused_close_is_retried_at_once_and_then_backed_off(self, pair):
        """A close at a shut market used to go out twice a second until it
        opened: a few hundred thousand orders over a weekend."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())
        pair.master_holds()

        sent, results = 0, []
        for _ in range(20):
            commands = pair.slave_polls(results=results)
            sent += len(commands)
            results = [refused(c) for c in commands]
        assert 3 <= sent <= 5

        # Never given up on: once the wait is over it goes out again.
        for event in pair.db.scalars(select(CopyEvent)).all():
            event.created_at = event.created_at - timedelta(minutes=5)
        pair.db.commit()
        assert [c["action"] for c in pair.slave_polls()] == ["close"]


class TestSavingSettings:
    def test_the_masters_positions_survive_it(self, pair):
        """They live beside the settings. Losing them reads as the master
        having closed everything, and every slave closes to match."""
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        pair.fill(pair.slave_polls())

        response = pair.client.put(
            f"/api/accounts/{pair.master.id}",
            json={"name": "renamed", "login": MASTER[0], "server": MASTER[1], "settings": {}},
        )
        assert response.status_code == 200, response.text
        assert pair.slave_polls() == []


class TestFineLotSteps:
    def test_a_thousandth_of_a_lot_is_not_rounded_up(self, pair):
        pair.symbols = [{**symbol_spec(), "volume_min": 0.001, "volume_step": 0.001}]
        pair.configure(mode="fixed_lot", fixed_lot=0.007)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1))
        assert [c["volume"] for c in pair.slave_polls()] == [0.007]


class TestPartialCloses:
    """The master takes some off; every copy gives up the same share."""

    def _copied(self, pair, lots=0.1, **settings):
        pair.configure(mode="fixed_lot", fixed_lot=lots, **settings)
        pair.arm()
        pair.master_holds(position(position_id=1, ticket=1, volume=1.0))
        pair.fill(pair.slave_polls())

    def _master_keeps(self, pair, volume, **changes):
        pair.master_holds(position(position_id=1, ticket=1, volume=volume, **changes))
        return pair.slave_polls()

    def _carry_out(self, pair, commands):
        for command in commands:
            assert command["action"] == "reduce"
            pair.held[0]["volume"] = command["keep"]

    def test_half_off_the_master_is_half_off_the_slave(self, pair):
        self._copied(pair)
        commands = self._master_keeps(pair, 0.5)
        assert [(c["action"], c["ticket"], c["volume"], c["keep"]) for c in commands] == [
            ("reduce", 500, 0.05, 0.05)
        ]
        self._carry_out(pair, commands)
        assert pair.slave_polls() == []

    def test_several_in_a_row_do_not_drift(self, pair):
        self._copied(pair)
        kept = []
        for left in (0.75, 0.5, 0.25):
            self._carry_out(pair, self._master_keeps(pair, left))
            kept.append(pair.held[0]["volume"])
        assert kept == [0.08, 0.05, 0.03]
        pair.master_holds()
        assert [c["action"] for c in pair.slave_polls()] == ["close"]

    def test_a_stop_moved_at_the_same_time_follows_too(self, pair):
        self._copied(pair)
        commands = self._master_keeps(pair, 0.5, sl=1.1000)
        assert [c["action"] for c in commands] == ["reduce", "modify"]

    def test_it_does_not_depend_on_mirroring_stops(self, pair):
        self._copied(pair, mirror_stops=False)
        assert [c["action"] for c in self._master_keeps(pair, 0.5)] == ["reduce"]

    def test_a_halted_slave_reduces_as_well(self, pair):
        self._copied(pair, max_daily_drawdown_percent=3.0, breach_action="stop_opening")
        pair.equity = 9_600.0
        pair.slave_polls()
        assert pair.halt_reason()
        assert [c["action"] for c in self._master_keeps(pair, 0.5)] == ["reduce"]

    def test_the_smallest_lot_stays_whole_and_says_so_once(self, pair):
        self._copied(pair, lots=0.01)
        for _ in range(5):
            assert self._master_keeps(pair, 0.5) == []
        assert [e.rule for e in pair.skips()] == ["partial_too_small"]
        pair.master_holds()
        assert [c["action"] for c in pair.slave_polls()] == ["close"]

    def test_it_never_goes_under_the_brokers_minimum(self, pair):
        self._copied(pair, lots=0.02)
        assert [c["keep"] for c in self._master_keeps(pair, 0.1)] == [0.01]

    def test_a_copy_already_reduced_by_hand_is_left_alone(self, pair):
        self._copied(pair)
        pair.held[0]["volume"] = 0.04
        assert self._master_keeps(pair, 0.5) == []

    def test_the_master_adding_to_a_trade_adds_nothing(self, pair):
        self._copied(pair)
        assert self._master_keeps(pair, 2.0) == []
        assert self._master_keeps(pair, 1.0) == []

    def test_a_partly_filled_copy_is_measured_from_what_it_got(self, pair):
        self._copied(pair)
        link = pair.db.scalar(select(CopyLink))
        link.slave_volume = pair.held[0]["volume"] = 0.06
        pair.db.commit()
        assert [c["keep"] for c in self._master_keeps(pair, 0.5)] == [0.03]

    def test_a_copy_from_before_this_existed_is_measured_from_now(self, pair):
        self._copied(pair)
        link = pair.db.scalar(select(CopyLink))
        link.master_volume = 0.0
        pair.db.commit()
        assert self._master_keeps(pair, 0.8) == []
        assert [c["keep"] for c in self._master_keeps(pair, 0.4)] == [0.05]

    def test_a_refusal_backs_off(self, pair):
        self._copied(pair)
        results, sent = [], 0
        for _ in range(12):
            pair.master_holds(position(position_id=1, ticket=1, volume=0.5))
            commands = pair.slave_polls(results=results)
            sent += len(commands)
            results = [refused(c) for c in commands]
        assert 3 <= sent <= 5

    def test_a_rehearsal_records_it_once(self, pair):
        pair.configure(mode="fixed_lot", fixed_lot=0.1)
        pair.arm(dry_run=True)
        pair.master_holds(position(position_id=1, ticket=1, volume=1.0))
        pair.slave_polls()
        for _ in range(3):
            assert self._master_keeps(pair, 0.5) == []
        events = pair.db.scalars(select(CopyEvent).where(CopyEvent.action == "reduce")).all()
        assert [(e.outcome, e.volume) for e in events] == [("dry_run", 0.05)]
        assert pair.db.scalar(select(CopyLink)).slave_volume == 0.05
