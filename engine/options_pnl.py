"""Verified FIFO option lifecycles and realised premium in trade currency."""

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from itertools import groupby
from pathlib import Path

from engine.broker_activity import broker_day, effective_version
from engine.execution import EXECUTION_CONTEXT, Cash, Issue, broker_conid, broker_number, event_day
from engine.option_contracts import (
    EVENT_MARKERS, Adjustment, Contract, OptionEvent, nonstandard_deliverable, normalise_option, resolve_adjustment,
)
from engine.statement_coverage import Coverage, WeekendGap, assess_coverage
from repository.sonictax_snapshot import (
    History, SNAPSHOT_PATH, BrokerTransaction, SnapshotError as SnapshotError, SourceVersion, Statement,
    broker_key, read_history,
)


_DELIVERY_EVENTS = {"Assignment", "Exercise"}
_INCOMPLETE = "Incomplete opening history"
_ZERO = Decimal(0)


@dataclass(frozen=True)
class Delivery:
    transaction: BrokerTransaction
    source: SourceVersion
    quantity: Decimal


@dataclass(frozen=True)
class OptionMatch:
    opening: OptionEvent
    quantity: Decimal
    opening_cash: Cash | None
    closing_cash: Cash | None


@dataclass(frozen=True)
class OptionRow:
    transaction: BrokerTransaction
    day: date | None
    instrument: str
    kind: str
    position: str = ""
    currency: str = ""
    event: OptionEvent | None = None
    quantity: Decimal | None = None
    matches: tuple[OptionMatch, ...] = ()
    delivery: Delivery | None = None
    adjustment: Adjustment | None = None
    cash: Cash | None = None
    issue: Issue | None = None
    gaps: tuple[WeekendGap, ...] = ()

    @property
    def written_opening(self) -> OptionEvent | None:
        if (self.kind == "Open" and self.position == "Short" and self.quantity is not None
                and self.event is not None and self.event.cash is not None):
            return self.event
        return None


@dataclass(frozen=True)
class Inventory:
    account_id: int
    instrument: str
    contract: Contract
    position: str
    through: date | None
    quantity: Decimal | None
    issue: Issue | None = None


@dataclass(frozen=True)
class OptionsPnl:
    events: tuple[OptionRow, ...]
    inventory: tuple[Inventory, ...]
    accounts: dict[int, str]
    coverage: dict[int, Coverage]

    def filtered_events(self, account_id: int | None, start: date | None, end: date | None) -> tuple[OptionRow, ...]:
        if start and end and start > end:
            raise ValueError("From date must be on or before To date.")
        return tuple(
            row for row in self.events
            if (account_id is None or row.transaction.account_id == account_id)
            and (start is None or (row.day is not None and row.day >= start))
            and (end is None or (row.day is not None and row.day <= end))
        )

    @staticmethod
    def currency_totals(rows: tuple[OptionRow, ...]) -> dict[str, Cash]:
        totals = {}
        for row in rows:
            if row.cash is not None:
                totals[row.currency] = totals.get(row.currency, Cash()) + row.cash
        return dict(sorted(totals.items()))

    @staticmethod
    def written_premiums(rows: tuple[OptionRow, ...]) -> dict[str, Cash]:
        totals = {}
        for row in rows:
            if opening := row.written_opening:
                totals[row.currency] = totals.get(row.currency, Cash()) + opening.cash
        return dict(sorted(totals.items()))


def _action_id(attrs: dict) -> str:
    value = attrs.get("positionActionID")
    return value if isinstance(value, str) and value.strip("0 ") else ""


def _delivery_candidates(event: OptionEvent, shares: list[BrokerTransaction]) -> list[Delivery]:
    c = event.contract
    buy = c.put_call == "P" if event.kind == "Assignment" else True
    side = "BUY" if buy else "SELL"
    marker = "A" if event.kind == "Assignment" else "Ex"
    matches = []
    for transaction in shares:
        selected = effective_version(transaction)
        for version in (selected,) if selected else transaction.versions:
            a = version.attributes
            if (a.get("assetCategory") != "STK" or a.get("levelOfDetail") != "EXECUTION"
                    or _action_id(a) != _action_id(event.source.attributes) or a.get("conid") != c.underlying
                    or a.get("currency") != c.currency or broker_day(a.get("tradeDate")) != event.moment.date()
                    or a.get("buySell") != side or a.get("transactionType") not in ("ExchTrade", "BookTrade")
                    or (a["transactionType"] == "BookTrade" and marker not in str(a.get("notes", "")).split(";"))):
                continue
            try:
                quantity, strike = broker_number(a.get("quantity")), broker_number(a.get("tradePrice"))
            except ValueError:
                matches.append(Delivery(transaction, version, _ZERO))
                continue
            if quantity and (quantity > 0) == buy and strike == c.strike:
                matches.append(Delivery(transaction, version, quantity.copy_abs()))
    return matches


