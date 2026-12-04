"""Historical Risk views within the standard SonicTrade workspace."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from nicegui import ui

from ui.activity_controls import chart_options, investor_table, money, panel, quantity_amount, table_columns

if TYPE_CHECKING:
    from engine.risk_assignment import AssignmentFollowThrough
    from engine.risk_behaviour import BehaviourReport
    from engine.risk_performance import RiskIntelligence
    from engine.risk_tail import TailAudit


ASSIGNMENT_INCOME_LIMIT = "Dividend and distribution payments are excluded because they are not allocated to individual assignments."


def _day(value: date | None, empty: str = "Unavailable") -> str:
    return value.strftime("%d %b %Y") if value else empty


def _percent(value) -> str:
    return "—" if value is None else f"{value:.1%}"


def _per_thousand(value, currency: str) -> str:
    return "—" if value is None else f"{currency} {value:,.2f}"


def _note(text: str, *, attention: bool = False) -> None:
    ui.label(text).classes(f"text-sm {'st-attention' if attention else 'st-muted'}")


def _stat(label: str, value: str, detail: str) -> None:
    with ui.card().classes("st-panel st-kpi"):
        ui.label(label).classes("st-kpi-label")
        ui.label(value).classes("st-value st-number")
        _note(detail)


def _detail(label: str, value: str) -> None:
    with ui.element("div").classes("st-stat-row"):
        ui.label(label)
        ui.label(value).classes("st-number min-w-0 break-words")


def _select(choices, value, label: str, *, searchable: bool = False):
    return ui.select(choices, value=value, label=label, with_input=searchable).props(
        "dense outlined options-dense"
    ).classes("w-full")


def _chart_settings(dark: bool, currency: str, x_type: str, *, labels=None, legend=False) -> dict:
    options = chart_options(dark, currency, x_type, labels=labels, legend=legend)
    options["useUTC"] = True
    options["tooltip"]["renderMode"] = "richText"
    return options


def _chart(options: dict, label: str):
    return ui.echart(options).classes("st-chart").props(f'aria-label="{label}"')


def _colours(dark: bool) -> tuple[str, str]:
    return ("#27aee4", "#ed9b42") if dark else ("#0076a8", "#a65900")


def _coverage(report: TailAudit) -> None:
    _note(f"{report.open_count} ongoing · {report.incomplete_count} incomplete · "
          f"{report.diagnostic_count} option evidence diagnostics")
    if report.partial:
        _note("Statement coverage or unresolved option evidence limits this sample.", attention=True)
    if report.coverage:
        with ui.expansion("Account coverage").classes("w-full"):
            for index, row in enumerate(report.coverage, 1):
                label = f"Account {index}" if row.closed is None else f"Account {index} · Closed {_day(row.closed)}"
                _detail(label, f"{_day(row.opened)} to {_day(row.through)}")


def show_tail(report: TailAudit, dark: bool) -> None:
    currency = report.currency
    with ui.element("div").classes("st-grid st-kpis"):
        _stat("Net option cash", money(report.net_pnl, currency),
              f"{report.completed} completed · {report.wins} wins · {report.losses} losses · {report.breakeven} flat")
        ratio = "—" if report.loss_to_median_win is None else f"{report.loss_to_median_win:.1f}×"
        _stat("Largest loss ÷ median winner", ratio, f"Median winner {money(report.median_win, currency)}")
        _stat("Gross losses from up to 3 worst orders", _percent(report.top_three_loss_share),
              f"Gross losses {money(report.gross_loss, currency)}")

    if not report.completed:
        ui.label("No completed, reconciled option orders in this selection.").props('role="status"')
        _coverage(report)
        return

    with ui.element("div").classes("st-grid"):
        with panel("Cumulative completed option cash"):
            if report.daily:
                first = report.daily[0].day - timedelta(days=1)
                values = [[first.isoformat(), 0], *[
                    [row.day.isoformat(), float(row.cumulative_pnl)] for row in report.daily
                ]]
                chart = _chart_settings(dark, currency, "time")
                chart["series"] = [{
                    "type": "line", "name": "Completed cash", "data": values, "step": "end", "symbol": "none",
                    "lineStyle": {"color": _colours(dark)[0], "width": 2},
                }]
                _chart(chart, "Cumulative net cash from completed option orders")
            _note("Each completed order contributes its lifetime option cash on its final close date.")
        with panel("Omit one underlying"):
            rows = sorted(report.underlyings, key=lambda item: (-abs(item.net_pnl), item.symbol))
            if rows:
                labels = {i: f"{row.symbol} · {row.count} orders · {money(row.net_pnl, currency)}"
                          for i, row in enumerate(rows)}
                chosen = _select(labels, 0, "Underlying to omit", searchable=True)
                details = ui.column().classes("w-full gap-2")

                def show_remainder() -> None:
                    row = rows[chosen.value]
                    details.clear()
                    with details:
                        _detail("Omitted net", money(row.net_pnl, currency))
                        _detail(f"Net of {row.remaining_count} retained orders", money(row.remaining_pnl, currency))

                chosen.on_value_change(lambda _: show_remainder())
                show_remainder()
            else:
                _note("No underlying identities are available for this selection.")
            _note("The comparison removes booked cash from the observed sample.")

    if report.worst_orders:
        with panel("Largest losing orders"):
            investor_table(table_columns(("symbol", "Underlying", "left"), ("day", "Final close", "left"),
                                         ("net", "Net option cash", "right")), [
                {"id": index, "symbol": row.symbol, "day": row.day.isoformat(), "display_day": _day(row.day),
                 "net": float(row.pnl), "display_net": money(row.pnl, currency)}
                for index, row in enumerate(report.worst_orders)
            ])
    _coverage(report)
    _note("Option cash includes recorded proceeds and direct costs. Share outcomes after assignment sit outside this view. "
          "All option orders can include individual spread legs.")


def show_drawdown(report: RiskIntelligence, dark: bool) -> None:
    currency = report.tail.currency
    if not report.episodes:
        _note("No declines on the completed-order curve." if report.tail.completed
              else "No completed option orders in this selection.")
        _coverage(report.tail)
        return
    worst = report.episodes[0]
    with ui.element("div").classes("st-grid st-kpis"):
        _stat("Deepest drawdown", money(worst.depth, currency), f"Trough {_day(worst.trough_day)}")
        open_episodes = sum(row.recovery_day is None for row in report.episodes)
        _stat("Drawdown episodes", str(len(report.episodes)), f"{open_episodes} unrecovered")
        _stat("Deepest episode recovery", _day(worst.recovery_day, "Unrecovered"),
              f"Peak {_day(worst.peak_day, 'at cohort start')}")

    first = report.drawdown[0].day - timedelta(days=1)
    end = report.drawdown[-1].day
    with ui.element("div").classes("st-grid"):
        with panel("Distance below the prior high"):
            colour = _colours(dark)[1]
            chart = _chart_settings(dark, currency, "time")
            chart["yAxis"]["max"] = 0
            chart["series"] = [{
                "type": "line", "name": "Below prior high", "step": "end", "symbol": "none",
                "data": [[first.isoformat(), 0], *[
                    [row.day.isoformat(), -float(row.drawdown)] for row in report.drawdown
                ]],
                "lineStyle": {"color": colour, "width": 2}, "areaStyle": {"color": colour, "opacity": .15},
                "markArea": {"silent": True, "itemStyle": {"color": _colours(dark)[0], "opacity": .14}, "data": []},
            }]
            trend = _chart(chart, "Distance below prior high on the completed-order cash curve")
        with panel("Inside an episode"):
            choices = {i: f"{_day(row.trough_day)} · {money(row.depth, currency)}"
                       for i, row in enumerate(report.episodes)}
            selected = _select(choices, 0, "Episode by trough date", searchable=True)
            details = ui.column().classes("w-full gap-2")

            def show_episode() -> None:
                row = report.episodes[selected.value]
                details.clear()
                with details:
                    _detail("Peak to trough", f"{_day(row.peak_day, 'Cohort start')} → {_day(row.trough_day)}")
                    _detail("Back at prior high", _day(row.recovery_day, "Unrecovered"))
                    _detail("Orders from peak to trough", f"{row.count} · {row.wins} wins · "
                            f"{row.losses} losses · {row.breakeven} flat")
                    if row.contributors:
                        with ui.expansion("Underlying contributions").classes("w-full"):
                            for item in sorted(row.contributors, key=lambda contributor: contributor.net_pnl):
                                _detail(f"{item.symbol} · {item.count} orders", money(item.net_pnl, currency))
                trend.options["series"][0]["markArea"]["data"] = [[
                    {"xAxis": (row.peak_day or first).isoformat()}, {"xAxis": (row.recovery_day or end).isoformat()},
                ]]
                trend.update()

            selected.on_value_change(lambda _: show_episode())
            show_episode()
    _coverage(report.tail)
    _note("The curve groups lifetime option cash on the final close date. Open positions and broker account balances are outside it.")


def show_severity(report: RiskIntelligence, dark: bool) -> None:
    currency, size = report.tail.currency, report.severity
    if size is None:
        _note("Select Written puts to compare losses against opening gross strike cash.")
        return
    if not size.orders:
        _note("No completed written puts with verified opening strike cash in this selection.")
        _coverage(report.tail)
        return
    cash = size.cash_worst[0] if size.cash_worst else None
    severity = size.normalized_worst[0] if size.normalized_worst else None
    with ui.element("div").classes("st-grid st-kpis"):
        _stat("Largest cash loss", money(cash.pnl, currency) if cash else "—",
              f"Severity rank {cash.normalized_loss_rank}" if cash else "No losing orders")
        _stat("Worst loss per 1,000 opening strike cash", _per_thousand(severity.pnl_per_1k if severity else None, currency),
              f"Cash-loss rank {severity.cash_loss_rank}" if severity else "No losing orders")
        _stat("Eligible completed orders", str(size.eligible_count),
              f"Median opening strike cash {money(size.median_initial_strike, currency)}")

    with ui.element("div").classes("st-grid"):
        with panel("Opening size and realised severity"):
            _note(f"Each point is one completed put. Vertical axis is net {currency} per 1,000 opening strike cash.")
            chart = _chart_settings(dark, currency, "value", legend=True)
            chart["xAxis"].update({
                "name": f"Opening strike cash ({currency})", "nameLocation": "middle", "nameGap": 24,
                "nameTextStyle": {"color": chart["xAxis"]["axisLabel"]["color"]},
            })
            chart["grid"]["bottom"] = 63
            chart["tooltip"].update({"trigger": "item"})
            chart["tooltip"].pop(":valueFormatter", None)
            gain, loss = _colours(dark)
            chart["series"] = []
            for label, colour, symbol, sign in (("Wins", gain, "circle", 1), ("Losses", loss, "triangle", -1),
                                               ("Flat", "#7890aa", "diamond", 0)):
                points = [[float(row.initial_strike), float(row.pnl_per_1k)] for row in size.orders
                          if (row.pnl > 0) - (row.pnl < 0) == sign]
                if points:
                    chart["series"].append({"name": label, "type": "scatter", "symbol": symbol, "symbolSize": 8,
                                            "itemStyle": {"color": colour}, "data": points})
            _chart(chart, "Opening strike cash versus realised option cash per 1,000")
        with panel("Compare the loss rankings"):
            selected = _select({"cash": "Cash loss", "strike": "Loss per 1,000 strike cash"}, "cash", "Rank losing orders by")
            details = ui.column().classes("w-full gap-2")

            def show_ranking() -> None:
                rows = size.cash_worst if selected.value == "cash" else size.normalized_worst
                details.clear()
                with details:
                    if not rows:
                        _note("No losing orders in the eligible sample.")
                    for row in rows[:5]:
                        _detail(f"{row.symbol} · {_day(row.day)}", money(row.pnl, currency))
                        _note(f"{_per_thousand(row.pnl_per_1k, currency)} per 1,000 · opening strike "
                              f"{money(row.initial_strike, currency)} · ranks {row.cash_loss_rank} cash, "
                              f"{row.normalized_loss_rank} severity")

            selected.on_value_change(lambda _: show_ranking())
            show_ranking()

    with panel("Results by opening size"):
        _note("Pooled results weight each order by its gross opening strike cash.")
        investor_table(table_columns(("size", "Opening strike cash", "left"), ("orders", "Orders", "right"),
                                     ("losses", "Losses", "right"), ("median", "Median net / 1,000", "right"),
                                     ("pooled", "Pooled net / 1,000", "right")), [
            {"id": i, "size": row.label, "orders": row.count, "losses": row.losses,
             "median": float(row.median_pnl_per_1k) if row.median_pnl_per_1k is not None else None,
             "pooled": float(row.weighted_pnl_per_1k) if row.weighted_pnl_per_1k is not None else None,
             "display_median": _per_thousand(row.median_pnl_per_1k, currency),
             "display_pooled": _per_thousand(row.weighted_pnl_per_1k, currency)}
            for i, row in enumerate(size.cohorts) if row.count
        ])
    _note(f"{size.excluded_count} completed orders excluded, including {size.excluded_loss_count} losses. "
          "Gross strike cash measures size before premiums and margin. This comparison reflects the orders selected.")
    _coverage(report.tail)


def show_assignment(report: AssignmentFollowThrough, dark: bool) -> None:
    currency = report.currency
    with ui.element("div").classes("st-grid st-kpis"):
        _stat("Completed stock lineages", str(report.completed), f"{report.ongoing} ongoing · {report.incomplete} incomplete")
        _stat("Completed combined trading P&L", money(report.completed_totals.combined, currency),
              f"{report.positive_put_negative_combined} had positive put cash and a combined loss")
        _stat("Assigned put orders", str(report.assigned_orders), f"{report.unlinked_orders} without an established stock link")
    _note(ASSIGNMENT_INCOME_LIMIT)
    if not report.lineages:
        _note("No verified assignment-linked stock lineages in this currency in this selection.")
        return

    rows = sorted(report.lineages, key=lambda row: (row.status != "Completed", row.cash.combined or 0,
                                                   row.assignment_day or date.min, row.symbol))
    with ui.element("div").classes("st-grid"):
        with panel("Put cash and stock outcome"):
            if report.completed:
                totals = report.completed_totals
                labels = ("Put", "Stock", "Call-away", "Linked calls", "Combined")
                values = (totals.put, totals.equity, totals.call_away, totals.confirmed_calls, totals.combined)
                chart = _chart_settings(dark, currency, "value")
                chart["yAxis"].update({"type": "category", "data": labels, "inverse": True})
                chart["xAxis"]["splitLine"] = chart["yAxis"].pop("splitLine")
                gain, loss = _colours(dark)
                chart["series"] = [{
                    "type": "bar", "name": "Completed cash", "barMaxWidth": 18,
                    "data": [{"value": float(value) if value is not None else None,
                              "itemStyle": {"color": loss if value is not None and value < 0 else gain}}
                             for value in values],
                }]
                _chart(chart, "Cash components of completed assignment-linked stock lineages")
                for label, value in zip(labels, values):
                    _detail(label, money(value, currency))
            else:
                _note("No linked lineages have a verified completed result in this selection.")
        with panel("Inspect a delivery lineage"):
            choices = {i: f"{row.symbol} · {_day(row.assignment_day)} · {row.status}" for i, row in enumerate(rows)}
            selected = _select(choices, 0, "Assignment lineage", searchable=True)
            details = ui.column().classes("w-full gap-2")

            def show_lineage() -> None:
                row = rows[selected.value]
                details.clear()
                with details:
                    _detail(row.status, row.exit_route)
                    _detail("Assignment to observed date", f"{_day(row.assignment_day)} → {_day(row.through)}")
                    _detail("Original / remaining shares",
                            f"{quantity_amount(row.original_shares)} / {quantity_amount(row.remaining_shares)}")
                    _detail("Allocated put P&L", money(row.cash.put, currency))
                    _detail("Realised stock P&L", money(row.cash.equity, currency))
                    _detail("Call-away P&L", money(row.cash.call_away, currency))
                    _detail("Confirmed call P&L", money(row.cash.confirmed_calls, currency))
                    if row.status == "Ongoing":
                        _detail("Cash booked to date", money(row.cash.booked, currency))
                    else:
                        _detail("Completed combined P&L", money(row.cash.combined, currency))
                    for issue in row.issues:
                        _note(issue, attention=True)

            selected.on_value_change(lambda _: show_lineage())
            show_lineage()

    if report.ongoing_booked is not None:
        _note(f"Ongoing lineages booked {money(report.ongoing_booked, currency)} to date and still hold stock.")
    _note(f"{report.incomplete_orders} incomplete put orders · {report.partially_linked_orders} partially linked · "
          f"{report.ambiguous_deliveries} overlapping deliveries excluded.", attention=report.partial)
    _note("Several put orders can contribute to one stock lineage. Open stock is unvalued. Call cash requires verified "
          "delivery or a saved confirmation.")


def _behaviour_orders(report: BehaviourReport, windows, labels) -> None:
    currency = report.currency
    period = _select(labels, "Earlier", "Opening window")
    group = _select([*report.pattern.groups, "Context unavailable"], report.pattern.groups[0], "Comparison group")
    detail = ui.column().classes("w-full gap-2")

    def show_orders() -> None:
        active = windows[period.value == "Later"]
        candidates = active.unknown if group.value == "Context unavailable" else tuple(
            row for row in active.orders if row.band == group.value
        )
        rows = sorted(candidates, key=lambda row: (row.pnl is None, row.pnl or 0, row.started))
        detail.clear()
        with detail:
            if not rows:
                _note("No supporting orders in this selection.")
                return
            choices = {i: f"{row.symbol} · {_day(row.started)} · {money(row.pnl, currency)}" for i, row in enumerate(rows)}
            selected = _select(choices, 0, "Opening order", searchable=True)
            fields = ui.column().classes("w-full gap-2")

            def show_order() -> None:
                row = rows[selected.value]
                fields.clear()
                with fields:
                    _detail("Opening evidence", row.opening_reference)
                    _detail("Entry context date", _day(row.reference_day))
                    measurement = money(row.observed, currency) if report.pattern_key == "overlap" else _percent(row.observed)
                    _detail("Observed entry context", measurement)
                    _detail("Opening strike cash", money(row.strike_cash, currency))
                    _detail("Completed option cash", money(row.pnl, currency))
                    _detail("Final close / follow-up cutoff", f"{_day(row.closed)} / {_day(row.deadline)}")
                    for reason in (row.reason, row.outcome_reason):
                        if reason:
                            _note(reason)

            selected.on_value_change(lambda _: show_order())
            show_order()

    period.on_value_change(lambda _: show_orders())
    group.on_value_change(lambda _: show_orders())
    show_orders()


def show_behaviour(report: BehaviourReport, dark: bool) -> None:
    currency = report.currency
    names = {row.underlying: row.symbol for row in reversed(report.orders)}
    busiest = report.busiest_underlying()
    choices = {"all": "All underlyings", "shared": f"Shared across windows ({len(report.shared_underlyings())})",
               "common": "Both groups within each window"}
    if busiest is not None:
        choices["omit"] = f"Omit busiest ({names[busiest]})"
    choices.update({f"underlying:{key}": name for key, name in sorted(names.items(), key=lambda item: item[1])})
    with panel(report.pattern.label):
        ui.label(report.pattern.definition)
        _note(report.pattern.timing)
        sensitivity = _select(choices, "all", "Underlying sensitivity", searchable=True)

    result = ui.column().classes("w-full min-w-0 gap-3")
    labels = {"Earlier": f"Earlier · before {_day(report.split)}", "Later": f"Later · from {_day(report.split)}"}

    def show_comparison() -> None:
        choice = sensitivity.value
        selected = choice.removeprefix("underlying:") if choice.startswith("underlying:") else None
        windows = report.windows(selected, shared_only=choice == "shared", omit_busiest=choice == "omit",
                                 common_groups=choice == "common")
        result.clear()
        with result:
            compared = sum(len(group.closed) for window in windows for group in window.groups)
            with ui.element("div").classes("st-grid st-kpis"):
                _stat("Compared completed orders", str(compared),
                      f"{sum(len(window.orders) for window in windows)} written put orders observed")
                _stat("Entry context unavailable", str(sum(len(window.unknown) for window in windows)),
                      "Outside both comparison groups")
                _stat("Outcome unavailable", str(sum(window.without_outcome for window in windows)),
                      "Each window uses its own follow-up")
            with ui.element("div").classes("st-grid"):
                with panel("Gross loss per 1,000 opening strike cash"):
                    _note(f"Amounts in {currency}. The denominator includes opening strike cash on gains and losses.")
                    if any(group.gross_loss_per_1000 is not None for window in windows for group in window.groups):
                        chart = _chart_settings(dark, currency, "category", labels=[w.label for w in windows], legend=True)
                        chart["yAxis"]["min"] = 0
                        chart["series"] = [
                            {"type": "bar", "name": name, "barMaxWidth": 35, "itemStyle": {"color": colour},
                             "data": [float(amount) if (amount := window.groups[i].gross_loss_per_1000) is not None
                                      else None for window in windows]}
                            for i, (name, colour) in enumerate(zip(report.pattern.groups, _colours(dark)))
                        ]
                        _chart(chart, "Gross loss per 1,000 opening strike cash by historical window and behaviour")
                    else:
                        _note("No comparable completed orders with verified strike cash in this selection.")
                with panel("Supporting orders"):
                    _behaviour_orders(report, windows, labels)

            for window in windows:
                with panel(labels[window.label]):
                    investor_table(table_columns(("group", "Comparison group", "left"),
                                                 ("closed", "Completed / observed", "right"),
                                                 ("losses", "Losing closes", "right"),
                                                 ("median", "Median / worst loss", "right"),
                                                 ("gross", "Gross loss / 1,000", "right"),
                                                 ("net", "Pooled net / 1,000", "right"),
                                                 ("dte", "Median DTE / strike sample", "right")), [
                        {"id": i, "group": group.label, "closed": len(group.closed),
                         "display_closed": f"{len(group.closed)} / {group.opened}", "losses": group.losses,
                         "display_losses": f"{group.losses} · {_percent(group.loss_fraction)}",
                         "median": float(group.median_loss) if group.median_loss is not None else None,
                         "display_median": f"{money(group.median_loss, currency)} / {money(group.worst_loss, currency)}",
                         "gross": float(group.gross_loss_per_1000) if group.gross_loss_per_1000 is not None else None,
                         "display_gross": _per_thousand(group.gross_loss_per_1000, currency),
                         "net": float(group.pooled_per_1000) if group.pooled_per_1000 is not None else None,
                         "display_net": _per_thousand(group.pooled_per_1000, currency),
                         "dte": float(group.median_dte) if group.median_dte is not None else None,
                         "display_dte": f"{group.median_dte:g} / {group.pooled_count}" if group.median_dte is not None
                         else f"— / {group.pooled_count}"}
                        for i, group in enumerate(window.groups)
                    ], pagination=0)
            _note(f"Outcome comparison requires contract expiry and final close within verified follow-up. "
                  f"Analysis cutoff {_day(report.cutoff)}. Context and outcome exclusions can overlap.")
            _note(report.pattern.limitations)
            _note("These historical comparisons describe observed written puts. Repeated trades can share market exposure.")

    sensitivity.on_value_change(lambda _: show_comparison())
    show_comparison()
