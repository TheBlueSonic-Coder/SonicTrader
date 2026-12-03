"""Investor balances from the existing equity FIFO lots and Wheel projections."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from engine.execution import Cash, Issue, per_share
from engine.options_pnl import replay_options_pnl
from engine.realised_pnl import Lot, RealisedPnl, replay_realised_pnl
from engine.statement_coverage import Coverage
from engine.strategies import UnderlyingIdentity, underlying_identity
from engine.strategy_holdings import Holding
from engine.strategy_management import Management, project_management
from repository.sonictax_snapshot import History
from repository.strategy_decisions import StrategyDecisionError, load_strategy_decisions
from repository.transfer_ownership import load_ownership


@dataclass(frozen=True)
class EquityHolding:
    account: int
    underlying: str
    instrument: str
    currency: str
    short: bool
    members: frozenset[tuple[int, str]]
    lots: tuple[Lot, ...]
    through: date | None
    issue: Issue | None
    wheel: Holding | None = None

    @property
    def shares(self) -> Fraction:
        return sum((lot.remaining for lot in self.lots), Fraction())

    @property
    def opening_amount(self) -> Decimal:
        net = sum((lot.cash for lot in self.lots), Cash()).net
        return net if self.short else net.copy_negate()

    @property
    def average_entry(self) -> Decimal | None:
        return per_share(self.opening_amount, self.shares)


@dataclass(frozen=True)
class EquityHoldings:
    accounts: dict[int, str]
    coverage: dict[int, Coverage]
    balances: tuple[EquityHolding, ...]
    unresolved: tuple[tuple[tuple[int, str], Issue], ...]
    identity: UnderlyingIdentity
    adjustments_error: str = ""


def project_equity_holdings(
    equity: RealisedPnl, identity: UnderlyingIdentity, as_of: date, management: Management | None,
    *, adjustments_error: str = "",
) -> EquityHoldings:
    history = equity.history
    assert history is not None
    long_lots = {key: checkpoints[-1][1] for key, checkpoints in history.checkpoints.items()}
    grouped = defaultdict(list)
    for short, balances in ((False, long_lots), (True, history.remaining_shorts)):
        for key, lots in balances.items():
            account, conid = key
            for lot in lots:
                grouped[account, identity(account, conid), lot.fill.currency, short].append(
                    (key, lot.take(lot.remaining))
                )

    wheels = {
        (account, holding.underlying, holding.currency): holding
        for account in {key[0] for key in grouped}
        for holding in management.holdings(account=account)
    } if management else {}
    names = {}
    fills = [*history.openings, *(sale.fill for sale in equity.sales if sale.cash is not None and sale.fill)]
    for fill in sorted(fills, key=lambda item: item.moment):
        if symbol := fill.source.attributes.get("symbol"):
            account = fill.transaction.account_id
            names[account, identity(account, fill.conid)] = symbol

    end = datetime.combine(as_of, time.max)
    rows = []
    represented = set()
    for (account, underlying, currency, short), parts in grouped.items():
        keys = {key for key, _ in parts}
        represented.update(keys)
        lots = tuple(sorted((lot for _, lot in parts), key=lambda lot: lot.fill.moment, reverse=True))
        issue = min((problem for key in keys if (problem := history.issue_at(key, end))),
                    key=lambda problem: problem.moment, default=None)
        through = equity.coverage[account].through
        if issue:
            through = min(through, issue.moment.date()) if through else None
        wheel = None if short else wheels.get((account, underlying, currency))
        name = names.get((account, underlying)) or lots[0].fill.source.attributes.get("symbol") or "Unlabelled equity"
        rows.append(EquityHolding(account, underlying, name, currency, short, identity.expand(keys),
                                  lots, through, issue, wheel))
    unresolved = tuple((key, issue) for key, issue in sorted(history.blockers.items())
                       if key not in represented and issue.moment <= end)
    rows.sort(key=lambda row: (row.short, row.instrument, equity.accounts[row.account], row.currency, row.underlying))
    return EquityHoldings(equity.accounts, equity.coverage, tuple(rows), unresolved, identity, adjustments_error)


def load_equity_workspace(
    *, history: History, ownership_path: Path, as_of: date | None = None,
) -> tuple[EquityHoldings, RealisedPnl]:
    cutoff = as_of or date.today()
    transactions, statements = history
    ownership = load_ownership(ownership_path)
    options = replay_options_pnl(transactions, statements, as_of=cutoff)
    equity = replay_realised_pnl(transactions, statements, options, ownership, as_of=cutoff, track_holdings=True)
    realised = replay_realised_pnl(transactions, statements, options, ownership, as_of=cutoff)
    try:
        management = project_management(options, equity, cutoff, load_strategy_decisions(ownership_path))
    except StrategyDecisionError as exc:
        holdings = project_equity_holdings(equity, underlying_identity(options, equity), cutoff, None,
                                          adjustments_error=str(exc))
    else:
        holdings = project_equity_holdings(equity, management.identity, cutoff, management)
    return holdings, realised
