"""Dated portfolio exposure and market context for pre-trade review."""

from asyncio import timeout
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import re
from time import monotonic

from nicegui import ui

from engine.ibkr_connection import broker_connection
from engine.live_market import MarketSelection, candidate_summary, market_clock, market_premium, option_break_even
from engine.risk_holdings import share_exposure
from engine.risk_observer import observe_risk
from repository.ibkr_api import FEED_MODES, Instrument, MarketValue
from ui.activity_controls import chart_options, money, panel, quantity_amount
from ui.broker_source import SOURCE_ERRORS
from ui.live_market import expired_price_receipts, market_quote_card, quote_details, show_market


_QUOTE_REFRESH_SECONDS = 30
_QUOTE_VISIBILITY_CHECK_SECONDS = 5


def _day(value):
    return f"{value:%d %b %Y}" if value is not None else "Unavailable"


def _cash(value, currency):
    return "Unavailable" if value is None else money(value, currency)


def _share(value):
    return "Unavailable" if value is None else f"{value:.1%}"


def _amount_change(before, after, currency):
    first = _cash(before, currency).replace(" ", "\u00a0")
    second = _cash(after, currency).replace(" ", "\u00a0")
    return f"{first} → {second}"


def _metric(label, value):
    with ui.row().classes("w-full justify-between gap-2 items-baseline border-t border-[var(--st-border)] py-2"):
        ui.label(label).classes("st-muted min-w-0")
        ui.label(value).classes("text-right st-number break-words min-w-0")


def _stats(title, value, caption):
    with panel(title).classes("min-w-0"):
        ui.label(value).classes("text-xl font-bold st-number break-words")
        ui.label(caption).classes("st-muted text-sm")


def _expiry_chart(dark, currency, dates, series):
    options = chart_options(dark, currency, "value", legend=len(series) > 1)
    options["xAxis"] = dict(options["xAxis"], min=0, splitNumber=4)
    options["yAxis"] = dict(options["yAxis"], type="category", inverse=True, data=[_day(day) for day in dates])
    options["series"] = [
        {"type": "bar", "name": title, "barMaxWidth": 21,
         "data": [None if value is None else float(value) for value in values]}
        for title, values in series
    ]
    if len(dates) > 8:
        options["dataZoom"] = [{"type": "slider", "yAxisIndex": 0, "startValue": 0,
                                "endValue": 7, "right": 1, "width": 12}]
    ui.echart(options).classes("w-full h-64").props('aria-label="Gross short-put strike cash by expiry"')


def _coverage(coverage, excluded, unknown):
    with ui.expansion("Account coverage and exclusions").classes("w-full"):
        ui.label(f"{excluded} unsupported positions · {unknown} unresolved positions or evidence records").classes("st-muted")
        for index, item in enumerate(coverage, 1):
            _metric(f"Account {index} · {item.status}", _day(item.closed if item.status == "Closed" else item.through))
            if item.reason:
                ui.label(item.reason).classes("st-muted text-sm")


def show_expiry(report, dark):
    currency = report.currency
    largest = max(report.buckets, key=lambda row: row.total, default=None)
    total = None if report.partial and not report.total else report.total
    with ui.element("div").classes("st-grid st-kpis"):
        _stats("Gross strike cash", _cash(total, currency),
               "Verified subtotal" if report.partial and total is not None else "Exposure at the statement cutoff")
        _stats("Largest observed expiry", _share(largest.share) if largest else "Unavailable",
               _day(largest.expiry) if largest else "No qualifying expiry")
        required = sum(item.status != "Closed" for item in report.coverage)
        covered = sum(item.eligible for item in report.coverage)
        _stats("Covered accounts", f"{covered} of {required}", _day(report.as_of))
    with panel("Open short puts by expiry").classes("w-full"):
        if not report.buckets:
            label = "Exposure unavailable at this cutoff." if report.total is None or report.partial else "Verified zero qualifying positions."
            ui.label(label).props('role="status"')
        else:
            _expiry_chart(dark, currency, [item.expiry for item in report.buckets],
                          [("Gross strike cash", [item.total for item in report.buckets])])
            choices = {index: _day(row.expiry) for index, row in enumerate(report.buckets)}
            select = ui.select(choices, value=report.buckets.index(largest), label="Inspect expiry").props("dense outlined")
            detail = ui.column().classes("w-full gap-0")

            def show_bucket():
                detail.clear()
                bucket = report.buckets[select.value]
                with detail:
                    for row in bucket.underlyings:
                        _metric(f"{row.symbol} · {quantity_amount(row.contracts)} contracts", _cash(row.strike_cash, currency))

            select.on_value_change(lambda _: show_bucket())
            show_bucket()
        if report.partial:
            ui.label("Coverage or contract evidence is incomplete. Any amounts and shares shown describe the verified subtotal.").classes("st-attention")
        ui.label("Gross strike cash uses strike × multiplier × open contracts. Offsets, premiums and broker margin sit outside this measure.").classes("st-muted text-sm")
    _coverage(report.coverage, report.excluded_count, report.unknown_count)


