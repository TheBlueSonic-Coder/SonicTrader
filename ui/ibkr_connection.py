"""Optional API observations in Settings. All controls use the engine session."""

import sqlite3
from time import monotonic

from nicegui import run, ui

from engine.ibkr_connection import BALANCE_LABELS, FEED_MODES, LEDGER_LABELS, BrokerEndpoint, broker_connection
from ui.activity_controls import panel


def _when(value):
    return value.strftime('%Y-%m-%d %H:%M:%S UTC') if value else '—'


def _table(columns):
    return ui.table(columns=[dict(name=key, label=label, field=key, align='left')
                             for key, label in columns], rows=[], row_key='key',
                    pagination=0).props('dense flat hide-bottom').classes('w-full min-w-0 max-w-full')


def _set_rows(table, rows):
    if table.rows != rows:
        table.rows = rows


def _balance_rows(book, account, tags):
    rows = []
    for tag in tags:
        selected, aggregated = [], []
        for (owner, name, currency), (value, stamp) in book.balances.items():
            if name != tag and not (name in LEDGER_LABELS and name.removeprefix('$LEDGER-') == tag):
                continue
            if owner == account:
                selected.append((currency, name, value, stamp))
            elif owner.casefold() == 'all' and (name in LEDGER_LABELS or name == 'CashBalance'):
                aggregated.append((currency, name, value, stamp))
        if not selected and (not aggregated or len(book.accounts) > 1):
            selected.append(('', tag, None, None))
        for scope, entries in [('Selected account', selected), ('All accounts', aggregated)]:
            for currency, name, value, stamp in sorted(entries):
                label = BALANCE_LABELS[tag]
                if tag == 'CashBalance' and currency == 'BASE':
                    label = 'Cash balance (base equivalent)'
                rows.append(dict(key=f'{scope}/{name}/{currency}', label=label, scope=scope,
                                 currency=currency or '—', value=f'{value:f}' if value is not None else 'Unavailable',
                                 received=_when(stamp)))
    return rows


def _quote_rows(quote):
    fields = [('Bid', ''), ('Ask', '')]
    if quote.contract.kind == 'STK':
        fields.append(('Last', ''))
    else:
        sources = [s for s in ('Model', 'Bid', 'Ask', 'Last') if any(k[1] == s for k in quote.values)]
        fields.extend((label, source) for source in sources or ['Model']
                      for label in ('Underlying price', 'Delta', 'Implied volatility'))
    rows = []
    for label, source in fields:
        obs = quote.values.get((label, source))
        value = obs.value if obs else None
        if value is None:
            display, status = '—', 'Unavailable'
        else:
            display = f'{value * 100:f}%' if label == 'Implied volatility' else f'{value:f}'
            status = 'Stale' if obs.stale(quote.generation, monotonic()) else 'Received'
        rows.append(dict(key=(label + source), field=label, source=source or 'Quote', value=display,
                         status=status, received=_when(obs.received if obs else None)))
    return rows


