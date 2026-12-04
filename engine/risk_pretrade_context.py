"""Evidence-backed underlying identity for the pre-trade review."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from engine.broker_activity import broker_day, effective_version
from engine.execution import broker_conid, broker_number, event_day
from repository.sonictax_snapshot import History, Statement, StatementRef


@dataclass(frozen=True)
class UnderlyingIdentity:
    conid: str | None
    label: str
    reason: str = ""


@dataclass(frozen=True)
class BrokerSharePosition:
    symbol: str
    conid: str
    as_of: date
    quantity: Decimal
    sources: tuple[StatementRef, ...]


def dated_stock_positions(statements: tuple[Statement, ...], as_of: date) -> dict[tuple[int, str], BrokerSharePosition]:
    """Use agreeing account-level stock summaries for the exact statement cutoff."""
    candidates = defaultdict(list)
    for statement in statements:
        start = broker_day(statement.start)
        if start is None or start > as_of or broker_day(statement.end) != as_of:
            continue
        for row in statement.open_positions:
            attrs = row.attributes
            conid = broker_conid(attrs)
            if (not conid or attrs.get("assetCategory") != "STK" or attrs.get("levelOfDetail") != "SUMMARY"
                    or attrs.get("model", "").strip() or broker_day(attrs.get("reportDate")) != as_of):
                continue
            try:
                quantity = broker_number(attrs.get("position"))
            except ValueError:
                quantity = None
            side = attrs.get("side", "").strip().casefold()
            if quantity is not None and (
                side not in ("", "long", "short") or side == "long" and quantity < 0 or side == "short" and quantity > 0
            ):
                quantity = None
            candidates[statement.account_id, conid].append((quantity, attrs.get("symbol", "").strip(), row.source))

    positions = {}
    for key, rows in candidates.items():
        quantity, symbol, _ = rows[0]
        if quantity is not None and all(row[:2] == (quantity, symbol) for row in rows):
            positions[key] = BrokerSharePosition(symbol, key[1], as_of, quantity, tuple(row[2] for row in rows))
    return positions


def _identity(attributes: dict) -> tuple[str, str]:
    if attributes.get("assetCategory") == "OPT":
        conid = broker_conid({"conid": attributes.get("underlyingConid")})
        name = attributes.get("underlyingSymbol")
    elif attributes.get("assetCategory") == "STK":
        conid, name = broker_conid(attributes), attributes.get("symbol")
    else:
        return "", ""
    return conid, name.strip() if isinstance(name, str) else ""


def resolve_underlying(history: History, as_of: date, value: str) -> UnderlyingIdentity:
    """Use exact broker identities. A ticker can resolve only if aliases agree."""
    entered = value.strip()
    if not entered or len(entered) > 50 or any(ord(letter) < 32 for letter in entered):
        raise ValueError("Enter an underlying symbol or a known IBKR contract ID.")
    entered = entered.removeprefix("IBKR ").strip()
    if not entered:
        raise ValueError("Enter an underlying symbol or a known IBKR contract ID.")
    by_name = defaultdict(set)
    labels = {}
    unresolved = set()
    for txn in history[0]:
        if txn.kind != "trade":
            continue
        source = effective_version(txn)
        if source is None:
            for candidate in txn.versions:
                day = event_day(txn.kind, candidate.attributes)
                _, name = _identity(candidate.attributes)
                if name and (day is None or day <= as_of):
                    unresolved.add(name.casefold())
            continue
        day = event_day(txn.kind, source.attributes)
        if day is None or day > as_of:
            continue
        conid, name = _identity(source.attributes)
        if not conid:
            continue
        if name:
            labels[conid] = max(labels.get(conid, (date.min, "")), (day, name))
        else:
            labels.setdefault(conid, (day, ""))
        if name:
            by_name[name.casefold()].add(conid)

    for position in dated_stock_positions(history[1], as_of).values():
        if position.symbol:
            by_name[position.symbol.casefold()].add(position.conid)
        labels[position.conid] = max(labels.get(position.conid, (date.min, "")), (position.as_of, position.symbol))

    if entered in labels:
        conid = entered
    else:
        key = entered.casefold()
        matches = by_name[key]
        if len(matches) > 1 or key in unresolved:
            return UnderlyingIdentity(None, entered, "The symbol is ambiguous in this snapshot. Enter the exact IBKR contract ID.")
        if not matches:
            return UnderlyingIdentity(None, entered, "The snapshot does not establish this underlying identity.")
        conid, = matches
    name = labels[conid][1]
    return UnderlyingIdentity(conid, f"{name} · IBKR {conid}" if name else f"IBKR {conid}")
