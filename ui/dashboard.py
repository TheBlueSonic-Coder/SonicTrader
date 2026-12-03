"""Snapshot-based performance dashboard and detail navigation."""

from calendar import monthrange
from datetime import date, timedelta

from nicegui import ui

from engine.dashboard import DashboardData, DashboardReport, DateRange, Underlying, load_dashboard
from repository.sonictax_snapshot import SnapshotError
from repository.transfer_ownership import OwnershipError
from ui.broker_source import calculate, open_analytics
from ui.activity_controls import (
    REPORTING_PERIODS, DetailScope, as_number, chart_options, currency_amount, detail_url, kpi,
    money, panel, plot, quantity_amount, source_reference, store_scope, table_action,
)
from ui.strategies import show_lifecycle_evidence


_SERIES = ("Options", "Equities", "Combined", "Net premiums")
_NO_VALUE = "—"


def _percent(value) -> str:
    return _NO_VALUE if value is None else f"{float(value):.1%}"


def _stat(label: str, value: str) -> None:
    with ui.element("div").classes("st-stat-row"):
        ui.label(label).classes("st-muted")
        ui.label(value).classes("st-number")


def _trading_history(account, currency, period, instrument: Underlying | None = None) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel max-w-lg"):
        title = f"{instrument.ticker} trading history" if instrument else "Supporting trades"
        ui.label(title).classes("text-lg font-semibold")
        if period.start or period.end:
            ui.label(f"{period.start or 'Start of history'} to {period.end or 'Latest evidence'}").classes("st-muted")
        members = instrument.option_members | instrument.equity_members | instrument.distribution_members if instrument else ()
        for caption, path, tab in (
            ("Options trading history", "/options", "history"),
            ("Realised equity P&L", "/equities", "realised"),
        ):
            ui.link(caption, detail_url(path, account, currency, period, underlying=instrument.ticker if instrument else "",
                                        members=members, tab=tab)).classes("st-link")
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _coverage_details(report: DashboardReport, data: DashboardData) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel max-w-3xl"):
        ui.label("Calculation coverage").classes("text-lg font-semibold")
        with ui.scroll_area().classes("w-full h-80"):
            for coverage in report.observations:
                ui.label(data.accounts[coverage.account]).classes("font-semibold")
                ui.label(f"Verified through {coverage.through or 'unavailable'}").classes("st-muted")
                if coverage.first is not None:
                    ui.label(f"Observed in period · {coverage.first} to {coverage.last}")
                if coverage.shortfall:
                    ui.label(coverage.limitation or "The selected period extends beyond verified evidence.").classes(
                        "st-attention"
                    )
            if not report.diagnostics:
                ui.label("No unresolved results in this selection.").classes("st-muted")
            for item in report.diagnostics:
                day = item.day.isoformat() if item.day is not None else "Date unresolved"
                heading = f"{item.section} · {item.instrument or 'Unlabelled instrument'} · {day}"
                with ui.expansion(heading).classes("w-full"):
                    ui.label(f"{data.accounts[item.account]} · {item.currency or 'Currency unresolved'}").classes("st-muted")
                    ui.label(item.issue.reason)
                    for source in item.issue.sources:
                        source_reference(source)
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _inventory_details(report: DashboardReport, data: DashboardData, currency: str) -> None:
    with ui.dialog() as dialog, ui.card().classes("st-panel max-w-3xl"):
        ui.label("Option inventory at the verified cutoff").classes("text-lg font-semibold")
        if not report.positions:
            ui.label("No remaining option inventory is recorded for this selection.").classes("st-muted")
        with ui.scroll_area().classes("w-full h-64" if report.positions else "w-full h-2"):
            for item in report.positions:
                row = item.row
                heading = f"{row.instrument} · {row.position} · {data.accounts[row.account_id]}"
                with ui.expansion(heading).classes("w-full"):
                    ui.label(f"Verified through {row.through or 'unavailable'} · {quantity_amount(row.quantity)} contracts")
                    if item.put_capital is not None:
                        ui.label(f"Written-put requirement · {money(item.put_capital, currency)}")
                    if item.call_shares is not None:
                        ui.label(f"Written-call requirement · {quantity_amount(item.call_shares)} deliverable shares")
                    if row.issue is not None:
                        ui.label(row.issue.reason).classes("st-attention")
                        for source in row.issue.sources:
                            source_reference(source)
                    url = detail_url("/options", row.account_id, currency, DateRange(), tab="open",
                                     underlying=item.ticker, members={(row.account_id, row.contract.underlying)})
                    ui.link("Open option positions", url).classes("st-link")
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _capital_evidence(data: DashboardData, account: int | None, currency: str, period: DateRange) -> None:
    parts = data.written_put_parts(account, currency, period)
    with ui.dialog() as dialog, ui.card().classes("st-panel max-w-3xl"):
        ui.label("Supporting written-put intervals").classes("text-lg font-semibold")
        with ui.column().classes("w-full"):
            if not parts:
                ui.label("No verified written-put intervals overlap these dates.").classes("st-muted")
            else:
                rows = [{
                    "id": index, "option": part.opening.instrument, "account": data.accounts[part.account],
                    "opened": part.opening.day.isoformat(), "through": part.exposure[-1].end.date().isoformat(),
                    "status": "Partial evidence" if part.interval_uncertain else "Verified interval",
                } for index, part in enumerate(parts)]
                columns = [{"name": key, "field": key, "label": label, "align": "left", "sortable": key != "evidence"}
                           for key, label in (("option", "Option"), ("account", "Account"), ("opened", "Opened"),
                                              ("through", "Through"), ("status", "Evidence"), ("evidence", ""))]
                table = ui.table(columns=columns, rows=rows, row_key="id", pagination=10).props("dense flat").classes("st-table")
                table_action(table, "evidence", "View lifecycle",
                              lambda index: show_lifecycle_evidence(parts[index], ()))
        ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


