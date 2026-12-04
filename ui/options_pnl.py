"""Option lifecycle, premium and source evidence."""

from datetime import date

from nicegui import run, ui

from engine.dashboard import option_underlying
from engine.execution import broker_conid
from engine.live_market import inventory_market_anchor
from engine.option_contracts import Contract, OptionEvent
from engine.options_pnl import OptionRow, SnapshotError, load_options_pnl
from engine.realised_pnl import OwnershipError
from engine.strategies import load_performance_replays, underlying_identity
from ui.broker_source import calculate, open_analytics
from ui.live_market import show_market
from ui.activity_controls import (
    OPTION_TABS, DetailScope, currency_amount, detail_url, historical_caption, instrument_scope, investor_table,
    money, panel, quantity_amount, related_views, source_reference, table_columns, update_query, workspace_filters,
    workspace_tabs,
)


EVENT_COLUMNS = [
    {"name": name, "field": name, "label": label, "align": "right" if numeric else "left",
     "sortable": name in {"day", "account", "instrument", "kind", "side", "currency", "status"}}
    for name, label, numeric in (
        ("day", "Event date", False), ("account", "Account", False), ("instrument", "Option", False),
        ("kind", "Event", False), ("side", "Position", False), ("quantity", "Source contracts", True),
        ("currency", "Currency", False), ("gross", "Gross P&L", True), ("costs", "Direct costs", True),
        ("net", "Net P&L", True), ("premium", "Net written premium", True),
        ("status", "Status", False),
    )
]
INVENTORY_COLUMNS = table_columns(
    ("instrument", "Underlying", "left"), ("account", "Account", "left"), ("expiry", "Expiry", "left"),
    ("strike", "Strike", "right"), ("kind", "Type", "left"), ("side", "Position", "left"),
    ("quantity", "Contracts remaining", "right"), ("through", "Verified through", "left"), ("status", "Status", "left"),
)


def _terms(c: Contract) -> str:
    return (f"{c.put_call} · Strike {c.strike:f} {c.currency} · Expiry {c.expiry.isoformat()} · "
            f"Multiplier {c.multiplier:f} · Contract ID {c.conid} · Underlying ID {c.underlying}")


def _execution(event: OptionEvent) -> None:
    ui.label(f"{event.moment:%Y-%m-%d %H:%M:%S} · {event.transaction.broker_id} · Version {event.source.version_id}")
    ui.label(f"Source quantity {event.signed_quantity:f} · {_terms(event.contract)}")
    for ref in event.source.occurrences:
        source_reference(ref)


def _cash(label: str, value, currency: str) -> None:
    if value is not None:
        ui.label(f"{label} · Gross {value.gross:f} · Commission {value.commission:f} · Tax {value.taxes:f} · Net {value.net:f} {currency}")