def _observer_panel(currency):
    identity = None
    account = None
    last_result = None
    dropdown_accounts = ()
    with panel("Connected IBKR portfolio evidence").classes("w-full"):
        ui.label("This observation is separate from IBKR market quotes and the dated Flex comparison. "
                 "Risk uses imported statements for portfolio calculations.").classes("st-muted text-sm")
        dropdown = ui.select({}, label="Connected broker account", clearable=True).props("dense outlined")
        dropdown.set_visibility(False)
        summary = ui.column().classes("w-full gap-1")

        def poll():
            nonlocal last_result, account, dropdown_accounts
            result = observe_risk(broker_connection, account=account, underlying=identity)
            if last_result == result:
                return
            last_result = result
            if result.accounts != dropdown_accounts:
                dropdown_accounts = result.accounts
                options = {key: f"Account {index} · {key[-4:]}" for index, key in enumerate(result.accounts, 1)}
                dropdown.set_options(options, value=result.account)
                dropdown.set_visibility(bool(options))
            summary.clear()
            with summary:
                ui.label(result.status).props('role="status"')
                if result.status == "Paper session":
                    ui.label("The paper session supplies market quotes. Portfolio calculations use imported Flex evidence."
                             ).classes("st-muted text-sm")
                    return
                if result.status != "Synchronized":
                    ui.link("Broker connection settings", "/settings").classes("st-link")
                    return
                ui.label(f"Last synchronized {result.synchronized:%d %b %Y %H:%M:%S %Z}").classes("st-muted text-sm")
                _metric("Signed shares on the exact reviewed IBKR ID",
                        "Unavailable" if result.exact_shares is None else quantity_amount(result.exact_shares))
                for row in result.cash:
                    if row.currency == currency:
                        _metric(row.label, money(row.amount, row.currency))
                        ui.label(f"Received {row.received:%d %b %Y %H:%M:%S %Z}").classes("st-muted text-xs")
                if not any(row.currency == currency for row in result.cash):
                    ui.label(f"No scoped cash fields available in {currency}.").classes("st-muted")
                ui.label("The observer does not establish standard option deliverables or historical assignment origin. "
                         "Current strike exposure and reserve headroom are withheld.").classes("st-muted text-sm")

        def select_account(event):
            nonlocal account
            account = event.value
            poll()

        dropdown.on_value_change(select_account)
        ui.timer(1, poll)
        poll()

    def set_identity(conid):
        nonlocal identity
        identity = conid
        poll()

    return set_identity