def _performance_charts(report: DashboardReport, account, currency, period, dark, interval, on_interval_change) -> None:
    with panel("Cumulative realised P&L"):
        points = report.cumulative
        if points:
            options = chart_options(dark, currency, "time")
            options["series"] = [
                {"name": label, "type": "line", "step": "end", "showSymbol": False,
                 "data": [[moment.isoformat(), as_number(getattr(value, field).net) if value else None]
                          for moment, value in points]}
                for label, field in zip(_SERIES, ("options", "equity", "combined"))
            ]

            def inspect_point(event) -> None:
                day = date.fromisoformat(event.data[0][:10])
                _trading_history(account, currency, DateRange(day, day))

            plot(options, inspect_point)
            ui.button("Supporting trades", on_click=lambda: _trading_history(account, currency, period)).props("flat no-caps")
        else:
            ui.label("No verified observations in this period.").classes("st-muted")

    with panel("Trading performance"):
        control = ui.toggle({"weekly": "Weekly", "monthly": "Monthly"}, value=interval).props(
            'dense no-caps unelevated aria-label="Performance chart interval"'
        )
        chart_area = ui.column().classes("w-full min-w-0")

    def redraw_interval(event) -> None:
        on_interval_change(event.value)
        chart_area.clear()
        with chart_area:
            _interval_chart(report, account, currency, period, dark, weekly=event.value == "weekly")

    with chart_area:
        _interval_chart(report, account, currency, period, dark, weekly=interval == "weekly")
    control.on_value_change(redraw_interval)


def _interval_chart(report: DashboardReport, account, currency, period, dark, *, weekly: bool) -> None:
    buckets = report.weekly if weekly else report.monthly
    dates = list(buckets)
    if not dates:
        ui.label("No verified observations in this period.").classes("st-muted")
        return

    if weekly:
        ui.label("Weeks run Monday to Sunday.").classes("st-muted text-xs")
    label_format = "%d %b %y" if weekly else "%b %Y"
    options = chart_options(dark, currency, "category", labels=[start.strftime(label_format) for start in dates])
    options["series"] = [
        {"name": label, "type": "bar", "barMaxWidth": 18,
         "data": [as_number(getattr(bucket, field).net) for bucket in buckets.values()]}
        for label, field in zip((_SERIES[0], _SERIES[1], _SERIES[3]), ("options", "equity", "premium"))
    ]
    options["series"][-1]["itemStyle"] = {"color": "#a68af8"}
    if weekly and len(dates) > 12:
        options["dataZoom"] = [{
            "type": "slider", "startValue": len(dates) - 12, "endValue": len(dates) - 1,
            "height": 17, "bottom": 6, "showDetail": False,
        }]
        options["grid"]["bottom"] = 74
        options["legend"]["bottom"] = 28

    def inspect_bucket(start: date) -> None:
        last = start + timedelta(days=6) if weekly else start.replace(day=monthrange(start.year, start.month)[1])
        _trading_history(account, currency, DateRange(max(start, period.start or start), min(last, period.end or last)))

    plot(options, lambda event: inspect_bucket(dates[event.data_index]))
    with ui.row().classes("st-controls"):
        date_format = "Week of %d %b %Y" if weekly else "%B %Y"
        selected = ui.select({index: start.strftime(date_format) for index, start in enumerate(dates)},
                             value=len(dates) - 1, label="Supporting week" if weekly else "Supporting month"
                             ).props("dense outlined").classes("w-48")
        ui.button("View weekly trades" if weekly else "View monthly trades",
                  on_click=lambda: inspect_bucket(dates[selected.value])).props("flat no-caps")


