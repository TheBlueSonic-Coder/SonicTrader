"""Risk workspace in the regular SonicTrade navigation and broker source."""

from datetime import date
import re

from nicegui import run, ui

from engine.broker_activity import broker_day
from engine.broker_sources import sources
from engine.risk_behaviour import PATTERNS
from engine.risk_tail import TAIL_SCOPES
from engine.risk_workspace import RiskWorkspace
from ui.activity_controls import workspace_tabs
from ui.broker_source import SOURCE_ERRORS, calculate, open_analytics
from ui.market_handoff import take_risk_selection
from ui.risk_exposure import PretradeDraft, pretrade_form, show_expiry
from ui.risk_history import show_assignment, show_behaviour, show_drawdown, show_severity, show_tail
from ui.risk_overview import show_overview


_AREAS = {"overview": "Overview", "exposure": "Expiry exposure", "pretrade": "Pre-trade review", "research": "Research"}
_RESEARCH = {
    "tail": ("Options tail audit", show_tail),
    "drawdown": ("Drawdown episodes", show_drawdown),
    "sizing": ("Size & severity", show_severity),
    "assignments": ("Assignment follow-through", show_assignment),
    "behaviour": ("Trading behaviour", show_behaviour),
}


async def risk_page() -> None:
    dark = True
    ready = False

    def change_theme(value):
        nonlocal dark
        dark = value
        if ready:
            ui.timer(0, refresh, once=True)

    view = await open_analytics(change_theme)
    if view is None:
        return

    study = None
    day = view.through or date.today()
    earliest = min((start for statement in view.history[1] if (start := broker_day(statement.start))),
                   default=day)
    currencies = sorted({value for transaction in view.history[0] for version in transaction.versions
                         if isinstance((value := version.attributes.get("currency")), str)
                         and re.fullmatch(r"[A-Z]{3}", value)})
    draft = PretradeDraft(selection=take_risk_selection())
    native_currencies = set(currencies or ["GBP", "USD", "EUR"])
    if draft.selection:
        native_currencies.add(draft.selection.option.contract.currency)
    default_currency = (draft.selection.option.contract.currency if draft.selection
                        else "USD" if "USD" in native_currencies else currencies[0])
    revision = 0

    def midpoint():
        return earliest + (day - earliest) // 2

    def current(request):
        return request == revision and view.revision == sources.revision

    async def risk_data(loader, *args):
        nonlocal study
        if study is None:
            study = await calculate(view, RiskWorkspace, ownership=True)
        if view.revision != sources.revision:
            raise ValueError("Broker history changed. Reloading this page.")
        return await run.io_bound(getattr(study, loader), *args)

    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Risk")
        tabs = workspace_tabs(_AREAS, "overview").classes("st-risk-tabs")
        with ui.row().classes("st-controls w-full"):
            native = ui.select(sorted(native_currencies), label="Currency", value=default_currency
                               ).props("dense outlined").classes("w-32")
            cutoff = ui.input("Statement cutoff", value=day.isoformat()).props("type=date stack-label dense outlined")
            apply = ui.button("Apply cutoff").props("outline no-caps")
        with ui.row().classes("st-controls w-full") as research_controls:
            analysis = ui.select({key: label for key, (label, _) in _RESEARCH.items()}, value="tail",
                                 label="Research view").props("dense outlined")
            cohort = ui.select(list(TAIL_SCOPES), value=TAIL_SCOPES[0], label="Option cohort").props("dense outlined")
            pattern = ui.select({key: item.label for key, item in PATTERNS.items()}, value="overlap",
                                label="Comparison").props("dense outlined")
            split = ui.input("Earlier / later boundary", value=midpoint().isoformat()).props(
                "type=date stack-label dense outlined"
            )
        research_controls.set_visibility(tabs.value == "research")
        result = ui.column().classes("w-full gap-3")
        feedback = ui.label().classes("st-muted").props('role="status" aria-live="polite"')
        feedback.set_visibility(False)

    def select_market_currency(currency: str) -> bool:
        if native.value == currency:
            return False
        native_currencies.add(currency)
        native.set_options(sorted(native_currencies), value=currency)
        return True

    def open_research(selection: str, comparison: str = "overlap") -> None:
        analysis.set_value(selection)
        if selection in ("tail", "drawdown", "sizing"):
            cohort.set_value(TAIL_SCOPES[0])
        if selection == "behaviour":
            pattern.set_value(comparison)
            split.set_value(midpoint().isoformat())
        tabs.set_value("research")
        ui.run_javascript("window.scrollTo(0, 0)")

    async def refresh() -> None:
        nonlocal revision
        revision += 1
        request = revision
        area = tabs.value
        selection = analysis.value
        is_research = area == "research"
        research_controls.set_visibility(is_research)
        cohort.set_visibility(is_research and selection in ("tail", "drawdown", "sizing"))
        pattern.set_visibility(is_research and selection == "behaviour")
        split.set_visibility(is_research and selection == "behaviour")
        result.clear()
        feedback.set_visibility(False)
        if area == "pretrade":
            with result:
                async def evaluate(*args):
                    return await risk_data("pretrade", *args)

                pretrade_form(day, native.value, dark, draft, evaluate, lambda: current(request),
                              select_market_currency)
            return
        feedback.set_visibility(True)
        feedback.set_text("Reading verified broker evidence…")
        try:
            if area == "overview":
                report = await risk_data("overview", day, native.value, midpoint())
            elif area == "exposure":
                report = await risk_data("expiry", day, native.value)
                render = show_expiry
            else:
                boundary = day
                if selection == "behaviour":
                    try:
                        boundary = date.fromisoformat(split.value or "")
                    except ValueError:
                        raise ValueError("Choose a valid earlier / later boundary.") from None
                    if not earliest <= boundary <= day:
                        raise ValueError(f"Choose a comparison boundary from {earliest:%d %b %Y} to {day:%d %b %Y}.")
                scope = TAIL_SCOPES[0] if selection in ("assignments", "behaviour") else cohort.value
                comparison = pattern.value if selection == "behaviour" else "overlap"
                report = await risk_data("research", day, native.value, selection, scope, comparison, boundary)
                render = _RESEARCH[selection][1]
        except SOURCE_ERRORS as exc:
            if current(request):
                feedback.set_text(str(exc))
            return
        if current(request):
            feedback.set_visibility(False)
            with result:
                if area == "overview":
                    show_overview(report, open_research)
                else:
                    render(report, dark)

    async def apply_date() -> None:
        nonlocal day
        try:
            updated = date.fromisoformat(cutoff.value or "")
            if not earliest <= updated <= (view.through or date.today()):
                raise ValueError
        except ValueError:
            feedback.set_visibility(True)
            feedback.set_text(f"Choose a cutoff from {earliest:%d %b %Y} to {(view.through or date.today()):%d %b %Y}.")
            cutoff.set_value(day.isoformat())
            return
        day = updated
        if not earliest.isoformat() <= (split.value or "") <= day.isoformat():
            split.set_value(midpoint().isoformat())
        await refresh()

    def refresh_research():
        if tabs.value == "research":
            return refresh()

    apply.on_click(apply_date)
    for element in (tabs, native):
        element.on_value_change(refresh)
    for element in (analysis, cohort, pattern, split):
        element.on_value_change(refresh_research)
    ready = True
    ui.timer(0, refresh, once=True)