def _show_evidence(row: OptionRow, account: str, scope: DetailScope) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
        ui.label("Option event evidence").classes("text-xl font-semibold")
        ui.label(f"{account} · {row.instrument} · {row.kind}")
        with ui.scroll_area().classes("w-full h-96"):
            with ui.column().classes("w-full gap-3 pr-4"):
                if row.issue:
                    ui.label(row.issue.status).classes("font-semibold text-amber-800")
                    ui.label(row.issue.reason)
                    for ref in dict.fromkeys(row.issue.sources):
                        source_reference(ref)
                if row.event:
                    _execution(row.event)
                    _cash("Source cash", row.event.cash, row.currency)
                else:
                    for source in row.transaction.versions:
                        ui.label(f"Broker transaction {row.transaction.broker_id} · Version {source.version_id}")
                        for ref in source.occurrences:
                            source_reference(ref)
                if adjustment := row.adjustment:
                    ui.label(f"{adjustment.name} · {adjustment.effective.isoformat()} · Ratio {adjustment.ratio}").classes("font-semibold")
                    ui.label(f"Before · {_terms(adjustment.before)}")
                    ui.label(f"After · {_terms(adjustment.after)}")
                    if row.quantity is not None:
                        ui.label(f"Normalised contracts {row.quantity:f}")
                    for source in adjustment.evidence:
                        ui.label(f"Continuity evidence · Version {source.version_id}").classes("font-medium")
                        for ref in source.occurrences:
                            source_reference(ref)
                if row.matches:
                    ui.label("FIFO matches").classes("font-semibold")
                    for match in row.matches:
                        ui.separator()
                        ui.label(f"Matched contracts {match.quantity:f}").classes("font-medium")
                        _execution(match.opening)
                        _cash("Allocated opening cash", match.opening_cash, row.currency)
                        _cash("Allocated closing cash", match.closing_cash, row.currency)
                if delivery := row.delivery:
                    ui.label("Verified share delivery").classes("font-semibold")
                    terms = delivery.source.attributes
                    ui.label(f"{terms['buySell']} {delivery.quantity:f} shares at {terms['tradePrice']} {terms['currency']}")
                    ui.label(f"{terms['tradeDate']} · Position action {terms['positionActionID']}")
                    ui.label(f"Broker transaction {delivery.transaction.broker_id} · Version {delivery.source.version_id}")
                    for ref in delivery.source.occurrences:
                        source_reference(ref)
                for gap in row.gaps:
                    ui.label(f"Verified weekend gap · {gap.start.isoformat()} to {gap.end.isoformat()}").classes("font-medium")
                    source_reference(gap.earlier)
                    source_reference(gap.later)
        related_views(scope, active=("/options", "history"),
                      wheel=bool(row.kind == "Assignment" and row.position == "Short" and row.event
                                 and row.event.contract.put_call == "P"))
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _event_row(row: OptionRow, account: str) -> dict:
    opening = row.written_opening
    return {
        "id": row.transaction.transaction_id, "day": row.day.isoformat() if row.day else "",
        "account": account, "instrument": row.instrument, "kind": row.kind, "side": row.position,
        "quantity": f"{row.event.quantity:f}" if row.event else "", "currency": row.currency,
        "gross": currency_amount(row.cash.gross, row.currency) if row.cash is not None else "",
        "costs": currency_amount(row.cash.direct_costs, row.currency) if row.cash is not None else "",
        "net": currency_amount(row.cash.net, row.currency) if row.cash is not None else "",
        "premium": currency_amount(opening.cash.net, row.currency) if opening is not None else "",
        "status": row.issue.status if row.issue else "Reconciled",
    }


def _contract_ids(row: OptionRow) -> set[str]:
    if row.event:
        return {row.event.contract.conid}
    if row.adjustment:
        return {row.adjustment.before.conid, row.adjustment.after.conid}
    conids = {broker_conid(source.attributes) for source in row.transaction.versions}
    return conids if len(conids) == 1 else set()