def _render_options(report: DashboardReport, data: DashboardData, currency: str) -> None:
    with panel("Options statistics"):
        stats = report.outcomes
        _stat("Winning / losing / breakeven", f"{stats.wins:,} / {stats.losses:,} / {stats.breakevens:,}"
              if report.has_observation else _NO_VALUE)
        _stat("Win rate", _percent(stats.win_rate))
        _stat("Average net premium per written contract", money(report.totals.average_premium, currency))
        _stat("Average holding period", f"{float(stats.average_days):,.1f} days" if stats.average_days is not None else _NO_VALUE)
        _stat("Assignment rate · written slices", _percent(stats.assignment_rate))
        _stat("Expiry rate · all realised slices", _percent(stats.expiry_rate))
        for label, segment in report.segments.items():
            _stat(f"{label} · realised slices", f"{segment.count:,} · {money(segment.cash.net, currency)}"
                  if report.has_observation else _NO_VALUE)
        ui.button("View verified inventory", on_click=lambda: _inventory_details(report, data, currency)).props("flat no-caps")
        ui.label("Outcome counts use verified FIFO matches.").classes("st-muted text-xs")


def _zero_capital(window) -> bool:
    return window.timeline is not None and window.timeline.peak == 0 and not window.partial


def _render_capital(report: DashboardReport, data: DashboardData, account, currency: str) -> None:
    with panel("Capital utilisation"):
        ui.label("Strike-based contractual requirement for written puts.").classes("st-muted text-sm")

        def render_account(observation, window):
            timeline = window.timeline
            with ui.element("h3"):
                ui.label(data.accounts[window.account])
            _stat("Observed peak", money(timeline.peak if timeline else None, currency))
            _stat("Average exposure", money(window.average, currency))
            _stat("Capital-days", f"{currency_amount(timeline.capital_days, currency)} {currency}-days" if timeline else _NO_VALUE)
            if observation.first is not None:
                label = f"Observed {observation.first} to {observation.last}"
                if window.partial:
                    label += " · Partial evidence"
                ui.label(label).classes("st-attention text-xs" if window.partial else "st-muted text-xs")

        zero = []
        for observation, window in zip(report.observations, report.capital):
            if account is None and _zero_capital(window):
                zero.append((observation, window))
            else:
                render_account(observation, window)
        if zero:
            with ui.expansion(f"Accounts with zero written-put requirement ({len(zero)})").classes("w-full"):
                with ui.column().classes("w-full gap-1 p-2"):
                    for observation, window in zero:
                        render_account(observation, window)


def _capital_chart(report: DashboardReport, data: DashboardData, account, currency, period, dark) -> None:
    with panel("Historical written-put capital requirements"):
        windows = [item for item in report.capital if item.timeline is not None]
        if not windows:
            ui.label("No verified exposure observations in this period.").classes("st-muted")
        elif account is None and all(_zero_capital(item) for item in windows):
            ui.label("Verified written-put requirement was zero for all observed accounts.").classes("st-muted")
        else:
            if any(item.partial for item in windows):
                ui.label("Partial series show the requirement supported by available evidence.").classes(
                    "st-attention text-xs"
                )
            options = chart_options(dark, currency, "time", legend=len(windows) > 1)
            names = [data.accounts[item.account] + (" · partial" if item.partial else "") for item in windows]
            if account is None:
                options["legend"]["selected"] = {name: not _zero_capital(item) for name, item in zip(names, windows)}
            options["series"] = [
                {"name": name, "type": "line", "step": "end", "showSymbol": False,
                 "data": [[moment.isoformat(), as_number(value)] for moment, value in item.timeline.points]}
                for name, item in zip(names, windows)
            ]

            def inspect_point(event):
                day = date.fromisoformat(event.data[0][:10])
                _capital_evidence(data, windows[event.series_index].account, currency, DateRange(day, day))

            plot(options, inspect_point)
            ui.button("Supporting written puts", on_click=lambda: _capital_evidence(data, account, currency, period)).props(
                "flat no-caps"
            )


