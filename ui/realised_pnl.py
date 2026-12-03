"""Realised P&L and the broker evidence behind each closing execution."""

from datetime import date

from nicegui import run, ui

from engine.broker_sources import sources
from engine.dashboard import equity_underlying
from engine.equity_holdings import load_equity_workspace
from engine.equity_movements import Movement
from engine.realised_pnl import Cash, Fill, Ownership, OwnershipError, Sale, SnapshotError
from ui.broker_source import calculate, open_analytics
from ui.activity_controls import (
    EQUITY_TABS, DetailScope, currency_amount as _amount, detail_url, instrument_scope, investor_table, panel,
    related_views, source_reference as _source_reference, table_columns, workspace_filters, workspace_tabs,
)
from ui.equity_holdings import render_holdings


COLUMNS = [
    {"name": name, "label": label, "field": name, "align": "right" if numeric else "left",
     "sortable": name in {"date", "account", "instrument", "currency", "status"}}
    for name, label, numeric in (
        ("date", "Close date", False), ("account", "Account", False), ("instrument", "Instrument", False),
        ("quantity", "Matched quantity", True), ("position", "Position", False),
        ("currency", "Currency", False), ("gross", "Gross P&L", True),
        ("costs", "Direct costs", True), ("net", "Net P&L", True), ("status", "Status", False),
    )
]


def _table_row(sale: Sale, account: str) -> dict:
    matched = sale.cash is not None
    return {
        "id": sale.transaction.transaction_id,
        "date": sale.day.isoformat() if sale.day else "",
        "account": account,
        "instrument": sale.instrument,
        "quantity": f"{sale.fill.quantity.copy_abs():f}" if matched else "",
        "position": ("Short" if sale.fill.is_short else "Long") if sale.fill else "",
        "currency": sale.currency,
        "gross": _amount(sale.cash.gross, sale.currency) if matched else "",
        "costs": _amount(sale.cash.direct_costs, sale.currency) if matched else "",
        "net": _amount(sale.cash.net, sale.currency) if matched else "",
        "status": sale.issue.status if sale.issue else "Reconciled",
    }


def _execution(fill: Fill) -> None:
    ui.label(f"{fill.moment:%Y-%m-%d %H:%M:%S} · {fill.transaction.broker_id} · Version {fill.source.version_id}")
    ui.label(f"Quantity {fill.quantity:f} · Price {fill.price:f} {fill.currency}")
    ui.label(f"Contract ID {fill.conid}").classes("text-xs st-muted")
    attrs = fill.source.attributes
    flags = attrs.get("notes")
    ui.label(f"Broker execution {attrs.get('buySell')} · {attrs.get('openCloseIndicator')}"
             + (f" · {flags}" if flags else "")).classes("text-slate-600")
    for source in fill.source.occurrences:
        _source_reference(source)
    if fill.funds:
        ui.label("Statement of Funds execution corroboration").classes("font-medium")
        for source in fill.funds:
            _source_reference(source)
    if option := fill.option_event:
        _cash_evidence("Stock source cash", fill.cash, fill.currency)
        ui.label(f"Linked option {option.kind.lower()}").classes("font-medium")
        ui.label(f"{option.moment:%Y-%m-%d %H:%M:%S} · {option.transaction.broker_id} · Version {option.source.version_id}")
        for source in option.source.occurrences:
            _source_reference(source)


def _cash_evidence(label: str, cash: Cash, currency: str) -> None:
    ui.label(f"{label} · Gross {cash.gross:f} · Commission {cash.commission:f} · Tax {cash.taxes:f} · Net {cash.net:f} {currency}")


def _movement_evidence(movement: Movement) -> None:
    day = f" · {movement.day.isoformat()}" if movement.day != date.min else ""
    ui.label(f"{movement.kind}{day} · {movement.detail}").classes("font-medium")
    if movement.quantity is not None:
        ui.label(f"Moved or removed quantity {movement.quantity}")
    if movement.received is not None:
        rounded = (movement.quantity is not None and movement.ratio is not None
                   and movement.quantity * movement.ratio != movement.received)
        label = "Broker-rounded receipt" if rounded else "Reported receipt or delta"
        ui.label(f"{label} {movement.received}")
    for source in movement.sources:
        _source_reference(source)


