"""Project custody, action and funds evidence for equity FIFO."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
import re

from engine.broker_activity import broker_day, effective_version
from engine.execution import broker_conid, broker_number, event_day, trade_moment
from repository.sonictax_snapshot import BrokerTransaction, FundsPosting, Occurrence, Statement, StatementRef
from repository.transfer_ownership import AccountPair


PositionKey = tuple[int, str]
Evidence = Occurrence | StatementRef
_LINK_FIELDS = ("isin", "securityID", "transactionID", "positionInstructionID", "positionInstructionSetID", "clientReference")
_RATIO = re.compile(r"\b(\d{1,9})\s+FOR\s+(\d{1,9})\b", re.IGNORECASE)


@dataclass(frozen=True)
class Movement:
    kind: str
    day: date
    keys: tuple[PositionKey, ...]
    sources: tuple[Evidence, ...]
    detail: str
    problem: str = ""
    pair: AccountPair | None = None
    currency: str | None = None
    quantity: Fraction | None = None
    received: Fraction | None = None
    ratio: Fraction | None = None
    half_unit: Fraction = Fraction(0)
    lot_day: date | None = None
    lot_time: datetime | None = None


@dataclass(frozen=True)
class MovementResult:
    movement: Movement
    reason: str
    applied: bool = False


def funds_index(statements: tuple[Statement, ...]) -> dict[tuple[int, str], list[FundsPosting]]:
    result = defaultdict(list)
    for statement in statements:
        for posting in statement.funds:
            a = posting.attributes
            if a.get("transactionID"):
                result[statement.account_id, a["transactionID"]].append(posting)
    return result


def execution_corroboration(postings: list[FundsPosting], attrs: dict) -> tuple[StatementRef, ...]:
    # Running balances and statement-local metadata do not identify a posting.
    versions = set()
    for posting in postings:
        a = posting.attributes
        if a.get("activityCode") not in ("BUY", "SELL") and not a.get("buySell"):
            continue
        try:
            quantity, price = (broker_number(a.get(field)) for field in ("tradeQuantity", "tradePrice"))
            money = tuple(broker_number(a[field]) if a.get(field) else None for field in (
                "amount", "credit", "debit", "tradeGross", "tradeCommission", "tradeTax",
            ))
        except ValueError:
            return ()
        versions.add((
            a.get("activityCode"), a.get("buySell"), a.get("conid"), broker_day(a.get("date")),
            quantity, price, a.get("currency"), a.get("levelOfDetail"), money,
        ))
    if len(versions) != 1:
        return ()
    record = versions.pop()
    side = attrs["buySell"]
    if record[:6] != (
        side, side, attrs.get("conid"), broker_day(attrs.get("tradeDate")),
        broker_number(attrs.get("quantity")), broker_number(attrs.get("tradePrice")),
    ):
        return ()
    if record[6] == attrs.get("currency"):
        # Compare the signed posting to net cash only in the execution currency.
        amount = record[-1][0]
        if amount is not None and amount != broker_number(attrs.get("netCash")):
            return ()
    return tuple(dict.fromkeys(
        posting.source for posting in postings if posting.attributes.get("activityCode") == side
    ))


def _earliest(days) -> date:
    return min((day or date.min for day in days), default=date.min)


def _transfer_movements(statements, accounts) -> list[Movement]:
    groups = defaultdict(dict)
    for statement in statements:
        for row in statement.transfers:
            a = row.attributes
            if a.get("assetCategory") not in ("STK", "", None):
                continue
            identity = statement.account_id, a["transactionID"]
            groups[identity].setdefault(tuple(sorted(a.items())), []).append(row.source)

    blocked, candidates = [], []
    for (account, _), versions in groups.items():
        entries = [(dict(values), tuple(refs)) for values, refs in versions.items()]
        a, refs = entries[0]
        day = _earliest(broker_day(attrs.get("date")) for attrs, _ in entries)
        keys = {(account, broker_conid(attrs)) for attrs, _ in entries}
        reason = ""
        if len(entries) != 1:
            reason = "Competing transfer source versions."
            refs = tuple(ref for _, group in entries for ref in group)
        elif a.get("type") != "INTERNAL":
            reason = ("External receipt lacks original acquisition lot dates, quantities and signed acquisition cash."
                      if a.get("type") == "FOP" and a.get("direction") == "IN" else "Unsupported custody movement.")
        else:
            try:
                quantity = broker_number(a.get("quantity"))
                cash = broker_number(a["cashTransfer"]) if a.get("cashTransfer") else Decimal(0)
            except ValueError:
                quantity, cash = Decimal(0), Decimal(0)
            if (a.get("assetCategory") != "STK" or not broker_conid(a) or day == date.min
                    or not quantity or cash or a.get("direction") not in ("IN", "OUT")
                    or (quantity > 0) != (a["direction"] == "IN")):
                reason = "Invalid stock transfer identity, quantity, direction or cash."
        if reason:
            for attrs, _ in entries:
                other = accounts.get(attrs.get("account")) if attrs.get("type") == "INTERNAL" else None
                if other is not None:
                    keys.add((other, broker_conid(attrs)))
            blocked.append(Movement("Transfer", day, tuple(sorted(keys)), refs, "Custody movement", reason))
        else:
            candidates.append((account, a, refs, day, Fraction(quantity)))

    peers = defaultdict(list)
    for i, (account, a, _, day, quantity) in enumerate(candidates):
        for j in range(i + 1, len(candidates)):
            other, b, _, other_day, other_quantity = candidates[j]
            if (account != other and a.get("account") == b.get("accountId") and b.get("account") == a.get("accountId")
                    and a["conid"] == b["conid"] and day == other_day and quantity == -other_quantity
                    and all(not a.get(field) or not b.get(field) or a[field] == b[field] for field in _LINK_FIELDS)):
                peers[i].append(j)
                peers[j].append(i)

    for i, (account, a, refs, day, quantity) in enumerate(candidates):
        matches = peers[i]
        key = account, a["conid"]
        if len(matches) != 1 or len(peers[matches[0]]) != 1:
            other = accounts.get(a.get("account"))
            keys = (key,) if other is None or other == account else (key, (other, a["conid"]))
            blocked.append(Movement("Transfer", day, keys, refs, "Internal custody movement",
                                    "A unique reciprocal internal transfer is unavailable."))
            continue
        if quantity > 0:
            continue
        other, b, incoming, _, _ = candidates[matches[0]]
        pair = AccountPair.between("IBKR", a["accountId"], b["accountId"])
        reason = ""
        lot_days, lot_times = set(), set()
        for leg in (a, b):
            if raw := leg.get("openDateTime"):
                lot_day = broker_day(raw)
                lot_days.add(lot_day)
                if lot_day is not None:
                    if moment := trade_moment({"tradeDate": lot_day.isoformat(), "dateTime": raw}):
                        lot_times.add(moment)
                    elif raw.casefold() not in (lot_day.isoformat(), lot_day.strftime("%d-%b-%y").casefold(), lot_day.strftime("%Y%m%d")):
                        lot_days.add(None)
        if None in lot_days or len(lot_days) > 1 or len(lot_times) > 1:
            reason = "Transfer legs contain contradictory or invalid original lot dates."
        if not a.get("currency") or a.get("currency") != b.get("currency"):
            reason = "The transfer legs do not establish a shared currency."
        if a.get("cost") and b.get("cost"):
            try:
                if abs(broker_number(a["cost"])) != abs(broker_number(b["cost"])):
                    reason = "Reciprocal broker transfer costs disagree."
            except ValueError:
                reason = "The broker transfer cost evidence is invalid."
        detail = "Specific original lot" if lot_days else "Oldest-lot-first under SonicTrade’s economic FIFO convention"
        blocked.append(Movement(
            "Transfer", day, (key, (other, a["conid"])), refs + incoming, detail, reason, pair,
            a.get("currency"), -quantity, lot_day=next(iter(lot_days), None), lot_time=next(iter(lot_times), None),
        ))
    return blocked


def _ratios(values):
    return {
        Fraction(int(n), int(d)) for attrs in values
        for field in ("description", "actionDescription") for n, d in _RATIO.findall(attrs.get(field, ""))
        if int(n) and int(d)
    }


def _split(account, legs, day, keys, refs, ratio) -> Movement:
    problem = "The split requires one documented ratio and consistent zero-cash stock legs."
    invalid = Movement("Corporate action", day, keys, refs, "Unverified stock split", problem)
    if ratio is None or ratio == 1 or not all(broker_conid(a) for a in legs):
        return invalid
    if any(_ratios([a]) != {ratio} or (a.get("type") == "FS") != (ratio > 1) for a in legs):
        return invalid
    try:
        if any(broker_number(a.get(field)) for a in legs for field in ("amount", "proceeds", "value")):
            return invalid
        quantities = [broker_number(a.get("quantity")) for a in legs]
    except ValueError:
        return invalid
    currencies = {a.get("currency") for a in legs}
    if len(currencies) != 1 or not next(iter(currencies)):
        return invalid
    currency = next(iter(currencies))
    if len(legs) == 1 and quantities[0] and (quantities[0] > 0) == (ratio > 1):
        return Movement("Split", day, keys, refs, f"Same-instrument split {ratio}", currency=currency,
                        received=Fraction(quantities[0]), ratio=ratio)
    if len(legs) == 2 and min(quantities) < 0 < max(quantities):
        old, new = sorted(zip(quantities, legs), key=lambda entry: entry[0])
        return Movement(
            "Split", day, ((account, old[1]["conid"]), (account, new[1]["conid"])), refs,
            f"Paired split {ratio}", currency=currency, quantity=-Fraction(old[0]), received=Fraction(new[0]),
            ratio=ratio, half_unit=(Fraction(10) ** new[0].as_tuple().exponent) / 2 if ratio < 1 else Fraction(0),
        )
    return invalid


def _corporate_movements(transactions, postings) -> list[Movement]:
    groups = defaultdict(list)
    conflicted_actions = set()
    for tx in transactions:
        if tx.kind == "corporate_action" and any(v.attributes.get("assetCategory") in ("STK", "", None) for v in tx.versions):
            action_ids = tuple(sorted({v.action_id for v in tx.versions if v.action_id}))
            groups[tx.account_id, action_ids or (f"transaction-{tx.transaction_id}",)].append(tx)
            if effective_version(tx) is None:
                conflicted_actions.update((tx.account_id, action_id) for action_id in action_ids)

    movements = []
    for (account, action_ids), group in groups.items():
        versions = [v for tx in group for v in tx.versions]
        refs = tuple(ref for v in versions for ref in v.occurrences)
        legs = [v.attributes for v in versions]
        days = {event_day("corporate_action", a) for a in legs}
        day = _earliest(days)
        keys = tuple(sorted({(account, broker_conid(a)) for a in legs}))
        kinds = {a.get("type") for a in legs}
        ratios = _ratios(legs)
        ratio = next(iter(ratios)) if len(ratios) == 1 else None
        identifiers = {tx.broker_id for tx in group}
        securities = {conid for _, conid in keys} - {""}
        linked = [
            (v.attributes, v.occurrences) for tx in transactions for v in tx.versions
            if tx.account_id == account and tx.kind == "cash"
            and (v.attributes.get("relatedTransactionID") in identifiers
                 or (v.attributes.get("actionID") in action_ids and broker_conid(v.attributes) in securities))
        ]
        linked += [
            (row.attributes, (row.source,)) for (owner, _), rows in postings.items() for row in rows
            if owner == account and (row.attributes.get("relatedTransactionID") in identifiers
                or (row.attributes.get("actionID") in action_ids and broker_conid(row.attributes) in securities))
        ]
        refs += tuple(ref for _, sources in linked for ref in sources)
        if (any(effective_version(tx) is None for tx in group) or len(days) != 1 or day == date.min
                or any((account, action_id) in conflicted_actions for action_id in action_ids)):
            movements.append(Movement("Corporate action", day, keys, refs, "Stock action legs",
                                      "Competing corporate action versions or invalid leg dates."))
        elif kinds <= {"FS", "RS"} and len(kinds) == 1:
            try:
                has_cash = any(broker_number(a.get("amount")) for a, _ in linked)
            except ValueError:
                has_cash = True
            if has_cash:
                movements.append(Movement("Corporate action", day, keys, refs, "Unverified stock split",
                                          "Linked cash requires separate reconciliation."))
            else:
                movements.append(_split(account, legs, day, keys, refs, ratio))
        else:
            label = "Merger" if "TC" in kinds else "Spin-off" if "SO" in kinds else "Other corporate action"
            signed = ", ".join(f"{a.get('quantity', '?')} ({a.get('conid', '?')})" for a in legs)
            amounts = ", ".join(dict.fromkeys(f"{a.get('amount', '?')} {a.get('currency', '')}".strip() for a, _ in linked))
            leg_cash = ", ".join(f"{a.get('amount', '?')} / {a.get('proceeds', '?')} {a.get('currency', '')}" for a in legs)
            reason = {"Merger": "Final settlement, including any cash or fractional consideration, is unverified.",
                      "Spin-off": "The original cost allocation to the delivered security is unverified."}.get(
                label, "The economic treatment of this corporate action is unsupported."
            )
            if label == "Spin-off":
                keys = tuple(sorted(set(keys) | {
                    (account, a["underlyingConid"]) for a in legs if broker_conid({"conid": a.get("underlyingConid")})
                }))
            detail = (f"{label} · signed legs {signed} · ratio {ratio or 'unverified'} · leg amount/proceeds {leg_cash}"
                      f" · related cash or funds amounts {amounts or 'unavailable'}")
            movements.append(Movement("Corporate action", day, keys, tuple(dict.fromkeys(refs)), detail, reason))
    return movements


def equity_movements(transactions: tuple[BrokerTransaction, ...], statements: tuple[Statement, ...], postings) -> list[Movement]:
    accounts = {tx.account: tx.account_id for tx in transactions if tx.broker == "IBKR"}
    accounts.update({row.attributes["accountId"]: statement.account_id
                     for statement in statements for row in statement.transfers})
    return _transfer_movements(statements, accounts) + _corporate_movements(transactions, postings)
