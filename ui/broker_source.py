"""Broker source setup, Settings, uploads, and analytics page state."""

from collections.abc import Callable
from datetime import date
import sqlite3

from nicegui import app, run, ui

from engine.broker_sources import SourceError, SourceMode, SourceView, list_database_locations, sources
from engine.market_research import connect_archive, disconnect_archive, inspect_archive, load_research
from engine.statement_coverage import verified_account_closures
from repository.user_store import load_account_closures
from ui.activity_controls import activity_header, panel, source_caption
from ui.ibkr_connection import connection_panel


SOURCE_ERRORS = (ValueError, OSError, sqlite3.Error)


def _reload_without_local_scope() -> None:
    ui.run_javascript("""(() => {
        const url = new URL(window.location.href);
        for (const key of ['account', 'member', 'underlying', 'source', 'strategy']) url.searchParams.delete(key);
        if (url.href === window.location.href) window.location.reload();
        else window.location.replace(url);
    })()""")


async def open_analytics(on_theme: Callable[[bool], None] | None = None) -> SourceView | None:
    view = await run.io_bound(sources.view)
    if view.mode is None and not view.error:
        ui.navigate.to('/setup')
        return None
    app.storage.client['broker_source_revision'] = view.revision
    def reload_broker_data() -> None:
        ui.run_javascript('window.location.reload()')

    reload_direct = reload_broker_data if view.mode is SourceMode.SONICTAX_DIRECT else None
    activity_header(view, on_theme, on_reload=reload_direct)

    def refresh_stale_view() -> None:
        if view.revision != sources.revision:
            timer.deactivate()
            _reload_without_local_scope()

    timer = ui.timer(0.75, refresh_stale_view)
    if view.error or view.empty:
        with ui.column().classes('st-dashboard'), panel('Source unavailable' if view.error else 'No broker history yet'):
            if view.error:
                ui.label(view.error).classes('st-muted break-all').props('role="alert"')
                ui.link('Open broker data source settings', '/settings').classes('st-link')
            else:
                ui.label('Import an IBKR Activity Flex XML file to start.').classes('st-muted')
                ui.link('Import Flex statements', '/import-flex').classes('st-link')
        return None
    return view


async def calculate(view: SourceView, loader: Callable, *, ownership: bool = False, **kwargs):
    if view.revision != sources.revision:
        raise SourceError('Broker history changed. Reloading this page.')
    if ownership:
        kwargs['ownership_path'] = sources.user
    result = await run.io_bound(loader, history=view.history, **kwargs)
    if view.revision != sources.revision:
        raise SourceError('Broker history changed. Reloading this page.')
    return result


async def setup_page() -> None:
    await settings_page(setup=True)


async def _browse_for_database(target: ui.input, title="Choose a SonicTax database") -> None:
    with ui.dialog() as dialog, ui.card().classes('w-full max-w-xl'):
        ui.label(title).classes('text-lg font-semibold')
        with ui.row().classes('w-full items-center'):
            folder = ui.input('Folder path').props('outlined dense').classes('min-w-0 flex-1')
            ui.button('Open folder', on_click=lambda: list_folder(folder.value)).props('flat no-caps')
        status = ui.label().classes('st-muted break-all').props('aria-live="polite"')
        with ui.scroll_area().classes('w-full h-64'):
            items = ui.column().classes('w-full gap-0')
        ui.button('Cancel', on_click=dialog.close).props('flat no-caps').classes('self-end')

    def choose(path) -> None:
        target.set_value(str(path))
        dialog.close()

    async def list_folder(location: str) -> None:
        status.set_text('Reading folder…')
        try:
            current, entries = await run.io_bound(list_database_locations, location)
        except SOURCE_ERRORS as exc:
            status.set_text(str(exc))
            return
        folder.set_value(str(current))
        items.clear()
        with items:
            if current.parent != current:
                ui.button('Parent folder', icon='arrow_upward', on_click=lambda: list_folder(str(current.parent))).props('flat no-caps')
            for is_database, path in entries:
                if is_database:
                    ui.button(path.name, icon='storage', on_click=lambda _, file=path: choose(file)).props('flat no-caps align=left')
                else:
                    ui.button(path.name, icon='folder', on_click=lambda _, directory=path: list_folder(str(directory))).props('flat no-caps align=left')
        status.set_text('' if entries else 'No folders or SQLite files in this location.')

    folder.on('keydown.enter', lambda: list_folder(folder.value))
    dialog.on('hide', lambda: dialog.delete())
    dialog.open()
    folder.set_value(target.value)
    await list_folder(target.value)