def _show_share_exposure(review, holdings, identity) -> None:
    comparison = share_exposure(holdings, review.shares)
    by_account = {item.account_id: item for item in comparison.accounts}
    subtotal = comparison.status == "Verified subtotal"
    with panel("Shares at the statement cutoff").classes("w-full"):
        status = "Verified portfolio" if comparison.status == "Verified" else comparison.status
        ui.label(f"{status} · {_day(review.as_of)}").classes("st-muted")
        for label, value in (
            ("Existing net shares" if not subtotal else "Existing net shares · verified subtotal", comparison.existing),
            ("Additional shares if assigned", comparison.added),
            ("Potential combined net shares" if not subtotal else "Verified subtotal plus assignment", comparison.combined),
        ):
            _metric(label, "Unavailable" if value is None else quantity_amount(value))
        increase = "Unavailable" if comparison.increase is None else f"{comparison.increase:.2%}"
        _metric("Increase in net share exposure", increase)
        if subtotal:
            ui.label("The subtotal covers the accounts listed below. The portfolio total is unavailable.").classes("st-muted")
        elif comparison.status == "Separate accounts":
            ui.label("The accounts use different surviving contract IDs. Review their share counts separately.").classes("st-muted")
        elif holdings is None:
            ui.label(identity.reason or "Share evidence is unavailable.").classes("st-muted")
        elif not by_account and comparison.status == "Unavailable":
            ui.label(holdings.reason).classes("st-muted")
        if comparison.existing is not None:
            ui.label("Net shares are long shares less short shares. The percentage uses a positive starting balance."
                     ).classes("st-muted text-sm")
        if holdings is None:
            return

        broker_counts = any(item.source == "IBKR Open Positions" for item in comparison.accounts)
        if broker_counts or comparison.status != "Verified":
            if comparison.accounts:
                with ui.element("h3"):
                    ui.label("Dated account holdings")
            for index, item in enumerate(holdings.accounts, 1):
                count = by_account.get(item.account_id)
                if count is None:
                    continue
                position = item.broker_position
                name = f"{position.symbol} · " if position and position.symbol else ""
                _metric(f"{name}Account {index} · {count.source} · {_day(review.as_of)}", quantity_amount(count.quantity))
                if position and item.reason:
                    ui.label(f"Holdings replay · {item.reason}").classes("st-muted text-sm")
                if count.replay_disagrees:
                    ui.label("The dated share count differs from the holdings replay below.").classes("st-muted text-sm")
        replay_differs = any(item.replay_disagrees for item in comparison.accounts)
        if holdings.assigned_shares is not None and not replay_differs:
            _metric("Long shares from verified put assignments", quantity_amount(holdings.assigned_shares))
        elif broker_counts:
            ui.label("Broker-reported balances provide share quantities. Cost basis, stock P&L and assignment origin "
                     "depend on the separate holdings replay.").classes("st-muted text-sm")
        with ui.expansion("Share coverage details").classes("w-full"):
            for index, item in enumerate(holdings.accounts, 1):
                _metric(f"Account {index} · {item.status}",
                        _day(item.closed if item.status == "Closed" else item.through))
                if item.reason:
                    ui.label(item.reason).classes("st-muted text-sm")
                stock = item.current or item.last_observed
                if stock is not None:
                    prefix = "Replay at cutoff" if item.current else f"Replay last observed {_day(stock.through)}"
                    ui.label(f"{prefix} · {quantity_amount(stock.long_shares)} long · {quantity_amount(stock.short_shares)} short · "
                             f"{quantity_amount(stock.assigned_shares)} from put assignments").classes("st-muted text-sm")


def _comparison(review, holdings, identity, dark, premium_note, break_even):
    currency = review.currency
    with ui.element("div").classes("st-grid st-kpis"):
        for caption, data in (("Same underlying", review.underlying), ("Portfolio short puts", review.portfolio),
                              ("Proposed expiry", review.expiry)):
            _stats(caption, _amount_change(data.before, data.after, currency),
                   f"{data.status} · {_cash(data.added, currency)} added")
    _show_share_exposure(review, holdings, identity)
    with ui.element("div").classes("st-grid"):
        with panel("Expiry concentration").classes("w-full"):
            rows = review.expiries
            if any(row.exposure.before is not None for row in rows):
                _expiry_chart(dark, currency, [row.expiry for row in rows], [
                    ("Existing", [row.exposure.before for row in rows]),
                    ("With proposal", [row.exposure.after for row in rows]),
                ])
            else:
                ui.label("Expiry distribution unavailable.").classes("st-muted")
            with ui.expansion("Expiry amounts and shares").classes("w-full"):
                for row in rows:
                    exposure = row.exposure
                    _metric(f"{_day(row.expiry)} · {exposure.status}", _amount_change(exposure.before, exposure.after, currency))
                    ui.label(f"Share of measured strike cash: {_share(exposure.share_before)} → {_share(exposure.share_after)}").classes("st-muted text-sm")
        with panel("Proposed contract").classes("w-full"):
            _metric("Underlying", identity.label)
            _metric("Expiry", _day(review.proposal.expiry))
            _metric("Additional gross strike cash", _cash(review.strike_cash, currency))
            _metric("Expected gross premium", _cash(review.expected_gross_premium, currency))
            _metric("Expected credit / strike", _share(review.expected_credit_rate))
            _metric("Short-put break-even per share", _cash(break_even, currency))
            _metric("Proposed expiry share", f"{_share(review.expiry.share_before)} → {_share(review.expiry.share_after)}")
            if identity.reason:
                ui.label(identity.reason).classes("st-attention")
            ui.label(premium_note).classes("st-muted text-sm")
            ui.label("Break-even is at expiry, before costs. Proposed terms use a standard 100-share deliverable."
                     ).classes("st-muted text-sm")
    _coverage(review.coverage, review.excluded_count, review.unknown_count)
    ui.label("The dated portfolio has no aligned settled-cash evidence for an uncommitted capital calculation.").classes("st-muted text-sm")