def _show_details(sale: Sale, account: str, scope: DetailScope, *, wheel: bool) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
        ui.label("Realised P&L evidence").classes("text-xl font-semibold")
        ui.label(f"{account} · {sale.instrument or 'Instrument unresolved'}")
        with ui.scroll_area().classes("w-full h-96"):
            with ui.column().classes("w-full gap-3 pr-4"):
                if sale.issue:
                    ui.label(sale.issue.status).classes("font-semibold text-amber-800")
                    ui.label(sale.issue.reason)
                    for source in dict.fromkeys(sale.issue.sources):
                        _source_reference(source)
                short = sale.fill is not None and sale.fill.is_short
                ui.label("Short cover · buying shares" if short else "Closing execution").classes("font-semibold")
                if sale.fill:
                    _execution(sale.fill)
                    if sale.fill.option_event is None:
                        _cash_evidence("Source cash", sale.fill.cash, sale.currency)
                else:
                    ui.label(f"Broker transaction {sale.transaction.broker_id}")
                    for version in sale.transaction.versions:
                        ui.label(f"Version {version.version_id}")
                        for source in version.occurrences:
                            _source_reference(source)
                if sale.residual_close is not None:
                    ui.label("C;O sale reconciled as a long close").classes("font-semibold")
                    ui.label("The subsequent close accounts for the exact remaining verified long quantity.")
                    _execution(sale.residual_close)
                if sale.matches:
                    ui.label("FIFO matches").classes("font-semibold")
                    for match in sale.matches:
                        ui.separator()
                        ui.label(f"Matched quantity {match.quantity:f}").classes("font-medium")
                        if short:
                            ui.label("Opening short sale").classes("font-medium")
                        _execution(match.buy)
                        for movement in match.movements:
                            _movement_evidence(movement)
                        _cash_evidence("Allocated short sale cash" if short else "Allocated buy cash", match.buy_cash, sale.currency)
                        _cash_evidence("Allocated cover cash" if short else "Allocated sale cash", match.sale_cash, sale.currency)
                for gap in sale.gaps:
                    ui.label(f"Verified weekend gap · {gap.start.isoformat()} to {gap.end.isoformat()}").classes("font-medium")
                    _source_reference(gap.earlier)
                    _source_reference(gap.later)
        related_views(scope, active=("/equities", "realised"), wheel=wheel)
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


