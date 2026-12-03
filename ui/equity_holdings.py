"""Equity balances and drill-down into the remaining acquisition lots."""

from collections import Counter
from datetime import date

from nicegui import ui

from engine.equity_holdings import EquityHolding, EquityHoldings
from ui.activity_controls import (
    DetailScope, historical_caption, instrument_scope, investor_table, money, panel, quantity_amount,
    related_views, share_price, source_reference, table_columns,
)


_DASH = "—"


def _adjustment(wheel, key: str, currency: str) -> str:
    if wheel is None:
        return _DASH
    value = getattr(wheel, key)
    if value is None:
        return "Unconfirmed" if key == "wheel_entry" and wheel.adjusted_entry is not None else "Unavailable"
    return f"{share_price(value, currency)} · {quantity_amount(wheel.shares)} shares"


def _acquisition(lot) -> str:
    if lot.fill.is_short:
        return "Short sale"
    if lot.fill.option_event:
        return f"Option {lot.fill.option_event.kind.lower()}"
    if {"R", "RP"} & set(lot.fill.source.attributes.get("notes", "").split(";")):
        return "Reinvestment"
    return "Purchase"


def _balance_status(row: EquityHolding) -> str:
    cutoff = str(row.through) if row.through else "cutoff unavailable"
    return f"Last observed · {cutoff}" if row.issue else f"Verified through {cutoff}"


