"""Dated portfolio exposure and the manual short-put review."""

from datetime import date
from decimal import Decimal
import re

from nicegui import ui

from engine.ibkr_connection import broker_connection
from engine.risk_holdings import share_exposure
from engine.risk_observer import observe_risk
from ui.activity_controls import chart_options, money, panel, quantity_amount
from ui.broker_source import SOURCE_ERRORS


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
    with panel("Connected IBKR session").classes("w-full"):
        ui.label("These figures belong to the connected session, which may be a paper account. "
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


def _comparison(review, holdings, identity, dark):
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
            _metric("Proposed expiry share", f"{_share(review.expiry.share_before)} → {_share(review.expiry.share_after)}")
            if identity.reason:
                ui.label(identity.reason).classes("st-attention")
            ui.label("Premium is a manual assumption before costs. Proposed terms use a standard 100-share deliverable.").classes("st-muted text-sm")
    _coverage(review.coverage, review.excluded_count, review.unknown_count)
    ui.label("The dated portfolio has no aligned settled-cash evidence for an uncommitted capital calculation.").classes("st-muted text-sm")


def pretrade_form(day, currency, dark, draft, evaluate, still_current):
    revision = 0
    with panel("Review a proposed short put").classes("w-full"):
        ui.label(f"Statement cutoff {_day(day)} · portfolio accounts · {currency}").classes("st-muted")
        if day < date.today():
            ui.label("The comparison uses imported statements at the selected date.").classes("st-muted text-sm")
        with ui.row().classes("st-controls w-full"):
            fields = {}
            for key, label, props in (
                ("underlying", "Underlying symbol or IBKR ID", ""),
                ("strike", "Strike per share", "inputmode=decimal"),
                ("expiry", "Proposed expiration", "type=date stack-label"),
                ("quantity", "Contracts", "inputmode=numeric"),
                ("premium", "Expected premium per share", "inputmode=decimal"),
            ):
                fields[key] = ui.input(label, value=draft.get(key, "")).props(f"dense outlined {props}").classes("w-56 max-w-full")
        button = ui.button("Review proposal").props("no-caps")
        feedback = ui.label().props('role="status" aria-live="polite"').classes("st-muted")
        feedback.set_visibility(False)
    output = ui.column().classes("w-full gap-3")
    set_observer_identity = _observer_panel(currency)

    def edited(key, value):
        nonlocal revision
        text = value or ""
        if draft.get(key, "") == text:
            return
        draft[key] = text
        revision += 1
        output.clear()
        feedback.set_visibility(False)
        set_observer_identity(None)

    for key, field in fields.items():
        field.on_value_change(lambda event, key=key: edited(key, event.value))

    async def submit():
        nonlocal revision
        revision += 1
        request = revision
        output.clear()
        set_observer_identity(None)
        feedback.set_visibility(True)
        feedback.set_text("Reading dated option and share evidence…")

        def decimal_field(name, label, optional=False):
            value = (fields[name].value or "").strip()
            if optional and not value:
                return None
            if not re.fullmatch(r"(?:\d+(?:\.\d+)?|\.\d+)", value) or len(value) > 40:
                raise ValueError(f"Enter a nonnegative decimal for {label}.")
            return Decimal(value)

        try:
            try:
                expiry = date.fromisoformat(fields["expiry"].value or "")
            except ValueError:
                raise ValueError("Choose a valid proposed expiration date.") from None
            if expiry <= max(day, date.today()):
                raise ValueError("Choose a proposed expiration after today and the statement cutoff.")
            quantity = (fields["quantity"].value or "").strip()
            if not re.fullmatch(r"\d{1,38}", quantity) or not int(quantity):
                raise ValueError("Enter a positive whole number of contracts.")
            data = await evaluate(day, currency, fields["underlying"].value or "", expiry,
                                  decimal_field("strike", "strike"), int(quantity),
                                  decimal_field("premium", "expected premium", optional=True))
        except SOURCE_ERRORS as exc:
            if request == revision and still_current():
                feedback.set_text(str(exc))
            return
        if request == revision and still_current():
            review, holdings, identity = data
            feedback.set_visibility(False)
            with output:
                _comparison(review, holdings, identity, dark)
            set_observer_identity(identity.conid)

    button.on_click(submit)
    for field in fields.values():
        field.on("keydown.enter", submit)
