"""Shared navigation and account/date controls for activity pages."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import re
from urllib.parse import urlencode

from nicegui import app, ui

from engine.broker_sources import SourceMode, SourceView, sources
from engine.execution import fraction_decimal
from engine.statement_coverage import DateRange


# Load the theme with the UI modules so an older running process serves matching styles.
_THEME_CSS = (Path(__file__).with_name("assets") / "theme.css").read_text(encoding="utf-8")


def source_caption(source: SourceView) -> str:
    if source.mode is None:
        return 'Broker data source unavailable' if source.error else 'Choose a broker data source'
    if source.error:
        coverage = 'Source unavailable'
    elif source.through is None:
        coverage = 'No verified coverage'
    else:
        coverage = f'Latest verified coverage {source.through.day} {source.through:%b %Y}'
    return f'{source.mode.label} · {coverage}'


def activity_header(source: SourceView, on_theme: Callable[[bool], None] | None = None, *,
                    on_reload: Callable[[], None] | None = None) -> ui.label:
    ui.add_css(_THEME_CSS)
    ui.colors(primary="#1684b6")
    dark = ui.dark_mode(True)
    path = ui.context.client.request.url.path

    def change_theme(event) -> None:
        dark.set_value(not event.value)
        preference = "light" if event.value else "dark"
        ui.run_javascript(f"try {{ localStorage.setItem('sonictrade.theme', '{preference}') }} catch {{}}")
        if on_theme is not None:
            on_theme(not event.value)

    async def restore_theme() -> None:
        try:
            preference = await ui.run_javascript(
                "try { return localStorage.getItem('sonictrade.theme') } catch { return null }", timeout=5
            )
        except TimeoutError:
            return
        if preference == "light":
            switch.set_value(True)

    with ui.header().classes("st-header"):
        with ui.element("div").classes("st-header-inner"):
            with ui.link(target="/").classes("st-brand").props('aria-label="SonicTrade dashboard"'):
                for theme in ("dark", "light"):
                    ui.element("img").props(f'src="/brand/t_logo_head_{theme}.png" alt="SonicTrade"').classes(
                        f"st-logo st-logo-{theme}"
                    )
            switch = ui.switch("Light mode", on_change=change_theme).props("dense").classes("st-theme-toggle")
            with ui.element("nav").classes("st-nav").props('aria-label="Main navigation"'):
                links = [
                    ("Dashboard", "/"), ("Equities", "/equities"), ("Options", "/options"),
                    ("Strategies", "/strategies"), ("Income", "/income"), ("Insights", "/insights"),
                    ("Risk", "/risk"), ("Activity", "/broker-activity"),
                ]
                if source.mode is SourceMode.STANDALONE:
                    links.append(('Import Flex', '/import-flex'))
                links.append(('Settings', '/settings'))
                scoped_links = {}
                for label, target in links:
                    link = ui.link(label, target).classes("st-nav-link")
                    if target in ("/", "/equities", "/options", "/strategies", "/income"):
                        scoped_links[target] = link
                    if path == target or path in LEGACY_WORKSPACES.get(target, ()):
                        link.props('aria-current="page"')
                app.storage.client['analytics_nav'] = scoped_links
            with ui.element('div').classes('st-source-status'):
                with ui.link(target='/settings').classes('st-source-link').props('aria-label="Broker data source settings"'):
                    caption = ui.label(source_caption(source)).props('role="status"')
                if on_reload is not None:
                    ui.button('Reload broker data', on_click=on_reload).props('flat dense no-caps size=sm')
    ui.timer(0, restore_theme, once=True)
    return caption


@dataclass(frozen=True)
class DetailScope:
    account: int | None
    currency: str | None
    start: str | None
    end: str | None
    underlying: str
    members: frozenset[tuple[int, str]]
    wheel: bool = False

    @property
    def period(self) -> DateRange:
        return DateRange(date.fromisoformat(self.start) if self.start else None,
                         date.fromisoformat(self.end) if self.end else None)

    @classmethod
    def from_request(cls) -> "DetailScope":
        query = ui.context.client.request.query_params
        current = query.get('source') == app.storage.client.get('broker_source_revision') == sources.revision
        account = query.get("account", "") if current else ''
        members = (value.split(":") for value in query.getlist("member")
                   if current and re.fullmatch(r"[0-9]{1,18}:[0-9]+", value))
        return cls(
            int(account) if re.fullmatch(r"[0-9]{1,18}", account) else None,
            query.get("currency") if re.fullmatch(r"[A-Z]{3}", query.get("currency", "")) else None,
            _iso_date(query.get("from")), _iso_date(query.get("to")),
            query.get("underlying", "")[:80] if current else '',
            frozenset((int(key), conid) for key, conid in members),
            current and query.get("strategy") == "wheel",
        )


LEGACY_WORKSPACES = {"/equities": ("/realised-pnl",), "/options": ("/options-pnl",)}
EQUITY_TABS = {"holdings": "Holdings", "realised": "Realised P&L", "movements": "Corporate Actions & Transfers"}
OPTION_TABS = {"open": "Open Positions", "history": "Trading History"}
STRATEGY_TABS = {"overview": "Overview", "positions": "Positions", "wheel": "Wheel", "review": "Review", "analysis": "Analysis"}


def _iso_date(value: str | None) -> str | None:
    try:
        return date.fromisoformat(value).isoformat() if value else None
    except ValueError:
        return None


def workspace_tabs(labels: dict[str, str], default: str, on_change=None):
    choice = ui.context.client.request.query_params.get("tab")
    initial = choice if choice in labels else default

    def change(event):
        update_query({"tab": event.value})
        if on_change:
            on_change(event.value)

    with ui.tabs(value=initial, on_change=change).classes("w-full st-workspace-tabs").props("align=left mobile-arrows") as tabs:
        for name, label in labels.items():
            ui.tab(name, label=label).props("no-caps")
    return tabs


def update_query(params: dict, members: frozenset[tuple[int, str]] | None = None) -> None:
    data = json.dumps(params)
    pairs = json.dumps([f"{key}:{conid}" for key, conid in sorted(members)]) if members is not None else "null"
    ui.run_javascript(f"""(() => {{
        const url = new URL(window.location.href);
        for (const [key, value] of Object.entries({data})) {{
            if (value === null || value === '') url.searchParams.delete(key);
            else url.searchParams.set(key, value);
        }}
        const members = {pairs};
        if (members !== null) {{
            url.searchParams.delete('member');
            for (const member of members) url.searchParams.append('member', member);
        }}
        if (url.href !== window.location.href) history.replaceState(history.state, '', url);
    }})()""")


def store_scope(scope: DetailScope) -> None:
    update_query({"account": scope.account, "currency": scope.currency, "from": scope.start, "to": scope.end,
                  "underlying": scope.underlying, "strategy": "wheel" if scope.wheel and scope.underlying else None,
                  "source": app.storage.client.get('broker_source_revision')
                  if scope.account is not None or scope.underlying or scope.members else None}, scope.members)
    for path, link in app.storage.client.get('analytics_nav', {}).items():
        href = detail_url(path, scope.account, scope.currency, scope.period, underlying=scope.underlying if path != '/' else '',
                          members=scope.members if path != '/' else (), wheel=scope.wheel)
        link.props(f'href="{href}"')


def workspace_filters(accounts, currencies, scope: DetailScope, *, dated: bool, show):
    with ui.column().classes("w-full gap-2"):
        with ui.row().classes("st-controls w-full"):
            account = ui.select(accounts, label="Account", clearable=True,
                                value=scope.account if scope.account in accounts else None).props("dense outlined").classes("w-56")
            currency = None
            if currencies is not None:
                choices = sorted(set(currencies) | ({scope.currency} if scope.currency else set()))
                currency = ui.select(choices, label="Currency", clearable=True,
                                     value=scope.currency).props("dense outlined").classes("w-32")
            underlying = ui.checkbox(f"Underlying · {scope.underlying or 'Selected instruments'}", value=True
                                     ) if scope.underlying or scope.members else None
            ui.button("Apply filters", on_click=lambda: apply()).props("unelevated no-caps")
            ui.button("Clear filters", on_click=lambda: clear()).props("flat no-caps")
        with ui.row().classes("st-controls w-full") as dates:
            first = ui.input("From date", value=scope.start).props("type=date stack-label dense outlined").classes("w-44")
            last = ui.input("To date", value=scope.end).props("type=date stack-label dense outlined").classes("w-44")
        dates.set_visibility(dated)
        error = ui.label().classes("st-attention empty:hidden").props('role="alert"')

    def apply(*, initial=False):
        active = underlying is not None and underlying.value
        selected = DetailScope(account.value, currency.value if currency is not None else None, first.value or None, last.value or None,
                               scope.underlying if active else "", scope.members if active else frozenset(),
                               active and scope.wheel)
        try:
            selected.period
        except ValueError:
            error.set_text("Enter valid dates with From date on or before To date.")
            if not initial:
                dates.set_visibility(True)
                return
            first.set_value(None)
            last.set_value(None)
            selected = DetailScope(selected.account, selected.currency, None, None, selected.underlying,
                                   selected.members, selected.wheel)
        else:
            error.set_text("")
        store_scope(selected)
        show(selected)

    def clear():
        for field in (account, currency, first, last):
            if field is not None:
                field.set_value(None)
        if underlying is not None:
            underlying.set_value(False)
        apply()

    apply(initial=True)
    return dates.set_visibility


def currency_amount(value: Decimal, currency: str) -> str:
    return f"{value:,.0f}" if currency == "JPY" else f"{value:,.2f}"


def quantity_amount(value: Decimal | Fraction | None) -> str:
    if value is None:
        return "—"
    number = value if isinstance(value, Decimal) else fraction_decimal(value)
    return format(number, ",.8f").rstrip("0").rstrip(".")


def source_reference(source) -> None:
    ui.label(f"File {source.file_id} · {source.file_name} · {source.locator}").classes("text-xs break-all")
    ui.label(f"SHA-256 {source.file_sha256}").classes("text-xs text-slate-600 break-all")


REPORTING_PERIODS = {
    "month": "This month", "previous-month": "Previous month",
    "year": "This calendar year", "previous-year": "Previous calendar year",
    "all": "All time", "custom": "Custom",
}

_NO_VALUE = '—'


def money(value, currency: str) -> str:
    return _NO_VALUE if value is None else f"{currency} {currency_amount(value, currency)}"


def share_price(value, currency: str) -> str:
    return _NO_VALUE if value is None else f"{currency} {value:,.4f}"

def as_number(value):
    return None if value is None else float(value)

def panel(title: str):
    panel = ui.card().classes("st-panel")
    with panel:
        with ui.element("h2").classes("st-panel-title text-base font-bold leading-snug m-0"):
            ui.label(title)
    return panel


def kpi(title: str, value, currency: str, icon: str, *, signed: bool = False) -> None:
    color = ""
    if signed and value:
        color = "st-positive" if value > 0 else "st-negative"
    with ui.card().classes("st-panel st-kpi"):
        ui.icon(icon, size="20px").props('aria-hidden="true"')
        ui.label(title).classes("st-kpi-label")
        ui.label(money(value, currency)).classes(f"st-value st-number {color}")


def detail_url(path: str, account: int | None, currency: str | None, period: DateRange, *,
                underlying: str = "", members=(), tab: str | None = None, revision: str | None = None,
                wheel: bool = False) -> str:
    params = [("currency", currency)] if currency else []
    if tab is not None:
        params.append(("tab", tab))
    if account is not None:
        params.append(("account", account))
    if period.start is not None:
        params.append(("from", period.start.isoformat()))
    if period.end is not None:
        params.append(("to", period.end.isoformat()))
    if underlying or members:
        if underlying:
            params.append(("underlying", underlying))
        params.extend(("member", f"{key}:{conid}") for key, conid in sorted(members))
        if wheel:
            params.append(("strategy", "wheel"))
    if account is not None or underlying or members:
        params.append(('source', revision or app.storage.client['broker_source_revision']))
    return f"{path}?{urlencode(params)}" if params else path


def related_views(scope: DetailScope, *, active: tuple[str, str | None], wheel: bool = False) -> None:
    if not scope.members:
        return
    try:
        period = scope.period
    except ValueError:
        return
    wheel = wheel or scope.wheel
    with ui.row().classes("st-related w-full").props('aria-label="Related views"'):
        ui.label("Related views").classes("font-semibold")
        for path, tab, label in (
            ("/equities", "holdings", "Equity holdings"), ("/equities", "realised", "Realised equity P&L"),
            ("/options", "open", "Open option positions"), ("/options", "history", "Options trading history"),
            ("/income", None, "Income"),
            ("/strategies", "wheel" if wheel else "overview", "Wheel" if wheel else "Strategies"),
        ):
            if (path, tab) != active:
                ui.link(label, detail_url(path, scope.account, scope.currency, period,
                                          underlying=scope.underlying, members=scope.members, tab=tab, wheel=wheel)).classes("st-link")


def instrument_scope(scope: DetailScope, account: int | None, currency: str | None, label: str, members) -> DetailScope:
    selected = frozenset((key, conid) for key, conid in members if conid and (account is None or key == account))
    if scope.members:
        selected |= frozenset((key, conid) for key, conid in scope.members if account is None or key == account)
    return DetailScope(account, currency, scope.start, scope.end, label, selected, scope.wheel)


def historical_caption():
    with ui.row().classes("st-related w-full"):
        ui.label("Historical reconstruction · Balances at each account’s verified statement cutoff").classes("st-muted")
        ui.link("Live broker positions in Settings", "/settings#ibkr-connection").classes("st-link")

def table_action(table, cell: str, label: str, action) -> None:
    table.add_slot(f"body-cell-{cell}", """
        <q-td :props="props">
            <q-btn dense flat no-caps color="primary" :label="props.row.action || 'BUTTON_LABEL'"
                   @click="$parent.$emit('inspect', props.row.id)" />
        </q-td>
    """.replace("BUTTON_LABEL", label))
    table.on("inspect", lambda event: action(event.args))


def investor_table(columns, rows, *, action=None, label="Details", pagination=12):
    if action:
        columns = [*columns, {"name": "detail", "field": "detail", "label": "", "align": "right"}]
    table = ui.table(columns=columns, rows=rows, row_key="id", pagination=pagination).props("flat dense").classes(
        "st-table st-investor-table"
    )
    if action:
        table.on("inspect", lambda event: action(event.args))
    button = """
        <q-td key="detail" :props="props" class="st-investor-action">
            <q-btn flat dense no-caps color="primary" :label="props.row.action || 'ACTION_LABEL'"
                @click="$parent.$emit('inspect', props.row.id)" />
        </q-td>
    """.replace("ACTION_LABEL", label) if action else ""
    table.add_slot("body", """
        <q-tr :props="props">
            <q-td v-for="(col, index) in props.cols.filter(col => col.name !== 'detail')" :key="col.name" :props="props"
                    :class="{'st-investor-primary': index === 0, 'st-number': col.align === 'right'}"
                    :data-mobile-label="index > 0 ? col.label : null">
                <span>{{ props.row['display_' + col.name] ?? col.value }}</span>
            </q-td>
            ROW_ACTION
        </q-tr>
    """.replace("ROW_ACTION", button))
    return table


def table_columns(*fields):
    return [{"name": key, "field": key, "label": label, "align": alignment, "sortable": True}
            for key, label, alignment in fields]


def chart_options(dark: bool, currency: str, x_type: str, *, labels=None, legend=True) -> dict:
    foreground, gridline, surface = (
        ("#a4b5c8", "#2c3a4a", "#18212d") if dark else ("#51657a", "#d7e2ec", "#ffffff")
    )
    axis_label = {"color": foreground, "hideOverlap": True}
    x_axis = {"type": x_type, "axisLabel": axis_label, "axisLine": {"lineStyle": {"color": gridline}}}
    if labels is not None:
        x_axis["data"] = labels
    digits = 0 if currency == "JPY" else 2
    return {
        "animation": False,
        "aria": {"enabled": True},
        "color": ["#27aee4", "#869ab1", "#46c789", "#a68af8", "#ed9b42"],
        "grid": {"top": 20, "bottom": 46 if legend else 30, "left": 12, "right": 18, "containLabel": True},
        "legend": {"show": legend, "bottom": 0, "textStyle": {"color": foreground}},
        "tooltip": {
            "trigger": "axis", "confine": True, "backgroundColor": surface, "borderColor": gridline,
            "textStyle": {"color": "#ebf2fa" if dark else "#122231"},
            ":valueFormatter": f"(value) => value == null ? '—' : '{currency} ' + "
                               f"Number(value).toLocaleString(undefined, {{maximumFractionDigits: {digits}}})",
        },
        "xAxis": x_axis,
        "yAxis": {"type": "value", "axisLabel": axis_label, "splitLine": {"lineStyle": {"color": gridline}}},
    }


def plot(options: dict, on_click):
    return ui.echart(options, on_point_click=on_click).classes("st-chart")
