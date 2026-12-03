"""The SonicTrade broker activity page."""

from dataclasses import replace

from nicegui import events, ui

from engine.broker_activity import ActivityRow, SnapshotError, load_activity
from ui.broker_source import calculate, open_analytics
from ui.activity_controls import DetailScope, panel, workspace_filters


COLUMNS = [
    {"name": "date", "label": "Date", "field": "date", "align": "left", "sortable": True},
    {"name": "account", "label": "Account", "field": "account", "align": "left", "sortable": True},
    {"name": "instrument", "label": "Instrument", "field": "instrument", "align": "left", "sortable": True},
    {"name": "activity", "label": "Activity", "field": "activity", "align": "left", "sortable": True},
    {"name": "quantity", "label": "Quantity", "field": "quantity", "align": "right"},
    {"name": "price", "label": "Price", "field": "price", "align": "right"},
    {"name": "amount", "label": "Cash amount", "field": "amount", "align": "right"},
    {"name": "currency", "label": "Currency", "field": "currency", "align": "left"},
    {"name": "commission", "label": "Commission", "field": "commission", "align": "right"},
    {"name": "source", "label": "Source", "field": "source", "align": "left"},
]

CATEGORY_LABELS = {"trade": "Trades", "cash": "Cash activity", "corporate_action": "Corporate actions"}


def _table_row(row: ActivityRow, account_label: str) -> dict:
    commission = " ".join(filter(None, (row.commission, row.commission_currency))) if row.commission else ""
    return {
        "id": row.source.version_id,
        "date": row.day.isoformat() if row.day else "",
        "account": account_label,
        "instrument": row.instrument,
        "activity": row.activity,
        "quantity": row.quantity,
        "price": row.price,
        "amount": row.amount,
        "currency": row.currency,
        "commission": commission,
        "source": row.status,
    }


def _show_source(row: ActivityRow) -> None:
    transaction = row.transaction
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-2xl gap-3"):
        ui.label("Source evidence").classes("text-xl font-semibold")
        ui.label(f"{transaction.broker} · {transaction.account} · {row.activity}")
        ui.label(f"Snapshot transaction {transaction.transaction_id} · {transaction.namespace} {transaction.broker_id}")
        if transaction.leg_key:
            ui.label(f"Leg {transaction.leg_key}")
        ui.label(f"{row.status} · displayed version {row.source.version_id}").classes("text-slate-600")
        if len(transaction.versions) > 1 and row.status == "Unresolved version":
            ui.label("The source versions disagree. Each candidate appears in the activity list.")
        with ui.scroll_area().classes("w-full h-64"):
            for version in transaction.versions:
                with ui.column().classes("w-full gap-1 pb-4"):
                    ui.label(f"Version {version.version_id}").classes("font-semibold")
                    if version.action_id:
                        ui.label(f"Corporate action {version.action_id}")
                    for field in ("description", "conid", "assetCategory", "origTransactionID", "origTradeID", "relatedTransactionID"):
                        if value := version.attributes.get(field):
                            ui.label(f"{field} · {value}").classes("break-all")
                    for occurrence in version.occurrences:
                        ui.label(f"Statement {occurrence.file_id} · {occurrence.file_name}").classes("font-medium break-all")
                        ui.label(f"Occurrence {occurrence.occurrence_id} · {occurrence.locator}").classes("break-all")
                        ui.label(f"SHA-256 {occurrence.file_sha256}").classes("text-xs text-slate-600 break-all")
        ui.button("Close", on_click=dialog.close).props("flat").classes("self-end")
    dialog.on("hide", lambda: dialog.delete())
    dialog.open()


async def broker_activity_page() -> None:
    view = await open_analytics()
    if view is None:
        return

    with ui.column().classes("st-dashboard"):
        with ui.element("h1"):
            ui.label("Broker Activity")
        try:
            snapshot = await calculate(view, load_activity)
        except SnapshotError as exc:
            with ui.card().classes("w-full shadow-none border border-red-200 bg-red-50"):
                ui.label("Broker data unavailable").classes("font-semibold text-red-900")
                ui.label(str(exc)).classes("text-red-900 break-all")
            return

        with panel("Activity date range"):
            covered_dates = (
                f"{snapshot.first_day:%d %b %Y} to {snapshot.last_day:%d %b %Y}"
                if snapshot.first_day and snapshot.last_day else "No dated activity"
            )
            ui.label(
                f"{covered_dates} · {snapshot.transaction_count:,} transactions · {len(snapshot.accounts)} accounts"
            ).classes("text-lg")
            category_summary = [
                f"{snapshot.category_counts.get(kind, 0):,} {label.lower()}"
                for kind, label in CATEGORY_LABELS.items()
            ]
            ui.label(" · ".join(category_summary)).classes("text-slate-600")
            if snapshot.unresolved_count:
                ui.label(f"{snapshot.unresolved_count:,} transactions with unresolved versions").classes("text-amber-800")
            if snapshot.undated_count:
                ui.label(f"{snapshot.undated_count:,} rows with no usable date").classes("text-amber-800")

        by_version = {row.source.version_id: row for row in snapshot.rows}

        def open_source(event: events.GenericEventArguments) -> None:
            if row := by_version.get(event.args):
                _show_source(row)

        def update_results(scope: DetailScope) -> None:
            filtered = snapshot.filtered_rows(scope.account, scope.period.start, scope.period.end)
            matching.set_text(f"{len(filtered):,} activity rows")
            table.update_rows([_table_row(row, snapshot.accounts[row.transaction.account_id]) for row in filtered])
            table.pagination = {**table.pagination, "page": 1}

        with panel("Transactions"):
            filters = ui.column().classes("w-full gap-0")
            matching = ui.label().classes("text-sm text-slate-600").props('aria-live="polite"')
            table = ui.table(
                columns=COLUMNS, rows=[], row_key="id",
                pagination={"rowsPerPage": 25, "sortBy": "date", "descending": True},
            ).props('flat dense no-data-label="No activities match these filters" :rows-per-page-options="[25,50,100]"').classes("w-full")
            table.add_slot("body-cell-source", """
                <q-td :props="props">
                    <q-btn flat dense no-caps size="sm"
                        :color="props.row.source === 'Unresolved version' ? 'orange-10' : 'primary'"
                        :label="props.row.source"
                        @click="() => $parent.$emit('source', props.row.id)" />
                </q-td>
            """)
            table.on("source", open_source)
        with filters:
            scope = replace(DetailScope.from_request(), underlying="", members=frozenset(), wheel=False)
            workspace_filters(snapshot.accounts, None, scope, dated=True, show=update_results)
