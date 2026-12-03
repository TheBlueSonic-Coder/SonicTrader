"""Reporting over the verified equity and options replays."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
import re

from engine.execution import EXECUTION_CONTEXT, Cash, Issue, broker_conid
from engine.income import DISTRIBUTIONS, IncomeData, IncomeReport, project_income
from engine.options_pnl import Inventory, OptionRow, OptionsPnl
from engine.realised_pnl import RealisedPnl, Sale
from engine.statement_coverage import Coverage, DateRange
from engine.strategies import Performance, replay_performance, underlying_identity
from engine.strategy_options import CapitalTimeline, OptionSlice, capital_timeline, option_slices, strike_requirement
from repository.sonictax_snapshot import History, SNAPSHOT_PATH, read_history


_DAY = timedelta(days=1)
_WEEK = timedelta(days=7)
_CURRENCY = re.compile(r"[A-Z]{3}")


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


@dataclass(frozen=True)
class Observation:
    account: int
    opened: date | None
    through: date | None
    first: date | None
    last: date | None
    shortfall: bool
    limitation: str


@dataclass(frozen=True)
class Diagnostic:
    account: int
    currency: str
    day: date | None
    instrument: str
    section: str
    issue: Issue


@dataclass
class Outcomes:
    cash: Cash = Cash()
    wins: int = 0
    losses: int = 0
    breakevens: int = 0
    holding_days: int = 0
    written: int = 0
    assigned: int = 0
    expired: int = 0

    @property
    def count(self) -> int:
        return self.wins + self.losses + self.breakevens

    def add(self, cash: Cash, days: int, position: str, kind: str) -> None:
        self.cash += cash
        self.wins += cash.net > 0
        self.losses += cash.net < 0
        self.breakevens += cash.net == 0
        self.holding_days += days
        self.written += position == "Short"
        self.assigned += kind == "Assignment" and position == "Short"
        self.expired += kind == "Expiry"

    @property
    def win_rate(self) -> Fraction | None:
        return Fraction(self.wins, self.count) if self.count else None

    @property
    def average_days(self) -> Fraction | None:
        return Fraction(self.holding_days, self.count) if self.count else None

    @property
    def assignment_rate(self) -> Fraction | None:
        return Fraction(self.assigned, self.written) if self.written else None

    @property
    def expiry_rate(self) -> Fraction | None:
        return Fraction(self.expired, self.count) if self.count else None


@dataclass
class Bucket:
    premium: Cash = Cash()
    options: Cash = Cash()
    equity: Cash = Cash()
    written_contracts: Decimal = Decimal(0)

    @property
    def performance(self) -> Performance:
        return Performance(self.premium, self.options, self.equity)

    def add(self, measure: str, cash: Cash) -> None:
        setattr(self, measure, getattr(self, measure) + cash)

    @property
    def average_premium(self) -> Decimal | None:
        with localcontext(EXECUTION_CONTEXT):
            return self.premium.net / self.written_contracts if self.written_contracts else None


@dataclass(frozen=True)
class Position:
    row: Inventory
    underlying: str
    ticker: str

    @property
    def put_capital(self) -> Decimal | None:
        item = self.row
        if item.position == "Short" and item.contract.put_call == "P" and item.quantity is not None:
            return strike_requirement(item.contract, Fraction(item.quantity))
        return None

    @property
    def call_shares(self) -> Fraction | None:
        item = self.row
        if item.position == "Short" and item.contract.put_call == "C" and item.quantity is not None:
            return Fraction(item.quantity) * Fraction(item.contract.multiplier)
        return None


@dataclass
class Underlying:
    ticker: str
    totals: Bucket = field(default_factory=Bucket)
    outcomes: Outcomes = field(default_factory=Outcomes)
    positions: list[Position] = field(default_factory=list)
    option_members: set[tuple[int, str]] = field(default_factory=set)
    equity_members: set[tuple[int, str]] = field(default_factory=set)
    distribution_members: set[tuple[int, str]] = field(default_factory=set)
    net_distributions: Decimal | None = None

    @property
    def written_exposure(self) -> tuple["WrittenExposure", ...]:
        accounts = defaultdict(list)
        for item in self.positions:
            if item.row.position == "Short":
                accounts[item.row.account_id].append(item)
        with localcontext(EXECUTION_CONTEXT):
            return tuple(
                WrittenExposure(
                    account, positions[0].row.through,
                    sum((item.put_capital or Decimal(0) for item in positions), Decimal(0)),
                    sum((item.call_shares or Fraction(0) for item in positions), Fraction(0)),
                    any(item.row.issue is not None for item in positions),
                )
                for account, positions in sorted(accounts.items())
            )


@dataclass(frozen=True)
class WrittenExposure:
    account: int
    through: date | None
    put_capital: Decimal
    call_shares: Fraction
    partial: bool


@dataclass(frozen=True)
class CapitalWindow:
    account: int
    timeline: CapitalTimeline | None
    average: Decimal | None
    partial: bool
    at_cutoff: Decimal | None
    cutoff_partial: bool


@dataclass(frozen=True)
class DashboardReport:
    totals: Bucket
    daily: dict[date, Bucket]
    weekly: dict[date, Bucket]
    monthly: dict[date, Bucket]
    underlyings: dict[str, Underlying]
    outcomes: Outcomes
    segments: dict[str, Outcomes]
    observations: tuple[Observation, ...]
    positions: tuple[Position, ...]
    capital: tuple[CapitalWindow, ...]
    zero_exposure_accounts: frozenset[int]
    diagnostics: tuple[Diagnostic, ...]
    option_events: int
    equity_closes: int
    premium_openings: int
    income: IncomeReport

    @property
    def has_observation(self) -> bool:
        return any(item.first is not None for item in self.observations)

    @property
    def partial(self) -> bool:
        return bool(self.diagnostics) or any(item.shortfall for item in self.observations)

    @property
    def cumulative(self) -> tuple[tuple[datetime, Performance | None], ...]:
        windows = []
        for first, last in sorted((item.first, item.last) for item in self.observations if item.first is not None):
            if windows and (first - windows[-1][1]).days <= 1:
                windows[-1] = (windows[-1][0], max(windows[-1][1], last))
            else:
                windows.append((first, last))
        options = equity = Cash()
        points = []
        for first, last in windows:
            if points:
                points.append((datetime.combine(points[-1][0].date() + _DAY, time.min), None))
            points.append((datetime.combine(first, time.min), Performance(options=options, equity=equity)))
            for day in sorted({last, *(day for day in self.daily if first <= day <= last)}):
                bucket = self.daily.get(day)
                if bucket is not None:
                    options += bucket.options
                    equity += bucket.equity
                points.append((datetime.combine(day, time(23, 59, 59)), Performance(options=options, equity=equity)))
        return tuple(points)


def _consensus(transaction, key: str) -> str:
    values = {version.attributes.get(key, "") for version in transaction.versions}
    if len(values) == 1:
        return values.pop() or ""
    return ""


def option_underlying(row: OptionRow) -> str:
    return (row.event.contract.underlying if row.event else
            broker_conid({"conid": _consensus(row.transaction, "underlyingConid")}))


def equity_underlying(row: Sale) -> str:
    return row.fill.conid if row.fill else broker_conid({"conid": _consensus(row.transaction, "conid")})


def _observation(account: int, coverage: Coverage, period: DateRange) -> Observation:
    first = max(coverage.opened, period.start or coverage.opened) if coverage.opened else None
    last = min(coverage.through, period.end or coverage.through) if coverage.through else None
    before_opening = coverage.opened is not None and period.end is not None and period.end < coverage.opened
    shortfall = not before_opening and (
        coverage.through is None or (period.end is not None and period.end > coverage.through)
        or (period.end is None and bool(coverage.limitation))
    )
    if first is None or last is None or first > last:
        first = last = None
    return Observation(account, coverage.opened, coverage.through, first, last, shortfall, coverage.limitation)


def _may_affect_written_put(row: OptionRow) -> bool:
    if row.quantity is not None:
        return False
    if row.event is not None:
        return row.position == "Short" and row.event.contract.put_call == "P"
    return any(version.attributes.get("putCall") != "C" for version in row.transaction.versions)


def _capital_window(
    observation: Observation, parts: list[OptionSlice], unresolved: list[date | None], positions: list[Position],
) -> CapitalWindow:
    first, last = observation.first, observation.last
    at_cutoff = None
    cutoff_partial = observation.through is None
    if observation.through is not None:
        at_cutoff = sum((item.put_capital or Decimal(0) for item in positions), Decimal(0))
        cutoff_partial = any(day is None or day <= observation.through for day in unresolved) or any(
            item.row.issue is not None and item.row.position == "Short" and item.row.contract.put_call == "P"
            for item in positions
        )
    if first is None or last is None:
        return CapitalWindow(observation.account, None, None, observation.shortfall, at_cutoff, cutoff_partial)
    unresolved_window = any(day is None or day <= last for day in unresolved)
    unresolved_window |= any(part.interval_uncertain and part.issue.moment.date() <= last for part in parts)
    history = capital_timeline(
        (interval for part in parts for interval in part.exposure),
        start=datetime.combine(first, time.min), end=datetime.combine(last, time.max),
    )
    days = (last - first).days
    average = history.capital_days / days if days and not unresolved_window else None
    return CapitalWindow(observation.account, history, average, observation.shortfall or unresolved_window,
                         at_cutoff, cutoff_partial)


@dataclass(frozen=True)
class DashboardData:
    options: OptionsPnl
    equity: RealisedPnl
    as_of: date
    option_parts: tuple[OptionSlice, ...]
    income: IncomeData

    @property
    def accounts(self) -> dict[int, str]:
        return self.equity.accounts | self.options.accounts | self.income.accounts

    def currencies(self, account: int | None) -> tuple[str, ...]:
        values = {row.currency for row in (*self.options.events, *self.equity.sales)
                  if (account is None or row.transaction.account_id == account) and _CURRENCY.fullmatch(row.currency)}
        values.update(row.contract.currency for row in self.options.inventory
                      if account is None or row.account_id == account)
        values.update(self.income.currencies(account))
        return tuple(sorted(values))

    def written_put_parts(self, account: int | None, currency: str, period: DateRange) -> tuple[OptionSlice, ...]:
        return tuple(
            part for part in self.option_parts
            if part.is_short and part.opening.event.contract.put_call == "P" and part.opening.currency == currency
            and (account is None or part.account == account)
            and any(
                (period.start is None or interval.end.date() >= period.start)
                and (period.end is None or interval.start.date() <= period.end)
                for interval in part.exposure
            )
        )

    def report(self, account: int | None, currency: str, period: DateRange) -> DashboardReport:
        accounts = {key for key in (self.equity.accounts | self.options.accounts) if account is None or key == account}
        income = self.income.report(account, currency, period)
        coverage = self.equity.coverage | self.options.coverage
        observations = tuple(
            _observation(key, coverage.get(key, Coverage(None, None)), period) for key in sorted(accounts)
        )
        identity = underlying_identity(self.options, self.equity)
        underlyings: dict[str, Underlying] = {}
        names: dict[str, tuple[date, str]] = {}

        def remember_name(account_id: int, conid: str, ticker: str, day: date | None) -> None:
            key = identity(account_id, conid)
            if day is not None and day <= self.as_of and (key not in names or day >= names[key][0]):
                names[key] = day, ticker

        for row in reversed(self.options.events):
            ticker = (row.event.source.attributes.get("underlyingSymbol") if row.event
                      else _consensus(row.transaction, "underlyingSymbol"))
            if ticker and (raw := option_underlying(row)):
                remember_name(row.transaction.account_id, raw, ticker, row.day)
        for sale in reversed(self.equity.sales):
            if sale.fill and (ticker := sale.fill.source.attributes.get("symbol")):
                remember_name(sale.transaction.account_id, sale.fill.conid, ticker, sale.day)

        def underlying(account_id: int, raw: str, measure: str) -> Underlying:
            key = identity(account_id, raw)
            ticker = names[key][1] if key in names else "Unlabelled underlying"
            if key not in underlyings:
                underlyings[key] = Underlying(ticker)
            item = underlyings[key]
            if raw and measure != "distribution":
                members = item.equity_members if measure == "equity" else item.option_members
                members.add((account_id, raw))
            return item

        totals = Bucket()
        daily: dict[date, Bucket] = defaultdict(Bucket)
        weekly: dict[date, Bucket] = defaultdict(Bucket)
        monthly: dict[date, Bucket] = defaultdict(Bucket)
        for item in observations:
            if item.first is not None:
                week = _week_start(item.first)
                while week <= item.last:
                    weekly.setdefault(week, Bucket())
                    week += _WEEK
                month = item.first.replace(day=1)
                last_month = item.last.replace(day=1)
                while month <= last_month:
                    monthly[month] = Bucket()
                    month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        diagnostics: list[Diagnostic] = []
        position_issues = set()
        outcomes = Outcomes()
        segments = {name: Outcomes() for name in ("Long", "Short", "Put", "Call")}
        uncertain_puts = defaultdict(list)
        cutoffs = {item.account: item.through for item in observations}
        unresolved_inventory_accounts = set()
        positions = []
        option_events = equity_closes = premium_openings = 0

        def in_period(day: date | None) -> bool:
            return day is not None and day <= self.as_of and period.contains(day)

        def post(measure: str, day: date, item: Underlying, cash: Cash, contracts: Decimal = Decimal(0)):
            for bucket in (totals, daily[day], weekly[_week_start(day)], monthly[day.replace(day=1)], item.totals):
                bucket.add(measure, cash)
                bucket.written_contracts += contracts

        with localcontext(EXECUTION_CONTEXT):
            for row in self.options.events:
                key = row.transaction.account_id
                if key not in accounts:
                    continue
                verified_currency = row.currency if row.event else _consensus(row.transaction, "currency")
                if row.issue and (not verified_currency or verified_currency == currency):
                    cutoff = cutoffs[key]
                    if row.quantity is None and (row.day is None or (cutoff is not None and row.day <= cutoff)):
                        unresolved_inventory_accounts.add(key)
                    if _may_affect_written_put(row):
                        uncertain_puts[key].append(row.day)
                    if row.day is None or in_period(row.day):
                        diagnostics.append(Diagnostic(key, verified_currency, row.day, row.instrument, "Options", row.issue))
                        position_issues.add((key, row.issue))
                if verified_currency != currency or not in_period(row.day):
                    continue
                if row.cash is not None:
                    item = underlying(key, option_underlying(row), "options")
                    post("options", row.day, item, row.cash)
                    option_events += 1
                    for match in row.matches:
                        cash = match.opening_cash + match.closing_cash
                        days = (row.day - match.opening.moment.date()).days
                        put_call = "Put" if row.event.contract.put_call == "P" else "Call"
                        for stats in (outcomes, item.outcomes, segments[row.position], segments[put_call]):
                            stats.add(cash, days, row.position, row.kind)
                if opening := row.written_opening:
                    item = underlying(key, option_underlying(row), "options")
                    post("premium", row.day, item, opening.cash, opening.quantity)
                    premium_openings += 1

            for row in self.equity.sales:
                key = row.transaction.account_id
                if key not in accounts:
                    continue
                verified_currency = row.currency if row.fill else _consensus(row.transaction, "currency")
                if row.issue and (not verified_currency or verified_currency == currency):
                    if row.day is None or in_period(row.day):
                        diagnostics.append(Diagnostic(key, verified_currency, row.day, row.instrument, "Equity", row.issue))
                if row.cash is not None and row.currency == currency and in_period(row.day):
                    item = underlying(key, equity_underlying(row), "equity")
                    post("equity", row.day, item, row.cash)
                    equity_closes += 1

            for row in self.options.inventory:
                if row.account_id not in accounts or row.contract.currency != currency:
                    continue
                item = underlying(row.account_id, row.contract.underlying, "options")
                position = Position(row, identity(row.account_id, row.contract.underlying), item.ticker)
                positions.append(position)
                item.positions.append(position)
                if row.issue and (row.account_id, row.issue) not in position_issues:
                    day = row.issue.moment.date() if row.issue.moment != datetime.min else None
                    if day is None or in_period(day):
                        diagnostics.append(Diagnostic(row.account_id, currency, day, row.instrument, "Inventory", row.issue))

            for row in reversed(income.summary.postings):
                if row.conid and row.symbol and row.category in DISTRIBUTIONS:
                    key = identity(row.account, row.conid)
                    if key not in underlyings:
                        remember_name(row.account, row.conid, row.symbol, row.day)
            for row in income.summary.postings:
                if row.category not in DISTRIBUTIONS or not row.conid:
                    continue
                item = underlying(row.account, row.conid, "distribution")
                item.distribution_members.add((row.account, row.conid))
                item.net_distributions = (item.net_distributions or Decimal(0)) + row.amount
            for item in underlyings.values():
                item.distribution_members.update(item.equity_members | item.option_members)
                if item.net_distributions is None and income.summary.status == "Covered":
                    item.net_distributions = Decimal(0)

            puts = defaultdict(list)
            for part in self.option_parts:
                contract = part.opening.event.contract
                if part.is_short and contract.put_call == "P" and contract.currency == currency:
                    puts[part.account].append(part)
            capital = tuple(_capital_window(item, puts[item.account], uncertain_puts[item.account],
                                            [position for position in positions if position.row.account_id == item.account])
                            for item in observations)

        inventory_accounts = {position.row.account_id for position in positions}
        zero_exposure_accounts = frozenset(
            item.account for item in capital
            if item.at_cutoff == 0 and not item.cutoff_partial
            and item.account not in inventory_accounts and item.account not in unresolved_inventory_accounts
        )
        return DashboardReport(
            totals, dict(sorted(daily.items())), dict(sorted(weekly.items())), dict(sorted(monthly.items())),
            underlyings, outcomes, segments, observations, tuple(positions), capital, zero_exposure_accounts,
            tuple(diagnostics), option_events, equity_closes, premium_openings, income,
        )


def load_dashboard(
    path: Path = SNAPSHOT_PATH, *, as_of: date | None = None, ownership_path: Path | None = None,
    history: History | None = None,
) -> DashboardData:
    cutoff = as_of or date.today()
    transactions, statements = read_history(path) if history is None else history
    options, equity = replay_performance(transactions, statements, path=path, as_of=cutoff, ownership_path=ownership_path)
    return DashboardData(options, equity, cutoff, option_slices(options, cutoff),
                         project_income(transactions, statements, cutoff))
