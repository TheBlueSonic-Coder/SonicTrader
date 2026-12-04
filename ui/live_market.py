"""Read-only quote checks for imported option positions and comparable strikes."""

import asyncio
from decimal import Decimal
from time import monotonic

from nicegui import ui

from engine.ibkr_connection import broker_connection
from engine.live_market import candidate_summary, position_summary, wheel_gap
from repository.ibkr_api import FEED_MODES
from ui.activity_controls import investor_table, money, panel, quantity_amount, table_columns


_NO_VALUE = "—"
_FEED_OPTIONS = {
    3: "Real-time or delayed",
    1: "Real-time only",
    2: "Real-time or frozen",
    4: "Allow delayed and frozen",
}


def _when(value):
    return value.strftime("%d %b %Y · %H:%M:%S %Z") if value else "—"


def _percent(value):
    return _NO_VALUE if value is None else f"{value:.2f}%"


def _iv(value):
    return _NO_VALUE if value is None else f"{value:.2%}"


def _price(value, currency):
    return _NO_VALUE if value is None else f"{currency} {quantity_amount(value)}"


def _mark(label, value, detail=None):
    with ui.element("div").classes("st-market-mark"):
        ui.label(label).classes("st-kpi-label")
        ui.label(value).classes("st-market-number st-number")
        if detail:
            ui.label(detail).classes("st-muted text-xs")


def _side(item):
    return "Put" if item.right == "P" else "Call"


def _expiry(value):
    return f"{value[:4]}-{value[4:6]}-{value[6:8]}" if len(value) == 8 and value.isdigit() else value


def _mode(quote):
    mode = quote.feed_mode
    if mode is None:
        return "Mode unconfirmed"
    label = "Real-time" if mode == 1 else FEED_MODES.get(mode, "Mode unconfirmed")
    return label if quote.mode is not None else "Delayed ticks · streaming/frozen unconfirmed"


def _quote_state(quote, now):
    fields = ("Bid", "Ask", "Last")
    if any(quote.current_value(label, "", now) is not None for label in fields):
        return "Recent price receipt"
    prices = [item for (label, source), item in quote.values.items()
              if label in fields and not source and item.value is not None]
    if any(not item.stale(quote.generation, now) for item in prices):
        return "Mismatched price ticks"
    return "Stale prices" if prices else "Prices unavailable"


def _quote_caption(quote, now):
    return f"{_mode(quote)} · {_quote_state(quote, now)}"


def _price_pair(candidate):
    return f"{quantity_amount(candidate.bid)} / {quantity_amount(candidate.ask)}"


def _quote_evidence(quote, now):
    item = quote.contract
    with ui.expansion(f"{item.symbol} · conId {item.con_id}").classes("w-full"):
        ui.label(_quote_caption(quote, now)).classes("st-muted text-sm")
        if quote.message:
            ui.label(quote.message).classes("st-muted text-sm")
        if item.kind == "OPT":
            ui.label(f"{_side(item)} · Strike {item.strike} {item.currency} · Expiry {_expiry(item.expiry)}"
                     f" · Multiplier {item.multiplier}").classes("text-sm")
        if quote.last_trade_time:
            ui.label(f"IBKR last trade timestamp {_when(quote.last_trade_time)}").classes("text-sm")
        if not quote.values:
            ui.label("IBKR supplied no quote fields.").classes("st-muted text-sm")
            return
        rows = []
        for index, ((label, source), tick) in enumerate(sorted(quote.values.items())):
            value = _iv(tick.value) if label == "Implied volatility" else quantity_amount(tick.value)
            if tick.value is None:
                status = "Unavailable"
            elif tick.stale(quote.generation, now):
                status = "Stale"
            elif quote.current_value(label, source, now) is None:
                status = "Feed mismatch"
            else:
                status = "Recent receipt"
            rows.append({"id": index, "field": " · ".join(filter(None, (label, source))),
                         "value": value, "status": status, "received": _when(tick.received)})
        columns = table_columns(("field", "Field", "left"), ("value", "Value", "right"),
                                ("status", "Receipt state", "left"), ("received", "Received", "left"))
        investor_table(columns, rows, pagination=0)


def _position_card(anchor):
    with panel("Flex position"):
        if anchor.through is None:
            ui.label("A Flex observation date is unavailable.").classes("st-muted text-sm")
        else:
            ui.label(f"Observed through {anchor.through:%d %b %Y}").classes("font-semibold")
            if anchor.account:
                ui.label(anchor.account).classes("st-muted text-sm")
        if anchor.quantity is not None or anchor.opening_net is not None:
            with ui.element("div").classes("st-market-position-marks"):
                if anchor.quantity is not None:
                    _mark("Short contracts at observation", quantity_amount(anchor.quantity))
                if anchor.opening_net is not None and anchor.contract is not None:
                    _mark("Remaining net opening credit", money(anchor.opening_net, anchor.contract.currency))
        if anchor.note:
            ui.label(anchor.note).classes("st-muted text-sm")


