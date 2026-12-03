"""Historical trade insights and source-linked drill-downs."""

from datetime import date
from decimal import Decimal

from nicegui import run, ui

from engine.insight_metrics import DIMENSIONS, DTE_BANDS, Filters
from engine.insights import OPTION_TYPES, load_insights
from engine.broker_sources import sources
from engine.market_research import BANDS, COMPONENTS, DIMENSION, research_revision
from engine.statement_coverage import DateRange
from ui.activity_controls import REPORTING_PERIODS, as_number, chart_options, money, panel, plot, quantity_amount, source_reference, table_action
from ui.broker_source import calculate, open_analytics
from ui.strategies import _execution, _strategy_evidence, show_lifecycle_evidence


def _format(metric, currency):
    value = metric.value
    if value is None:
        return "—"
    if metric.unit in ("rate", "contract rate"):
        return f"{value:.1%}"
    if metric.unit in ("cash", "cash/contract"):
        return money(value, currency)
    if metric.unit == "per capital-day":
        return f"{value:,.6f}"
    if metric.unit == "capital-days":
        return f"{currency} {value:,.2f} days"
    return f"{value:,.2f}".rstrip("0").rstrip(".") if value != 0 else "0"


def _dialog(title):
    dialog = ui.dialog()
    with dialog:
        card = ui.card().classes("st-panel w-full max-w-4xl max-h-[88vh] overflow-auto")
    with card:
        with ui.row().classes("w-full justify-between items-center"):
            ui.label(title).classes("text-lg font-bold")
            ui.button(icon="close", on_click=dialog.close).props('flat round dense aria-label="Close details"')
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()
    return card


