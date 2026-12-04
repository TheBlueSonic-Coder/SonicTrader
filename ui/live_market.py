"""Read-only quote checks for imported option positions and comparable strikes."""

import asyncio
from decimal import Decimal
from math import isfinite
from time import monotonic

from nicegui import ui

from engine.ibkr_connection import broker_connection
from engine.live_market import MarketSelection, candidate_summary, position_summary, wheel_gap
from repository.ibkr_api import COMPETING_MARKET_SESSION, FEED_MODES
from ui.activity_controls import investor_table, money, panel, quantity_amount, table_columns
from ui.market_handoff import send_to_risk
from ui.option_picker import ContractPicker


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


def _delta(value):
    return _NO_VALUE if value is None else f"{value:.3f}"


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
    if quote.error_code == COMPETING_MARKET_SESSION:
        return "Prices unavailable · Competing IBKR session"
    state = _quote_state(quote, now)
    if state == "Stale prices":
        return f"{state} · Previous feed: {_mode(quote)}"
    return f"{_mode(quote)} · {state}"


def _price_pair(candidate):
    return f"{quantity_amount(candidate.bid)} / {quantity_amount(candidate.ask)}"


def expired_price_receipts(quote, now):
    if not isfinite(now) or _quote_state(quote, now) != "Stale prices":
        return []
    prices = []
    for side in ("Bid", "Ask"):
        tick = quote.values.get((side, ""))
        # Check that this receipt matched the feed and quote generation when it arrived.
        if tick is not None and quote.current_value(side, "", tick.tick_time) is not None:
            prices.append((side, tick))
    return prices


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
            if label == "Delta":
                value = _delta(tick.value)
            elif label == "Implied volatility":
                value = _iv(tick.value)
            else:
                value = quantity_amount(tick.value)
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


def market_quote_card(candidate, underlying, now, *, stale_prices=()):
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
        expired = stale_prices or expired_price_receipts(quote, now)
        if expired:
            ui.label("Last received prices · Reference only").classes("st-muted text-sm")
        with ui.element("div").classes("st-market-marks"):
            if expired:
                for side, tick in expired:
                    _mark(f"Last {side.lower()} · {item.currency}", quantity_amount(tick.value),
                          f"Received {_when(tick.received)}")
            else:
                _mark(f"Bid / Ask · {item.currency}", _price_pair(candidate),
                      f"Size {quantity_amount(candidate.bid_size)} / {quantity_amount(candidate.ask_size)} contracts"
                      if candidate.bid_size is not None or candidate.ask_size is not None else None)
                _mark(f"Spread · {item.currency}", quantity_amount(candidate.spread), _percent(candidate.spread_percent))
                _mark("IBKR delta", _delta(candidate.delta))
                _mark("IBKR implied volatility", _iv(candidate.iv))
                if item.right == "P" and candidate.break_even is not None:
                    _mark("Bid-based put break-even / share", _price(candidate.break_even, item.currency))
                elif item.right == "C" and candidate.called_away is not None:
                    _mark("Strike + bid / share", _price(candidate.called_away, item.currency),
                          "Option-only short call break-even")
        if candidate.status:
            ui.label(candidate.status).classes("st-muted text-sm")
        if underlying is not None:
            bid = underlying.current_value("Bid", "", now)
            ask = underlying.current_value("Ask", "", now)
            prices = f"{quantity_amount(bid.value if bid else None)} / {quantity_amount(ask.value if ask else None)}"
            ui.label(f"Underlying bid / ask · {underlying.contract.currency} {prices}"
                     f" · {_quote_caption(underlying, now)}").classes("st-muted text-sm")
            if last := underlying.current_value("Last", "", now):
                ui.label(f"Underlying last · {_price(last.value, underlying.contract.currency)}"
                         f" · Received {_when(last.received)}").classes("st-muted text-sm")


def quote_details(quotes, now):
    with ui.expansion("Quote details").classes("st-market-evidence w-full"):
        ui.label("Receipt timestamps describe arrival at SonicTrade. "
                 "Feed mode describes what IBKR supplied. "
                 "Spread percentage divides the spread by the bid/ask midpoint."
                 ).classes("st-muted text-sm px-4")
        for quote in quotes:
            _quote_evidence(quote, now)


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
            ui.label("Select a standard call on this lot’s underlying with a usable bid."
                     ).classes("st-muted text-sm")
            return
        with ui.element("div").classes("st-market-marks"):
            _mark("If called away / share", _price(candidate.called_away, wheel.currency))
            _mark(f"Difference from {basis} / share", _price(gap, wheel.currency))
        ui.label("If called away uses strike plus bid per share, before fees. Quotes can change before execution."
                 ).classes("st-muted text-sm")


