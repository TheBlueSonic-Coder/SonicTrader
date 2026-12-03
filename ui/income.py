"""Investment income and cash evidence over native-currency broker postings."""

from datetime import date

from nicegui import ui

from engine.income import ACCOUNT_CASH, DISTRIBUTIONS, CashBucket, Category, IncomeData, IncomeReport, Posting, load_income
from engine.statement_coverage import DateRange
from repository.sonictax_snapshot import SnapshotError
from ui.broker_source import calculate, open_analytics
from ui.activity_controls import (
    REPORTING_PERIODS, DetailScope, as_number, chart_options, currency_amount, instrument_scope,
    kpi, money, panel, plot, related_views, source_reference, store_scope, table_action,
)


_DISTRIBUTION_COLUMNS = (
    ("gross", "Gross dividends and distributions", Category.DIVIDEND),
    ("pil", "Payments in lieu", Category.PIL),
    ("withholding", "Linked withholding", Category.WITHHOLDING),
    ("net", "Net cash distributions", None),
)
_OTHER_COLUMNS = tuple((category.name.lower(), str(category), category) for category in
                       (*ACCOUNT_CASH, Category.UNLINKED))
_CASH_COLUMNS = (*_DISTRIBUTION_COLUMNS, ("roc", "Of which return of capital", None), *_OTHER_COLUMNS)


def _value(bucket: CashBucket, key: str, category: Category | None):
    totals = bucket.totals
    if key == "roc":
        return bucket.value(totals.return_of_capital)
    return bucket.value(totals.get(category) if category is not None else totals.net_distributions)


def _close_button(dialog) -> None:
    ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")


def _posting_fields(row: Posting, data: IncomeData) -> None:
    tx = row.transaction
    attrs = row.source.attributes
    ui.label(f"{data.accounts[row.account]} · {row.category} · {money(row.amount, row.currency)}")
    ui.label(f"Event date {row.day} · Report date {row.report_day or '—'} · Settlement date {row.settle_day or '—'}")
    ui.label(f"Broker type · {attrs.get('type', '')}")
    ui.label(f"Broker amount · {row.currency} {attrs.get('amount', '')}").classes("st-number")
    if attrs.get("description"):
        ui.label(attrs["description"]).classes("break-all")
    ui.label(f"Transaction {tx.transaction_id} · Version {row.source.version_id} · {tx.namespace} {tx.broker_id}")
    if row.conid or attrs.get("actionID"):
        ui.label(f"Instrument {row.symbol or '—'} · conid {row.conid or '—'} · actionID {attrs.get('actionID') or '—'}")
    if row.return_of_capital:
        ui.label("Broker-labelled return of capital").classes("st-attention")
    for source in row.source.occurrences:
        source_reference(source)
    if row.corroboration:
        ui.label("Statement of Funds evidence").classes("font-semibold")
        if attrs.get("fxRateToBase") and attrs.get("description") == "ADJUSTMENT: COMMISSION":
            ui.label(f"Posting FX rate to account base · {attrs['fxRateToBase']}")
        for source in row.corroboration:
            source_reference(source)


def _posting_evidence(row: Posting, data: IncomeData, scope: DetailScope) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel max-w-3xl"):
        ui.label("Broker cash evidence").classes("text-lg font-semibold")
        with ui.column().classes("w-full max-h-[65vh] overflow-y-auto"):
            _posting_fields(row, data)
            related = data.related(row)
            if related:
                ui.label("Related broker postings · all broker dates").classes("font-semibold")
                for item in related:
                    label = f"{item.day} · {item.category} · {money(item.amount, item.currency)}"
                    with ui.expansion(label).classes("w-full"):
                        _posting_fields(item, data)
        related_views(instrument_scope(scope, row.account, row.currency, row.symbol or "Unlabelled underlying",
                                       {(row.account, row.conid)}), active=("/income", None))
        _close_button(dialog)
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _posting_table(postings, data: IncomeData, scope: DetailScope) -> None:
    if not postings:
        ui.label("No broker cash postings match this selection.").classes("st-muted")
        return
    by_id = {row.transaction.transaction_id: row for row in postings}
    rows = [{
        "id": key, "date": row.day.isoformat(), "account": data.accounts[row.account],
        "instrument": (row.symbol or row.instrument) if row.instrument else "Account-level cash",
        "category": str(row.category), "amount": as_number(row.amount),
        "display_amount": money(row.amount, row.currency),
    } for key, row in by_id.items()]
    columns = [{"name": key, "field": key, "label": label, "align": "right" if key == "amount" else "left",
                "sortable": key != "evidence"}
               for key, label in (("date", "Event date"), ("account", "Account"), ("instrument", "Instrument"),
                                  ("category", "Classification"), ("amount", "Cash amount"), ("evidence", ""))]
    table = ui.table(columns=columns, rows=rows, row_key="id",
                     pagination={"rowsPerPage": 12, "sortBy": "date", "descending": True}
                     ).props("flat dense").classes("st-table")
    table.add_slot("body-cell-amount", '<q-td :props="props">{{ props.row.display_amount }}</q-td>')
    table_action(table, "evidence", "View evidence", lambda key: _posting_evidence(by_id[key], data, scope))


