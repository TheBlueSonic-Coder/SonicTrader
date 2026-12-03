"""Strategies, written-option exposure and source evidence."""

from collections import defaultdict
from datetime import date

from nicegui import ui

from engine.execution import Cash
from engine.strategies import Execution, Strategies, StrategyRow
from engine.strategy_management import Management, load_management
from engine.strategy_options import OptionSlice
from repository.sonictax_snapshot import SnapshotError
from repository.strategy_decisions import StrategyDecisionError
from repository.transfer_ownership import OwnershipError
from ui.broker_source import calculate, open_analytics
from ui.activity_controls import (
    STRATEGY_TABS, DetailScope, currency_amount, quantity_amount, related_views, source_reference,
    store_scope, update_query, workspace_tabs,
)
from ui.strategy_management import StrategyWorkspace


_STATUSES = ["Ongoing", "Completed", "Closed", "Incomplete", "Candidate"]


def _amount(value, currency) -> str:
    return "—" if value is None else currency_amount(value, currency)


def _table(fields, *, evidence=None):
    columns = [{"name": key, "label": label, "field": key, "align": align}
               for key, label, align in fields]
    if evidence:
        columns.append({"name": "evidence", "label": "", "field": "evidence"})
    table = ui.table(columns=columns, rows=[], row_key="id", pagination=15).props("flat dense").classes("w-full")
    if evidence:
        table.add_slot("body-cell-evidence", """
            <q-td :props="props">
                <q-btn flat dense no-caps color="primary" label="View evidence"
                    @click="() => $parent.$emit('evidence', props.row.id)" />
            </q-td>
        """)
        table.on("evidence", lambda event: evidence(event.args))
    return table


def _execution(execution: Execution) -> None:
    source = execution.source
    attrs = source.attributes
    with ui.expansion(
        f"{execution.label} · {attrs.get('symbol', '')} · {attrs.get('tradeDate', '')}",
    ).props("dense").classes("w-full border border-slate-200 rounded"):
        ui.label(f"Broker execution {execution.transaction.broker_id} · Source version {source.version_id}")
        ui.label(f"{attrs.get('buySell', '')} {attrs.get('quantity', '')} at "
                 f"{attrs.get('tradePrice', '')} {attrs.get('currency', '')}")
        if attrs.get("netCash") not in (None, ""):
            ui.label(f"Fill net cash {attrs['netCash']} {attrs.get('currency', '')} · "
                     f"Commission {attrs.get('ibCommission', '—')} {attrs.get('ibCommissionCurrency', '')}")
        for occurrence in source.occurrences:
            source_reference(occurrence)