def _show_lot(row, lot, execution, movement, cash_evidence) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
        ui.label(f"{row.instrument} · {_acquisition(lot)} evidence").classes("text-lg font-semibold")
        ui.label(f"{quantity_amount(lot.remaining)} shares remaining · {_balance_status(row)}").classes("st-muted")
        if row.issue:
            ui.label(row.issue.reason).classes("st-attention")
        cash_evidence("Remaining lot cash", lot.cash, row.currency)
        ui.label("Broker evidence").classes("font-semibold")
        execution(lot.fill)
        for item in lot.movements:
            movement(item)
        if row.issue:
            for source in dict.fromkeys(row.issue.sources):
                source_reference(source)
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _show_lots(row, account, scope, execution, movement, cash_evidence) -> None:
    counts = Counter(lot.fill.source.version_id for lot in row.lots)
    wheel = row.wheel
    wheel_lots = {}
    if wheel:
        for item in wheel.lots:
            wheel_lots.setdefault(item.row.stock_origin.source.version_id, []).append(item)
    rows = []
    for index, lot in enumerate(row.lots):
        origin = lot.fill.source.version_id
        slices = wheel_lots.get(origin, ())
        adjusted = "See Wheel lots" if slices else _DASH
        break_even = adjusted
        if len(slices) == 1 and counts[origin] == 1:
            item = slices[0]
            size = quantity_amount(item.row.shares)
            adjusted = f"{share_price(item.adjusted_entry, row.currency)} · {size} shares" if item.adjusted_entry is not None else "Unavailable"
            break_even = f"{share_price(item.wheel_entry, row.currency)} · {size} shares" if item.wheel_entry is not None else "Unconfirmed" if item.adjusted_entry is not None else "Unavailable"
        amount = lot.cash.net if row.short else lot.cash.net.copy_negate()
        rows.append({"id": index, "date": str(lot.fill.moment.date()), "kind": _acquisition(lot),
                     "shares": float(lot.remaining), "display_shares": quantity_amount(lot.remaining),
                     "amount": float(amount), "display_amount": money(amount, row.currency),
                     "adjusted": adjusted, "wheel": break_even})
    with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-5xl"):
        ui.label(f"{row.instrument} · {'Short lots' if row.short else 'Acquisition lots'}").classes("text-lg font-semibold")
        ui.label(f"{account} · {row.currency} · {_balance_status(row)}").classes("st-muted")
        if row.issue:
            ui.label(row.issue.reason).classes("st-attention")
        columns = [("date", "Opened" if row.short else "Acquired", "left"), ("kind", "Acquisition", "left"),
                   ("shares", "Shares remaining", "right"),
                   ("amount", "Net opening proceeds" if row.short else "Acquisition cost", "right")]
        if not row.short:
            columns.extend((("adjusted", "Premium-adjusted entry", "right"), ("wheel", "Confirmed wheel break-even", "right")))
        investor_table(table_columns(*columns), rows, label="View evidence",
                       action=lambda index: _show_lot(row, row.lots[index], execution, movement, cash_evidence))
        related_views(instrument_scope(scope, row.account, row.currency, row.instrument, row.members),
                      active=("/equities", "holdings"), wheel=wheel is not None)
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _unresolved_evidence(account, issue):
    with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
        ui.label(f"{account} · Unresolved equity evidence").classes("text-lg font-semibold")
        ui.label(issue.reason)
        for source in dict.fromkeys(issue.sources):
            source_reference(source)
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def render_holdings(data: EquityHoldings, scope: DetailScope, execution, movement, cash_evidence) -> None:
    historical_caption()
    selected_accounts = {key for key in data.accounts if scope.account is None or key == scope.account}
    members = data.identity.expand(scope.members)
    if scope.underlying or members:
        selected_accounts &= {key for key, _ in members}
    if data.adjustments_error:
        with ui.expansion("Wheel adjustments unavailable").classes("w-full st-attention"):
            ui.label(data.adjustments_error)
    any_balances = False
    for short in (False, True):
        selected = [row for row in data.balances if row.short == short and row.account in selected_accounts
                    and (scope.currency is None or row.currency == scope.currency)
                    and (not members or bool(row.members & members))]
        if not selected:
            continue
        any_balances = True
        rows = []
        for index, row in enumerate(selected):
            currency = row.currency
            rows.append({"id": index, "instrument": row.instrument, "account": data.accounts[row.account],
                         "currency": currency, "shares": float(row.shares), "display_shares": quantity_amount(row.shares),
                         "amount": float(row.opening_amount), "display_amount": money(row.opening_amount, currency),
                         "entry": float(row.average_entry), "display_entry": share_price(row.average_entry, currency),
                         "adjusted": _adjustment(row.wheel, "adjusted_entry", currency), "status": _balance_status(row),
                         "wheel": _adjustment(row.wheel, "wheel_entry", currency)})
        columns = [("instrument", "Underlying", "left"), ("account", "Account", "left"),
                   ("currency", "Currency", "left"), ("shares", "Shares short" if short else "Shares remaining", "right"),
                   ("amount", "Net opening proceeds" if short else "Acquisition cost", "right"),
                   ("entry", "Average short entry" if short else "Average entry", "right")]
        if not short:
            columns.extend((("adjusted", "Premium-adjusted entry", "right"), ("wheel", "Confirmed wheel break-even", "right")))
        with panel("Short positions" if short else "Equity holdings"):
            investor_table(table_columns(*columns, ("status", "Coverage", "left")), rows, label="View lots",
                           action=lambda index, items=selected: _show_lots(items[index], data.accounts[items[index].account],
                                                                           scope, execution, movement, cash_evidence))
    if not any_balances:
        ui.label("No reconstructed equity balances match these filters.").classes("st-muted")
    uncertain = [(key, item) for key, item in data.unresolved if key[0] in selected_accounts
                 and (not members or not key[1] or key in members)]
    limitations = [(data.accounts[key], data.coverage.get(key)) for key in sorted(selected_accounts)
                   if key not in data.coverage or data.coverage[key].through is None or data.coverage[key].limitation]
    if uncertain or limitations:
        with panel("Coverage and unresolved balances"):
            for account, coverage in limitations:
                reason = coverage.limitation if coverage and coverage.limitation else "Verified statement cutoff is unavailable."
                ui.label(f"{account} · {reason}").classes("st-attention")
            if uncertain:
                rows = [{"id": index, "account": data.accounts[key[0]],
                         "date": str(issue.moment.date()) if issue.moment.date() > date.min else _DASH,
                         "reason": issue.reason}
                        for index, (key, issue) in enumerate(uncertain)]
                investor_table(table_columns(("account", "Account", "left"), ("date", "Evidence date", "left"),
                                              ("reason", "Balance unavailable", "left")), rows, label="View evidence",
                               action=lambda index: _unresolved_evidence(data.accounts[uncertain[index][0][0]],
                                                                          uncertain[index][1]))