def _comparison(candidates, now, wheel, underlying, on_select, label):
    first = candidates[0].quote.contract
    gaps = {row.quote.contract.con_id: wheel_gap(wheel, row, underlying) for row in candidates} if wheel else {}
    columns = [("strike", "Strike", "right"), ("feed", "Feed / receipt", "left"), ("quote", "Bid / Ask", "right"),
               ("spread", "Spread", "right"), ("spread_percent", "Spread %", "right"), ("delta", "Delta", "right"),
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
                     "spread_percent": float(candidate.spread_percent) if candidate.spread_percent is not None else None,
                     "display_spread_percent": _percent(candidate.spread_percent),
                     "delta": candidate.delta, "display_delta": _delta(candidate.delta),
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
        investor_table(fields, rows, pagination=0, action=on_select, label=label)
        text = ("Put break-even is strike less bid. Credit / strike cash uses gross strike cash."
                if first.right == "P" else "If called away is strike plus bid per share.")
        ui.label(f"Spread % uses the bid/ask midpoint. Bid-based estimates exclude fees. {text} "
                 "Quotes can change before execution.").classes("st-muted text-sm")


def show_market(anchors=(), *, initial=None, wheel=None, on_select=None):
    """Find and compare stock options, optionally returning a selection to the caller."""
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
        show_picker = selected() is None
        picker.root.set_visibility(show_picker)
        if choose_other is not None:
            choose_other.set_visibility(not show_picker)
        set_feedback("")
        render()

    def transfer(selection):
        if on_select is None:
            send_to_risk(selection)
        else:
            dialog.close()
            on_select(selection)

    def select_quoted(quote_batch, option_id, mode):
        try:
            selection = MarketSelection.from_batch(quote_batch, option_id, mode)
        except ValueError as exc:
            set_feedback(str(exc))
        else:
            transfer(selection)

    def use_selected():
        if batch and len(batch.quotes) >= 2:
            select_quoted(batch, batch.quotes[1].contract.con_id, feed.value)
        elif qualified := picker.selected_quotes:
            try:
                selection = MarketSelection(*qualified, broker_connection.market_generation, feed.value)
            except ValueError as exc:
                set_feedback(str(exc))
            else:
                transfer(selection)
        else:
            set_feedback("Select a qualified strike, or check the quote for an advanced conId.")

    def render():
        nonlocal last_state
        anchor = selected()
        invalidated = batch is not None and batch.generation != broker_connection.market_generation
        now = float("inf") if invalidated else monotonic()
        quotes = batch.quotes if batch else ()
        if invalidated:
            message = (batch.message if any(quote.error_code == COMPETING_MARKET_SESSION for quote in quotes)
                       else "The IBKR session changed. Request a new quote to refresh this snapshot.")
            set_feedback(message)
        underlying = quotes[0] if quotes else None
        candidates = [candidate_summary(quote, now, underlying=underlying) for quote in quotes[1:]]
        if use is not None:
            use.set_enabled(not active and bool(candidates or picker.selected_quotes))
        position = position_summary(anchor, candidates[0], underlying, now) if anchor and candidates else None
        states = tuple((_quote_caption(quote, now), tuple(key for key, tick in quote.values.items()
                       if tick.value is not None and not tick.stale(quote.generation, now))) for quote in quotes)
        state = (anchor, tuple(candidates), position, states, was_comparison, invalidated)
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
                        market_quote_card(candidates[0], underlying, now)
            if candidates and was_comparison:
                rendered_batch, mode = batch, feed.value
                _comparison(
                    candidates, now, wheel, underlying,
                    lambda option_id: select_quoted(rendered_batch, option_id, mode),
                    "Use in review" if on_select else "Review in Risk",
                )
            if position:
                _valuation(anchor, candidates[0], position)
            if candidates and wheel:
                _wheel_valuation(wheel, candidates[0], underlying)
            if quotes:
                quote_details(quotes, now)

    async def fetch(compare=False):
        nonlocal batch, was_comparison, active, last_state
        if active is not None or was_closed or picker.active is not None:
            return
        anchor = selected()
        con_id = anchor.option_id if anchor else picker.option_id
        if con_id is None:
            set_feedback("Find an underlying and select a qualified strike, or enter an advanced conId.")
            return
        batch = last_state = None
        was_comparison = compare
        active = asyncio.current_task()
        render()
        set_feedback("Finding comparable strikes and requesting quotes…" if compare else "Requesting IBKR quotes…")
        for control in controls:
            control.disable()
        picker.set_enabled(False)
        spinner.set_visibility(True)
        try:
            batch = await broker_connection.market_batch(con_id, mode=feed.value, compare=compare)
            if wheel and len(batch.quotes) >= 2:
                stock, option = batch.quotes[:2]
                if (stock.contract.con_id != wheel.underlying_id or option.contract.right != "C"
                        or option.contract.currency != wheel.currency):
                    batch = None
                    set_feedback("Select a call on this Wheel lot’s underlying and currency.")
                    return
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
                picker.set_enabled(True)
                if use is not None:
                    use.set_enabled(bool((batch and len(batch.quotes) >= 2) or picker.selected_quotes))

    async def check_quote():
        await fetch()

    async def compare_strikes():
        await fetch(compare=True)

    def release():
        nonlocal was_closed
        was_closed = True
        if active is not None:
            active.cancel()
        picker.close()
        timer.deactivate()
        dialog.delete()

    with ui.dialog() as dialog, ui.card().classes("st-panel st-market-dialog"):
        with ui.row().classes("w-full items-center justify-between no-wrap"):
            with ui.element("h2").classes("st-market-title"):
                title = "Wheel market check" if wheel else ("Choose market contract" if on_select else "Market check")
                ui.label(title)
            ui.button(icon="close", on_click=dialog.close).props(
                'flat round aria-label="Close market check"'
            ).classes("st-market-close")
        if initial or wheel:
            ui.label("Position evidence comes from dated Flex statements. This check uses IBKR for quotes."
                     ).classes("st-muted text-sm")
        with ui.row().classes("st-controls w-full"):
            selector = choose_other = None
            if choices:
                options = {index: f"{item.label} · {item.through:%d %b %Y} · {item.account}"
                           if item.through and item.account else item.label for index, item in enumerate(choices)}
                selector = ui.select(options, value=initial_index, label="Option from Flex", clearable=True,
                                     on_change=changed).props("outlined dense").classes("st-market-select")
                choose_other = ui.button("Choose another contract", on_click=lambda: selector.set_value(None)).props(
                    "flat no-caps"
                ).classes("st-market-secondary")
                choose_other.set_visibility(initial_index is not None)
        picker = ContractPicker(
            changed, fixed_underlying=wheel.underlying_id if wheel else None,
            underlying_label=f"{wheel.label} · {wheel.currency}" if wheel else "", right="C" if wheel else None,
        )
        picker.root.set_visibility(initial_index is None)
        with ui.row().classes("st-controls st-market-actions w-full"):
            feed = ui.select(_FEED_OPTIONS, value=3, label="Requested feed",
                             on_change=changed).props("outlined dense").classes("st-market-feed")
            check = ui.button("Check quote", icon="refresh", on_click=check_quote).props(
                "no-caps" if initial else "outline no-caps"
            ).classes("st-market-primary" if initial else "st-market-secondary")
            compare = ui.button("Compare strikes", icon="compare_arrows", on_click=compare_strikes).props(
                "outline no-caps" if initial else "no-caps"
            ).classes("st-market-secondary" if initial else "st-market-primary")
            use = None
            if on_select is not None:
                use = ui.button("Use selected contract", on_click=use_selected).props("no-caps").classes(
                    "st-market-primary"
                )
            ui.link("IBKR connection settings", "/settings#ibkr-connection").classes("st-link text-sm")
        with ui.row().classes("w-full gap-2 items-center") as status_row:
            spinner = ui.spinner(size="sm").classes("text-primary")
            spinner.set_visibility(False)
            feedback = ui.label().props('role="status" aria-live="polite"').classes("st-muted text-sm")
            status_row.set_visibility(False)
        result = ui.column().classes("w-full gap-3")
        controls = [item for item in (feed, check, compare, selector, choose_other) if item is not None]
        render()
        timer = ui.timer(2, render)
    dialog.on("hide", release)
    dialog.open()
    return dialog