def _strategy_evidence(row: StrategyRow, scope: DetailScope) -> None:
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl max-h-[85vh] overflow-auto"):
        ui.label(f"{row.instrument} · {row.kind}").classes("text-xl font-semibold")
        ui.label(f"{row.status} · {row.evidence}")
        if row.detail:
            ui.label(row.detail)
        if row.holding_days is not None and row.stock_cost is not None:
            ui.label(f"{row.holding_days:,} elapsed days · "
                     f"{_amount(row.stock_cost, row.currency)} {row.currency} stock acquisition cost")
        if row.effective_entry is not None:
            ui.label(f"{row.effective_entry:,.4f} {row.currency} effective entry per original delivered share")
        for issue in row.issues:
            ui.label(f"{issue.status} · {issue.reason}").classes("text-amber-900")
            for source in issue.sources:
                source_reference(source)
        if row.contributions:
            ui.label("Attributed cash by event").classes("font-semibold")
            labels = {"premium": "Opening premium", "options": "Realised options P&L", "equity": "Realised equity P&L"}
            for item in row.contributions:
                ui.label(f"{item.day} · {labels[item.measure]} · "
                         f"{quantity_amount(item.quantity)} {item.unit} · "
                         f"{_amount(item.cash.net, row.currency)} {row.currency} net · "
                         f"Version {item.execution.source.version_id}")
        for execution in row.executions:
            _execution(execution)
        for source in row.references:
            source_reference(source)
        related_views(scope, active=("/strategies", "analysis"), wheel="Assignment-linked" in row.kind or row.kind == "Wheel call-away")
        ui.button("Close", on_click=dialog.close).props("flat").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def show_lifecycle_evidence(part: OptionSlice, cover: tuple[Execution, ...]) -> None:
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl max-h-[85vh] overflow-auto"):
        ui.label(part.opening.instrument).classes("text-xl font-semibold")
        status = "Inferred continuous share coverage" if cover else "Continuous share coverage unverified"
        if part.opening.event.contract.put_call == "C":
            ui.label(status)
        if part.issue:
            ui.label(f"{part.issue.status} · {part.issue.reason}").classes("text-amber-900")
            for source in part.issue.sources:
                source_reference(source)
        for period in part.exposure:
            label = (f"{_amount(period.secured_capital, period.contract.currency)} {period.contract.currency} required"
                     if period.contract.put_call == "P" else f"{quantity_amount(period.shares)} shares required")
            ui.label(f"{period.start.date()} to {period.end.date()} · {period.days} elapsed days · "
                     f"{quantity_amount(period.contracts)} contracts · {label}")
        event = part.opening.event
        _execution(Execution("Option opening", event.transaction, event.source))
        if part.terminal:
            end = part.terminal.event
            _execution(Execution(part.terminal.kind, end.transaction, end.source))
            if delivery := part.terminal.delivery:
                _execution(Execution("Stock delivery", delivery.transaction, delivery.source))
        for execution in cover:
            _execution(execution)
        if adjustment := part.opening.adjustment:
            ui.label(f"{adjustment.name} · {adjustment.effective}")
            for source in adjustment.evidence:
                for occurrence in source.occurrences:
                    source_reference(occurrence)
        ui.button("Close", on_click=dialog.close).props("flat").classes("self-end")
    dialog.open()


def _strategy_item(index, row: StrategyRow, account: int | None):
    values = defaultdict(Cash)
    for part in row.contributions:
        if account is None or part.execution.transaction.account_id == account:
            values[part.measure] += part.cash
    realised = sum((values[measure] for measure in ("options", "equity") if measure in values), Cash()).net
    return {
        "id": index, "kind": row.kind, "status": row.status, "relationship": row.evidence, "instrument": row.instrument,
        "through": str(row.through or "—"), "shares": quantity_amount(row.shares), "currency": row.currency,
        "entry": f"{row.effective_entry:,.4f}" if row.effective_entry is not None else "—",
        "realised": _amount(realised if {"options", "equity"} & values.keys() else None, row.currency),
    }


def _lifecycle_item(index, part: OptionSlice, inferred: bool):
    last = part.exposure[-1]
    currency = last.contract.currency
    if part.terminal:
        status = part.terminal.kind
    else:
        status = "Open through verified date"
    if part.issue:
        status += " · Incomplete"
    if inferred:
        status += " · Inferred coverage"
    return {
        "id": index, "instrument": part.opening.instrument, "status": status,
        "start": str(part.opening.day), "end": str(last.end.date()),
        "days": sum(period.days for period in part.exposure),
        "contracts": quantity_amount(last.contracts), "shares": quantity_amount(last.shares), "currency": currency,
        "capital": _amount(last.secured_capital if last.contract.put_call == "P" else None, currency),
        "premium": _amount(part.premium.net if part.premium is not None else None, currency),
        "realised": _amount(part.realised.net if part.realised is not None else None, currency),
    }