def _wheel_card(wheel):
    with panel("Flex wheel lot"):
        ui.label(f"{wheel.label} · Observed through {wheel.through:%d %b %Y}").classes("font-semibold")
        if wheel.account:
            ui.label(wheel.account).classes("st-muted text-sm")
        with ui.element("div").classes("st-market-position-marks"):
            _mark("Shares at observation", quantity_amount(wheel.shares))
            _mark(f"{wheel.basis_label} / share", _price(wheel.break_even, wheel.currency))
        ui.label("The Flex date applies to the shares. Check current share availability before using a call.").classes(
            "st-muted text-sm"
        )


def _market_card(candidate, underlying, now):
    quote, item = candidate.quote, candidate.quote.contract
    with panel("IBKR option quote"):
        symbol = underlying.contract.symbol if underlying is not None else item.symbol
        ui.label(f"{symbol} · {item.strike} {item.currency} {_side(item).lower()}"
                 f" · {_expiry(item.expiry)}").classes("font-semibold")
        ui.label(_quote_caption(quote, now)).classes("text-sm")
        recent = [tick.received for label in ("Bid", "Ask", "Last")
                  if (tick := quote.current_value(label, "", now)) is not None]
        if recent:
            ui.label(f"Latest receipt {_when(max(recent))}").classes("st-muted text-xs")
        with ui.element("div").classes("st-market-marks"):
            _mark(f"Bid / Ask · {item.currency}", _price_pair(candidate),
                  f"Size {quantity_amount(candidate.bid_size)} / {quantity_amount(candidate.ask_size)} contracts"
                  if candidate.bid_size is not None or candidate.ask_size is not None else None)
            _mark(f"Spread · {item.currency}", quantity_amount(candidate.spread), _percent(candidate.spread_percent))
            _mark("IBKR delta", quantity_amount(candidate.delta))
            _mark("IBKR implied volatility", _iv(candidate.iv))
        if candidate.status:
            ui.label(candidate.status).classes("st-muted text-sm")
        if underlying is not None:
            bid = underlying.current_value("Bid", "", now)
            ask = underlying.current_value("Ask", "", now)
            prices = f"{quantity_amount(bid.value if bid else None)} / {quantity_amount(ask.value if ask else None)}"
            ui.label(f"Underlying bid / ask · {underlying.contract.currency} {prices}"
                     f" · {_quote_caption(underlying, now)}").classes("st-muted text-sm")


def _valuation(anchor, candidate, position):
    currency = candidate.quote.contract.currency
    if anchor.through is not None:
        with panel("Close estimate for the observed position"):
            if anchor.quantity is not None:
                with ui.element("div").classes("st-market-marks"):
                    _mark("Estimated buyback at ask", money(position.close_cost, currency))
                    _mark("Option P&L if bought back at ask", money(position.scenario_pnl, currency))
                    if position.strike_distance is not None:
                        _mark("Underlying midpoint less strike", _price(position.strike_distance, currency))
                ui.label("Uses the dated contract count. The buyback estimate excludes closing fees and slippage."
                         ).classes("st-muted text-sm")
            if position.status:
                ui.label(position.status).classes("st-muted text-sm")
            if position.depth_note:
                ui.label(position.depth_note).classes("st-attention text-sm")


def _wheel_valuation(wheel, candidate, underlying):
    basis = wheel.basis_label.removeprefix("Confirmed ").lower()
    with panel(f"Call against {basis}"):
        gap = wheel_gap(wheel, candidate, underlying)
        if gap is None:
            ui.label("Enter the conId of a standard call on the lot’s underlying to compare a usable bid."
                     ).classes("st-muted text-sm")
            return
        with ui.element("div").classes("st-market-marks"):
            _mark("If called away / share", _price(candidate.called_away, wheel.currency))
            _mark(f"Difference from {basis} / share", _price(gap, wheel.currency))
        ui.label("If called away uses strike plus bid per share, before fees. Quotes can change before execution."
                 ).classes("st-muted text-sm")