async def connection_panel(store):
    session = broker_connection
    ui.link_target('ibkr-connection')
    with panel('IBKR API connection'):
        ui.label('Read-only observations from TWS or IB Gateway. Enable Read-Only API in the broker application.').classes('st-muted')
        try:
            saved = await run.io_bound(session.load_settings, store)
        except (ValueError, OSError, sqlite3.Error) as exc:
            ui.label(f'Cannot load endpoint settings · {exc}').props('role="alert"')
            return
        with ui.row().classes('w-full items-center'):
            host = ui.input('Host', value=saved.host).props('outlined dense').classes('w-48 max-w-full')
            port = ui.input('Port', value=str(saved.port)).props('outlined dense inputmode=numeric').classes('w-28')
            client = ui.input('Client ID', value=str(saved.client_id)).props('outlined dense inputmode=numeric').classes('w-28')
        error = ui.label().classes('st-attention break-all empty:hidden').props('role="alert"')

        def endpoint():
            return BrokerEndpoint(host.value.strip(), int(port.value), int(client.value))

        async def save():
            try:
                await session.save_settings(store, endpoint())
                error.set_text('Endpoint saved.')
            except (ValueError, OSError, sqlite3.Error) as exc:
                error.set_text(str(exc))

        async def connect():
            try:
                target = endpoint()
                error.set_text('')
                await session.connect(target)
            except ValueError as exc:
                error.set_text(str(exc))
            refresh()

        with ui.row():
            ui.button('Save endpoint', on_click=save).props('flat no-caps')
            connect_button = ui.button('Connect', icon='link', on_click=connect)
            disconnect = ui.button('Disconnect', on_click=session.disconnect).props('flat no-caps')
        status = ui.label().classes('font-medium break-all').props('role="status"')
        detail = ui.label().classes('st-muted break-all empty:hidden').props('aria-live="polite"')
        synchronization = ui.label().classes('st-muted')
        account = ui.select([], label='Broker account').props('outlined dense').classes('w-64 max-w-full')
        with ui.column().classes('w-full min-w-0') as account_box:
            balance_tables = []
            for title, tags in [('Cash balances', ('TotalCashValue', 'SettledCash', 'CashBalance')),
                                ('Funds and margin', ('BuyingPower', 'AvailableFunds', 'InitMarginReq',
                                                      'MaintMarginReq', 'ExcessLiquidity')),
                                ('Account value', ('NetLiquidation',))]:
                ui.label(title).classes('font-semibold')
                columns = [('label', 'IBKR field')]
                if title == 'Cash balances':
                    columns.append(('scope', 'Scope'))
                table = _table(columns + [('currency', 'Currency'), ('value', 'Amount'), ('received', 'Received')])
                balance_tables.append((tags, table))
            positions_title = ui.label('Stock and option positions').classes('font-semibold')
            positions = _table([('symbol', 'Instrument'), ('kind', 'Type'), ('quantity', 'Quantity'),
                                ('currency', 'Currency'), ('id', 'ConId'), ('expiry', 'Expiry'),
                                ('right', 'Right'), ('strike', 'Strike'), ('multiplier', 'Multiplier')])
        ui.label('Market-data test').classes('font-semibold')
        with ui.row().classes('w-full items-center'):
            con_id = ui.input('Equity-option conId').props('outlined dense inputmode=numeric').classes('w-48')
            mode = ui.select(FEED_MODES, value=3, label='Requested feed').props('outlined dense').classes('w-44')

            async def test():
                try:
                    error.set_text('')
                    await session.test_market(int(con_id.value), mode.value, on_resolved=refresh)
                except (ValueError, TypeError) as exc:
                    error.set_text(f'Check the equity-option conId. {exc}')
                refresh()

            test_button = ui.button('Test market data', on_click=test)
        test_status = ui.label().classes('st-muted break-all empty:hidden').props('role="status"')
        quote_tables = []
        for _ in range(2):
            with ui.column().classes('w-full min-w-0') as box:
                title = ui.label().classes('font-medium break-all')
                feed = ui.label().classes('st-muted break-all')
                table = _table([('field', 'Field'), ('source', 'Source'), ('value', 'Value'),
                                ('status', 'Status'), ('received', 'Received')])
            quote_tables.append((box, title, feed, table))

        def refresh():
            active = session.state in ('Connected', 'Recovering', 'Connecting')
            connect_button.set_enabled(not active)
            disconnect.set_enabled(active)
            status.set_text(session.connection_status + (f' · {session.endpoint.host}:{session.endpoint.port}'
                            f' · client {session.endpoint.client_id}' if active or session.detail else ''))
            detail.set_text(session.detail)
            synchronization.set_text(f'Account data · {session.account_status} · Last synchronized {_when(session.sync_time)}')
            book = session.book
            if account.options != list(book.accounts):
                selected = account.value if account.value in book.accounts else next(iter(book.accounts), None)
                account.set_options(list(book.accounts), value=selected)
            account.set_visibility(bool(book.accounts))
            account_box.set_visibility(bool(account.value))
            for tags, table in balance_tables:
                _set_rows(table, _balance_rows(book, account.value, tags))
            rows = [dict(key=c.con_id, symbol=c.symbol, kind=c.kind, quantity=str(q), currency=c.currency,
                         id=c.con_id, expiry=c.expiry, right=c.right, strike=c.strike, multiplier=c.multiplier)
                    for (acc, _), (c, q, _) in sorted(book.positions.items()) if acc == account.value]
            positions_title.set_text('Stock and option positions' + (' · None reported' if not rows and
                                     session.account_status == 'Synchronized' and book.positions_complete else ''))
            _set_rows(positions, rows)
            test_button.set_enabled(session.can_test)
            test_status.set_text(session.test_status)
            for i, (box, title, feed, table) in enumerate(quote_tables):
                box.set_visibility(i < len(session.quotes))
                if i < len(session.quotes):
                    quote = session.quotes[i]
                    c = quote.contract
                    title.set_text(f'{c.symbol} · {c.kind} · {c.currency} · conId {c.con_id}')
                    observed = FEED_MODES.get(quote.mode, 'Delayed ticks (frozen status unconfirmed)'
                                              if quote.delayed_ticks else 'Mode unconfirmed')
                    parts = [f'Requested {FEED_MODES[session.requested_mode]}', f'Observed {observed}']
                    if quote.last_trade_time:
                        parts.append(f'Last trade {_when(quote.last_trade_time)}')
                    if quote.message:
                        parts.append(quote.message)
                    feed.set_text(' · '.join(parts))
                    _set_rows(table, _quote_rows(quote))

        account.on_value_change(lambda _: refresh())
        refresh()
        ui.timer(0.5, refresh)