async def realised_pnl_page() -> None:
    view = await open_analytics()
    if view is None:
        return
    scope = DetailScope.from_request()
    show_dates = None

    def change_tab(tab: str) -> None:
        if show_dates:
            show_dates(tab != "holdings")
        render_links(tab)

    def render_links(tab: str) -> None:
        links.clear()
        with links:
            related_views(scope, active=("/equities", tab), wheel=wheel_scope)

    wheel_scope = False
    path = ui.context.client.request.url.path
    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Equities")
        tabs = workspace_tabs(EQUITY_TABS, "realised" if path == "/realised-pnl" else "holdings", change_tab)
        filters = ui.column().classes("w-full")
        links = ui.column().classes("w-full gap-0")
        status = ui.label("Loading equity history…").classes("st-muted empty:hidden").props('role="status"')
        with ui.tab_panels(tabs, value=tabs.value).classes("w-full min-w-0 bg-transparent"):
            with ui.tab_panel("holdings").classes("p-0 st-workspace-panel"):
                holding_body = ui.column().classes("w-full min-w-0")
            with ui.tab_panel("realised").classes("p-0 st-workspace-panel"):
                realised_body = ui.column().classes("w-full min-w-0")
            with ui.tab_panel("movements").classes("p-0 st-workspace-panel"):
                movement_body = ui.column().classes("w-full min-w-0")

    async def populate() -> None:
        nonlocal scope, show_dates, wheel_scope
        try:
            holdings, result = await calculate(view, load_equity_workspace, ownership=True)
        except (SnapshotError, OwnershipError) as exc:
            status.set_text(f"Broker data unavailable · {exc}")
            return

        by_id = {sale.transaction.transaction_id: sale for sale in result.sales}
        accounts = dict(sorted((result.accounts | holdings.accounts).items(), key=lambda item: item[1]))
        identity = holdings.identity

        def open_details(key) -> None:
            sale = by_id[key]
            account = sale.transaction.account_id
            members = identity.expand({(account, equity_underlying(sale))})
            selected = instrument_scope(scope, account, sale.currency, sale.instrument, members)
            wheel = any(event.kind == "Assignment" and event.contract.put_call == "P"
                        for match in sale.matches if (event := match.buy.option_event))
            _show_details(sale, accounts[account], selected, wheel=wheel)

        def update_results(selected: DetailScope) -> None:
            nonlocal scope, wheel_scope
            scope = selected
            account_id, currency_filter = scope.account, scope.currency
            start, end = scope.period.start, scope.period.end
            scoped = bool(scope.underlying or scope.members)
            members = identity.expand(scope.members) if scoped else None
            wheel_scope = bool(members and any(row.wheel and row.members & members for row in holdings.balances))
            render_links(tabs.value)
            holding_body.clear()
            with holding_body:
                render_holdings(holdings, scope, _execution, _movement_evidence, _cash_evidence)
            sales = tuple(
                sale for sale in result.filtered_sales(account_id, start, end)
                if (currency_filter is None or sale.currency == currency_filter)
                and (members is None or (sale.transaction.account_id, equity_underlying(sale)) in members)
            )
            totals = result.currency_totals(sales)
            excluded = sum(sale.issue is not None for sale in sales)
            matching.set_text(f"{len(sales) - excluded:,} reconciled · {excluded:,} excluded from totals")
            total_cards.clear()
            with total_cards:
                for currency, cash in totals.items():
                    with ui.card().classes("st-panel st-history-total gap-1"):
                        ui.label(currency).classes("text-sm st-muted")
                        ui.label(f"{_amount(cash.net, currency)} net P&L").classes("text-xl font-semibold")
                        ui.label(f"Gross {_amount(cash.gross, currency)} · Direct costs {_amount(cash.direct_costs, currency)}")
                if not totals:
                    ui.label("No reconciled equity closes match these filters.").classes("st-muted")
            table.update_rows([_table_row(sale, result.accounts[sale.transaction.account_id]) for sale in sales])
            table.pagination = {**table.pagination, "page": 1}
            movement_table.update_rows([
                {
                    "id": index, "date": row.movement.day.isoformat() if row.movement.day != date.min else "",
                    "kind": row.movement.kind,
                    "status": "Applied" if row.applied else "Unresolved",
                    "reason": row.reason,
                }
                for index, row in enumerate(result.movements)
                if any((account_id is None or key[0] == account_id) and (members is None or key in members)
                       for key in row.movement.keys)
                and (currency_filter is None or row.movement.currency in (None, currency_filter))
                and (start is None or row.movement.day >= start)
                and (end is None or row.movement.day <= end)
            ])
            movement_table.pagination = {**movement_table.pagination, "page": 1}

        def open_movement(index: int) -> None:
            row = result.movements[index]
            with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
                ui.label("Movement evidence").classes("text-xl font-semibold")
                ui.label(f"{'Applied' if row.applied else 'Unresolved'} · {row.reason}")
                for account, conid in row.movement.keys:
                    ui.label(f"{result.accounts.get(account, account)} · {conid or 'Instrument unresolved'}")
                with ui.scroll_area().classes("w-full h-64"):
                    _movement_evidence(row.movement)
                ui.button("Close", on_click=dialog.close).props("flat").classes("self-end")
            dialog.on("hide", lambda: dialog.delete())
            dialog.open()

        def manage_ownership() -> None:
            pairs = sorted({row.movement.pair for row in result.movements if row.movement.pair})

            def show_saved() -> None:
                decision = result.ownership.get(pairs[pair_field.value]) if pair_field.value is not None else None
                start_field.set_value(decision.start.isoformat() if decision else "")
                end_field.set_value(decision.end.isoformat() if decision else "")
                status.set_text("Common ownership confirmed for these dates." if decision else "Common ownership is unconfirmed.")
                revoke_button.set_enabled(decision is not None)

            async def change(revoke: bool) -> None:
                if pair_field.value is None:
                    status.set_text("Select an account pair.")
                    return
                pair = pairs[pair_field.value]
                dialog.props("persistent")
                save_button.disable()
                revoke_button.disable()
                close_button.disable()
                try:
                    if revoke:
                        decision = pair
                    else:
                        try:
                            start, end = date.fromisoformat(start_field.value), date.fromisoformat(end_field.value)
                        except (ValueError, TypeError) as exc:
                            raise OwnershipError("Enter both confirmation dates.") from exc
                        decision = Ownership(pair, start, end)
                    revision = await run.io_bound(sources.change_ownership, decision, view.revision)
                    ui.navigate.to(detail_url('/equities', scope.account, scope.currency, scope.period, tab='movements',
                                              underlying=scope.underlying, members=scope.members, revision=revision, wheel=scope.wheel))
                except (SnapshotError, OwnershipError) as exc:
                    status.set_text(str(exc))
                finally:
                    dialog.props(remove="persistent")
                    save_button.enable()
                    close_button.enable()
                    revoke_button.set_enabled(pair in result.ownership)

            async def save() -> None:
                await change(False)

            async def revoke() -> None:
                await change(True)

            with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl gap-3"):
                ui.label("Transfer ownership").classes("text-xl font-semibold")
                ui.label("Confirm common beneficial ownership only for the selected accounts and dates.")
                pair_field = ui.select(
                    {i: f"{pair.broker} · {pair.first} ↔ {pair.second}" for i, pair in enumerate(pairs)},
                    label="Account pair", value=0 if pairs else None, on_change=lambda _: show_saved(),
                ).props("outlined").classes("w-full")
                with ui.row():
                    start_field = ui.input("Ownership start").props("type=date stack-label outlined")
                    end_field = ui.input("Ownership end").props("type=date stack-label outlined")
                status = ui.label().props('aria-live="polite"')
                with ui.row():
                    save_button = ui.button("Confirm common ownership", on_click=save).props("unelevated no-caps")
                    revoke_button = ui.button("Revoke confirmation", on_click=revoke).props("outline no-caps")
                    close_button = ui.button("Close", on_click=dialog.close).props("flat no-caps")
                show_saved()
            dialog.on("hide", lambda: dialog.delete())
            dialog.open()

        with realised_body, panel("Realised P&L"):
            matching = ui.label().classes("text-sm st-muted").props('aria-live="polite"')
            total_cards = ui.row().classes("w-full gap-3")
            table = investor_table(
                COLUMNS, [], label="View evidence", action=open_details,
                pagination={"rowsPerPage": 25, "sortBy": "date", "descending": True},
            ).props('no-data-label="No closing executions match these filters"')
        with movement_body, panel("Corporate Actions & Transfers"):
            if any(row.movement.pair for row in result.movements):
                ui.button("Transfer ownership", on_click=manage_ownership).props("outline no-caps").classes("self-start")
            movement_table = investor_table(
                table_columns(("date", "Date", "left"), ("kind", "Movement", "left"),
                              ("status", "Status", "left"), ("reason", "Reason", "left")),
                [], label="View movement", action=open_movement,
                pagination={"rowsPerPage": 10, "sortBy": "date", "descending": True},
            ).props('no-data-label="No movements match these filters"')
        currencies = ({sale.currency for sale in result.sales if sale.currency}
                      | {row.currency for row in holdings.balances}
                      | {row.movement.currency for row in result.movements if row.movement.currency})
        with filters:
            show_dates = workspace_filters(accounts, currencies, scope, dated=tabs.value != "holdings", show=update_results)
        status.set_text("")

    ui.timer(0, populate, once=True)