def _verify_deliveries(events, share_index, unresolved_actions) -> dict[int, Delivery | Issue]:
    prospects = {}
    claimed = Counter()
    for event in events:
        if event.kind not in _DELIVERY_EVENTS:
            continue
        action = (event.transaction.account_id, _action_id(event.source.attributes))
        candidates = _delivery_candidates(event, share_index.get(action, [])) if action[1] else []
        claimed.update({candidate.transaction.transaction_id for candidate in candidates})
        prospects[event.transaction.transaction_id] = (event, action, candidates)

    outcomes = {}
    for identity, (event, action, candidates) in prospects.items():
        supported = (
            event.contract.multiplier == 100 and not nonstandard_deliverable(event.source.attributes)
            and (event.kind == "Assignment" or event.contract.put_call == "C")
        )
        evidence = tuple(ref for candidate in candidates for ref in candidate.source.occurrences)
        if not supported:
            reason = "A standard written assignment or purchased-call exercise with a 100-share deliverable is required."
        elif not action[1]:
            reason = "The option event has no broker position action ID."
        elif event.cash is None:
            reason = event.cash_problem
        elif len(candidates) != 1:
            reason = ("The share delivery is missing." if not candidates
                      else "Several share executions could belong to this event. A unique full delivery is required.")
        else:
            candidate = candidates[0]
            if effective_version(candidate.transaction) is None:
                reason = "The candidate share execution has competing source versions."
            elif candidate.quantity != event.quantity * event.contract.multiplier:
                reason = "The share execution does not establish the full delivered quantity."
            elif action in unresolved_actions or claimed[candidate.transaction.transaction_id] != 1:
                reason = "The candidate share execution could be claimed by another option event."
            else:
                outcomes[identity] = candidate
                continue
        outcomes[identity] = Issue(event.moment, "Unresolved share delivery", reason, evidence or event.source.occurrences)
    return outcomes


def _moment(day: date | None) -> datetime:
    return datetime.combine(day, time.min) if day else datetime.min


def _match_close(event, quantity, lots, delivery) -> tuple[tuple[OptionMatch, ...], Delivery | None, Cash | None, Issue | None]:
    matched = _ZERO
    matches = []
    while matched < quantity:
        opening, whole, consumed = lots.popleft()
        used = min(whole - consumed, quantity - matched)
        matches.append(OptionMatch(
            opening, used,
            opening.cash.portion(consumed, consumed + used, whole) if opening.cash is not None else None,
            event.cash.portion(matched, matched + used, quantity) if event.cash is not None else None,
        ))
        if consumed + used < whole:
            lots.appendleft((opening, whole, consumed + used))
        matched += used

    if isinstance(delivery, Issue):
        return tuple(matches), None, None, delivery
    missing = tuple(match.opening for match in matches if match.opening_cash is None)
    if event.cash is None or missing:
        issue = Issue(
            event.moment, "Unverified cash", event.cash_problem or "A matched opening lot has unverified premium or costs.",
            event.source.occurrences if event.cash is None
            else tuple(ref for opening in missing for ref in opening.source.occurrences),
        )
        return tuple(matches), delivery, None, issue
    cash = sum((match.opening_cash + match.closing_cash for match in matches), Cash())
    return tuple(matches), delivery, cash, None