def _show_postings(title: str, postings, data: IncomeData, scope: DetailScope, *, instrument=False) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel w-full max-w-5xl"):
        ui.label(title).classes("text-lg font-semibold")
        _posting_table(postings, data, scope)
        if instrument:
            related_views(scope, active=("/income", None))
        _close_button(dialog)
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _show_coverage(report: IncomeReport, data: IncomeData) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel max-w-3xl"):
        ui.label("Cash calculation coverage").classes("text-lg font-semibold")
        with ui.column().classes("w-full max-h-[65vh] overflow-y-auto"):
            for item in report.coverage:
                with ui.expansion(data.accounts[item.account]).classes("w-full"):
                    if not item.observed:
                        ui.label("No verified cash statement interval in this selection.")
                    for gap in item.gaps:
                        ui.label(f"Statement gap · {gap.start or 'Start of history'} to {gap.end or 'Latest date'}")
                    for source in item.sources:
                        source_reference(source)
            for item in report.issues:
                tx = item.transaction
                with ui.expansion(f"Unresolved cash · {data.accounts[tx.account_id]} · {tx.broker_id}").classes("w-full"):
                    ui.label(item.reason).classes("st-attention")
                    for source in tx.versions:
                        attrs = source.attributes
                        ui.label(f"Version {source.version_id} · {attrs.get('type', '')} · {attrs.get('dateTime', '')}"
                                 f" · {attrs.get('currency', '')} {attrs.get('amount', '')}")
                        for occurrence in source.occurrences:
                            source_reference(occurrence)
                    for source in item.corroboration:
                        source_reference(source)
        _close_button(dialog)
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _cash_chart(report: IncomeReport, data: IncomeData, currency: str, dark: bool, state: dict, scope: DetailScope) -> None:
    measures = {key: label for key, label, _ in _CASH_COLUMNS if key != "roc"}
    with panel("Cash by period"):
        with ui.row().classes("st-controls"):
            interval = ui.toggle({"monthly": "Monthly", "yearly": "Yearly"}, value=state["interval"]).props(
                'dense no-caps unelevated aria-label="Income chart interval"')
            measure = ui.select(measures, value=state["measure"], label="Chart measure").props("dense outlined")
        area = ui.column().classes("w-full min-w-0")

    def render() -> None:
        state.update(interval=interval.value, measure=measure.value)
        buckets = report.monthly if interval.value == "monthly" else report.yearly
        entries = list(buckets.items())
        titles = [day.strftime("%b %Y" if interval.value == "monthly" else "%Y") for day, _ in entries]
        key = measure.value
        category = next(category for field, _, category in _CASH_COLUMNS if field == key)
        area.clear()
        with area:
            if not entries:
                ui.label("No verified cash observations in this period.").classes("st-muted")
                return
            options = chart_options(dark, currency, "category", labels=titles, legend=False)
            options["series"] = [{"name": measures[key], "type": "bar", "barMaxWidth": 28, "data": [
                {"value": as_number(_value(bucket, key, category)),
                 "itemStyle": {"opacity": 1 if bucket.status == "Covered" else .55}}
                for _, bucket in entries
            ]}]
            if len(entries) > 12:
                options["dataZoom"] = [{"type": "inside", "startValue": len(entries) - 12, "endValue": len(entries) - 1}]

            def inspect(index: int) -> None:
                bucket = entries[index][1]
                categories = DISTRIBUTIONS if key == "net" else (category,)
                postings = tuple(row for row in bucket.postings if row.category in categories)
                _show_postings(f"{titles[index]} · {measures[key]}", postings, data, scope)

            plot(options, lambda event: inspect(event.data_index))
            with ui.row().classes("st-controls"):
                choices = {index: f"{title} · {entries[index][1].status}" for index, title in enumerate(titles)}
                selected = ui.select(choices, label="Cash period", value=len(entries) - 1).props("dense outlined")
                ui.button("View period postings", on_click=lambda: inspect(selected.value)).props("flat no-caps")

    for control in (interval, measure):
        control.on_value_change(lambda _: render())
    render()