def _comparison(candidates, now, wheel, underlying):
    first = candidates[0].quote.contract
    gaps = {row.quote.contract.con_id: wheel_gap(wheel, row, underlying) for row in candidates} if wheel else {}
    columns = [("strike", "Strike", "right"), ("feed", "Feed / receipt", "left"), ("quote", "Bid / Ask", "right"),
               ("spread", "Spread", "right"), ("delta", "Delta", "right"),
               ("credit", "Bid credit / contract", "right")]
    if first.right == "P":
        columns.extend([("yield", "Credit / strike cash", "right"), ("outcome", "Break-even / share", "right")])
    else:
        columns.append(("outcome", "If called away / share", "right"))
        if any(gap is not None for gap in gaps.values()):
            basis = wheel.basis_label.removeprefix("Confirmed ").lower()
            columns.append(("wheel_gap", f"Vs {basis} / share", "right"))
    rows = []
    for candidate in sorted(candidates, key=lambda row: (Decimal(row.quote.contract.strike), row.quote.contract.con_id)):
        item = candidate.quote.contract
        outcome = candidate.break_even if first.right == "P" else candidate.called_away
        gap = gaps.get(item.con_id)
        rows.append({"id": item.con_id, "strike": float(item.strike),
                     "display_strike": f"{item.strike} · Selected" if candidate is candidates[0] else item.strike,
                     "feed": _quote_caption(candidate.quote, now), "quote": _price_pair(candidate),
                     "spread": candidate.spread, "display_spread": quantity_amount(candidate.spread),
                     "delta": candidate.delta, "display_delta": quantity_amount(candidate.delta),
                     "credit": candidate.gross_credit, "display_credit": money(candidate.gross_credit, item.currency),
                     "yield": candidate.credit_percent, "display_yield": _percent(candidate.credit_percent),
                     "outcome": outcome, "display_outcome": _price(outcome, item.currency),
                     "wheel_gap": gap, "display_wheel_gap": _price(gap, item.currency)})
    with panel("Compare strikes"):
        ui.label(f"{_side(first)}s · Expiry {_expiry(first.expiry)} · {first.currency}"
                 f" · Multiplier {first.multiplier}").classes("st-muted text-sm")
        fields = table_columns(*columns)
        for field in fields:
            if field["name"] in ("feed", "quote"):
                field["sortable"] = False
        investor_table(fields, rows, pagination=0)
        text = ("Put break-even is strike less bid. Credit / strike cash uses gross strike cash."
                if first.right == "P" else "If called away is strike plus bid per share.")
        ui.label(f"Bid-based estimates exclude fees. {text} Quotes can change before execution.").classes("st-muted text-sm")


