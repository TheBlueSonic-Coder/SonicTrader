"""Classify and report signed broker cash from the verified snapshot."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum
from pathlib import Path
import re

from engine.broker_activity import broker_day, effective_version
from engine.execution import EXECUTION_CONTEXT, broker_conid, broker_number
from engine.statement_coverage import DateRange
from repository.sonictax_snapshot import (
    History, SNAPSHOT_PATH, BrokerTransaction, SourceVersion, Statement, StatementRef, broker_key, read_history,
)


class Category(StrEnum):
    DIVIDEND = "Gross dividends and distributions"
    PIL = "Payments in lieu"
    WITHHOLDING = "Linked withholding"
    UNLINKED = "Unlinked withholding"
    INTEREST_IN = "Broker interest received"
    INTEREST_OUT = "Broker interest paid"
    LENDING = "Securities lending"
    REBATE = "Commission rebates"
    FEE = "Separate fees and adjustments"
    FUNDING = "Deposits and withdrawals"
    TRANSFER = "Internal transfers"


DISTRIBUTIONS = (Category.DIVIDEND, Category.PIL, Category.WITHHOLDING)
ACCOUNT_CASH = (Category.INTEREST_IN, Category.INTEREST_OUT, Category.LENDING, Category.REBATE, Category.FEE)
_CASH_TYPES = {"Dividends": Category.DIVIDEND, "Payment In Lieu Of Dividends": Category.PIL,
               "Withholding Tax": Category.UNLINKED, "Other Fees": Category.FEE}
_CURRENCY = re.compile(r"[A-Z]{3}")
_REBATE = re.compile(r"COMMISSIONREBATE - (\d{4}-\d{2}-\d{2}) FOR [A-Z]{3} \d{4}")
_FUNDS_REBATE = re.compile(r"Commission Rebate for (\d{4}-\d{2}-\d{2})")
_FEE_MIRRORS = {
    "Commission Adjustment (Consolidated Audit Trail Fee Refund)": "DEP",
    "Commission Adjustment (Options Regulatory Fee Adjustment)": "WITH",
}
_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Posting:
    transaction: BrokerTransaction
    source: SourceVersion
    category: Category
    currency: str
    amount: Decimal
    day: date
    report_day: date | None
    settle_day: date | None
    conid: str
    symbol: str
    return_of_capital: bool = False
    corroboration: tuple[StatementRef, ...] = ()

    @property
    def account(self) -> int:
        return self.transaction.account_id

    @property
    def instrument(self) -> str:
        return "" if self.category == Category.UNLINKED else self.conid

    @property
    def group(self) -> tuple | None:
        action = self.source.attributes.get("actionID", "")
        if action.strip() and self.conid and self.category in (*DISTRIBUTIONS, Category.UNLINKED):
            return self.account, action, self.conid, self.currency
        return None


@dataclass(frozen=True)
class CashIssue:
    transaction: BrokerTransaction
    reason: str
    corroboration: tuple[StatementRef, ...] = ()

    def in_scope(self, currency: str, period: DateRange, as_of: date, members) -> bool:
        for version in self.transaction.versions:
            attrs = version.attributes
            code = _currency(attrs)
            day = broker_day(attrs.get("dateTime"))
            conid = broker_conid(attrs)
            if ((not code or code == currency) and (day is None or (day <= as_of and period.contains(day)))
                    and (members is None or not conid or (self.transaction.account_id, conid) in members)):
                return True
        return False


@dataclass
class CashTotals:
    amounts: dict[Category, Decimal] = field(default_factory=dict)
    return_of_capital: Decimal = Decimal(0)

    def add(self, posting: Posting) -> None:
        with localcontext(EXECUTION_CONTEXT):
            self.amounts[posting.category] = self.get(posting.category) + posting.amount
            if posting.return_of_capital:
                self.return_of_capital += posting.amount

    def get(self, category: Category) -> Decimal:
        return self.amounts.get(category, Decimal(0))

    @property
    def net_distributions(self) -> Decimal:
        with localcontext(EXECUTION_CONTEXT):
            return sum((self.get(category) for category in DISTRIBUTIONS), Decimal(0))


@dataclass(frozen=True)
class AccountCoverage:
    account: int
    observed: bool
    gaps: tuple[DateRange, ...]
    sources: tuple[StatementRef, ...]


@dataclass
class CashBucket:
    totals: CashTotals = field(default_factory=CashTotals)
    postings: list[Posting] = field(default_factory=list)
    status: str = "Unavailable"

    def add(self, posting: Posting) -> None:
        self.postings.append(posting)
        self.totals.add(posting)

    def value(self, amount: Decimal) -> Decimal | None:
        return amount if self.status == "Covered" or self.postings else None


@dataclass(frozen=True)
class IncomeReport:
    summary: CashBucket
    monthly: dict[date, CashBucket]
    yearly: dict[date, CashBucket]
    instruments: dict[str, CashBucket]
    coverage: tuple[AccountCoverage, ...]
    issues: tuple[CashIssue, ...]


@dataclass(frozen=True)
class IncomeData:
    accounts: dict[int, str]
    postings: tuple[Posting, ...]
    excluded: tuple[Posting, ...]
    issues: tuple[CashIssue, ...]
    statements: dict[int, tuple[Statement, ...]]
    groups: dict[tuple, tuple[Posting, ...]]
    as_of: date

    def currencies(self, account: int | None) -> tuple[str, ...]:
        currencies = {row.currency for row in self.postings if account is None or account == row.account}
        currencies.update(
            currency for issue in self.issues if account is None or account == issue.transaction.account_id
            for source in issue.transaction.versions if (currency := _currency(source.attributes))
        )
        return tuple(sorted(currencies))

    def related(self, posting: Posting) -> tuple[Posting, ...]:
        return tuple(row for row in self.groups.get(posting.group, ()) if row != posting)

    def report(self, account: int | None, currency: str, period: DateRange, members=None) -> IncomeReport:
        accounts = {key for key in self.accounts if account is None or key == account}
        if members is not None:
            accounts.intersection_update(key for key, _ in members)
        postings = [
            row for row in self.postings
            if row.account in accounts and row.currency == currency and period.contains(row.day)
            and (members is None or (row.account, row.instrument) in members)
        ]
        candidates = [issue for issue in self.issues if issue.transaction.account_id in accounts]
        issues = tuple(issue for issue in candidates if issue.in_scope(currency, period, self.as_of, members))
        coverage = self.coverage(accounts, period)
        summary = CashBucket(status=_status(coverage, bool(postings), bool(issues)))
        monthly, yearly = {}, {}
        instruments: dict[str, CashBucket] = defaultdict(CashBucket)
        for row in postings:
            summary.add(row)
            monthly.setdefault(row.day.replace(day=1), CashBucket()).add(row)
            yearly.setdefault(row.day.replace(month=1, day=1), CashBucket()).add(row)
            instruments[row.instrument].add(row)
        for conid, bucket in instruments.items():
            has_issue = any(
                issue.in_scope(currency, period, self.as_of,
                               {(key, conid) for key in accounts} if members is None else
                               {(key, value) for key, value in members if value == conid})
                for issue in issues
            )
            bucket.status = _status(coverage, True, has_issue)

        bounds = [row.day for row in postings]
        for key in accounts:
            for first, last in _intervals(self.statements.get(key, ()), self.as_of):
                if (period.end is None or first <= period.end) and (period.start is None or last >= period.start):
                    bounds.extend((max(first, period.start or first), min(last, period.end or last)))
        if bounds:
            for buckets, annual in ((monthly, False), (yearly, True)):
                first, last = min(bounds), max(bounds)
                day = first.replace(month=1 if annual else first.month, day=1)
                while day <= last:
                    end = _bucket_end(day, annual)
                    window = DateRange(max(day, period.start or day), min(end, period.end or end))
                    bucket = buckets.setdefault(day, CashBucket())
                    bucket.status = _status(
                        self.coverage(accounts, window, observed_limits=period),
                        bool(bucket.postings),
                        any(issue.in_scope(currency, window, self.as_of, members) for issue in issues),
                    )
                    if end >= last:
                        break
                    day = end + _DAY
        return IncomeReport(summary, dict(sorted(monthly.items())), dict(sorted(yearly.items())),
                            dict(instruments), coverage, issues)

    def coverage(self, accounts, period: DateRange, *, observed_limits: DateRange | None = None) -> tuple[AccountCoverage, ...]:
        return tuple(
            _account_coverage(key, self.statements.get(key, ()), period, self.as_of, observed_limits or period)
            for key in sorted(accounts)
        )


def _currency(attrs: dict) -> str:
    value = attrs.get("currency", "")
    return value if isinstance(value, str) and _CURRENCY.fullmatch(value) else ""


def _bucket_end(day: date, annual: bool) -> date:
    if annual or day.month == 12:
        return date(day.year, 12, 31)
    return date(day.year, day.month + 1, 1) - _DAY


def _intervals(statements: tuple[Statement, ...], as_of: date) -> list[tuple[date, date]]:
    intervals = []
    for statement in statements:
        first, last = broker_day(statement.start), broker_day(statement.end)
        if first is not None and last is not None and first <= min(last, as_of):
            intervals.append((first, min(last, as_of)))
    return sorted(intervals)


def _account_coverage(account, statements, period, as_of, limits) -> AccountCoverage:
    intervals = _intervals(statements, as_of)
    sources = tuple(statement.source for statement in statements)
    if not intervals:
        return AccountCoverage(account, False, (period,), sources)
    openings = {broker_day(statement.opened) for statement in statements if statement.opened}
    opening = next(iter(openings)) if len(openings) == 1 else None
    if opening is not None and opening > intervals[0][0]:
        # A first statement can start before an account opens. Retain its
        # bounds, and use the broker opening to bound the requested coverage.
        intervals = [(max(first, opening), last) for first, last in intervals if last >= opening]
        if not intervals:
            return AccountCoverage(account, False, (period,), sources)
    first = opening or intervals[0][0]
    last = max(end for _, end in intervals)
    start = period.start or first
    end = period.end or last
    if limits.start is None:
        start = max(start, first)
    elif opening is not None:
        start = max(start, opening)
    if limits.end is None:
        end = min(end, last)
    if start > end:
        return AccountCoverage(account, False, (), sources)
    observed = False
    gaps = []
    for lower, upper in intervals:
        if upper < start or lower > end:
            continue
        observed = True
        if lower > start:
            gaps.append(DateRange(start, lower - _DAY))
        if upper >= end:
            return AccountCoverage(account, observed, tuple(gaps), sources)
        start = upper + _DAY
    if start <= end:
        gaps.append(DateRange(start, end))
    return AccountCoverage(account, observed, tuple(gaps), sources)


def _status(coverage, has_postings: bool, has_issues: bool) -> str:
    if not has_postings and not any(item.observed for item in coverage):
        return "Unavailable"
    if has_issues or not coverage or any(item.gaps for item in coverage):
        return "Partial evidence"
    return "Covered"


def _signed_amount(attrs: dict) -> Decimal:
    try:
        return broker_number(attrs.get("amount"))
    except ValueError as exc:
        raise ValueError("The broker cash amount is missing or invalid.") from exc


def _amount_agrees(cash, amount: Decimal, mirror, base: str, *, allow_base=False) -> bool:
    try:
        funds_amount = _signed_amount(mirror)
        if mirror.get("currency") == cash["currency"]:
            return funds_amount == amount
        if allow_base and base == mirror.get("currency") and mirror.get("levelOfDetail") == "BaseCurrency":
            rate = broker_number(cash.get("fxRateToBase"))
            with localcontext(EXECUTION_CONTEXT):
                return rate > 0 and funds_amount == amount * rate
    except ValueError:
        return False
    return False


def _classify(attrs: dict, amount: Decimal, day: date, mirrors) -> Category:
    kind = attrs.get("type")
    text = attrs.get("description", "").strip()
    upper = text.upper()
    if kind in _CASH_TYPES:
        return _CASH_TYPES[kind]
    if kind in ("Broker Interest Received", "Broker Interest Paid"):
        if kind == "Broker Interest Received" and amount > 0 and "MANAGED SECURITIES (SYEP) INTEREST" in upper:
            return Category.LENDING
        if not any(cue in upper for cue in ("SYEP", "SECURITIES LENDING", "MANAGED SECURITIES")):
            if kind == "Broker Interest Received" and amount > 0:
                return Category.INTEREST_IN
            if kind == "Broker Interest Paid" and amount < 0:
                return Category.INTEREST_OUT
        raise ValueError("The cash type, sign or description leaves the interest classification unresolved.")
    if kind == "Commission Adjustments":
        rebate = _REBATE.fullmatch(upper)
        if rebate is None:
            if "REBATE" in upper or any(_FUNDS_REBATE.fullmatch(m.get("activityDescription", "")) for m, _, _ in mirrors):
                raise ValueError("The commission rebate description or trading date is unresolved.")
            return Category.FEE
        trade_day = broker_day(rebate[1])
        if (amount <= 0 or trade_day is None or trade_day > day
                or any(not (m.get("activityCode") == "ADJ"
                            and (match := _FUNDS_REBATE.fullmatch(m.get("activityDescription", "")))
                            and broker_day(match[1]) == trade_day and broker_day(m.get("date")) == day
                            and _amount_agrees(attrs, amount, m, base))
                       for m, base, _ in mirrors)):
            raise ValueError("The commission rebate has conflicting signed amount, date or currency evidence.")
        return Category.REBATE
    if kind == "Deposits/Withdrawals":
        expected = "DEP" if amount > 0 else "WITH" if amount < 0 else ""
        if upper == "ADJUSTMENT: COMMISSION":
            if mirrors and all(
                expected and m.get("activityCode") == expected == _FEE_MIRRORS.get(m.get("activityDescription"))
                and _amount_agrees(attrs, amount, m, base, allow_base=True) for m, base, _ in mirrors
            ):
                return Category.FEE
            raise ValueError("The commission adjustment lacks exact signed Statement of Funds corroboration.")
        if mirrors and all(
            expected and m.get("activityCode") == expected and _amount_agrees(attrs, amount, m, base)
            and "COMMISSION ADJUSTMENT" not in m.get("activityDescription", "").upper()
            for m, base, _ in mirrors
        ):
            return Category.TRANSFER if upper == "INTERNAL TRANSFER" else Category.FUNDING
        raise ValueError("The funding or transfer posting lacks matching signed broker evidence.")
    raise ValueError("This broker cash type has no supported income classification.")


def project_income(
    transactions: tuple[BrokerTransaction, ...], statements: tuple[Statement, ...], as_of: date,
) -> IncomeData:
    accounts = {t.account_id: f"{t.broker} · {t.account}" for t in transactions}
    observed = defaultdict(list)
    funds = defaultdict(list)
    for statement in statements:
        if statement.broker_account:
            accounts.setdefault(statement.account_id, f"IBKR · {statement.broker_account}")
        observed[statement.account_id].append(statement)
        for row in statement.funds:
            if identifier := row.attributes.get("transactionID"):
                funds[statement.account_id, identifier].append((row.attributes, statement.base_currency, row.source))

    postings, excluded, issues = [], [], []
    for tx in transactions:
        if tx.kind != "cash":
            continue
        mirrors = funds[tx.account_id, tx.broker_id]
        refs = tuple(ref for _, _, ref in mirrors)
        source = effective_version(tx)
        if source is None:
            issues.append(CashIssue(tx, "Competing broker cash versions require review.", refs))
            continue
        attrs = source.attributes
        day = broker_day(attrs.get("dateTime"))
        if day is not None and day > as_of:
            continue
        try:
            currency = _currency(attrs)
            if not currency or day is None:
                raise ValueError("The broker event date or native currency is missing or invalid.")
            report_day = broker_day(attrs.get("reportDate"))
            settle_day = broker_day(attrs.get("settleDate"))
            if (attrs.get("reportDate") and report_day is None) or (attrs.get("settleDate") and settle_day is None):
                raise ValueError("The broker report or settlement date is invalid.")
            amount = _signed_amount(attrs)
            category = _classify(attrs, amount, day, mirrors)
        except ValueError as exc:
            issues.append(CashIssue(tx, str(exc), refs))
            continue
        row = Posting(tx, source, category, currency, amount, day, report_day, settle_day,
                      broker_conid(attrs), attrs.get("symbol", ""),
                      category == Category.DIVIDEND and bool(re.search(r"\bRETURN OF CAPITAL\b",
                                                                      attrs.get("description", ""), re.I)), refs)
        (excluded if category in (Category.FUNDING, Category.TRANSFER) else postings).append(row)

    distribution_keys = {row.group for row in postings if row.group and row.category in (Category.DIVIDEND, Category.PIL)}
    ordered = sorted(
        (replace(row, category=Category.WITHHOLDING)
         if row.category == Category.UNLINKED and row.group in distribution_keys else row for row in postings),
        key=lambda row: (row.day, broker_key(row.transaction)), reverse=True,
    )
    groups = defaultdict(list)
    for row in ordered:
        if row.group is not None:
            groups[row.group].append(row)
    return IncomeData(dict(sorted(accounts.items(), key=lambda item: item[1])), tuple(ordered), tuple(excluded),
                      tuple(issues), {key: tuple(rows) for key, rows in observed.items()},
                      {key: tuple(rows) for key, rows in groups.items()}, as_of)


def load_income(
    path: Path = SNAPSHOT_PATH, *, as_of: date | None = None, history: History | None = None,
) -> IncomeData:
    transactions, statements = read_history(path) if history is None else history
    return project_income(transactions, statements, as_of or date.today())