def _render_underlyings(report: DashboardReport, data: DashboardData, account, currency, period, dark) -> None:
    with panel("Performance by underlying"):
        if not report.underlyings:
            ui.label("No trading results, distributions or known inventory match these filters.").classes("st-muted")
            return
        by_id = report.underlyings
        measures = {
            "gross": "Gross premium", "premium": "Net premium", "options": "Options P&L",
            "equity": "Equity P&L", "combined": "Combined realised P&L",
            "distributions": "Net cash distributions",
        }

        def inspect(key):
            _trading_history(account, currency, period, by_id[key])

        def exposure_text(instrument: Underlying) -> str:
            entries = []
            for exposure in instrument.written_exposure:
                parts = []
                if exposure.put_capital:
                    parts.append(money(exposure.put_capital, currency))
                if exposure.call_shares:
                    parts.append(f"{quantity_amount(exposure.call_shares)} call shares")
                if exposure.partial:
                    parts.append("partial evidence")
                term = " / ".join(parts) or _NO_VALUE
                prefix = f"{data.accounts[exposure.account]} · " if account is None else ""
                entries.append(f"{prefix}{term} · {exposure.through or 'cutoff unknown'}")
            return " | ".join(entries) or _NO_VALUE

        rows = []
        for key, instrument in sorted(by_id.items(), key=lambda pair: (pair[1].ticker, pair[0])):
            cash = instrument.totals.performance
            values = dict(zip(measures, (cash.premium.gross, cash.premium.net, cash.options.net,
                                         cash.equity.net, cash.combined.net, instrument.net_distributions)))
            if not report.has_observation:
                values = {field: value if field == "distributions" else None for field, value in values.items()}
            display = {f"display_{field}": currency_amount(value, currency) if value is not None else _NO_VALUE
                       for field, value in values.items()}
            rows.append({
                "id": key, "ticker": instrument.ticker, "action": instrument.ticker,
                **{field: as_number(value) for field, value in values.items()},
                **display, "outcomes": instrument.outcomes.count if report.has_observation else None,
                "win": as_number(instrument.outcomes.win_rate), "display_win": _percent(instrument.outcomes.win_rate),
                "exposure": exposure_text(instrument),
                "income_url": detail_url("/income", account, currency, period, underlying=instrument.ticker,
                                         members=instrument.distribution_members),
            })
        if report.income.summary.status != "Covered":
            ui.label(f"Distribution coverage · {report.income.summary.status}").classes("st-muted text-xs")
        ui.label("Net cash distributions may include return of capital.").classes("st-muted text-xs")
        with ui.row().classes("st-controls"):
            measure = ui.select(measures, value="combined", label="Chart measure").props("dense outlined").classes("w-56")
            ui.label(f"{currency} · 12 largest values by magnitude").classes("st-muted text-xs")

        def plotted_rows():
            return sorted((row for row in rows if row[measure.value]), key=lambda row: abs(row[measure.value]), reverse=True)[:12]

        def chart_data():
            leaders = plotted_rows()
            options = chart_options(dark, currency, "category", labels=[row["ticker"] for row in leaders], legend=False)
            options["series"] = [{"type": "bar", "name": measures[measure.value], "barMaxWidth": 28, "data": [{
                "value": row[measure.value],
                "itemStyle": {"color": "#d96777" if row[measure.value] < 0 else "#27aee4"},
            } for row in leaders]}]
            return options

        def inspect_point(event) -> None:
            row = plotted_rows()[event.data_index]
            if measure.value == "distributions":
                ui.navigate.to(row["income_url"])
            else:
                inspect(row["id"])

        chart = plot(chart_data(), inspect_point)

        def update_chart():
            chart.options.clear()
            chart.options.update(chart_data())
            chart.update()
            chart.set_visibility(bool(plotted_rows()))

        measure.on_value_change(lambda _: update_chart())
        chart.set_visibility(bool(plotted_rows()))
        columns = [{"name": key, "label": label, "field": key, "align": align, "sortable": key != "exposure"}
                   for key, label, align in (("ticker", "Underlying", "left"), *(
                       (key, name, "right") for key, name in measures.items()
                   ), ("outcomes", "Realised slices", "right"), ("win", "Win rate", "right"),
                       ("exposure", "Outstanding written exposure", "left"))]
        table = ui.table(columns=columns, rows=rows, row_key="id",
                         pagination={"rowsPerPage": 12, "sortBy": "combined", "descending": True}
                         ).props("dense flat").classes("st-table")
        table_action(table, "ticker", "Trading history", inspect)
        table.add_slot("body-cell-distributions", """
            <q-td :props="props" class="st-number">
                <a v-if="props.value != null" :href="props.row.income_url" class="st-link"
                   :aria-label="'View net cash distributions for ' + props.row.ticker">
                    {{ props.row.display_distributions }}
                </a>
                <span v-else>{{ props.row.display_distributions }}</span>
            </q-td>
        """)
        for key in (*measures, "win"):
            if key == "distributions":
                continue
            table.add_slot(f"body-cell-{key}", f"""
                <q-td :props="props" class="st-number">
                    <span :class="['options', 'equity', 'combined'].includes(props.col.name)
                        ? (props.value > 0 ? 'st-positive' : props.value < 0 ? 'st-negative' : '') : ''">
                        {{{{ props.row.display_{key} }}}}
                    </span>
                </q-td>
            """)


