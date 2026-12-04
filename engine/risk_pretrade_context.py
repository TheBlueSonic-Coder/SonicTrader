"""Evidence-backed underlying identity for the pre-trade review."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from engine.broker_activity import effective_version
from engine.execution import broker_conid, event_day
from repository.sonictax_snapshot import History


@dataclass(frozen=True)
class UnderlyingIdentity:
    conid: str | None
    label: str
    reason: str = ""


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