def _replay(events, actions, blockers, coverage, deliveries) -> tuple[list[OptionRow], list[Inventory]]:
    rows, inventory = [], []
    events.sort(key=lambda event: (event.moment, event.transaction.broker_id))
    first_blocker = min(blockers, key=lambda issue: issue.moment, default=None)
    covered = coverage.through
    proof = [event for event in events if covered and event.moment.date() <= covered
             and (first_blocker is None or event.moment < first_blocker.moment)]
    verified_actions = tuple(
        source for _, source, day in actions if day and covered and day <= covered
        and (first_blocker is None or _moment(day) < first_blocker.moment)
    )
    adjustment = resolve_adjustment(proof, verified_actions)
    for transaction, source, day in actions:
        accepted = adjustment is not None and any(source is item for item in adjustment.evidence)
        issue = None if accepted else Issue(
            _moment(day), "Unresolved contract adjustment", "The broker action does not establish supported split continuity.",
            source.occurrences,
        )
        if issue is not None and (first_blocker is None or issue.moment < first_blocker.moment):
            first_blocker = issue
        rows.append(OptionRow(transaction, day, source.attributes.get("symbol") or broker_conid(source.attributes),
                              "Adjustment", adjustment=adjustment if accepted else None, issue=issue))

    lots = {"Long": deque(), "Short": deque()}
    balances = {"Long": _ZERO, "Short": _ZERO}
    side_issues = {}
    last_event = {}
    original = events[0].contract if events else None
    for moment, grouped in groupby(events, key=lambda event: event.moment):
        same_time = tuple(grouped)
        day = moment.date()
        in_scope = covered is not None and day <= covered
        if in_scope and (first_blocker is None or moment < first_blocker.moment):
            expected = adjustment.after if adjustment and day >= adjustment.effective else original
            if any(event.contract != expected for event in same_time):
                first_blocker = Issue(
                    moment, "Unresolved contract adjustment", "The selected terms change without supported contract continuity.",
                    tuple(ref for event in same_time for ref in event.source.occurrences),
                )
            for side in lots:
                kinds = {event.kind == "Open" for event in same_time if event.position == side}
                if len(kinds) > 1 and side not in side_issues:
                    side_issues[side] = Issue(
                        moment, "Ambiguous ordering", "An opening and a close share the same timestamp on this position side.",
                        tuple(ref for event in same_time if event.position == side for ref in event.source.occurrences),
                    )

        for event in same_time:
            side = event.position
            if in_scope or covered is None:
                last_event[side] = event
            issue = side_issues.get(side)
            if first_blocker is not None and first_blocker.moment <= moment:
                issue = min(filter(None, (issue, first_blocker)), key=lambda item: item.moment)
            if not in_scope:
                issue = Issue(moment, _INCOMPLETE, coverage.limitation or "Verified coverage does not reach this event.", coverage.evidence)
            row = OptionRow(
                event.transaction, day, event.source.attributes.get("symbol") or event.contract.conid,
                event.kind, side, event.contract.currency, event, adjustment=adjustment,
                issue=issue, gaps=coverage.gaps_for(day),
            )
            if issue is not None:
                rows.append(row)
                continue

            quantity = adjustment.quantity(event) if adjustment else event.quantity
            if event.kind == "Open":
                balances[side] += quantity
                lots[side].append((event, quantity, _ZERO))
                issue = (Issue(moment, "Unverified cash", event.cash_problem, event.source.occurrences)
                         if event.cash is None else None)
                rows.append(replace(row, quantity=quantity, issue=issue))
                continue
            if quantity > balances[side]:
                issue = Issue(moment, _INCOMPLETE, "The close exceeds the verified opening quantity.", event.source.occurrences)
                side_issues[side] = issue
                rows.append(replace(row, issue=issue))
                continue
            matches, delivery, cash, issue = _match_close(
                event, quantity, lots[side], deliveries.get(event.transaction.transaction_id),
            )
            balances[side] -= quantity
            rows.append(replace(row, quantity=quantity, matches=matches, delivery=delivery, cash=cash, issue=issue))

    for side, event in last_event.items():
        issue = side_issues.get(side)
        if covered is None:
            issue = Issue(event.moment, _INCOMPLETE, coverage.limitation, coverage.evidence)
        elif first_blocker is not None and first_blocker.moment.date() <= covered:
            issue = min(filter(None, (issue, first_blocker)), key=lambda item: item.moment)
        if issue is not None or balances[side]:
            adjusted = adjustment is not None and covered is not None and adjustment.effective <= covered
            contract = adjustment.after if adjusted else event.contract
            quantity = balances[side]
            if issue is None and covered >= contract.expiry:
                issue = Issue(_moment(contract.expiry), "Missing expiry evidence",
                              "The contract reached expiry with a remaining position and no verified terminal event.",
                              event.source.occurrences)
            if adjusted and issue is None:
                quantity = quantity * Decimal(adjustment.ratio.numerator) / Decimal(adjustment.ratio.denominator)
            inventory.append(Inventory(
                event.transaction.account_id, event.source.attributes.get("symbol") or contract.conid,
                contract, side, covered, None if issue else quantity, issue,
            ))
    return rows, inventory


def _source_kind(source: SourceVersion) -> str:
    attrs = source.attributes
    return EVENT_MARKERS.get(attrs.get("notes"), {"O": "Open", "C": "Close"}.get(attrs.get("openCloseIndicator"), "Unclassified"))


def load_options_pnl(
    path: Path = SNAPSHOT_PATH, *, as_of: date | None = None, history: History | None = None,
) -> OptionsPnl:
    transactions, statements = read_history(path) if history is None else history
    return replay_options_pnl(transactions, statements, as_of=as_of or date.today())