async def strategies_page() -> None:
    dark = True

    def theme(enabled: bool) -> None:
        nonlocal dark
        dark = enabled

    view = await open_analytics(theme)
    if view is None:
        return
    incoming = DetailScope.from_request()
    analysis_date = ui.context.client.request.query_params.get("as_of")
    try:
        analysis_date = date.fromisoformat(analysis_date).isoformat() if analysis_date else None
    except ValueError:
        analysis_date = None
    result: Strategies | None = None
    model: Management | None = None
    loading = False
    current_scope = incoming
    workspace = StrategyWorkspace(view, lambda: reload(), _execution, lambda row: strategy_detail(row), lambda: dark)

    def strategy_detail(row):
        selected = workspace.detail_scope(row.account, row.currency, row.instrument, {(row.account, row.underlying)})
        _strategy_evidence(row, selected)

    def show_links(tab):
        links.clear()
        with links:
            related_views(current_scope, active=("/strategies", tab), wheel=tab == "wheel")

    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Strategies")
        with ui.row().classes("st-controls w-full"):
            account = ui.select({}, label="Account", clearable=True).props("outlined dense").classes("w-56")
            instrument = ui.select({}, label="Underlying", clearable=True, with_input=True).props("outlined dense").classes("w-52")
            currency_filter = ui.select([], label="Currency", clearable=True).props("outlined dense").classes("w-32")
            as_of = ui.input("Analysis date", value=analysis_date or date.today().isoformat()).props("type=date stack-label outlined dense")
            refresh = ui.button("Apply analysis date", on_click=lambda: reload()).props("no-caps")
            linked = ui.checkbox(f"Underlying · {incoming.underlying or 'Selected instruments'}", value=True
                                 ) if incoming.underlying or incoming.members else None
        feedback = ui.label().classes("st-muted").props('aria-live="polite"')
        views = workspace_tabs(STRATEGY_TABS, "overview", show_links)
        links = ui.column().classes("w-full gap-0")
        with ui.tab_panels(views, value=views.value).classes("w-full min-w-0 bg-transparent"):
            with ui.tab_panel("overview").classes("p-0 st-workspace-panel"):
                with ui.row().classes("w-full items-end gap-3 pb-3"):
                    start_field = ui.input("From date", value=incoming.start).props("type=date stack-label outlined dense").classes("w-40")
                    end_field = ui.input("To date", value=incoming.end).props("type=date stack-label outlined dense").classes("w-40")
                    ui.button("Apply P&L dates", on_click=lambda: apply_dates()).props("outline no-caps")
                    ui.button("Clear dates", on_click=lambda: clear_dates()).props("flat no-caps")
                date_error = ui.label().classes("st-attention empty:hidden").props('role="alert"')
                workspace.overview()
            with ui.tab_panel("positions").classes("p-0 st-workspace-panel"):
                workspace.positions()
            with ui.tab_panel("wheel").classes("p-0 st-workspace-panel"):
                workspace.wheel()
            with ui.tab_panel("review").classes("p-0 st-workspace-panel"):
                workspace.review()
            with ui.tab_panel("analysis").classes("p-0 st-workspace-panel"):
                status = ui.select(_STATUSES, label="Attribution status", clearable=True).props("outlined dense").classes("w-48")
                with ui.tabs().classes("w-full").props("align=left mobile-arrows") as tabs:
                    overview = ui.tab("Performance and capital")
                    attribution = ui.tab("Strategy attribution")
                    lifecycle = ui.tab("Written option lifecycles")
                with ui.tab_panels(tabs, value=overview).classes("w-full border border-slate-200 rounded-lg"):
                    with ui.tab_panel(overview):
                        ui.label("Realised performance by underlying").classes("text-lg font-semibold")
                        performance = _table([
                            ("instrument", "Underlying", "left"), ("currency", "Currency", "left"),
                            ("gross", "Gross premium collected", "right"), ("net", "Net premium collected", "right"),
                            ("options", "Options P&L", "right"), ("equity", "Equity P&L", "right"),
                            ("combined", "Combined realised P&L", "right"),
                        ])
                        ui.separator().classes("my-4")
                        ui.label("Written-put secured capital by account").classes("text-lg font-semibold")
                        ui.label("Strike-based cash requirement. Actual cash segregation and broker margin are unknown. "
                                 "This table uses the account and as-of date.").classes("text-sm text-slate-600")
                        capital = _table([
                            ("account", "Account", "left"), ("currency", "Currency", "left"),
                            ("through", "Verified through", "left"), ("current", "Known at cutoff", "right"),
                            ("peak", "Observed peak", "right"), ("days", "Capital-days", "right"),
                            ("status", "Evidence", "left"),
                        ])
                    with ui.tab_panel(attribution):
                        ui.label("Each row represents a matched quantity slice. One call-away can span several FIFO lots.")
                        rows = _table([
                            ("instrument", "Underlying", "left"), ("kind", "Strategy", "left"), ("status", "Status", "left"),
                            ("relationship", "Relationship", "left"), ("through", "Through", "left"),
                            ("shares", "Shares", "right"), ("currency", "Currency", "left"),
                            ("entry", "Effective entry", "right"), ("realised", "Realised P&L", "right"),
                        ], evidence=lambda index: strategy_detail(result.rows[index]))
                    with ui.tab_panel(lifecycle):
                        ui.label("Exposure at the final observed terms for each opening slice. "
                                 "Use the attribution tab for strategy totals.").classes("text-sm text-slate-600")
                        options = _table([
                            ("instrument", "Contract", "left"), ("status", "Outcome", "left"), ("start", "Opened", "left"),
                            ("end", "Through", "left"), ("days", "Days", "right"),
                            ("contracts", "Contracts", "right"), ("shares", "Deliverable shares", "right"),
                            ("currency", "Currency", "left"), ("capital", "Put cash requirement", "right"),
                            ("premium", "Net opening premium", "right"), ("realised", "Options P&L", "right"),
                        ], evidence=lambda index: show_lifecycle_evidence(result.options[index], result.call_candidates.get(index, ())))

        try:
            start, end = incoming.period.start, incoming.period.end
        except ValueError:
            start = end = None
            start_field.set_value(None)
            end_field.set_value(None)
            date_error.set_text("Enter valid dates with From date on or before To date.")

        def apply_dates() -> None:
            nonlocal start, end
            try:
                first = date.fromisoformat(start_field.value) if start_field.value else None
                last = date.fromisoformat(end_field.value) if end_field.value else None
                if first and last and first > last:
                    raise ValueError
            except ValueError:
                date_error.set_text("Enter valid dates with From date on or before To date.")
                return
            start, end = first, last
            date_error.set_text("")
            show()

        def clear_dates() -> None:
            start_field.set_value(None)
            end_field.set_value(None)
            apply_dates()

        def show() -> None:
            nonlocal current_scope
            if result is None or model is None or loading:
                return
            members = model.identity.expand(incoming.members) if linked is not None and linked.value else None
            choices = members
            label = incoming.underlying if members is not None else ""
            if instrument.value is not None:
                choices = model.identity.expand({(key, instrument.value) for key in result.accounts
                                                 if account.value in (None, key)})
                label = instrument.options[instrument.value]
            current_scope = DetailScope(account.value, currency_filter.value, start.isoformat() if start else None,
                                        end.isoformat() if end else None, label, choices or frozenset(),
                                        members is not None and incoming.wheel)
            store_scope(current_scope)
            show_links(views.value)
            workspace.update(model, account=account.value, underlying=instrument.value, currency=currency_filter.value,
                             start=start, end=end, members=members, scope=current_scope)
            selected = [
                (index, row) for index, row in enumerate(result.rows)
                if workspace._matches(row) and (status.value is None or status.value == row.status)
            ]
            by_underlying = result.performance(
                tuple(row for row in result.rows if status.value is None or status.value == row.status),
                account.value, currency=currency_filter.value, start=start, end=end, underlying=instrument.value, members=members,
            )
            labels = instrument.options
            performance.update_rows([{
                "id": f"{conid}/{currency}", "instrument": labels.get(conid, "Unlabelled underlying"), "currency": currency,
                "gross": _amount(values.premium.gross, currency), "net": _amount(values.premium.net, currency),
                "options": _amount(values.options.net, currency), "equity": _amount(values.equity.net, currency),
                "combined": _amount(values.combined.net, currency),
            } for (conid, currency), values in by_underlying.items()])
            capital.update_rows([{
                "id": f"{key}/{currency}", "account": result.accounts[key], "currency": currency,
                "through": str(result.coverage[key] or "—"), "current": _amount(values.at_verified_cutoff, currency),
                "peak": _amount(values.peak, currency), "days": _amount(values.capital_days, currency),
                "status": "Partial evidence" if values.uncertain else "Verified intervals",
            } for (key, currency), values in result.secured_capital(account.value, members=members).items()
                if currency_filter.value is None or currency_filter.value == currency])
            rows.update_rows([_strategy_item(index, row, account.value) for index, row in selected])
            options.update_rows([
                _lifecycle_item(index, part, index in result.call_candidates)
                for index, part in enumerate(result.options)
                if part.is_short and (account.value is None or part.account == account.value)
                and (instrument.value is None or instrument.value == result.option_underlyings[index])
                and (members is None or (part.account, result.option_underlyings[index]) in members)
                and (currency_filter.value is None or currency_filter.value == part.opening.currency)
            ])
            for table in (performance, capital, rows, options):
                table.pagination = {**table.pagination, "page": 1}
            latest = max(filter(None, result.coverage.values()), default=None)
            feedback.set_text(f"Analysis date {result.as_of}" + (f" · Latest verified coverage {latest}" if latest else ""))

        async def reload() -> None:
            nonlocal result, model, loading
            if loading:
                return
            try:
                cutoff = date.fromisoformat(as_of.value or "")
            except ValueError:
                feedback.set_text("Enter a valid as-of date.")
                return
            refresh.disable()
            loading = True
            feedback.set_text("Replaying verified broker data…")
            try:
                loaded = await calculate(view, load_management, ownership=True, as_of=cutoff)
            except (SnapshotError, OwnershipError, StrategyDecisionError) as exc:
                feedback.set_text(f"Strategies unavailable · {exc}")
            else:
                initial = result is None
                result, model = loaded.analysis, loaded
                preferred = incoming.account if initial else account.value
                account.set_options(result.accounts, value=preferred if preferred in result.accounts else None)
                names = {row.underlying: row.instrument for row in reversed(result.rows) if row.underlying}
                for row in result.rows:
                    for part in row.contributions:
                        if part.underlying and part.underlying not in names:
                            names[part.underlying] = part.execution.source.attributes.get("underlyingSymbol") or row.instrument
                names.update((row.underlying, row.instrument) for row in (*model.positions, *model.wheel))
                labels = dict(sorted(names.items(), key=lambda item: item[1]))
                instrument.set_options(labels, value=instrument.value if instrument.value in names else None)
                preferred = incoming.currency if initial else currency_filter.value
                currencies = sorted({row.currency for row in result.rows if row.currency} | ({preferred} if preferred else set()))
                currency_filter.set_options(currencies, value=preferred if preferred in currencies else None)
                update_query({"as_of": None if cutoff == date.today() else cutoff.isoformat()})
            finally:
                loading = False
                refresh.enable()
            if result is not None and result.as_of == cutoff:
                show()

        def change_instrument() -> None:
            if linked is not None and linked.value and instrument.value is not None:
                linked.set_value(False)
            show()

        for control in (account, status, currency_filter, *((linked,) if linked is not None else ())):
            control.on_value_change(lambda _: show())
        instrument.on_value_change(lambda _: change_instrument())
        ui.timer(0, reload, once=True)
