"""At-a-glance observations from the existing historical Risk reports."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from nicegui import ui
from ui.activity_controls import money

if TYPE_CHECKING:
    from engine.risk_assignment import AssignmentFollowThrough
    from engine.risk_performance import RiskIntelligence
    from engine.risk_tail import TailAudit
    from engine.risk_workspace import RiskOverview


_RESEARCH_LINKS = (
    ("Option gains and losses", "Largest losses and results by stock", ("tail",)),
    ("Drawdown episodes", "Depth, dates and recovery", ("drawdown",)),
    ("Size and severity", "Losses relative to opening strike cash", ("sizing",)),
    ("Assignment follow-through", "Put, stock and call results", ("assignments",)),
    ("Existing put exposure", "Adding puts on the same stock", ("behaviour", "overlap")),
    ("Opening premium comparison", "Losses by premium relative to strike cash", ("behaviour", "credit")),
)


def _metric(label: str, value: str | None, detail: str, *, featured: bool = False) -> None:
    classes = "st-risk-metric st-risk-metric-featured" if featured else "st-risk-metric"
    with ui.element("div").classes(classes):
        ui.label(label).classes("st-kpi-label")
        if value is None:
            ui.label("Unavailable").classes("st-risk-metric-unavailable")
        else:
            ui.label(value).classes("st-risk-metric-value st-number")
        ui.label(detail).classes("st-risk-detail")


def _headline_metrics(performance: RiskIntelligence) -> None:
    tail = performance.tail
    ratio = tail.loss_to_median_win
    ratio_text = None if ratio is None else "<1×" if ratio < 1 else f"{ratio:,.1f}×"
    episode = performance.episodes[0] if performance.episodes else None
    drawdown = money(episode.depth if episode else 0, tail.currency) if tail.completed else None
    with ui.element("div").classes("st-risk-metrics"):
        _metric("Largest loss vs. typical win", ratio_text, "Typical win is the median winner", featured=True)
        _metric("Net put result", money(tail.net_pnl, tail.currency) if tail.net_pnl is not None else None,
                "Completed option orders")
        _metric("Verified completed puts", f"{tail.completed:,}",
                f"{tail.wins:,} won · {tail.losses:,} lost · {tail.breakeven:,} broke even"
                if tail.completed else "No verified results")
        _metric("Deepest drawdown", drawdown, f"Lowest on {episode.trough_day:%d %b %Y}" if episode
                else "End-of-day completed put results")


def _lesson(title: str, detail: str, *, featured: bool = False) -> None:
    classes = "st-risk-lesson st-risk-lesson-featured" if featured else "st-risk-lesson"
    with ui.element("article").classes(classes):
        with ui.element("h3"):
            ui.label(title)
        ui.label(detail).classes("st-risk-detail")


def _loss_lesson(tail: TailAudit) -> None:
    ratio = tail.loss_to_median_win
    if ratio is not None:
        if ratio < 1:
            title = "Your largest losing trade was smaller than a typical win."
        else:
            rounded = round(ratio)
            typical = "typical winning trade" if rounded == 1 else "typical winning trades"
            about = "" if ratio == rounded else "about "
            title = f"Your largest losing trade wiped out the equivalent of {about}{rounded:,} {typical}."
        detail = (f"Largest loss {money(abs(tail.worst_loss), tail.currency)} · "
                  f"Median win {money(tail.median_win, tail.currency)}")
    elif tail.worst_loss is not None:
        title = "There were no winning puts to compare with the largest loss."
        detail = f"Largest loss {money(abs(tail.worst_loss), tail.currency)}."
    elif tail.completed:
        title = "None of the verified completed puts lost money."
        detail = "This covers option results through the selected statement cutoff."
    else:
        title = "No verified completed put results in this selection."
        detail = "A loss-to-win comparison needs both a completed loss and a completed win."
    _lesson(title, detail, featured=True)


def _drawdown_lesson(performance: RiskIntelligence) -> None:
    if performance.episodes:
        episode = performance.episodes[0]
        title = (f"The deepest drawdown recovered on {episode.recovery_day:%d %b %Y}."
                 if episode.recovery_day else "The deepest drawdown was still unrecovered at the cutoff.")
        detail = f"{episode.losses:,} of {episode.count:,} orders completed during that decline lost money."
    elif performance.tail.completed:
        title = "Completed put results had no end-of-day drawdown."
        detail = "Drawdown tracks the running result when each order finishes."
    else:
        title = "Drawdown is unavailable for this selection."
        detail = "It needs verified completed put results over time."
    _lesson(title, detail)


def _assignment_lesson(report: AssignmentFollowThrough) -> None:
    if report.completed:
        title = (f"{report.positive_put_negative_combined:,} of {report.completed:,} completed assignments "
                 "earned put premium and still ended in a trading loss.")
        detail = (f"Combined trading result {money(report.completed_totals.combined, report.currency)} "
                  "after stock exits and verified calls. Dividends and distributions excluded.")
    else:
        title = "No verified completed assignment outcomes in this selection."
        detail = (f"{report.ongoing:,} linked cases still hold shares." if report.ongoing
                  else "A completed outcome needs a verified exit from the assigned shares.")
    if report.partial:
        detail += " Gaps or unresolved links limit the assignment sample."
    _lesson(title, detail)


def show_overview(report: RiskOverview, open_research) -> None:
    tail = report.performance.tail
    with ui.element("div").classes("st-risk-overview"):
        with ui.element("div").classes("st-risk-overview-intro"):
            ui.label(f"Written puts · {tail.currency} · Through {tail.as_of:%d %b %Y}").classes("st-muted")
            if tail.partial or tail.open_count or tail.incomplete_count:
                coverage = []
                if tail.partial:
                    coverage.append("Statement gaps or unresolved records limit this sample.")
                excluded = [f"{count:,} {status}" for count, status in (
                    (tail.open_count, "ongoing"), (tail.incomplete_count, "incomplete")
                ) if count]
                if excluded:
                    coverage.append(f"Excluded orders · {', '.join(excluded)}")
                ui.label(" ".join(coverage)).classes(
                    "st-risk-detail st-attention" if tail.partial else "st-risk-detail"
                )

        with ui.element("section").classes("st-risk-overview-section"):
            with ui.element("h2"):
                ui.label("Headline metrics")
            _headline_metrics(report.performance)

        with ui.element("section").classes("st-risk-overview-section"):
            with ui.element("h2"):
                ui.label("Key historical lessons")
            with ui.element("div").classes("st-risk-lessons"):
                _loss_lesson(tail)
                _drawdown_lesson(report.performance)
                _assignment_lesson(report.assignments)

        with ui.element("section").classes("st-risk-overview-section"):
            with ui.element("h2"):
                ui.label("Supporting research")
            with ui.element("div").classes("st-risk-research"):
                for label, detail, route in _RESEARCH_LINKS:
                    with ui.button(on_click=partial(open_research, *route), color=None).props(
                        "flat no-caps"
                    ).classes("st-risk-research-button"):
                        with ui.element("span").classes("st-risk-research-copy"):
                            ui.label(label).classes("st-risk-research-label")
                            ui.label(detail).classes("st-risk-detail")
                        ui.icon("arrow_forward", size="18px").props('aria-hidden="true"')