async def _research_settings():
    current = await run.io_bound(load_research, sources.user)
    preview = None
    with panel("Historical market research"):
        ui.label("Connect a local scanner_reference.sqlite to add archived Market Safety to written-put Insights.")
        status = ui.label(current.status).classes("st-muted break-all").props('role="status"')
        path = ui.input("Research archive path", value=str(current.path or "")).props("outlined dense").classes("w-full")
        message = ui.label().classes("break-all").props('aria-live="polite"')

        async def inspect():
            nonlocal preview
            location = path.value
            invalidate()
            try:
                result = await run.io_bound(inspect_archive, location)
                if path.value == location:
                    preview = result
                    message.set_text(f"{result.status} · archive SHA-256 {result.fingerprint}")
                    connect.enable()
            except SOURCE_ERRORS as exc:
                message.set_text(f"Research inspection failed · {exc}")

        async def save():
            if preview is None:
                return
            try:
                result = await run.io_bound(connect_archive, sources.user, path.value, preview.fingerprint)
            except SOURCE_ERRORS as exc:
                invalidate()
                message.set_text(str(exc))
                return
            status.set_text(result.status)
            invalidate()
            disconnect.enable()

        async def clear():
            try:
                result = await run.io_bound(disconnect_archive, sources.user)
            except SOURCE_ERRORS as exc:
                message.set_text(str(exc))
                return
            path.set_value("")
            status.set_text(result.status)
            invalidate()
            disconnect.disable()

        def invalidate():
            nonlocal preview
            preview = None
            message.set_text("")
            connect.disable()

        with ui.row():
            ui.button("Browse archive", on_click=lambda: _browse_for_database(path, "Choose a historical market archive"))
            ui.button("Inspect archive", on_click=inspect)
            connect = ui.button("Connect archive", on_click=save)
            disconnect = ui.button("Disconnect archive", on_click=clear)
        connect.disable()
        disconnect.set_enabled(current.path is not None)
        path.on_value_change(lambda _: invalidate())


async def _account_lifecycle_settings(view: SourceView) -> None:
    account_ids = {row.broker_account: row.account_id for row in view.history[1] if row.broker_account}
    if not account_ids:
        return
    saved = await run.io_bound(load_account_closures, sources.user)
    broker = await run.io_bound(verified_account_closures, view.history)
    effective = await run.io_bound(verified_account_closures, view.history, saved)

    with panel('Account lifecycle'):
        ui.label('Confirm a closure date for an account whose IBKR statements do not establish one. '
                 'Its history stays available for research.').classes('st-muted')
        labels = {account: f'Account {index} · {account[-4:]}'
                  for index, account in enumerate(sorted(account_ids, key=account_ids.get), 1)}
        with ui.row().classes('st-controls w-full'):
            account = ui.select(labels, value=next(iter(labels)), label='Broker account').props('outlined dense')
            closed = ui.checkbox('Permanently closed')
            cutoff = ui.input('Closure date').props('type=date stack-label dense outlined')
            save = ui.button('Save account status').props('unelevated no-caps')
        status = ui.label().classes('st-muted').props('aria-live="polite"')

    def show_account() -> None:
        account_id = account_ids[account.value]
        documented = broker.get(account_id)
        confirmed = saved.get(account.value)
        value = documented or confirmed
        closed.set_value(value is not None)
        cutoff.set_value(value.isoformat() if value else '')
        closed.set_enabled(documented is None)
        cutoff.set_enabled(documented is None and value is not None)
        save.set_enabled(documented is None)
        if documented:
            status.set_text(f'Closed {documented:%d %b %Y} · IBKR statement')
        elif confirmed and effective.get(account_id) == confirmed:
            status.set_text(f'Closed {confirmed:%d %b %Y} · Investor confirmation')
        elif confirmed:
            status.set_text('The saved closure date conflicts with the current broker evidence.')
        else:
            status.set_text('No confirmed closure date.')

    async def save_status() -> None:
        selected = account.value
        try:
            value = date.fromisoformat(cutoff.value or '') if closed.value else None
        except ValueError:
            status.set_text('Enter the confirmed closure date.')
            return
        save.disable()
        try:
            await run.io_bound(sources.confirm_account_closure, view, selected, value)
        except SOURCE_ERRORS as exc:
            status.set_text(str(exc))
            save.enable()
        else:
            ui.navigate.to('/settings')

    account.on_value_change(show_account)
    closed.on_value_change(lambda: cutoff.set_enabled(closed.value and account_ids[account.value] not in broker))
    save.on_click(save_status)
    show_account()