def _trade(data, row, selected=None):
    with _dialog(f"{row.symbol} · {row.strategy}"):
        ui.label(f"{data.accounts[row.account]} · {row.status} · {row.outcome} · opened {row.opened}")
        if row.strategy != "Wheel" and row.key[0] != "vertical":
            ui.label(f"Opening order {row.key[-1] if row.identifiable else 'unavailable'}")
        if row.key in data.market_contexts and (data.source.research.path or data.source.research.archive):
            context = data.market_contexts[row.key]
            with ui.expansion(f"Archived historical backfill · {context.band}").classes("w-full"):
                ui.label(f"First broker fill {context.timestamp or 'time unavailable'} · trade date {context.trade_date}")
                ui.label(f"Prior archived session {context.reference_session or 'unavailable'} · "
                         f"Market Safety score {context.score if context.score is not None else 'unavailable'}")
                if context.archived_band and context.archived_band != context.band:
                    ui.label(f"Label stored on the ineligible archive row · {context.archived_band}")
                for label, value in zip(COMPONENTS, context.components):
                    ui.label(f"{label} · {value if value is not None else 'unavailable'}")
                ui.label(context.reason or "Historical classification from archived daily inputs.").classes("st-muted")
                ui.label(data.source.research.status).classes("break-all")
                ui.label(f"Archive SHA-256 {context.fingerprint}").classes("break-all")
                _execution(context.opening)
        if row.through:
            ui.label(f"Observed through {row.through}")
        opening_count = len({entry.execution.source.version_id for entry in row.entries})
        ui.label(f"{opening_count} distinct entry fills · {len(row.execution_ids)} linked trade executions"
                 + (f" · {quantity_amount(row.contracts)} original contracts" if row.contracts is not None else ""))
        if selected is not None:
            ui.label(f"Selected allocation · {selected.day} · {quantity_amount(selected.quantity)} {selected.unit}"
                     f" · {money(selected.cash.net, row.currency)}").classes("font-bold")
            _execution(selected.execution)
        for reason in sorted(row.issues):
            ui.label(reason).classes("st-attention")
        if row.strategy == "Wheel":
            components, lots = data.wheel_details(row)
            if data.source.research.path:
                attribution = data.wheel_attributions[row.key]
                ui.label(f"Archived wheel attribution · {attribution.band}")
                for origin in attribution.origins:
                    band = data.market_contexts[origin.key].band
                    ui.button(f"Originating put order {origin.key[-1]} · {band}",
                              on_click=lambda _, o=origin: _trade(data, o)).props("flat dense no-caps")
            for name, cash in components.items():
                ui.label(f"{name} · {money(cash.net, row.currency)}")
            if "Confirmed covered-call P&L" in components:
                ui.label(f"Wheel subtotal on Strategies · {money(row.strategies_subtotal, row.currency)}")
                ui.label("Strategies books these confirmed closed calls under their original option positions.")
            ui.label(f"Combined realised wheel P&L · {money(row.pnl if row.flows else None, row.currency)}").classes("font-bold")
            for stock in row.stocks:
                days = (stock.through - stock.start).days
                ui.button(f"{stock.kind} · {quantity_amount(stock.original_shares)} original shares · "
                          f"{quantity_amount(stock.shares)} shares · {stock.start} to {stock.through} · {days} days",
                          on_click=lambda _, s=stock: _strategy_evidence(s)).props("flat no-caps")
            for lot in lots:
                ui.label(f"Remaining stock cost {money(lot.stock_cost, row.currency)} · put-adjusted cost "
                         f"{money(lot.adjusted_cost, row.currency)} · put-adjusted entry {money(lot.adjusted_entry, row.currency)}"
                         f" · confirmed wheel cost {money(lot.wheel_cost, row.currency)}")
        else:
            linked = (tuple(w.wheel for w in data.market_linked_wheels((row,))) if
                      row.strategy == "Written put" and data.source.research.archive else data.linked_wheels((row,)))
            for wheel in linked:
                ui.button(f"Linked wheel · {wheel.symbol} · {wheel.status}", on_click=lambda _, w=wheel: _trade(data, w)).props("flat no-caps")
        for decision in sorted(row.confirmations):
            ui.label(f"Investor confirmation · {decision}").classes("text-xs break-all")
            for call in data.management.covered_calls:
                if call.decision.id == decision:
                    with ui.expansion(f"Covered-call batch · {call.decision.closed}").classes("w-full"):
                        for part in call.parts:
                            ui.button(f"{part.opening.instrument} · {part.opening.transaction.broker_id}",
                                      on_click=lambda _, p=part: show_lifecycle_evidence(p, ())).props("flat no-caps")
        ui.label("Entry fills and allocations").classes("font-semibold")
        for entry in row.entries:
            ui.label(f"{entry.day} · {entry.execution.transaction.broker_id} · {quantity_amount(entry.quantity)} units"
                     + (f" · expiry {entry.expiry}" if entry.expiry else "")
                     + (f" · net opening cash {money(entry.premium.net, row.currency)}" if entry.premium else ""))
        for allocation in row.allocations:
            ui.label(allocation).classes("text-sm")
        for flow in row.flows:
            ui.label(f"{flow.day} · {flow.measure} · {money(flow.cash.net, row.currency)} · "
                     f"{quantity_amount(flow.quantity)} {flow.unit} · {flow.execution.transaction.broker_id}")
        unique = {e.source.version_id: e for e in (*row.evidence, *(c.execution for c in row.flows))}
        for execution in unique.values():
            _execution(execution)
        for ref in dict.fromkeys(row.references):
            source_reference(ref)


