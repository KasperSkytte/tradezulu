"""What the copier should do, given a master and a slave.

Still pure: this module decides, it does not execute. The result is a list of
:class:`Action` objects that an executor turns into broker calls, which means
the whole decision surface — including every refusal and every prop-firm rule
— is testable without a broker, a terminal or a network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum

from .risk import (
    BreachAction,
    Decision,
    OpenPosition,
    RiskConfig,
    SlaveSnapshot,
    Verdict,
    check_account_guards,
    check_consistency,
    check_trade_gates,
    positions_to_close_early,
)
from .sizing import (
    AccountState,
    MasterTrade,
    SizingConfig,
    SymbolSpec,
    compute_volume,
    round_to_step,
)
from .symbols import SymbolRules, resolve


class ActionType(str, Enum):
    OPEN = "open"
    CLOSE = "close"
    MODIFY = "modify"
    #: Close part of a copy, because the master closed part of its trade.
    REDUCE = "reduce"
    #: Recorded, not executed: a copy that was considered and refused.
    SKIP = "skip"
    #: Account-level stop.
    HALT = "halt"


@dataclass
class Action:
    type: ActionType
    master_position_id: int
    symbol: str = ""
    slave_symbol: str = ""
    direction: str = ""
    volume: float = 0.0
    stop_loss: float | None = None
    take_profit: float | None = None
    #: Set on CLOSE/MODIFY/REDUCE for a position we already own.
    slave_position_id: int | None = None
    #: On REDUCE, the lots to be left with. ``volume`` is what that closes, but
    #: this is what the terminal is told: carrying it out twice changes nothing.
    keep: float = 0.0
    #: On OPEN, the size of the master's trade this copy was measured against.
    master_volume: float = 0.0
    reason: str = ""
    rule: str = ""


@dataclass
class MasterPosition:
    """A live position on the master account."""

    position_id: int
    symbol: str
    direction: str
    volume: float
    open_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    #: When the master actually entered, in UTC, as well as it can be known --
    #: the earlier of what its terminal reported and when this server first
    #: heard of the position. ``None`` means nobody knows, and an unknown age
    #: is not treated as a late one.
    opened_at: datetime | None = None

    def age_ms(self, now: datetime) -> float | None:
        """How long ago the master took this trade, in milliseconds."""
        if self.opened_at is None:
            return None
        return (now - self.opened_at).total_seconds() * 1000.0


@dataclass
class CopiedPosition:
    """A position this slave already holds because of the master."""

    master_position_id: int
    slave_position_id: int
    slave_symbol: str
    direction: str
    volume: float
    open_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    profit: float = 0.0
    #: What the master and this slave each held when the copy was made. Zero
    #: when not known, and then a partial close cannot be measured.
    master_volume: float = 0.0
    opened_volume: float = 0.0


@dataclass
class SlaveContext:
    """Everything about one slave at the moment of a decision."""

    account_id: int
    account: AccountState
    snapshot: SlaveSnapshot
    sizing: SizingConfig
    risk: RiskConfig
    symbol_rules: SymbolRules = field(default_factory=SymbolRules)
    #: Symbols the slave's broker actually offers.
    available_symbols: list[str] = field(default_factory=list)
    #: Contract specs by the *slave's* symbol name.
    specs: dict[str, SymbolSpec] = field(default_factory=dict)
    copied: list[CopiedPosition] = field(default_factory=list)
    halted: bool = False
    #: How long after the master's entry a copy is still worth placing, in
    #: milliseconds. Past it the trade is refused once and for good rather than
    #: filled at a price the master never traded -- see :func:`_plan_open`.
    #: Zero switches the deadline off.
    max_copy_delay_ms: int = 0


def _price_changed(a: float | None, b: float | None, digits: int) -> bool:
    """Whether two price levels differ by more than rounding noise."""
    if a is None and b is None:
        return False
    if a is None or b is None:
        return True
    return round(abs(a - b), digits + 1) > 10 ** -(digits)


def plan(
    master_positions: list[MasterPosition],
    master_account: AccountState,
    context: SlaveContext,
    today: date,
    *,
    mirror_stops: bool = True,
    now: datetime | None = None,
) -> list[Action]:
    """The actions this slave should take right now.

    Order matters. Closes come before opens so freeing a slot can immediately
    admit a new trade, and an account-level halt short-circuits everything
    that would add exposure.
    """
    now = now or datetime.now(timezone.utc)
    actions: list[Action] = []
    by_master_id = {p.position_id: p for p in master_positions}
    copied_by_master = {c.master_position_id: c for c in context.copied}

    # --- 1. the master closed something, so we do too --------------------
    for copied in context.copied:
        if copied.master_position_id not in by_master_id:
            actions.append(
                Action(
                    ActionType.CLOSE,
                    copied.master_position_id,
                    slave_symbol=copied.slave_symbol,
                    slave_position_id=copied.slave_position_id,
                    volume=copied.volume,
                    reason="the master closed this position",
                    rule="mirror_close",
                )
            )

    # --- 2. prop-firm shaping: bank outsized winners ---------------------
    open_as_positions = [
        OpenPosition(
            symbol=c.slave_symbol,
            direction=c.direction,
            volume=c.volume,
            entry_price=c.open_price,
            profit=c.profit,
            stop_loss=c.stop_loss,
            master_position_id=c.master_position_id,
        )
        for c in context.copied
    ]
    already_closing = {a.master_position_id for a in actions}
    for position, why in positions_to_close_early(
        open_as_positions, context.risk, context.specs
    ):
        if position.master_position_id in already_closing:
            continue
        copied = copied_by_master.get(position.master_position_id or -1)
        if copied is None:
            continue
        actions.append(
            Action(
                ActionType.CLOSE,
                copied.master_position_id,
                slave_symbol=copied.slave_symbol,
                slave_position_id=copied.slave_position_id,
                volume=copied.volume,
                reason=why,
                rule="take_profit_early",
            )
        )
        already_closing.add(copied.master_position_id)

    # --- 3. account guards ------------------------------------------------
    guard = check_account_guards(context.snapshot, context.risk)
    if guard.allowed:
        guard = check_consistency(context.snapshot, context.risk, today)

    if guard.verdict is Verdict.HALT:
        # Said once. The guard usually stays tripped, and what it closes is
        # asked for again below until the broker has actually closed it.
        if not context.halted:
            actions.append(
                Action(
                    ActionType.HALT,
                    0,
                    reason=guard.reason,
                    rule=guard.rule,
                )
            )
        if context.risk.breach_action is BreachAction.CLOSE_ALL or (
            context.risk.breach_action is BreachAction.FLATTEN_ON_EQUITY_STOP
            and guard.rule.startswith("equity_stop")
        ):
            for copied in context.copied:
                if copied.master_position_id in already_closing:
                    continue
                actions.append(
                    Action(
                        ActionType.CLOSE,
                        copied.master_position_id,
                        slave_symbol=copied.slave_symbol,
                        slave_position_id=copied.slave_position_id,
                        volume=copied.volume,
                        reason=f"flattening: {guard.reason}",
                        rule=guard.rule,
                    )
                )
                already_closing.add(copied.master_position_id)
        # Nothing below this point may add exposure.
        return actions + _mirror_actions(
            by_master_id, context, already_closing, mirror_stops
        )

    if guard.verdict is Verdict.SKIP:
        # A guard that refuses rather than halts -- an equity nobody can read,
        # so far. Nothing new is opened, because sizing it would divide by a
        # figure that is not there, but what is open is still managed and no
        # latch is set: the next pass after the terminal logs back in copies
        # again without anyone clearing anything.
        actions.append(Action(ActionType.SKIP, 0, reason=guard.reason, rule=guard.rule))
        return actions + _mirror_actions(
            by_master_id, context, already_closing, mirror_stops
        )

    if context.halted:
        # Halted earlier and not yet reset: mirror management, open nothing.
        return actions + _mirror_actions(
            by_master_id, context, already_closing, mirror_stops
        )

    # --- 4. mirror stop/target changes on what we hold --------------------
    actions += _mirror_actions(by_master_id, context, already_closing, mirror_stops)

    # --- 5. the master opened something new ------------------------------
    # Track the effect of this same pass, so two new master trades cannot both
    # slip past a "max 1 open position" limit in one cycle.
    pending = list(context.snapshot.open_positions)
    for master in master_positions:
        if master.position_id in copied_by_master:
            continue

        action = _plan_open(master, master_account, context, pending, today, now)
        actions.append(action)
        if action.type is ActionType.OPEN:
            pending.append(
                OpenPosition(
                    symbol=action.slave_symbol,
                    direction=action.direction,
                    volume=action.volume,
                    entry_price=master.open_price,
                    stop_loss=action.stop_loss,
                )
            )

    return actions


def _reduce_actions(
    by_master_id: dict[int, MasterPosition],
    context: SlaveContext,
    already_closing: set[int],
) -> list[Action]:
    """Take the same share off each copy as the master has taken off its trade.

    Worked out from what both sides opened with rather than from the last step,
    so a trade closed in four parts comes down in four parts without drifting,
    and a pass that is repeated asks for nothing new. A copy already smaller
    than that -- reduced by hand, say -- is left as it is, and a master that
    adds to a trade adds nothing here: that is new risk nobody sized.
    """
    out: list[Action] = []
    for copied in context.copied:
        master = by_master_id.get(copied.master_position_id)
        if master is None or copied.master_position_id in already_closing:
            continue
        if copied.master_volume <= 0 or copied.opened_volume <= 0:
            continue
        share = master.volume / copied.master_volume
        if share >= 1:
            continue
        spec = context.specs.get(copied.slave_symbol.upper())
        if spec is None:
            continue

        # Down to the lot step, so never a larger share than the master closed,
        # and never below the smallest position the broker will hold.
        excess = min(
            copied.volume - copied.opened_volume * share, copied.volume - spec.volume_min
        )
        volume = round_to_step(excess, spec.volume_step) if excess > 0 else 0.0
        if volume <= 0 or volume < spec.volume_min:
            if copied.volume >= copied.opened_volume:
                out.append(
                    Action(
                        ActionType.SKIP,
                        copied.master_position_id,
                        symbol=master.symbol,
                        slave_symbol=copied.slave_symbol,
                        direction=copied.direction,
                        reason=(
                            f"the master closed {1 - share:.0%} of this, and "
                            f"{copied.volume:g} lots is too small to split that way -- "
                            "it stays open until the master closes the rest"
                        ),
                        rule="partial_too_small",
                    )
                )
            continue
        out.append(
            Action(
                ActionType.REDUCE,
                copied.master_position_id,
                slave_symbol=copied.slave_symbol,
                direction=copied.direction,
                slave_position_id=copied.slave_position_id,
                volume=volume,
                keep=round(copied.volume - volume, 8),
                reason=f"the master closed {1 - share:.0%} of this position",
                rule="mirror_partial",
            )
        )
    return out


def _mirror_actions(
    by_master_id: dict[int, MasterPosition],
    context: SlaveContext,
    already_closing: set[int],
    mirror_stops: bool,
) -> list[Action]:
    out = _reduce_actions(by_master_id, context, already_closing)
    if not mirror_stops:
        return out

    for copied in context.copied:
        if copied.master_position_id in already_closing:
            continue
        master = by_master_id.get(copied.master_position_id)
        if master is None:
            continue

        spec = context.specs.get(copied.slave_symbol.upper())
        digits = spec.digits if spec else 5
        stop_moved = _price_changed(master.stop_loss, copied.stop_loss, digits)
        target_moved = _price_changed(master.take_profit, copied.take_profit, digits)
        if not (stop_moved or target_moved):
            continue

        changes = []
        if stop_moved:
            changes.append("stop")
        if target_moved:
            changes.append("target")
        out.append(
            Action(
                ActionType.MODIFY,
                copied.master_position_id,
                slave_symbol=copied.slave_symbol,
                slave_position_id=copied.slave_position_id,
                stop_loss=master.stop_loss,
                take_profit=master.take_profit,
                reason=f"the master moved its {' and '.join(changes)}",
                rule="mirror_levels",
            )
        )
    return out


def _plan_open(
    master: MasterPosition,
    master_account: AccountState,
    context: SlaveContext,
    pending: list[OpenPosition],
    today: date,
    now: datetime,
) -> Action:
    # Late is the same as wrong. A copy is worth having because it is the
    # master's trade at the master's price; minutes or hours later it is a
    # different trade at a price nobody chose -- which is exactly what a
    # cleared halt used to produce, opening everything the master had been
    # holding all along as if it had just been taken.
    #
    # Refused rather than deferred: the age only grows, so this position is
    # refused on this pass and on every pass after it. Nothing retries.
    age = master.age_ms(now)
    if context.max_copy_delay_ms > 0 and age is not None and age > context.max_copy_delay_ms:
        return Action(
            ActionType.SKIP,
            master.position_id,
            symbol=master.symbol,
            direction=master.direction,
            reason=(
                f"the master opened this {age / 1000:,.1f}s ago, past the "
                f"{context.max_copy_delay_ms}ms copy window -- too late to be "
                "the same trade"
            ),
            rule="too_late",
        )

    slave_symbol = resolve(master.symbol, context.symbol_rules, context.available_symbols)
    if slave_symbol is None:
        return Action(
            ActionType.SKIP,
            master.position_id,
            symbol=master.symbol,
            direction=master.direction,
            reason=f"this broker has no symbol matching {master.symbol}",
            rule="symbol_not_found",
        )

    spec = context.specs.get(slave_symbol.upper())
    if spec is None:
        return Action(
            ActionType.SKIP,
            master.position_id,
            symbol=master.symbol,
            slave_symbol=slave_symbol,
            direction=master.direction,
            reason=f"no contract specification for {slave_symbol}",
            rule="missing_symbol_spec",
        )

    trade = MasterTrade(
        symbol=master.symbol,
        direction=master.direction,
        volume=master.volume,
        entry_price=master.open_price,
        stop_loss=master.stop_loss,
        take_profit=master.take_profit,
    )

    sized = compute_volume(trade, master_account, context.account, spec, context.sizing)
    if not sized.tradable:
        return Action(
            ActionType.SKIP,
            master.position_id,
            symbol=master.symbol,
            slave_symbol=slave_symbol,
            direction=master.direction,
            reason=sized.reason,
            rule=sized.capped_by or "sizing",
        )

    snapshot = SlaveSnapshot(
        balance=context.snapshot.balance,
        equity=context.snapshot.equity,
        day_start_equity=context.snapshot.day_start_equity,
        peak_equity=context.snapshot.peak_equity,
        open_positions=pending,
        day_realised_pnl=context.snapshot.day_realised_pnl,
        realised_by_day=context.snapshot.realised_by_day,
    )
    gate: Decision = check_trade_gates(trade, sized.volume, spec, snapshot, context.risk)
    if not gate.allowed:
        return Action(
            ActionType.SKIP,
            master.position_id,
            symbol=master.symbol,
            slave_symbol=slave_symbol,
            direction=master.direction,
            volume=sized.volume,
            reason=gate.reason,
            rule=gate.rule,
        )

    return Action(
        ActionType.OPEN,
        master.position_id,
        symbol=master.symbol,
        slave_symbol=slave_symbol,
        direction=master.direction,
        volume=sized.volume,
        stop_loss=master.stop_loss,
        take_profit=master.take_profit,
        master_volume=master.volume,
        reason=sized.reason,
        rule="copy_open",
    )