def _instrument_table(report: IncomeReport, data: IncomeData, currency: str, scope: DetailScope) -> None:
    with panel("Income by instrument"):
        if not report.instruments:
            ui.label("No instrument or account-level cash matches these filters.").classes("st-muted")
            return
        rows = []
        for conid, bucket in report.instruments.items():
            symbol = next((row.symbol for row in bucket.postings if row.symbol), "")
            name = (symbol or "Unlabelled underlying") if conid else "Account-level cash"
            values = {key: _value(bucket, key, category) for key, _, category in _CASH_COLUMNS}
            rows.append({
                "id": conid, "name": name, "action": name, "status": bucket.status,
                **{key: as_number(value) for key, value in values.items()},
                **{f"display_{key}": currency_amount(value, currency) if value is not None else "—"
                   for key, value in values.items()},
            })
        columns = [{"name": key, "field": key, "label": label, "align": align, "sortable": True}
                   for key, label, align in (("name", "Instrument", "left"), *(
                       (key, label, "right") for key, label, _ in _CASH_COLUMNS
                   ), ("status", "Coverage", "left"))]
        table = ui.table(columns=columns, rows=rows, row_key="id",
                         pagination={"rowsPerPage": 12, "sortBy": "net", "descending": True}
                         ).props("dense flat").classes("st-table")

        def inspect(conid: str) -> None:
            label = next(row["name"] for row in rows if row["id"] == conid)
            postings = report.instruments[conid].postings
            selected = instrument_scope(scope, scope.account, currency, label, {(row.account, conid) for row in postings})
            _show_postings(label, postings, data, selected, instrument=bool(conid))

        table_action(table, "name", "View postings", inspect)
        for key, _, _ in _CASH_COLUMNS:
            table.add_slot(f"body-cell-{key}", '<q-td :props="props" class="st-number">'
                           f'{{{{ props.row.display_{key} }}}}</q-td>')


def _render_report(report: IncomeReport, data: IncomeData, currency: str, dark: bool, chart_state: dict, scope: DetailScope) -> None:
    summary = report.summary
    with ui.row().classes("st-controls justify-between w-full"):
        ui.label(summary.status).classes("st-attention" if summary.status != "Covered" else "st-muted")
        ui.button("View cash calculation coverage", on_click=lambda: _show_coverage(report, data)).props("flat no-caps")
    with ui.element("div").classes("st-grid st-kpis"):
        for (key, label, category), icon in zip(_DISTRIBUTION_COLUMNS,
                                               ("payments", "swap_horiz", "receipt_long", "account_balance_wallet")):
            kpi(label, _value(summary, key, category), currency, icon, signed=True)
    ui.label(f"Broker-labelled return of capital · {money(_value(summary, 'roc', None), currency)}"
             " · Included in gross distribution cash").classes("st-muted text-sm")
    with panel("Other investment cash"):
        for key, label, category in _OTHER_COLUMNS:
            with ui.element("div").classes("st-stat-row"):
                ui.label(label).classes("st-muted")
                ui.label(money(_value(summary, key, category), currency)).classes("st-number")
    _cash_chart(report, data, currency, dark, chart_state, scope)
    _instrument_table(report, data, currency, scope)
    with panel("Supporting broker postings"):
        _posting_table(summary.postings, data, scope)
        ui.link("Open Broker Activity for funding, transfers and FX", "/broker-activity").classes("st-link")