def _supports(data, title, rows, pairs=None, metric=None):
    with _dialog(title):
        if metric:
            denominator = f" · denominator {quantity_amount(Decimal(metric.denominator))}" if metric.denominator is not None else ""
            numerator = f" · numerator {quantity_amount(Decimal(metric.numerator))}" if metric.numerator is not None else ""
            ui.label(f"{len(metric.rows)} supporting positions{numerator}{denominator} · {metric.unit}")
            if metric.excluded_count:
                ui.label(f"{metric.excluded_count} positions lack an applicable measure or supported denominator.")
            if metric.reason:
                ui.label(metric.reason)
        if pairs is None:
            records = [dict(id=i, symbol=r.symbol, day=str(r.through or r.opened), status=r.status,
                            cash=as_number(r.pnl) if r.flows else None, action="Position evidence") for i, r in enumerate(rows)]
        else:
            rows = [r for r, _ in pairs]
            records = [dict(id=i, symbol=r.symbol, day=str(c.day), status=c.measure, cash=as_number(c.cash.net),
                            action="Allocation evidence") for i, (r, c) in enumerate(pairs)]
        if not records:
            ui.label("No supporting observations in this selection.").classes("st-muted")
            return
        cols = [dict(name=k, field=k, label=l, sortable=k != "evidence", align="left") for k, l in (
            ("symbol", "Underlying"), ("day", "Date"), ("status", "Basis"), ("cash", "Net P&L"), ("evidence", "Evidence"))]
        table = ui.table(columns=cols, rows=records, row_key="id", pagination=8).props("flat dense").classes("st-table")
        table_action(table, "evidence", "Evidence", lambda index: _trade(
            data, rows[int(index)], pairs[int(index)][1] if pairs is not None else None))


def _metric_button(data, name, metric, currency):
    caption = _format(metric, currency)
    if metric.unit != "positions":
        caption += f" · n={len(metric.rows)}"
    btn = ui.button(caption,
                    on_click=lambda: _supports(data, name, metric.rows, metric=metric)).props("flat dense no-caps")
    btn.tooltip(metric.reason or f"{name} · {metric.unit} · inspect eligible observations")


def _group_table(data, groups, dimension, currency, symbols, measures=None):
    columns = [dict(name="label", label=dimension, field="label", align="left", sortable=True)]
    measures = measures or ("Completed", "Win rate", "Expectancy", "Completed net P&L", "P&L / strike capital")
    records = []
    for i, (key, stats) in enumerate(groups.items()):
        item = dict(id=i, label=symbols.get(key, key) if dimension == "Underlying" else key)
        for index, name in enumerate(measures):
            metric = stats[name]
            item[f"m{index}"] = as_number(metric.value)
            item[f"text{index}"] = _format(metric, currency)
            if len(metric.rows) != stats["Completed"].value or (dimension == DIMENSION and name != "Completed"):
                item[f"text{index}"] += f" · n={len(metric.rows)}"
        records.append(item)
    for i, name in enumerate(measures):
        label = {"Premium / strike capital": "Capital-weighted opening yield",
                 "Completed net P&L": "Lifetime option P&L", "Completed": "Completed orders"}.get(name, name)
        columns.append(dict(name=f"m{i}", label=label if dimension == DIMENSION else name,
                            field=f"m{i}", sortable=True, align="right"))
    table = ui.table(columns=columns, rows=records, row_key="id", pagination=8).props("flat dense").classes("st-table")
    values = list(groups.items())
    for i, name in enumerate(measures):
        table.add_slot(f"body-cell-m{i}", f'''<q-td :props="props"><q-btn flat dense no-caps color="primary"
            :label="props.row.text{i}" @click="$parent.$emit('metric', [props.row.id, {i}])" /></q-td>''')
    def inspect(event):
        index, measure = map(int, event.args)
        key, stats = values[index]
        name = measures[measure]
        _supports(data, f"{key} · {name}", stats[name].rows, metric=stats[name])
    table.on("metric", inspect)


def _remaining_lots(title, metric):
    with _dialog(title):
        ui.label(f"{len(metric.rows)} eligible lots · {metric.excluded_count} excluded")
        for lot in metric.rows:
            row = lot.row
            ui.button(f"{row.instrument} · {quantity_amount(row.shares)} shares · {row.start} to {row.through}"
                      f" · {row.holding_days} days · stock cost {money(lot.stock_cost, row.currency)}",
                      on_click=lambda _, r=row: _strategy_evidence(r)).props("flat no-caps")