@dataclass
class PretradeDraft:
    values: dict[str, str] = field(default_factory=dict)
    selection: MarketSelection | None = None
    premium_basis: str = "Manual"
    prices: dict[tuple[str, Instrument | None], dict[str, str]] = field(default_factory=dict)
    last_quote_prices: tuple[tuple[str, MarketValue], ...] = ()
    quote_refresh_error: str = ""
    next_quote_refresh: float = field(default_factory=lambda: monotonic() + _QUOTE_REFRESH_SECONDS)

    def select_contract(self, selection: MarketSelection | None):
        self.selection = selection
        self.premium_basis = "Manual"
        self.last_quote_prices = ()
        self.quote_refresh_error = ""
        self.next_quote_refresh = monotonic()

    def quoted_premium(self, side, *, currency, now, generation):
        selected = self.selection
        if selected is None or self.quote_refresh_error or selected.option.contract.currency != currency:
            return None
        return market_premium(selected, side, now=now, generation=generation)

    def field_values(self, key: str, currency: str) -> dict[str, str]:
        if key not in ("strike", "premium"):
            return self.values
        option = self.selection.option.contract if key == "premium" and self.selection else None
        if option is not None:
            currency = option.currency
        return self.prices.setdefault((currency, option), {})


def _decimal_input(field, label, *, optional=False):
    value = (field.value or "").strip()
    if optional and not value:
        return None
    if not re.fullmatch(r"(?:\d+(?:\.\d+)?|\.\d+)", value) or len(value) > 40:
        raise ValueError(f"Enter a nonnegative decimal for {label}.")
    return Decimal(value)


def _quote_premium_note(tick, side, mode):
    return (f"IBKR {side.lower()} · {FEED_MODES.get(mode, 'Unknown feed')} · "
            f"received {tick.received:%d %b %Y %H:%M:%S %Z}. Assumed premium before costs.")


def _recent_option_prices(quote, now):
    return tuple((side, tick) for side in ("Bid", "Ask")
                 if (tick := quote.current_value(side, "", now)) is not None and tick.value > 0)