def show_market(anchors=(), *, initial=None, wheel=None):
    """Open a market check scoped to dated Flex options or a manually entered conId."""
    choices = list(anchors)
    if initial is not None and initial not in choices:
        choices.insert(0, initial)
    initial_index = choices.index(initial) if initial is not None else None
    batch = None
    was_comparison = False
    active = None
    was_closed = False
    last_state = None

    def selected():
        return choices[selector.value] if selector is not None and selector.value is not None else None

    def set_feedback(text):
        feedback.set_text(text)
        status_row.set_visibility(bool(text))

    def changed(_=None):
        nonlocal batch, last_state
        batch = last_state = None
        option_id.set_visibility(selected() is None)
        set_feedback("")
        render()

    def render():
        nonlocal last_state
        anchor = selected()
        invalidated = batch is not None and batch.generation != broker_connection.market_generation
        now = float("inf") if invalidated else monotonic()
        quotes = batch.quotes if batch else ()
        if invalidated:
            set_feedback("The IBKR session changed. Request a new quote to refresh this snapshot.")
        underlying = quotes[0] if quotes else None
        candidates = [candidate_summary(quote, now, underlying=underlying) for quote in quotes[1:]]
        position = position_summary(anchor, candidates[0], underlying, now) if anchor and candidates else None
        states = tuple((_quote_caption(quote, now), tuple(key for key, tick in quote.values.items()
                       if tick.value is not None and not tick.stale(quote.generation, now))) for quote in quotes)
        state = (anchor, tuple(candidates), position, states, was_comparison)
        if state == last_state:
            return
        last_state = state
        result.clear()
        with result:
            if anchor or wheel or candidates:
                layout = "st-market-duo" if (anchor or wheel) and candidates else "st-market-single"
                with ui.element("div").classes(layout):
                    if anchor:
                        _position_card(anchor)
                    elif wheel:
                        _wheel_card(wheel)
                    if candidates:
                        _market_card(candidates[0], underlying, now)
            if candidates and was_comparison:
                _comparison(candidates, now, wheel, underlying)
            if position:
                _valuation(anchor, candidates[0], position)
            if candidates and wheel:
                _wheel_valuation(wheel, candidates[0], underlying)
            if quotes:
                with ui.expansion("Quote details").classes("st-market-evidence w-full"):
                    ui.label("Receipt timestamps describe arrival at SonicTrade. "
                             "Feed mode describes what IBKR supplied. "
                             "Spread percentage divides the spread by the bid/ask midpoint."
                             ).classes("st-muted text-sm px-4")
                    for quote in quotes:
                        _quote_evidence(quote, now)

    async def fetch(compare=False):
        nonlocal batch, was_comparison, active, last_state
        if active is not None or was_closed:
            return
        anchor = selected()
        if anchor:
            con_id = anchor.option_id
        else:
            text = (option_id.value or "").strip()
            if not (0 < len(text) <= 10 and text.isascii() and text.isdigit() and 0 < int(text) <= 2_147_483_647):
                set_feedback("Enter a positive IBKR option conId.")
                return
            con_id = int(text)
        batch = last_state = None
        was_comparison = compare
        render()
        set_feedback("Finding comparable strikes and requesting quotes…" if compare else "Requesting IBKR quotes…")
        for control in controls:
            control.disable()
        spinner.set_visibility(True)
        active = asyncio.current_task()
        try:
            batch = await broker_connection.market_batch(con_id, mode=feed.value, compare=compare)
            if not was_closed:
                set_feedback(batch.message or batch.status)
                render()
        except (RuntimeError, ValueError, TimeoutError) as exc:
            if not was_closed:
                set_feedback(str(exc) or "IBKR quote request timed out.")
        finally:
            active = None
            if not was_closed:
                spinner.set_visibility(False)
                for control in controls:
                    control.enable()

    async def check_quote():
        await fetch()

    async def compare_strikes():
        await fetch(compare=True)

    def release():
        nonlocal was_closed
        was_closed = True
        if active is not None:
            active.cancel()
        timer.deactivate()
        dialog.delete()

    with ui.dialog() as dialog, ui.card().classes("st-panel st-market-dialog"):
        with ui.row().classes("w-full items-center justify-between no-wrap"):
            with ui.element("h2").classes("st-market-title"):
                ui.label("Wheel market check" if wheel else "Market check")
            ui.button(icon="close", on_click=dialog.close).props(
                'flat round aria-label="Close market check"'
            ).classes("st-market-close")
        ui.label("Position evidence comes from dated Flex statements. This check uses IBKR for quotes."
                 ).classes("st-muted text-sm")
        with ui.row().classes("st-controls w-full"):
            selector = None
            if choices:
                options = {index: f"{item.label} · {item.through:%d %b %Y} · {item.account}"
                           if item.through and item.account else item.label for index, item in enumerate(choices)}
                selector = ui.select(options, value=initial_index, label="Option from Flex", clearable=True,
                                     on_change=changed).props("outlined dense").classes("st-market-select")
            option_id = ui.input("IBKR call conId" if wheel else "IBKR option conId", on_change=changed).props(
                'outlined dense inputmode="numeric" maxlength="10" '
                'hint="Find the numeric option conId in IBKR contract details or a Flex trade."'
            ).classes("st-market-id")
            option_id.set_visibility(initial_index is None)
            option_id.on("keydown.enter", check_quote)
            feed = ui.select(_FEED_OPTIONS, value=3, label="Requested feed",
                             on_change=changed).props("outlined dense").classes("st-market-feed")
        with ui.row().classes("st-controls st-market-actions w-full"):
            check = ui.button("Check quote", icon="refresh", on_click=check_quote).props(
                "no-caps" if initial else "outline no-caps"
            ).classes("st-market-primary" if initial else "st-market-secondary")
            compare = ui.button("Compare strikes", icon="compare_arrows", on_click=compare_strikes).props(
                "outline no-caps" if initial else "no-caps"
            ).classes("st-market-secondary" if initial else "st-market-primary")
            ui.link("IBKR connection settings", "/settings#ibkr-connection").classes("st-link text-sm")
        with ui.row().classes("w-full gap-2 items-center") as status_row:
            spinner = ui.spinner(size="sm").classes("text-primary")
            spinner.set_visibility(False)
            feedback = ui.label().props('role="status" aria-live="polite"').classes("st-muted text-sm")
            status_row.set_visibility(False)
        result = ui.column().classes("w-full gap-3")
        controls = [option_id, feed, check, compare]
        if selector is not None:
            controls.append(selector)
        render()
        timer = ui.timer(2, render)
    dialog.on("hide", release)
    dialog.open()
    return dialog