def replay_options_pnl(
    transactions: tuple[BrokerTransaction, ...], statements: tuple[Statement, ...], *, as_of: date,
) -> OptionsPnl:
    """Replay a single verified snapshot, also usable by the equity calculation."""
    accounts = {}
    activity = defaultdict(set)
    periods = defaultdict(list)
    groups, actions, blockers, shares = (defaultdict(list) for _ in range(4))
    unresolved_actions = set()
    rows, inventory = [], []
    known_contracts = {
        (transaction.account_id, broker_conid(version.attributes))
        for transaction in transactions for version in transaction.versions
        if transaction.kind == "trade" and version.attributes.get("assetCategory") == "OPT"
    }

    for statement in statements:
        account = statement.account_id
        periods[account].append(statement)
        for transfer in statement.transfers:
            attrs = transfer.attributes
            day = broker_day(attrs.get("date"))
            activity[account].add(day)
            conid = broker_conid(attrs)
            if attrs.get("assetCategory") == "OPT" or (conid and (account, conid) in known_contracts):
                blockers[account, conid].append(Issue(
                    _moment(day), "Option transfer", "A custody transfer affects this option history.", (transfer.source,),
                ))

    with localcontext(EXECUTION_CONTEXT):
        for transaction in transactions:
            account = transaction.account_id
            accounts[account] = f"{transaction.broker} · {transaction.account}"
            versions = transaction.versions
            days = {event_day(transaction.kind, source.attributes) for source in versions}
            activity[account].update(days)
            if transaction.kind == "cash":
                continue
            conids = {broker_conid(version.attributes) for version in versions}
            if transaction.kind == "trade":
                for action in {_action_id(v.attributes) for v in versions if v.attributes.get("assetCategory") == "STK"} - {""}:
                    shares[account, action].append(transaction)
            if not any(v.attributes.get("assetCategory") == "OPT" for v in versions) and not any(
                (account, conid) in known_contracts for conid in conids - {""}
            ):
                continue

            day = next(iter(days)) if len(days) == 1 else None
            selected = effective_version(transaction)
            if selected is not None and transaction.kind == "corporate_action":
                actions[account, broker_conid(selected.attributes)].append((transaction, selected, day))
                continue
            if selected is None:
                issue = Issue(_moment(min(days) if None not in days else None), "Unresolved source version",
                              "The option record has competing source versions.",
                              tuple(ref for version in versions for ref in version.occurrences))
            else:
                try:
                    event = normalise_option(transaction, selected)
                except ValueError as exc:
                    issue = Issue(_moment(day), "Unsupported option event", str(exc), selected.occurrences)
                else:
                    groups[account, event.contract.conid].append(event)
                    continue

            for version in versions:
                if _action_id(version.attributes):
                    unresolved_actions.add((account, _action_id(version.attributes)))
            for conid in conids:
                blockers[account, conid].append(issue)
            source = selected or versions[0]
            kinds = {_source_kind(version) for version in versions}
            kind = "Adjustment" if transaction.kind == "corporate_action" else (
                kinds.pop() if len(kinds) == 1 else "Unclassified"
            )
            rows.append(OptionRow(transaction, day, source.attributes.get("symbol") or broker_conid(source.attributes),
                                  kind, currency=source.attributes.get("currency") or "", issue=issue))

        coverage = {}
        for account in accounts:
            dates = [day for period in periods[account] if (day := broker_day(period.end))]
            coverage[account] = assess_coverage(periods[account], activity[account], max(dates, default=as_of), as_of)
        deliveries = _verify_deliveries(
            (event for events in groups.values() for event in events), shares, unresolved_actions,
        )
        for (account, conid), records in actions.items():
            if not conid:
                blockers[account, ""].extend(
                    Issue(_moment(day), "Unresolved contract adjustment", "The option action lacks a contract identifier.",
                          source.occurrences) for _, source, day in records
                )
        for account, conid in groups.keys() | actions.keys():
            found, remaining = _replay(
                groups[account, conid], actions[account, conid],
                blockers[account, conid] + (blockers[account, ""] if conid else []), coverage[account], deliveries,
            )
            rows.extend(found)
            inventory.extend(remaining)

    rows.sort(key=lambda row: (row.day or date.min, broker_key(row.transaction)), reverse=True)
    inventory.sort(key=lambda item: (item.account_id, item.instrument, item.position, item.contract.conid))
    return OptionsPnl(tuple(rows), tuple(inventory), dict(sorted(accounts.items(), key=lambda item: item[1])), coverage)
