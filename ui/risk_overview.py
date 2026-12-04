"""Plain-English observations from the existing historical Risk reports."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nicegui import ui

from ui.activity_controls import money, panel
from ui.risk_history import ASSIGNMENT_INCOME_LIMIT

if TYPE_CHECKING:
    from engine.risk_assignment import AssignmentFollowThrough
    from engine.risk_performance import RiskIntelligence
    from engine.risk_tail import TailAudit
    from engine.risk_workspace import RiskOverview


def _note(text: str) -> None:
    ui.label(text).classes("st-muted text-sm")


def _read_more(label, on_click) -> None:
    ui.button(label, on_click=on_click).props("flat no-caps").classes("st-link self-start mt-auto")


def _losses(tail: TailAudit) -> None:
    if not tail.completed:
        ui.label("There are no completed written put orders with verified results in this selection.")
    else:
        currency = tail.currency
        if tail.worst_loss is not None:
            largest = f"The largest loss was {money(abs(tail.worst_loss), currency)}"
            if tail.median_win is not None:
                largest += f", compared with {money(tail.median_win, currency)} in the middle of the winning results"
            ui.label(f"{largest}.")
            if len(tail.worst_orders) < tail.losses:
                ui.label(f"The three largest losses made up {tail.top_three_loss_share:.1%} of losses before gains.")
        orders = "order" if tail.completed == 1 else "orders"
        ui.label(f"Of {tail.completed:,} completed {orders}, {tail.wins:,} made money, {tail.losses:,} lost money "
                 f"and {tail.breakeven:,} broke even.")
        leading = tail.underlyings[0]
        if tail.net_pnl > 0 and leading.remaining_pnl is not None and leading.remaining_pnl <= 0:
            ui.label(f"The recorded total was {money(tail.net_pnl, currency)}. Removing the {leading.count:,} orders "
                     f"on {leading.symbol} leaves {money(leading.remaining_pnl, currency)} in this sample.")
    _note("Win counts can hide the size of losses. The figures cover completed option trades and exclude what "
          "happened to shares after assignment.")


def _drawdown(performance: RiskIntelligence) -> None:
    if performance.episodes:
        episode = performance.episodes[0]
        depth = money(episode.depth, performance.tail.currency)
        baseline = "its previous high" if episode.peak_day else "its starting level"
        ui.label(f"The running result from completed puts fell as much as {depth} from {baseline}, "
                 f"reaching its low on {episode.trough_day:%d %b %Y}.")
        recovery = (f"It returned to that level on {episode.recovery_day:%d %b %Y}." if episode.recovery_day
                    else "It was still below that level at the statement cutoff.")
        ui.label(f"During that decline, {episode.losses:,} out of {episode.count:,} completed orders lost money. {recovery}")
    elif performance.tail.completed:
        ui.label("The end-of-day running result from completed puts never fell below its previous high in this selection.")
    else:
        ui.label("There are no verified completed put results to trace over time.")
    _note("This shows losing stretches that the final total can hide. It uses results on the date each order "
          "finished and excludes open positions and changes in the account balance.")


def _sizing(performance: RiskIntelligence) -> None:
    currency, size = performance.tail.currency, performance.severity
    if size is None or not size.eligible_count:
        ui.label("There are no completed puts with verified opening strike cash to compare by size.")
    else:
        if size.cash_worst:
            cash, relative = size.cash_worst[0], size.normalized_worst[0]
            largest = money(abs(cash.pnl), currency)
            rate = money(abs(relative.pnl_per_1k), currency)
            ui.label(f"The largest cash loss was {largest} on {cash.symbol}. The largest loss per {currency} 1,000 "
                     f"of opening strike cash was {rate} on {relative.symbol}.")
        else:
            ui.label("There were no losses among the completed puts with verified opening strike cash.")
        ui.label(f"{size.eligible_count:,} of {performance.tail.completed:,} completed orders had a verified "
                 "opening size.")
        if size.excluded_loss_count:
            _note(f"Orders left out for missing opening size included {size.excluded_loss_count:,} losses.")
    _note("This compares losses against the cash needed to buy the shares at the strike. That starting amount "
          "excludes premiums, broker margin and offsets.")


def _assignment(report: AssignmentFollowThrough) -> None:
    if report.completed:
        combined = money(report.completed_totals.combined, report.currency)
        ui.label(f"Of the completed assignments, {report.positive_put_negative_combined:,} out of {report.completed:,} "
                 "brought in put cash and ended in a combined trading loss.")
        ui.label(f"Completed cases totalled {combined} after stock exits and any verified call results.")
    else:
        ui.label("There are no verified completed outcomes for assigned shares in this selection.")
    if report.assigned_orders:
        orders = "order" if report.assigned_orders == 1 else "orders"
        ui.label(f"Assignment occurred on {report.assigned_orders:,} put {orders}. Stock is still held in "
                 f"{report.ongoing:,} linked cases. Orders without a verified stock link totalled {report.unlinked_orders:,}.")
    _note("The stock exit can change the outcome of a put that earned a premium. Shares still held have no "
          "completed result.")
    if report.partial:
        _note("Gaps in statements or unresolved assignment records may limit these figures.")
    _note(ASSIGNMENT_INCOME_LIMIT)


def _behaviour(windows, split, currency, group_names) -> None:
    for window, period in zip(windows, (f"Before {split:%d %b %Y}", f"From {split:%d %b %Y}")):
        first, second = window.groups
        with ui.column().classes("w-full gap-1"):
            with ui.element("h3"):
                ui.label(period)
            if first.gross_loss_per_1000 is None or second.gross_loss_per_1000 is None:
                ui.label("A comparison needs verified completed orders in both groups.")
                evidence = (f"Orders with verified outcomes and sizes totalled {first.pooled_count:,} in the "
                            f"{group_names[0].lower()} group and {second.pooled_count:,} in the "
                            f"{group_names[1].lower()} group.")
            else:
                amounts = tuple(money(group.gross_loss_per_1000, currency) for group in window.groups)
                if amounts[0] == amounts[1]:
                    ui.label("Losses relative to opening size were about the same in both groups.")
                else:
                    higher = group_names[0] if first.gross_loss_per_1000 > second.gross_loss_per_1000 else group_names[1]
                    ui.label(f"Losses relative to opening size were higher in the {higher.lower()} group.")
                counts = tuple(f"{group.pooled_count:,} {'order' if group.pooled_count == 1 else 'orders'}"
                               for group in window.groups)
                evidence = (f"{group_names[0]} ({amounts[0]} across {counts[0]}) and "
                            f"{group_names[1]} ({amounts[1]} across {counts[1]}).")
            ui.label(evidence).classes("text-sm")
    _note(f"Losses are added without subtracting gains, per {currency} 1,000 of opening strike cash. An order’s "
          "expiry and final close must fall within verified follow-up. Differences may reflect the stocks, "
          "contracts or dates traded.")


def show_overview(report: RiskOverview, open_research) -> None:
    performance = report.performance
    tail = performance.tail
    with ui.element("h2"):
        ui.label("Risk overview")
    ui.label(f"Written puts in {tail.currency} from the active broker source, through {tail.as_of:%d %b %Y}.")
    if tail.open_count or tail.incomplete_count:
        _note(f"Completed put results exclude {tail.open_count:,} ongoing and {tail.incomplete_count:,} incomplete "
              "orders.")
    if tail.partial:
        _note("Gaps in statements or unresolved option records may limit this history.")

    with ui.element("div").classes("st-grid"):
        with panel("How large were the losses?"):
            _losses(tail)
            _read_more("Review option gains and losses", lambda: open_research("tail"))
        with panel("How far did the result fall?"):
            _drawdown(performance)
            _read_more("Review drawdown episodes", lambda: open_research("drawdown"))
        with panel("How large were losses for the size of the trade?"):
            _sizing(performance)
            _read_more("Review size and severity", lambda: open_research("sizing"))
        with panel("What happened after assignment?"):
            _assignment(report.assignments)
            _read_more("Review assignment follow-through", lambda: open_research("assignments"))
        with panel("What happened when you added puts on the same stock?"):
            _note("The comparison checks for existing puts on the same stock, in the selected currency and the "
                  "same account, at the previous day’s close.")
            _behaviour(report.overlap, report.split, tail.currency, ("Existing puts", "No existing puts"))
            _read_more("Review existing put exposure", lambda: open_research("behaviour", "overlap"))
        with panel("How did results differ by opening premium?"):
            _note("The comparison uses net premium at the first recorded fill time as a share of the cash needed to "
                  "buy the shares at the strike. Market quotes before the fill are outside this comparison.")
            _behaviour(report.credit, report.split, tail.currency, tuple(group.label for group in report.credit[0].groups))
            _read_more("Review opening premium comparison", lambda: open_research("behaviour", "credit"))