def _wheel_bands(data, report, currency, symbols):
    with ui.expansion("Wheel outcomes and remaining holdings by origin band").classes("w-full"):
        ui.label("Each linked wheel appears once below. Attribution uses every originating put order.")
        for band, (statuses, cash, days, holdings) in report.market_wheels.items():
            with ui.expansion(f"{band} · {sum(map(len, statuses.values()))} wheels").classes("w-full"):
                for status, wheels in statuses.items():
                    ui.button(f"{status} wheels · {len(wheels)}",
                              on_click=lambda _, s=status, w=wheels: _supports(data, s, w)).props("flat no-caps")
                ui.button(f"Completed wheel P&L · {_format(cash, currency)} · n={len(cash.rows)}",
                          on_click=lambda _, m=cash: _supports(data, "Completed wheel P&L", m.rows, metric=m)).props("flat no-caps")
                ui.button(f"Mean remaining holding days · {_format(days, currency)} · {len(days.rows)} lots",
                          on_click=lambda _, m=days: _remaining_lots("Remaining holding days", m)).props("flat no-caps")
                for underlying, metrics in holdings.items():
                    for label, measure in zip(("Remaining shares", "Verified stock cost"), metrics):
                        ui.button(f"{symbols.get(underlying, underlying)} · {label} · {_format(measure, currency)} · "
                                  f"{len(measure.rows)} lots" + (" · partial" if measure.excluded_count else ""),
                                  on_click=lambda _, t=label, m=measure: _remaining_lots(t, m)).props("flat no-caps")