async def settings_page(*, setup: bool = False) -> None:
    view = await run.io_bound(sources.view)
    if setup and view.mode is not None:
        ui.navigate.to('/')
        return
    caption = activity_header(view)
    expected = view.revision

    with ui.column().classes('st-dashboard'):
        with ui.element('h1'):
            ui.label('Set up SonicTrade' if setup else 'Settings')
        with panel('Broker data source'):
            ui.label('Choose how SonicTrade obtains your trading history.').classes('st-muted')
            choice = ui.radio({SourceMode.SONICTAX: 'Use SonicTax snapshot',
                               SourceMode.SONICTAX_DIRECT: 'Connect to SonicTax database',
                               SourceMode.STANDALONE: 'Standalone mode'},
                              value=view.mode).props('aria-label="Broker data source"')
            sonic = ui.column().classes('w-full gap-2')
            with sonic:
                ui.label('Use an existing SonicTax database snapshot.').classes('st-muted')
                ui.label('data/sonictax.sqlite · Read-only access').classes('font-medium')
                ui.label('Update broker history through SonicTax, then upload a fresh SQLite backup here.').classes('st-muted')
                validation = ui.label().classes('st-muted break-all').props('aria-live="polite"')
                uploader = ui.upload(label='Upload snapshot', auto_upload=True, max_files=1).props(
                    'accept=".sqlite,.sqlite3,.db" flat bordered'
                ).classes('w-full max-w-lg')
            direct = ui.column().classes('w-full gap-2')
            with direct:
                ui.label('Read the existing SonicTax database directly. Reload after importing statements in SonicTax.').classes('st-muted')
                with ui.row().classes('items-center w-full gap-2'):
                    saved_path = str(view.direct_path) if view.direct_path is not None else ''
                    database_path = ui.input('SonicTax database path', value=saved_path).props('outlined dense').classes('w-full max-w-lg')
                    browse = ui.button('Browse', icon='folder_open', on_click=lambda: _browse_for_database(database_path)).props('flat no-caps')
                ui.label('Browse or paste the full path to the database on this computer.').classes('st-muted')
                if view.mode is SourceMode.SONICTAX_DIRECT and view.error:
                    ui.label('Choose its new location or a compatible database and save. If SonicTax is importing, wait and retry.').classes('st-muted')
            standalone = ui.column().classes('w-full gap-2')
            with standalone:
                ui.label('Import IBKR Activity Flex XML files directly into SonicTrade.').classes('st-muted')
                if view.mode is SourceMode.STANDALONE:
                    ui.link('Open Import Flex', '/import-flex').classes('st-link')
            source_error = ui.label(view.error).classes('st-attention break-all empty:hidden').props('role="alert"')
            status = ui.label().classes('st-muted break-all').props('aria-live="polite"')
            save = ui.button('Continue' if setup else 'Save source', on_click=lambda: switch()).props('unelevated no-caps')
        if not setup:
            await _account_lifecycle_settings(view)
            await _research_settings()
            await connection_panel(sources.user)

    def show_choice() -> None:
        sonic.set_visibility(choice.value == SourceMode.SONICTAX)
        is_direct = choice.value == SourceMode.SONICTAX_DIRECT
        direct.set_visibility(is_direct)
        standalone.set_visibility(choice.value == SourceMode.STANDALONE)
        changed = choice.value is not None and choice.value != view.mode
        if is_direct:
            path = database_path.value.strip()
            changed = bool(path and (changed or path != saved_path or view.error))
        save.set_enabled(changed)

    async def switch() -> None:
        save.disable()
        choice.disable()
        uploader.disable()
        database_path.disable()
        browse.disable()
        status.set_text('Validating broker data source…')
        try:
            mode = SourceMode(choice.value)
            path = database_path.value if mode is SourceMode.SONICTAX_DIRECT else None
            await run.io_bound(sources.select, mode, expected, path)
        except SOURCE_ERRORS as exc:
            status.set_text(str(exc))
        else:
            ui.navigate.to('/' if setup else '/settings')
        finally:
            choice.enable()
            uploader.enable()
            database_path.enable()
            browse.enable()
            show_choice()

    async def upload(event) -> None:
        nonlocal expected, view
        save.disable()
        choice.disable()
        uploader.disable()
        status.set_text('Validating the uploaded SQLite backup…')
        try:
            expected = await run.io_bound(sources.refresh, await event.file.read(), expected)
            view = await run.io_bound(sources.view)
            caption.set_text(source_caption(view))
            source_error.set_text(view.error)
            validation.set_text('Snapshot validated')
            action = 'Continue' if setup else 'Save source'
            status.set_text('Broker data refreshed.' if view.mode is SourceMode.SONICTAX
                            else f'Snapshot installed. Select {action} to use it.')
        except SOURCE_ERRORS as exc:
            status.set_text(str(exc))
        finally:
            uploader.reset().enable()
            choice.enable()
            show_choice()

    choice.on_value_change(lambda _: show_choice())
    database_path.on_value_change(lambda _: show_choice())
    uploader.on_upload(upload)
    uploader.on_rejected(lambda _: status.set_text('Choose one SQLite backup file.'))
    show_choice()
    problem = view.error if view.mode is SourceMode.SONICTAX else await run.io_bound(sources.snapshot_status)
    validation.set_text(problem or 'Snapshot validated')