async def options_pnl_page() -> None:
    view = await open_analytics()
    if view is None:
        return
    scope = DetailScope.from_request()
    contract_hint = ui.context.client.request.query_params.get("contract", "")
    show_dates = None

    def change_tab(tab: str) -> None:
        if show_dates:
            show_dates(tab == "history")
        render_links(tab)

    def render_links(tab: str) -> None:
        links.clear()
        with links:
            related_views(scope, active=("/options", tab))

    path = ui.context.client.request.url.path
    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Options")
        tabs = workspace_tabs(OPTION_TABS, "history" if path == "/options-pnl" else "open", change_tab)
        filters = ui.column().classes("w-full")
        links = ui.column().classes("w-full gap-0")
        status = ui.label("Loading option history…").classes("st-muted empty:hidden").props('role="status"')
        with ui.tab_panels(tabs, value=tabs.value).classes("w-full min-w-0 bg-transparent"):
            with ui.tab_panel("open").classes("p-0 st-workspace-panel"):
                inventory_body = ui.column().classes("w-full min-w-0")
            with ui.tab_panel("history").classes("p-0 st-workspace-panel"):
                history_body = ui.column().classes("w-full min-w-0")

    async def populate() -> None:
        nonlocal scope, show_dates
        try:
            try:
                result, equity = await calculate(view, load_performance_replays, ownership=True, as_of=date.today())
            except OwnershipError:
                # Option cash and inventory are independent of stock transfer ownership.
                result, equity = await calculate(view, load_options_pnl), None
        except SnapshotError as exc:
            status.set_text(f"Broker data unavailable · {exc}")
            return

        by_id = {row.transaction.transaction_id: row for row in result.events}
        identity = underlying_identity(result, equity)
        names = {}
        for row in reversed(result.events):
            if row.event and (symbol := row.event.source.attributes.get("underlyingSymbol")):
                account = row.transaction.account_id
                names[account, identity(account, row.event.contract.underlying)] = symbol

        def name(account, conid):
            return names.get((account, identity(account, conid)), "Unlabelled underlying")

        contract_scope = next((item for item in result.inventory
                               if item.account_id == scope.account and item.contract.conid == contract_hint
                               and (item.account_id, item.contract.underlying) in identity.expand(scope.members)), None)

        def open_evidence(key) -> None:
            row = by_id[key]
            account = row.transaction.account_id
            raw = option_underlying(row)
            selected = instrument_scope(scope, account, row.currency, name(account, raw), identity.expand({(account, raw)}))
            _show_evidence(row, result.accounts[account], selected)

        def open_position(index: int) -> None:
            item = result.inventory[index]
            account, contract = item.account_id, item.contract
            label = name(account, contract.underlying)
            selected = instrument_scope(scope, account, contract.currency, label,
                                        identity.expand({(account, contract.underlying)}))
            with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
                ui.label(f"{label} · {item.position} {'put' if contract.put_call == 'P' else 'call'}").classes("text-lg font-semibold")
                ui.label(f"{result.accounts[account]} · {money(contract.strike, contract.currency)} strike · {contract.expiry} expiry")
                balance = f"{quantity_amount(item.quantity)} contracts remaining" if item.quantity is not None else "Balance unavailable"
                ui.label(f"{balance} · Verified statement cutoff {item.through or 'unavailable'}").classes("st-muted")
                if item.issue:
                    ui.label(item.issue.reason).classes("st-attention")
                url = detail_url("/options", account, contract.currency, selected.period, underlying=label,
                                 members=selected.members, tab="history", wheel=selected.wheel)
                async def check_market() -> None:
                    right = "put" if contract.put_call == "P" else "call"
                    title = f"{label} · {contract.strike:f} {right} · {contract.expiry}"
                    anchor = await run.io_bound(inventory_market_anchor, result, item, title, today=date.today())
                    if anchor:
                        show_market(initial=anchor)
                    else:
                        ui.notify("Market checks require an unexpired standard equity option.", type="warning")

                with ui.row().classes("items-center"):
                    ui.link("View contract history", f"{url}&contract={contract.conid}").classes("st-link")
                    if contract.expiry >= date.today() and contract.multiplier == 100:
                        ui.button("Check market", on_click=check_market, icon="monitoring").props("outline no-caps")
                with ui.expansion("Broker evidence").classes("w-full"):
                    ui.label(_terms(contract))
                    if item.issue:
                        for ref in dict.fromkeys(item.issue.sources):
                            source_reference(ref)
                related_views(selected, active=("/options", "open"))
                ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
            dialog.on("hide", lambda: dialog.delete())
            dialog.open()

        def update_results(selected: DetailScope) -> None:
            nonlocal scope
            scope = selected
            render_links(tabs.value)
            account_id, currency_filter = scope.account, scope.currency
            start, end = scope.period.start, scope.period.end
            members = identity.expand(scope.members) if scope.underlying or scope.members else None
            include_contract = contract_filter is not None and contract_filter.value and members is not None
            if contract_filter is not None and members is None:
                contract_filter.set_value(False)
            update_query({"contract": contract_scope.contract.conid if include_contract else None})
            rows = tuple(
                row for row in result.filtered_events(account_id, start, end)
                if (currency_filter is None or row.currency == currency_filter)
                and (members is None or (row.transaction.account_id, option_underlying(row)) in members)
                and (not include_contract or contract_scope.contract.conid in _contract_ids(row))
            )
            totals = result.currency_totals(rows)
            premiums = result.written_premiums(rows)
            realised = sum(row.cash is not None for row in rows)
            unresolved = sum(row.issue is not None for row in rows)
            summary.set_text(f"{len(rows):,} events · {realised:,} realised · {unresolved:,} unresolved")
            total_cards.clear()
            with total_cards:
                for currency in sorted(totals.keys() | premiums.keys()):
                    with ui.card().classes("st-panel st-history-total gap-1"):
                        ui.label(currency).classes("text-sm st-muted")
                        if cash := totals.get(currency):
                            ui.label(f"{currency_amount(cash.net, currency)} net P&L").classes("text-xl font-semibold")
                            ui.label(f"Gross {currency_amount(cash.gross, currency)} · Direct costs {currency_amount(cash.direct_costs, currency)}")
                        if premium := premiums.get(currency):
                            ui.label(f"Written premium · {currency_amount(premium.gross, currency)} gross · "
                                     f"{currency_amount(premium.net, currency)} net")
                if not totals:
                    ui.label("No realised option P&L matches these filters.").classes("st-muted")
            table.update_rows([_event_row(row, result.accounts[row.transaction.account_id]) for row in rows])
            table.pagination = {**table.pagination, "page": 1}
            remaining = [
                {
                    "id": index, "account": result.accounts[item.account_id],
                    "instrument": name(item.account_id, item.contract.underlying), "side": item.position,
                    "expiry": str(item.contract.expiry), "kind": "Put" if item.contract.put_call == "P" else "Call",
                    "strike": float(item.contract.strike), "display_strike": money(item.contract.strike, item.contract.currency),
                    "through": item.through.isoformat() if item.through else "—",
                    "quantity": float(item.quantity) if item.quantity is not None else None,
                    "display_quantity": quantity_amount(item.quantity),
                    "status": item.issue.status if item.issue else "Verified quantity",
                }
                for index, item in enumerate(result.inventory) if (account_id is None or item.account_id == account_id)
                and (currency_filter is None or item.contract.currency == currency_filter)
                and (members is None or (item.account_id, item.contract.underlying) in members)
            ]
            positions.update_rows(remaining)
            positions.pagination = {**positions.pagination, "page": 1}

        with history_body, panel("Trading History"):
            contract_filter = None
            if contract_scope is not None:
                contract = contract_scope.contract
                label = f"{money(contract.strike, contract.currency)} {'put' if contract.put_call == 'P' else 'call'} · {contract.expiry}"
                contract_filter = ui.checkbox(f"Contract · {label}", value=True, on_change=lambda: update_results(scope))
            summary = ui.label().classes("text-sm st-muted").props('aria-live="polite"')
            total_cards = ui.row().classes("w-full gap-3")
            table = investor_table(EVENT_COLUMNS, [], label="View evidence", action=open_evidence,
                                   pagination={"rowsPerPage": 25, "sortBy": "day", "descending": True}
                                   ).props('no-data-label="No option events match these filters"')
        with inventory_body:
            historical_caption()
            with panel("Open Positions"):
                ui.button("Compare strikes", on_click=show_market, icon="compare_arrows").props("outline no-caps")
                positions = investor_table(INVENTORY_COLUMNS, [], label="Position details", action=open_position, pagination=15
                                           ).props('no-data-label="No reconstructed option positions match these filters"')
        currencies = {row.currency for row in result.events if row.currency} | {row.contract.currency for row in result.inventory}
        with filters:
            show_dates = workspace_filters(result.accounts, currencies, scope, dated=tabs.value == "history", show=update_results)
        status.set_text("")

    ui.timer(0, populate, once=True)