async def income_page() -> None:
    data: IncomeData | None = None
    period = DateRange()
    chart_state = {"interval": "monthly", "measure": "net"}
    dark, loading = True, False
    initial_load = True

    def change_theme(value: bool) -> None:
        nonlocal dark
        dark = value
        show()

    view = await open_analytics(change_theme)
    if view is None:
        return
    scope = DetailScope.from_request()
    active = "custom" if scope.start or scope.end else "all"
    initial_currency = scope.currency
    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Investment income")
        with ui.element("div").classes("st-controls"):
            account = ui.select({"all": "All accounts"}, value="all", label="Account").props("dense outlined").classes("w-56")
            currency = ui.select([], label="Currency").props("dense outlined").classes("w-44")
            refresh = ui.button("Reload data", icon="refresh", on_click=lambda: ui.run_javascript("window.location.reload()")).props("flat no-caps")
        instrument = None
        if scope.underlying or scope.members:
            instrument = ui.checkbox(f"Underlying · {scope.underlying or 'Selected instruments'}", value=True)
        with ui.element("div").classes("st-periods").props('role="group" aria-label="Reporting period"'):
            buttons = {
                key: ui.button(label, on_click=lambda _, key=key: choose_period(key)).props(
                    f'flat dense no-caps aria-pressed="{"true" if key == active else "false"}"'
                ) for key, label in REPORTING_PERIODS.items()
            }
        with ui.element("div").classes("st-controls") as custom:
            first = ui.input("From date", value=scope.start).props("type=date stack-label outlined dense").classes("w-44")
            last = ui.input("To date", value=scope.end).props("type=date stack-label outlined dense").classes("w-44")
            ui.button("Apply dates", on_click=lambda: apply_custom()).props("unelevated no-caps")
            error = ui.label().classes("st-attention empty:hidden").props('role="alert"')
        custom.set_visibility(active == "custom")
        status = ui.label("Loading verified broker data…").classes("st-muted empty:hidden").props('aria-live="polite"')
        body = ui.column().classes("w-full min-w-0 gap-3")

    def selected_account() -> int | None:
        return None if account.value == "all" else int(account.value)

    def set_currencies() -> None:
        choices = data.currencies(selected_account())
        value = currency.value or (initial_currency if initial_load else None)
        if value and value not in choices:
            choices = tuple(sorted((*choices, value)))
        currency.set_options(list(choices), value=value if value in choices else
                             "USD" if "USD" in choices else next(iter(choices), None))

    def show() -> None:
        if data is None or loading:
            return
        body.clear()
        with body:
            members = scope.members if instrument is not None and instrument.value else None
            selected = DetailScope(selected_account(), currency.value,
                                   period.start.isoformat() if period.start else None, period.end.isoformat() if period.end else None,
                                   scope.underlying if members is not None else "", members or frozenset(), scope.wheel and members is not None)
            store_scope(selected)
            related_views(selected, active=("/income", None))
            report = data.report(selected_account(), currency.value or "", period, members)
            if currency.value is None:
                with panel("Cash analytics"):
                    ui.label("No native-currency income postings are available for this account.").classes("st-muted")
                    ui.button("View cash calculation coverage", on_click=lambda: _show_coverage(report, data)).props("flat no-caps")
                    ui.link("Open Broker Activity", "/broker-activity").classes("st-link")
            else:
                _render_report(report, data, currency.value, dark, chart_state, selected)

    def select_period(key: str) -> None:
        nonlocal active
        active = key
        for name, button in buttons.items():
            button.props(f'aria-pressed="{"true" if key == name else "false"}"')

    def choose_period(key: str) -> None:
        nonlocal period
        custom.set_visibility(key == "custom")
        if data is None or key == "custom":
            return
        period = DateRange.for_preset(key, data.as_of)
        select_period(key)
        show()

    def apply_custom(*, from_link: bool = False) -> None:
        nonlocal period
        try:
            if not from_link and (not first.value or not last.value):
                raise ValueError
            period = DateRange(date.fromisoformat(first.value) if first.value else None,
                               date.fromisoformat(last.value) if last.value else None)
        except ValueError:
            error.set_text("Enter both dates with From date on or before To date.")
            return
        error.set_text("")
        select_period("custom")
        show()

    async def reload() -> None:
        nonlocal data, loading, period, initial_load
        if loading:
            return
        loading = True
        body.clear()
        status.set_text("Loading verified broker data…")
        for control in (account, currency, refresh, *buttons.values()):
            control.disable()
        try:
            data = await calculate(view, load_income)
        except SnapshotError as exc:
            data = None
            status.set_text("Broker data unavailable. Review the details or reload to retry.")
            with body, ui.expansion("Broker data error").classes("w-full"):
                ui.label(str(exc)).classes("break-all")
        else:
            choices = {"all": "All accounts", **data.accounts}
            preferred = scope.account if initial_load else account.value
            account.set_options(choices, value=preferred if preferred in choices else "all")
            set_currencies()
            initial_load = False
            if active != "custom":
                period = DateRange.for_preset(active, data.as_of)
            status.set_text("")
            for control in (account, currency, *buttons.values()):
                control.enable()
        finally:
            loading = False
            refresh.enable()
        show()

    def change_account() -> None:
        if data is not None and not loading:
            set_currencies()
            show()

    if active == "custom":
        apply_custom(from_link=True)
    if instrument is not None:
        instrument.on_value_change(lambda _: show())
    account.on_value_change(lambda _: change_account())
    currency.on_value_change(lambda _: show())
    ui.timer(0, reload, once=True)