def _render_report(report: DashboardReport, data: DashboardData, account, currency, period, dark,
                   interval, on_interval_change) -> None:
    latest = max((item.through for item in report.observations if item.through is not None), default=None)
    with ui.row().classes("st-controls justify-between w-full"):
        with ui.column().classes("gap-0"):
            through = f"{latest.day} {latest:%B %Y}" if latest else "unavailable"
            ui.label(f"Latest verified broker data · {through}").classes("font-semibold")
            label = f"{report.equity_closes:,} equity closes · {report.option_events:,} option terminal events · "
            label += f"{report.premium_openings:,} written openings · {len(report.diagnostics):,} unresolved results"
            ui.label(label).classes("st-muted text-xs")
            if report.partial:
                ui.label("Partial evidence · totals show verified results.").classes("st-attention text-sm")
        ui.button("View calculation coverage", on_click=lambda: _coverage_details(report, data)).props("flat no-caps")
    cash = report.totals.performance
    with ui.element("div").classes("st-grid st-kpis"):
        for label, amount, icon, signed in (
            ("Realised options P&L", cash.options.net, "show_chart", True),
            ("Realised equity P&L", cash.equity.net, "candlestick_chart", True),
            ("Combined realised P&L", cash.combined.net, "account_balance_wallet", True),
            ("Gross written premium", cash.premium.gross, "payments", False),
            ("Net written premium", cash.premium.net, "price_check", False),
            ("Direct costs in realised P&L", cash.combined.direct_costs, "receipt_long", False),
        ):
            kpi(label, amount if report.has_observation else None, currency, icon, signed=signed)
    with panel("Known written-option exposure"):
        def render_requirement(observation, window):
            label = f"{data.accounts[window.account]} · {observation.through or 'cutoff unavailable'}"
            amount = money(window.at_cutoff, currency)
            if window.cutoff_partial:
                amount += " · Partial evidence"
            _stat(label, f"{amount} written-put requirement")

        zero = []
        for observation, window in zip(report.observations, report.capital):
            if account is None and window.account in report.zero_exposure_accounts:
                zero.append((observation, window))
            else:
                render_requirement(observation, window)
        for position in report.positions:
            if position.call_shares is not None:
                _stat(f"{position.ticker} · {data.accounts[position.row.account_id]} · {position.row.through}",
                      f"{quantity_amount(position.call_shares)} written-call deliverable shares")
            elif position.row.position == "Short" and position.row.contract.put_call == "C":
                _stat(f"{position.ticker} · {data.accounts[position.row.account_id]}",
                      "Written-call requirement unresolved")
        if zero:
            with ui.expansion(f"Accounts with zero option exposure ({len(zero)})").classes("w-full"):
                with ui.column().classes("w-full gap-1 p-2"):
                    for observation, window in zero:
                        render_requirement(observation, window)
    _performance_charts(report, account, currency, period, dark, interval, on_interval_change)
    with ui.element("div").classes("st-grid"):
        _render_options(report, data, currency)
        _render_capital(report, data, account, currency)
    _capital_chart(report, data, account, currency, period, dark)
    _render_underlyings(report, data, account, currency, period, dark)