def pretrade_form(day, currency, dark, draft, evaluate, still_current, select_currency):
    client = ui.context.client
    revision = 0
    quote_used = None
    rendered_state = None
    updating_premium = False
    refreshing = False

    with panel("Review a proposed option").classes("w-full"):
        ui.label(f"Statement cutoff {_day(day)} · portfolio accounts · {currency}").classes("st-muted")
        ui.label("The historical comparison uses imported Flex statements at this cutoff.").classes("st-muted text-sm")
        with ui.row().classes("st-controls w-full"):
            pick = ui.button("Choose market contract").props("outline no-caps")
            refresh = ui.button("Refresh quote").props("outline no-caps")
            clear = ui.button("Reset to manual").props("flat no-caps")
            market_status = ui.label(draft.quote_refresh_error).classes("st-muted").props(
                'role="status" aria-live="polite"')
        auto_refresh_note = ui.label(f"Quotes refresh about every {_QUOTE_REFRESH_SECONDS} seconds while this view is visible."
                                     ).classes("st-muted text-sm")

        fields = {}

        def input_field(key, label, props=""):
            values = draft.field_values(key, currency)
            fields[key] = ui.input(label, value=values.get(key, "")).props(f"dense outlined {props}").classes(
                "w-56 max-w-full"
            )

        with ui.row().classes("st-controls w-full") as manual_contract:
            input_field("underlying", "Underlying symbol or IBKR ID")
            input_field("strike", "Strike per share", "inputmode=decimal")
            input_field("expiry", "Proposed expiration", "type=date stack-label")
        manual_note = ui.label("Manual contract entry supports standard short puts.").classes("st-muted text-sm")
        with ui.row().classes("st-controls w-full"):
            input_field("quantity", "Contracts", "inputmode=numeric")
            premium_basis = ui.select({"Manual": "Manual premium"}, value="Manual", label="Premium basis").props(
                "dense outlined"
            ).classes("w-56 max-w-full")
            input_field("premium", "Expected premium per share", "inputmode=decimal")
        premium_status = ui.label().classes("st-muted text-sm")
        button = ui.button("Review proposal").props("no-caps")
        feedback = ui.label().props('role="status" aria-live="polite"').classes("st-muted")
        feedback.set_visibility(False)

    market = ui.column().classes("w-full gap-3")
    output = ui.column().classes("w-full gap-3")
    set_observer_identity = _observer_panel(currency)

    def invalidate_result():
        nonlocal revision, quote_used
        revision += 1
        quote_used = None
        output.clear()
        feedback.set_visibility(False)
        set_observer_identity(None)

    def current_quote(side, now):
        return draft.quoted_premium(side, currency=currency, now=now, generation=broker_connection.market_generation)

    def quote_basis(tick):
        if tick is None:
            return None
        selected = draft.selection
        # A new receipt for the same price and feed does not change the reviewed premium.
        return selected.generation, selected.option.mode, tick.value

    def refresh_view():
        nonlocal rendered_state, updating_premium
        if not still_current():
            return
        selected = draft.selection
        now = monotonic()
        effective = market_clock(selected, now, broker_connection.market_generation) if selected else now
        if draft.quote_refresh_error:
            effective = float("inf")
        market_signature = None
        stale_prices = ()
        if selected:
            markets = (selected.option, selected.underlying)
            if not draft.last_quote_prices:
                draft.last_quote_prices = (_recent_option_prices(selected.option, effective)
                                           or tuple(expired_price_receipts(selected.option, effective)))
            if effective != now:
                stale_prices = draft.last_quote_prices
            stale_ticks = tuple(
                tuple(tick.stale(quote.generation, effective) for tick in quote.values.values()) for quote in markets
            )
            market_signature = (effective == now, stale_ticks, stale_prices)
        premiums = {side: current_quote(side, now) for side in ("Bid", "Ask")}
        selected_premium = premiums.get(draft.premium_basis)
        state = (selected, market_signature, premiums, draft.premium_basis)
        current_basis = quote_basis(selected_premium)
        if quote_used is not None and quote_used != current_basis:
            invalidate_result()
            if current_basis is None:
                feedback.set_text("The premium quote used in this result is no longer available. "
                                  "Refresh the quote or choose manual premium.")
            else:
                feedback.set_text("The premium quote changed. Review the proposal again.")
            feedback.set_visibility(True)
        if rendered_state == state:
            return
        previous = rendered_state
        rendered_state = state
        has_contract = selected is not None
        for element in (manual_contract, manual_note):
            element.set_visibility(not has_contract)
        for element in (refresh, clear, premium_basis, auto_refresh_note):
            element.set_visibility(has_contract)
        fields["quantity"].set_visibility(not selected or selected.option.contract.right == "P")
        fields["premium"].set_visibility(draft.premium_basis == "Manual")
        fields["premium"].set_enabled(not selected or selected.option.contract.currency == currency)

        options = {"Manual": "Manual premium"}
        for side, tick in premiums.items():
            if tick is not None:
                options[side] = f"IBKR {side.lower()} · {quantity_amount(tick.value)}"
            elif draft.premium_basis == side:
                options[side] = f"IBKR {side.lower()} · unavailable"
        updating_premium = True
        try:
            premium_basis.set_options(options, value=draft.premium_basis)
        finally:
            updating_premium = False

        if selected and selected.option.contract.currency != currency:
            status = f"Select {selected.option.contract.currency} as the review currency or clear the market contract."
        elif draft.premium_basis != "Manual":
            if selected_premium is None:
                status = "The chosen quote is unavailable or stale. Refresh the quote or choose manual premium."
            else:
                status = _quote_premium_note(selected_premium, draft.premium_basis, selected.option.mode)
        else:
            status = ""
        premium_status.set_text(status)
        premium_status.set_visibility(bool(status))

        if previous is not None and previous[:2] == state[:2]:
            return
        market.clear()
        if selected:
            with market:
                market_quote_card(candidate_summary(selected.option, effective, underlying=selected.underlying),
                                  selected.underlying, effective, stale_prices=stale_prices)
                quote_details(markets, effective)
                if selected.option.mode is None and not selected.option.values and not draft.quote_refresh_error:
                    ui.label("Contract qualified. Waiting for the first quote.").classes("st-muted text-sm")
                if not selected.standard:
                    ui.label("This contract is outside the standard equity option scope for scenario calculations."
                             ).classes("st-attention text-sm")

    def choose_contract(selected):
        draft.select_contract(selected)
        invalidate_result()
        market_status.set_text("")
        if not select_currency(selected.option.contract.currency):
            fields["premium"].set_value(draft.field_values("premium", currency).get("premium", ""))
            refresh_view()

    def reset_contract(message=""):
        draft.select_contract(None)
        invalidate_result()
        market_status.set_text(message)
        fields["premium"].set_value(draft.field_values("premium", currency).get("premium", ""))
        refresh_view()

    def quote_refresh_failed(reason):
        draft.quote_refresh_error = reason
        market_status.set_text(reason)
        refresh_view()

    async def refresh_quote(*, automatic=False):
        nonlocal refreshing
        selected = draft.selection
        if selected is None or refreshing or not still_current():
            return
        refreshing = True
        draft.next_quote_refresh = monotonic() + _QUOTE_REFRESH_SECONDS
        refresh.disable()
        if not automatic:
            market_status.set_text("Requesting IBKR prices…")
        try:
            response = await broker_connection.market_batch(selected.option.contract.con_id, selected.requested_mode)
            if not still_current() or selected is not draft.selection:
                return
            if response.status == "Busy":
                draft.next_quote_refresh = monotonic() + _QUOTE_VISIBILITY_CHECK_SECONDS
                if not automatic:
                    market_status.set_text(response.message)
                return
            if len(response.quotes) < 2:
                quote_refresh_failed(response.message or "IBKR did not return a usable quote. Choose manual premium to continue.")
                return
            different_contract = "IBKR returned different contract terms. The selected contract was cleared. Choose it again."
            try:
                received = MarketSelection.from_batch(response, selected.option.contract.con_id, selected.requested_mode)
            except ValueError:
                reset_contract(different_contract)
                return
            if (received.option.contract != selected.option.contract
                    or received.underlying.contract.con_id != selected.underlying.contract.con_id):
                reset_contract(different_contract)
                return
            effective = market_clock(received, monotonic(), broker_connection.market_generation)
            prices = _recent_option_prices(received.option, effective)
            if not prices:
                quote_refresh_failed(response.message or "IBKR did not return an option bid or ask. Choose manual premium to continue.")
                return
            draft.selection = received
            draft.last_quote_prices = prices
            draft.quote_refresh_error = ""
            market_status.set_text("" if automatic else response.message or response.status)
            refresh_view()
        except (ValueError, OSError, RuntimeError) as exc:
            if still_current() and selected is draft.selection:
                quote_refresh_failed(str(exc) or "IBKR did not return a usable quote. Choose manual premium to continue.")
        finally:
            refreshing = False
            if still_current():
                refresh.enable()

    async def refresh_visible_quote():
        selected = draft.selection
        if (not still_current() or refreshing or selected is None or selected.expiry < date.today()
                or selected.option.contract.currency != currency or monotonic() < draft.next_quote_refresh
                or not client.has_socket_connection or not broker_connection.can_test):
            return
        try:
            async with timeout(2):
                visible = await client.run_javascript("""
                    document.visibilityState === 'visible' && !document.querySelector('.st-market-dialog')
                """)
        except (TimeoutError, RuntimeError):
            return
        if (visible and selected is draft.selection and client.has_socket_connection
                and broker_connection.can_test and monotonic() >= draft.next_quote_refresh):
            await refresh_quote(automatic=True)

    def edited(key, value):
        values = draft.field_values(key, currency)
        if values.get(key, "") != (value or ""):
            values[key] = value or ""
            invalidate_result()

    def choose_premium(event):
        if not updating_premium and event.value in {"Manual", "Bid", "Ask"} and draft.premium_basis != event.value:
            draft.premium_basis = event.value
            invalidate_result()
            refresh_view()

    async def submit():
        nonlocal quote_used
        invalidate_result()
        request = revision
        selected = draft.selection
        premium_basis_value = draft.premium_basis
        feedback.set_text("Reading dated option and share evidence…")
        feedback.set_visibility(True)
        used_basis = None
        try:
            right = "P"
            if selected is None:
                try:
                    expiry = date.fromisoformat(fields["expiry"].value or "")
                except ValueError:
                    raise ValueError("Choose a valid proposed expiration date.") from None
                if expiry <= max(day, date.today()):
                    raise ValueError("Choose a proposed expiration after today and the statement cutoff.")
                strike = _decimal_input(fields["strike"], "strike")
                underlying = fields["underlying"].value or ""
            else:
                if not selected.standard:
                    raise ValueError("Choose a supported standard equity option or reset to manual.")
                option = selected.option.contract
                if option.currency != currency:
                    raise ValueError(f"Select {option.currency} as the review currency or clear the market contract.")
                right, expiry, strike = option.right, selected.expiry, selected.strike
                if expiry < date.today() or (right == "P" and expiry <= day):
                    raise ValueError("Choose an unexpired option with an expiry after the statement cutoff.")
                underlying = str(selected.underlying.contract.con_id)
            if premium_basis_value == "Manual":
                premium = _decimal_input(fields["premium"], "expected premium", optional=True)
                premium_note = ("Manual premium assumption, before costs." if premium is not None
                                else "No premium assumption selected.")
            else:
                tick = current_quote(premium_basis_value, monotonic())
                if tick is None:
                    raise ValueError("The chosen quote is unavailable or stale. Refresh the quote or choose manual premium.")
                used_basis = quote_basis(tick)
                premium = tick.value
                premium_note = _quote_premium_note(tick, premium_basis_value, selected.option.mode)
            break_even = option_break_even(right, strike, premium) if premium is not None else None
            if right == "P":
                quantity = (fields["quantity"].value or "").strip()
                if not re.fullmatch(r"\d{1,38}", quantity) or not int(quantity):
                    raise ValueError("Enter a positive whole number of contracts.")
                args = (day, currency, underlying, expiry, strike, int(quantity), premium)
                data = await evaluate(*args, selected) if selected else await evaluate(*args)
        except SOURCE_ERRORS as exc:
            if request == revision and still_current():
                feedback.set_text(str(exc))
            return
        if request != revision or not still_current():
            return
        if used_basis is not None and used_basis != quote_basis(current_quote(premium_basis_value, monotonic())):
            feedback.set_text("The chosen quote expired or changed during the review. Review the proposal again or choose manual premium.")
            return
        feedback.set_visibility(False)
        quote_used = used_basis
        with output:
            if right == "C":
                with panel("Short-call scenario").classes("w-full"):
                    _metric("Short-call break-even per share", _cash(break_even, currency))
                    ui.label(premium_note).classes("st-muted text-sm")
                    ui.label("Option-only at expiry. Strike plus premium excludes costs and any shares held. "
                             "The historical short-put comparison applies to puts.").classes("st-muted text-sm")
            else:
                review, holdings, identity = data
                _comparison(review, holdings, identity, dark, premium_note, break_even)
                set_observer_identity(identity.conid)

    pick.on_click(lambda: show_market(on_select=choose_contract))
    clear.on_click(lambda: reset_contract())
    refresh.on_click(refresh_quote)
    premium_basis.on_value_change(choose_premium)
    button.on_click(submit)
    for key, field in fields.items():
        field.on_value_change(lambda event, key=key: edited(key, event.value))
        field.on("keydown.enter", submit)
    ui.timer(1, refresh_view)
    ui.timer(_QUOTE_VISIBILITY_CHECK_SECONDS, refresh_visible_quote, immediate=False)
    refresh_view()