async def import_page() -> None:
    view = await run.io_bound(sources.view)
    if view.mode is not SourceMode.STANDALONE:
        ui.navigate.to('/settings' if view.mode or view.error else '/setup')
        return
    caption = activity_header(view)
    expected = view.revision
    busy = False
    with ui.column().classes('st-dashboard'):
        with ui.element('h1'):
            ui.label('Import Flex')
        with panel('IBKR Activity Flex XML'):
            ui.label('Choose one or more statement files. Overlapping statements are supported.').classes('st-muted')
            picker = ui.upload(label='Choose XML files', multiple=True, auto_upload=True).props(
                'accept=".xml,application/xml,text/xml" flat bordered batch'
            ).classes('w-full max-w-lg')
            progress = ui.label().classes('st-muted').props('aria-live="polite"')
            results = ui.column().classes('w-full gap-2').props('aria-live="polite"')
            ui.link('View broker activity', '/broker-activity').classes('st-link')

    def refresh_stale_page() -> None:
        if not busy and sources.revision != expected:
            timer.deactivate()
            ui.navigate.to('/import-flex')

    async def import_uploads(event) -> None:
        nonlocal expected, busy
        if busy:
            return
        busy = True
        picker.disable()
        results.clear()
        try:
            for index, upload in enumerate(event.files, 1):
                progress.set_text(f'Importing file {index} of {len(event.files)}…')
                try:
                    result, expected = await run.io_bound(sources.import_file, upload.name, await upload.read(), expected)
                except SOURCE_ERRORS as exc:
                    with results:
                        ui.label(f'{upload.name} · {exc}').classes('st-attention break-all')
                    continue
                if result['duplicate_file']:
                    summary = 'Already imported · exact duplicate'
                else:
                    rows = sum(result['canonical_created'].values())
                    conflicts = len({item['transaction_id'] for item in result['conflicts']})
                    summary = (f'{rows:,} new transactions · {result["canonical_reuses"]:,} previously seen records · '
                               f'{result["occurrences_added"]:,} evidence occurrences · {conflicts:,} competing transactions')
                    if result['transfer_records']:
                        summary += (f' · {result["transfer_records"]:,} transfer occurrences · '
                                    f'{result["transfer_conflicts"]:,} competing transfers')
                with results:
                    ui.label(f'{upload.name} · {summary}').classes('break-all')
            current = await run.io_bound(sources.view)
            caption.set_text(source_caption(current))
            progress.set_text('Import finished.')
        finally:
            busy = False
            picker.reset().enable()

    picker.on_multi_upload(import_uploads)
    picker.on_rejected(lambda _: progress.set_text('Choose Activity Flex XML files.'))
    timer = ui.timer(0.75, refresh_stale_page)
