"""Project broker evidence into an activity list and snapshot coverage."""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re

from repository.sonictax_snapshot import (
    SNAPSHOT_PATH, History, broker_key, version_key,
    BrokerTransaction,
    SnapshotError as SnapshotError,
    SourceVersion,
    read_transactions,
)


_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_FLEX_DATE = re.compile(r"(\d{1,2})-([A-Za-z]{3})-(\d{4}|\d{2})(?:[ ;T]?\d{2}:\d{2}:\d{2}|[ ;T]\d{6})?")
_ISO_DATE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|\d{8})(?=$|[ ;T])")


def broker_day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        if match := _ISO_DATE.match(value):
            return date.fromisoformat(match[0])
        if match := _FLEX_DATE.fullmatch(value):
            day, month, year = match.groups()
            full_year = int(year)
            if len(year) == 2:
                full_year += 2000 if full_year < 69 else 1900
            return date(full_year, _MONTHS.index(month.lower()) + 1, int(day))
    except ValueError:
        return None
    return None


def _text(value: object) -> str:
    return str(value).strip() if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


@dataclass(frozen=True)
class ActivityRow:
    transaction: BrokerTransaction
    source: SourceVersion
    day: date | None
    activity: str
    instrument: str
    quantity: str
    price: str
    amount: str
    currency: str
    commission: str
    commission_currency: str
    status: str


@dataclass(frozen=True)
class ActivitySnapshot:
    rows: tuple[ActivityRow, ...]
    accounts: dict[int, str]
    category_counts: dict[str, int]
    transaction_count: int
    version_count: int
    occurrence_count: int
    unresolved_count: int
    first_day: date | None
    last_day: date | None
    undated_count: int

    def filtered_rows(
        self, account_id: int | None, start: date | None, end: date | None,
    ) -> tuple[ActivityRow, ...]:
        if start and end and start > end:
            raise ValueError("From date must be on or before To date.")
        return tuple(
            row for row in self.rows
            if (account_id is None or row.transaction.account_id == account_id)
            and (start is None or (row.day is not None and row.day >= start))
            and (end is None or (row.day is not None and row.day <= end))
        )


def _comparable_version(kind: str, source: SourceVersion) -> tuple[str, dict]:
    return source.action_id, {
        key: value for key, value in source.attributes.items()
        if kind != "trade" or key != "rtn"
    }


def effective_version(transaction: BrokerTransaction) -> SourceVersion | None:
    first, *alternatives = transaction.versions
    comparable = _comparable_version(transaction.kind, first)
    if all(_comparable_version(transaction.kind, other) == comparable for other in alternatives):
        return min(transaction.versions, key=version_key) if alternatives else first
    return None


def _activity_row(transaction: BrokerTransaction, source: SourceVersion, status: str) -> ActivityRow:
    attrs = source.attributes
    kind = transaction.kind
    trade = kind == "trade"
    cash = kind == "cash"
    day = (
        (broker_day(attrs.get("tradeDate")) if trade else None)
        or broker_day(attrs.get("dateTime"))
        or broker_day(attrs.get("reportDate"))
    )
    if trade:
        activity = " · ".join(filter(None, ("Trade", _text(attrs.get("buySell")), _text(attrs.get("transactionType")))))
    else:
        category = {"cash": "Cash", "corporate_action": "Corporate action"}.get(kind, kind)
        activity = " · ".join(filter(None, (category, _text(attrs.get("type")))))
    return ActivityRow(
        transaction, source, day, activity,
        _text(attrs.get("symbol")) or (_text(attrs.get("description")) if not cash else ""),
        _text(attrs.get("quantity")) if not cash else "",
        _text(attrs.get("tradePrice")) if trade else "",
        _text(attrs.get("amount")) if not trade else "",
        _text(attrs.get("currency")),
        _text(attrs.get("ibCommission")) if trade else "",
        _text(attrs.get("ibCommissionCurrency")) if trade else "",
        status,
    )


def load_activity(path: Path = SNAPSHOT_PATH, *, history: History | None = None) -> ActivitySnapshot:
    transactions = read_transactions(path) if history is None else history[0]
    rows = []
    accounts = {}
    unresolved_count = 0
    for transaction in transactions:
        accounts[transaction.account_id] = f"{transaction.broker} · {transaction.account}"
        if selected := effective_version(transaction):
            status = "Effective" if len(transaction.versions) == 1 else "Equivalent versions"
            rows.append(_activity_row(transaction, selected, status))
            continue
        unresolved_count += 1
        rows.extend(_activity_row(transaction, source, "Unresolved version") for source in transaction.versions)

    rows.sort(key=lambda row: (row.day or date.min, broker_key(row.transaction), version_key(row.source)), reverse=True)
    dated = [row.day for row in rows if row.day is not None]
    return ActivitySnapshot(
        tuple(rows), dict(sorted(accounts.items(), key=lambda item: item[1])),
        dict(Counter(transaction.kind for transaction in transactions)),
        len(transactions), sum(len(transaction.versions) for transaction in transactions),
        sum(len(source.occurrences) for transaction in transactions for source in transaction.versions),
        unresolved_count,
        dated[-1] if dated else None,
        dated[0] if dated else None,
        len(rows) - len(dated),
    )