def _report(data, report, dark, dimension, change_dimension, symbols):
    currency = report.filters.currency
    metrics = report.metrics
    booked = report.ledger["Booked in period"]
    ui.label(f"Booked-in-period cash in {currency} · {len(report.completed)} completed positions · "
             + ("Partial evidence" if report.partial else "Verified coverage")).classes("st-muted")
    if report.filters.scope == "Written puts" and (report.filters.market_band or dimension == DIMENSION):
        ui.label("Completed-order measures use lifetime option P&L of orders completed in-period.").classes("st-muted")
    with ui.element("div").classes("st-grid st-kpis"):
        for name in ("Realised net P&L", "Win rate", "Expectancy", "Profit factor", "Average win", "Average loss"):
            is_booked = name == "Realised net P&L"
            metric = report.booked_metric if is_booked else metrics[name]
            with ui.card().classes("st-panel st-kpi"):
                ui.label(name).classes("st-kpi-label")
                action = ((lambda: _supports(data, "Booked in period", (), booked)) if is_booked else
                          (lambda _, n=name, m=metric: _supports(data, n, m.rows, metric=m)))
                ui.button(_format(metric, currency), color=None, on_click=action).props("flat dense no-caps").classes("st-insight-value")
                ui.label(f"{len(booked)} booked allocations" if is_booked else
                         metric.reason or f"{len(metric.rows)} eligible positions").classes("text-xs st-muted")
    with panel("Winning vs losing trades"):
        left, right = report.comparison["Wins"], report.comparison["Losses"]
        with ui.element("div").classes("st-insight-compare"):
            for title, color in (("Metric", ""), ("Wins", "st-positive"), ("Losses", "st-negative")):
                ui.label(title).classes(f"font-semibold {color}")
            for key in ("Completed", "Average entry DTE", "Average days held", "Opening premium / contract",
                        "Average contracts", "Average strike capital", "Assignment frequency"):
                ui.label("Trade count" if key == "Completed" else key)
                for group in (left, right):
                    _metric_button(data, key, group[key], currency)
        with ui.expansion("Outcome, underlying and strategy distributions").classes("w-full"):
            for dim in ("Terminal outcome", "Underlying", "Strategy"):
                for key, distribution in report.comparison_distribution(dim).items():
                    with ui.row().classes("items-center"):
                        ui.label(symbols.get(key, key) if dim == "Underlying" else key)
                        for label, subset in distribution.items():
                            ui.button(f"{len(subset)} {label}", on_click=lambda _, rows=subset, n=label:
                                      _supports(data, n, rows)).props("flat dense no-caps")
    with panel("Performance by trading characteristic"):
        written = report.filters.scope == "Written puts"
        ui.select([*DIMENSIONS, *([DIMENSION] if written else [])], value=dimension, label="Group completed trades by",
                  on_change=lambda e: change_dimension(e.value)).props("outlined dense").classes("w-full")
        if written and (data.source.research.path or dimension == DIMENSION or report.filters.market_band):
            ui.label(report.research_status).classes("st-muted break-all")
            ui.label(f"{report.matched_orders} of {report.eligible_orders} eligible completed orders matched "
                     "before the band filter · archived historical backfill")
        groups = report.grouped(dimension)
        labels = [(symbols.get(k, k) if dimension == "Underlying" else k) + f" · n={s['Completed'].value}" for k, s in groups.items()]
        options = chart_options(dark, currency, "category", labels=labels, legend=False)
        if len(labels) > 12:
            options["dataZoom"] = [{"type": "inside"}, {"type": "slider", "height": 14, "bottom": 2}]
            options["grid"]["bottom"] = 55
        options["series"] = [dict(type="bar", name="Completed net P&L", data=[
            dict(value=as_number(v["Completed net P&L"].value), itemStyle={"color": "#dc6575" if
                 (v["Completed net P&L"].value or 0) < 0 else "#239dd2"}) for v in groups.values()])]
        def inspect_bar(e):
            key, stats = list(groups.items())[e.data_index]
            _supports(data, f"{key} · completed positions", stats["Completed"].rows)
        plot(options, inspect_bar)
        if dimension == DIMENSION:
            ui.label("Lifetime option P&L of orders completed in-period")
            _group_table(data, groups, dimension, currency, symbols, ("Completed", "Win rate", "Completed net P&L",
                         "Expectancy", "Profit factor", "Average win", "Average loss", "Assignment frequency"))
            with ui.expansion("Opening yields and contractual capital").classes("w-full"):
                _group_table(data, groups, dimension, currency, symbols, ("Mean opening yield per order",
                             "Premium / strike capital", "Average strike capital", "P&L / strike capital", "P&L / capital-day"))
        else:
            _group_table(data, groups, dimension, currency, symbols)
        if written and (dimension == DIMENSION or report.filters.market_band):
            _wheel_bands(data, report, currency, symbols)
    if dimension != "Underlying":
        with panel("Performance by underlying"):
            _group_table(data, report.grouped("Underlying"), "Underlying", currency, symbols)
    with panel("Assignment outcomes"):
        wheels = report.wheels
        for label, rows in report.assignment_outcomes.items():
            ui.button(f"{label} · {len(rows)}", on_click=lambda _, n=label, s=rows: _supports(data, n, s)).props("flat dense no-caps")
        if wheels and not report.filters.market_band:
            ui.button(f"Combined realised P&L of linked wheels · {money(report.linked_wheel_result.value, currency)}",
                      on_click=lambda: _supports(data, "Linked wheels · lifetime through observation", wheels)).props("flat no-caps")
    with ui.expansion("Trade statistics and contractual capital").classes("st-panel w-full"):
        ui.label("Strike exposure uses the original contractual requirement. Capital-days use elapsed calendar days.")
        for name, metric in metrics.items():
            with ui.row().classes("items-center"):
                ui.label(name)
                _metric_button(data, name, metric, currency)
    with ui.expansion("Reconcile booked and completed P&L").classes("w-full"):
        ui.label("From booked cash, subtract outside-cohort and uncountable cash, then add earlier cash of completed trades.")
        for name, pairs in report.ledger.items():
            ui.button(f"{name} · {money(report.amount(name), currency)} · {len(pairs)} allocations",
                      on_click=lambda _, n=name, p=pairs: _supports(data, n, (), p)).props("flat no-caps")
    with ui.expansion("Coverage and evidence limitations").classes("w-full"):
        for status in ("Ongoing", "Incomplete"):
            subset = tuple(row for row in report.observations if row.status == status)
            ui.button(f"{status} positions · {len(subset)}", on_click=lambda _, s=subset, n=status:
                      _supports(data, n, s)).props("flat dense no-caps")
        for account, coverage in report.coverage.items():
            ui.label(f"{data.accounts[account]} · {coverage.opened or 'Unknown opening date'} to "
                     f"{coverage.through or 'Unknown cutoff'} · {coverage.limitation}")
        for diagnostic in report.diagnostics:
            with ui.expansion(f"{diagnostic.day or 'Undated'} · {diagnostic.issue.status}").classes("w-full"):
                ui.label(diagnostic.issue.reason)
                for ref in diagnostic.issue.sources:
                    source_reference(ref)
        ui.label("Entry premium is observed on execution. Historical entry delta, IV, market price and distance from strike "
                 "remain unavailable. Archived Market Safety describes a prior session. Strategy confirmations describe retrospective attribution.")
        for review in data.management.review:
            ui.label(f"Strategy review · {review.reason} · {review.decision.id}")
        supported = {call.decision.id for call in data.management.covered_calls}
        for decision in data.management.store.covered_calls:
            if decision.closed <= data.as_of and decision.disposition == "confirmed" and decision.id not in supported:
                ui.label(f"Covered-call confirmation lacks matching evidence · {decision.instrument} · {decision.closed}")
        ui.link(f"Review inferred groupings ({len(data.management.candidates)})", "/strategies").classes("st-link")


