"""Short-lived in-process handoff from a market comparison to Risk."""

from secrets import token_urlsafe
from time import monotonic

from nicegui import ui

from engine.live_market import MarketSelection
from ui.activity_controls import update_query


_HANDOFF_SECONDS = 120
_HANDOFF_LIMIT = 64
_pending: dict[str, tuple[float, MarketSelection]] = {}


def _store(selection: MarketSelection, now: float) -> str:
    for token, (expires, _) in tuple(_pending.items()):
        if expires <= now:
            del _pending[token]
    if len(_pending) >= _HANDOFF_LIMIT:
        del _pending[next(iter(_pending))]
    token = token_urlsafe(24)
    _pending[token] = (now + _HANDOFF_SECONDS, selection)
    return token


def _take(token: str, now: float) -> MarketSelection | None:
    item = _pending.pop(token, None) if len(token) == 32 else None
    return item[1] if item is not None and item[0] > now else None


def send_to_risk(selection: MarketSelection) -> None:
    token = _store(selection, monotonic())
    ui.navigate.to(f"/risk?tab=pretrade&market={token}")


def take_risk_selection() -> MarketSelection | None:
    token = ui.context.client.request.query_params.get("market")
    if not token:
        return None
    update_query({"market": None})
    return _take(token, monotonic())