async def dashboard_page() -> None:
    data: DashboardData | None = None
    period = DateRange()
    active = "all"
    interval = "monthly"
    dark = True
    loading = False
    initial = True

    def change_theme(enabled: bool) -> None:
        nonlocal dark
        dark = enabled
        show()

    def change_interval(value: str) -> None:
        nonlocal interval
        interval = value

    view = await open_analytics(change_theme)
    if view is None:
        return
    incoming = DetailScope.from_request()
    try:
        period = incoming.period
    except ValueError:
        pass
    active = "custom" if period.start or period.end else "all"
    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Performance overview")
        with ui.element("div").classes("st-controls"):
            account = ui.select({"all": "All accounts"}, value="all", label="Account").props("dense outlined").classes("w-56")
            currency = ui.select([], label="Currency").props("dense outlined").classes("w-44")
            refresh = ui.button("Reload data", icon="refresh", on_click=lambda: ui.run_javascript("window.location.reload()")).props("flat no-caps")
        with ui.element("div").classes("st-periods").props('role="group" aria-label="Reporting period"'):
            buttons = {
                key: ui.button(label, on_click=lambda _, selected=key: choose_period(selected)).props(
                    f'flat dense no-caps aria-pressed="{"true" if key == active else "false"}"'
                ) for key, label in REPORTING_PERIODS.items()
            }
        with ui.element("div").classes("st-controls") as custom:
            first = ui.input("From date", value=incoming.start if period.start else None).props("type=date stack-label outlined dense").classes("w-44")
            last = ui.input("To date", value=incoming.end if period.end else None).props("type=date stack-label outlined dense").classes("w-44")
            ui.button("Apply dates", on_click=lambda: apply_custom()).props("unelevated no-caps")
            error = ui.label().classes("st-attention empty:hidden").props('role="alert"')
        custom.set_visibility(active == "custom")
        status = ui.label("Loading verified broker data…").classes("st-muted empty:hidden").props('aria-live="polite"')
        body = ui.column().classes("w-full min-w-0 gap-3")

    def selected_account() -> int | None:
        return None if account.value == "all" else int(account.value)

    def set_currencies() -> None:
        options = data.currencies(selected_account())
        preferred = incoming.currency if initial else currency.value
        if preferred and preferred not in options:
            options = (*options, preferred)
        selected = preferred if preferred in options else "USD" if "USD" in options else next(iter(options), None)
        currency.set_options(list(options), value=selected)

    def show() -> None:
        if data is None or loading:
            return
        store_scope(DetailScope(selected_account(), currency.value, period.start.isoformat() if period.start else None,
                               period.end.isoformat() if period.end else None, "", frozenset()))
        body.clear()
        with body:
            if currency.value is None:
                with panel("Trading performance"):
                    ui.label("No native-currency trading results are available for this account.").classes("st-muted")
                    result = data.report(selected_account(), "", period)
                    ui.button("View calculation coverage", on_click=lambda: _coverage_details(result, data)).props(
                        "flat no-caps"
                    )
            else:
                result = data.report(selected_account(), currency.value, period)
                _render_report(result, data, selected_account(), currency.value, period, dark, interval, change_interval)

    def indicate_selection(key: str) -> None:
        for name, button in buttons.items():
            button.props(f'aria-pressed="{"true" if name == key else "false"}"')

    def choose_period(key: str) -> None:
        nonlocal period, active
        custom.set_visibility(key == "custom")
        if key == "custom" or data is None:
            return
        active = key
        period = DateRange.for_preset(key, data.as_of)
        indicate_selection(active)
        show()

    def apply_custom() -> None:
        nonlocal period, active
        try:
            period = DateRange(date.fromisoformat(first.value or ""), date.fromisoformat(last.value or ""))
        except ValueError:
            error.set_text("Enter both dates with From date on or before To date.")
            return
        error.set_text("")
        active = "custom"
        indicate_selection(active)
        show()

    async def reload() -> None:
        nonlocal data, loading, period, initial
        if loading:
            return
        loading = True
        body.clear()
        status.set_text("Loading verified broker data…")
        for control in (refresh, account, currency, *buttons.values()):
            control.disable()
        try:
            data = await calculate(view, load_dashboard, ownership=True)
        except (SnapshotError, OwnershipError) as exc:
            data = None
            status.set_text("Broker data unavailable. Review the details or reload to retry.")
            with body:
                with ui.expansion("Broker data error").classes("w-full"):
                    ui.label(str(exc)).classes("break-all")
        else:
            options = {"all": "All accounts", **data.accounts}
            preferred = incoming.account if initial else account.value
            account.set_options(options, value=preferred if preferred in options else "all")
            set_currencies()
            initial = False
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

    account.on_value_change(lambda _: change_account())
    currency.on_value_change(lambda _: show())
    ui.timer(0, reload, once=True)