async def insights_page():
    dark = True
    data = None
    dimension = "Entry DTE"
    period = DateRange()
    request = 0
    research_token = None

    def change_theme(value):
        nonlocal dark
        dark = value
        if data:
            show()

    view = await open_analytics(change_theme)
    if view is None:
        return

    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Trade Insights")
        with ui.element("div").classes("st-insight-filters"):
            underlying = ui.select({"all": "All underlyings"}, value="all", label="Underlying", with_input=True)
            scope = ui.select([*OPTION_TYPES, "All option orders", "Equities", "All strategies", "Wheels and verticals", "Wheel"],
                              value="Written puts", label="Strategy")
            preset = ui.select(REPORTING_PERIODS, value="all", label="Period")
            dte = ui.select({"all": "All durations", **{k: k for k in (*DTE_BANDS, "Unavailable")}}, value="all", label="Entry DTE")
        with ui.row().classes("st-controls w-full") as custom:
            first = ui.input("From date").props("type=date stack-label dense outlined")
            last = ui.input("To date").props("type=date stack-label dense outlined")
            ui.button("Apply dates", on_click=lambda: apply_dates()).props("no-caps")
        custom.set_visibility(False)
        with ui.expansion("More filters").classes("w-full"):
            with ui.element("div").classes("st-insight-filters"):
                account = ui.select({"all": "All accounts"}, value="all", label="Account")
                currency = ui.select([], label="Currency")
                side = ui.select(["Long", "Short", "Mixed"], label="Long or short", clearable=True)
                right = ui.select(["Put", "Call"], label="Put or call", clearable=True)
                outcome = ui.select([], label="Terminal outcome", clearable=True)
                band = ui.select(["All bands", *BANDS], value="All bands", label="Market Safety band")
        for control in (underlying, scope, preset, dte, account, currency, side, right, outcome, band):
            control.props("outlined dense options-dense")
        active = ui.label().classes("text-sm st-muted")
        feedback = ui.label().classes("st-attention st-insight-feedback").props('role="status"')
        body = ui.column().classes("w-full gap-3")

    def change_dimension(value):
        nonlocal dimension
        dimension = value
        show()

    def show():
        nonlocal dimension
        if not data:
            return
        written = scope.value == "Written puts"
        band.set_visibility(written)
        if not written:
            if dimension == DIMENSION:
                dimension = "Entry DTE"
            if band.value != "All bands":
                band.set_value("All bands")
        body.clear()
        key = None if account.value == "all" else account.value
        filters = Filters(currency.value or "", scope.value, period, key,
                          None if underlying.value == "all" else underlying.value, side.value,
                          right.value, None if dte.value == "all" else dte.value, outcome.value,
                          band.value if written and band.value != "All bands" else None)
        report = data.report(filters)
        active.set_text(" · ".join(str(v) for v in (data.accounts.get(key, "All accounts"), currency.value,
                        side.value, right.value, outcome.value, filters.market_band,
                        f"{period.start} – {period.end}" if period.start else "") if v))
        with body:
            if report.filter_unavailable:
                ui.label(f"{report.research_status}. The {band.value} filter is still selected.").props('role="status"')
                ui.link("Historical market research settings", "/settings")
                ui.button("Show all bands", on_click=lambda: band.set_value("All bands"))
                return
            if written and data.source.research.archive is None and data.source.research.path is not None:
                ui.label(report.research_status).classes("st-attention break-all").props('role="status"')
            _report(data, report, dark, dimension, change_dimension, dict(underlying.options))

    async def load(force=False):
        nonlocal data, request, research_token
        request += 1
        current = request
        cutoff = min(period.end or date.today(), date.today())
        if data is not None and data.as_of == cutoff and not force:
            feedback.set_text("")
            show()
            return
        data = None
        body.clear()
        feedback.set_text("Reading verified trade history…")
        try:
            token = await run.io_bound(research_revision, sources.user)
            loaded = await calculate(view, load_insights, ownership=True, as_of=cutoff)
        except (ValueError, OSError) as exc:
            if current == request:
                feedback.set_text(str(exc))
            return
        if current != request:
            return
        rows = (*loaded.options, *loaded.equities, *loaded.strategies)
        def options(control, choices, default):
            # An earlier cutoff can precede the first trade in the selected instrument.
            # Keep the requested scope so the resulting empty report is meaningful.
            if control.value is not None and control.value not in choices and control.value in control.options:
                if isinstance(choices, dict):
                    choices[control.value] = control.options[control.value]
                else:
                    choices.append(control.value)
            control.set_options(choices, value=control.value if control.value in choices else default)
        options(account, {"all": "All accounts", **loaded.accounts}, "all")
        currencies = sorted({r.currency for r in rows} | {d.currency for d in loaded.diagnostics if d.currency})
        options(currency, currencies, "USD" if "USD" in currencies else next(iter(currencies), None))
        options(underlying, {"all": "All underlyings", **dict(sorted({r.underlying:r.symbol for r in rows}.items(),
                                                                 key=lambda item: item[1]))}, "all")
        options(scope, list(dict.fromkeys([*OPTION_TYPES, "All option orders", "Equities", "All strategies", "Wheels and verticals", "Wheel",
                                           *(r.strategy for r in loaded.strategies)])), "Written puts")
        options(outcome, sorted({r.outcome for r in rows}), None)
        data = loaded
        research_token = token
        feedback.set_text("")
        show()

    async def apply_dates():
        nonlocal period
        try:
            period = DateRange(date.fromisoformat(first.value), date.fromisoformat(last.value))
        except (TypeError, ValueError):
            feedback.set_text("Enter both dates with From date on or before To date.")
            return
        await load()

    async def select_period(e):
        nonlocal period
        custom.set_visibility(e.value == "custom")
        if e.value != "custom":
            period = DateRange.for_preset(e.value, date.today())
            await load()

    preset.on_value_change(select_period)
    async def refresh_research():
        if data and await run.io_bound(research_revision, sources.user) != research_token:
            await load(force=True)

    for control in (underlying, scope, dte, account, currency, side, right, outcome, band):
        control.on_value_change(lambda _: show())
    ui.timer(0, load, once=True)
    ui.timer(4, refresh_research)

