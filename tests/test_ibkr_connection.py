"""Session and data-quality regressions. All broker and investor data are synthetic."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
import sqlite3
from time import monotonic
from types import SimpleNamespace

import pytest

from engine.ibkr_connection import BrokerConnection
from repository.ibkr_api import AccountBook, IBKRAdapter, Instrument, Quote, UnderlyingChoice, _Callbacks, utcnow
from repository.user_store import BrokerEndpoint, load_broker_endpoint, save_broker_endpoint
from ui.ibkr_connection import _balance_rows, _quote_rows


def test_display_cash_from_all_accounts_ledger():
    book = AccountBook(('PAPER-A',))
    stamp = utcnow()
    for cur, value in [('BASE', '84.1234'), ('GBP', '0.00'), ('USD', '100.25')]:
        book.balances['All', '$LEDGER-CashBalance', cur] = (Decimal(value), stamp)
    book.balances['PAPER-A', 'TotalCashValue', 'GBP'] = (Decimal('84.12'), stamp)
    tags = ('TotalCashValue', 'SettledCash', 'CashBalance')
    rows = _balance_rows(book, 'PAPER-A', tags)
    assert [(r['scope'], r['currency'], r['value']) for r in rows] == [
        ('Selected account', 'GBP', '84.12'), ('Selected account', '—', 'Unavailable'),
        ('All accounts', 'BASE', '84.1234'), ('All accounts', 'GBP', '0.00'), ('All accounts', 'USD', '100.25')]
    assert rows[2]['label'] == 'Cash balance (base equivalent)'
    assert rows[1]['received'] == '—' and rows[3]['received'] != '—'

    book.accounts = ('PAPER-A', 'PAPER-B')
    book.balances['PAPER-B', '$LEDGER-CashBalance', 'USD'] = (Decimal('7.80'), stamp)
    for account, expected in [('PAPER-A', 'Unavailable'), ('PAPER-B', '7.80')]:
        rows = _balance_rows(book, account, ('CashBalance',))
        assert [r['value'] for r in rows if r['scope'] == 'Selected account'] == [expected]
        assert [r['value'] for r in rows if r['scope'] == 'All accounts'] == ['84.1234', '0.00', '100.25']
        assert len({r['key'] for r in rows}) == len(rows)


def contract(kind='OPT', con_id=2):
    return SimpleNamespace(secType=kind, conId=con_id, symbol='TEST', localSymbol='',
                           currency='USD', lastTradeDateOrContractMonth='20991215',
                           strike=10, right='P', multiplier='100')


class Fake:
    def __init__(self, lost, notice):
        self.lost, self.notice = lost, notice
        self.book = AccountBook(('PAPER-A', 'PAPER-B'))
        self.market_available = True
        self.pair = (contract('STK', 1), contract())
        self.subscriptions = self.cancellations = self.syncs = self.closes = 0
        self.discovery_invalidations = 0

    async def open(self, endpoint):
        return 178

    async def synchronize(self, initial=False):
        self.syncs += 1
        self.book.positions_complete = self.book.summary_complete = True

    async def resolve(self, option_id):
        return self.pair

    def subscribe(self, pair, quotes, mode):
        self.subscriptions += 1

    def cancel_quotes(self, *, subscriptions_lost=False):
        self.cancellations += 1

    def invalidate_contract_discovery(self):
        self.discovery_invalidations += 1

    def close(self):
        self.closes += 1
        self.lost()  # A library may emit a final asynchronous or immediate callback.


def test_only_endpoint_is_persisted(tmp_path):
    path = tmp_path / 'user.sqlite'
    assert load_broker_endpoint(path) == BrokerEndpoint() and not path.exists()
    target = BrokerEndpoint('localhost', 7497, 31)
    save_broker_endpoint(path, target)
    assert load_broker_endpoint(path) == target
    with sqlite3.connect(path) as db:
        assert db.execute('select name from sqlite_schema where type="table"').fetchall() == [('ibkr_endpoint',)]
    for values in [('', 4002, 12), ('localhost', 65536, 12), ('localhost', 4002, 0)]:
        with pytest.raises(ValueError):
            BrokerEndpoint(*values)


def test_callbacks_preserve_identity_units_and_field_receipts():
    wrapper = SimpleNamespace(**{name: lambda *args: None for name in
                                ['marketDataType', 'tickOptionComputation', 'priceSizeTick', 'tickString',
                                 'accountSummaryEnd', 'positionEnd']})
    wrapper.reqId2Ticker = {7: object()}
    q = Quote(Instrument.read(contract()))
    adapter = SimpleNamespace(summary_id=4, streams={7:q}, book=AccountBook(), market_available=True)
    cb = _Callbacks(adapter, wrapper)
    cb.accountSummary(3, 'A', 'SettledCash', '900', 'USD')
    assert not adapter.book.balances
    for account, currency, val in [('A', 'USD', '0'), ('A', 'CAD', '-3.22'), ('B', 'USD', '5')]:
        cb.accountSummary(4, account, 'CashBalance', val, currency)
    assert len(adapter.book.balances) == 3 and adapter.book.balances['A', 'CashBalance', 'USD'][0] == 0
    for currency in ('BASE','USD','GBP'):
        cb.accountSummary(4, 'B', '$LEDGER-CashBalance', '2.35', currency)
        assert adapter.book.balances['B','$LEDGER-CashBalance',currency][0] == Decimal('2.35')
    adapter.book.position(SimpleNamespace(account='A', position=-2, contract=contract()))
    assert adapter.book.positions['A', 2][1] == -2
    adapter.book.position(SimpleNamespace(account='A', position=0, contract=contract()))
    assert not adapter.book.positions
    stock = contract('STK', 1)
    adapter.book.position(SimpleNamespace(account='A', position=1.5, contract=stock))
    adapter.book.position(SimpleNamespace(account='B', position=-3, contract=stock))
    assert adapter.book.positions['A', 1][1] == Decimal('1.5')
    assert adapter.book.positions['B', 1][1] == -3
    cb.priceSizeTick(7, 66, 3.5, 1)
    assert q.mode is None and q.delayed_ticks
    for mode in (1, 2, 3, 4):
        cb.marketDataType(7, mode)
        assert q.mode == mode
    cb.tickOptionComputation(7, 83, 0, .27, -.32, 0, 0, 0, 0, 0, 100)
    delta = q.values['Delta','Model']
    assert delta.value == Decimal('-.32')
    cb.priceSizeTick(7, 67, 4, 2)
    assert q.values['Delta','Model'] is delta
    assert not delta.stale(q.generation, delta.tick_time + 59)
    assert delta.stale(q.generation, delta.tick_time + 60)
    cb.tickOptionComputation(7, 80, 0, -1, 0, 0, 0, 0, 0, 0, -1)
    assert q.values['Delta','Bid'].value == 0 and q.values['Implied volatility','Bid'].value is None
    cb.priceSizeTick(7, 1, -1, 0)
    assert q.values['Bid',''].value is None
    cb.tickString(7, 88, '1750000000')
    assert q.last_trade_time is not None
    assert any(row['value']=='27.00%' for row in _quote_rows(q))


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.001)


def test_upstream_recovery_and_field_freshness():
    async def scenario():
        s = BrokerConnection(Fake, quote_seconds=.15)
        await asyncio.gather(s.connect(BrokerEndpoint()), s.connect(BrokerEndpoint()))
        a = s._adapter
        assert a.syncs == 1
        s.book.balances['PAPER-A','SettledCash','USD'] = (Decimal('0'), utcnow()-timedelta(minutes=30))
        assert s.account_status == 'Synchronized'
        test = asyncio.create_task(s.test_market(2))
        await until(lambda: a.subscriptions == 1)
        q = s.quotes[0]
        q.record('Bid', '', Decimal(9))
        tick = q.values['Bid','']
        a.notice(2103, 'Market data farm disconnected:us')
        assert s.account_status == 'Synchronized' and tick.stale(q.generation, tick.tick_time)
        a.notice(2104, 'Market data farm OK:us')
        a.notice(1100, 'lost')
        assert s.state == 'Connected' and s.account_status == 'Stale' and not a.market_available
        a.notice(2157, 'Security definition farm warning')
        assert s.connection_status == 'Gateway connected · IBKR upstream unavailable'
        a.notice(1102, 'maintained')
        await until(lambda: s.account_status == 'Synchronized')
        assert a.subscriptions == 1 and a.syncs == 2 and tick.stale(q.generation, tick.tick_time)
        a.notice(1100, 'lost')
        a.notice(1101, 'lost requests')
        await until(lambda: s.account_status == 'Synchronized')
        assert a.subscriptions == 2
        await test
        assert s.test_status == 'Test finished' and a.cancellations == 2
        a.notice(1100, 'lost')
        a.notice(1101, 'restored')
        await until(lambda: s.account_status == 'Synchronized')
        assert a.subscriptions == 2
        test = asyncio.create_task(s.test_market(2))
        await until(lambda: a.subscriptions == 3)
        def reject(*args):
            raise ConnectionError('quote request refused')
        a.subscribe = reject
        a.notice(1100, 'lost')
        a.notice(1101, 'restored')
        await test
        await until(lambda: s.account_status == 'Synchronized')
        assert s.test_status == 'Market-data recovery failed · quote request refused'
        s.disconnect()
    asyncio.run(scenario())


def test_disconnect_and_retry_are_bounded():
    async def scenario():
        created = []
        def factory(*args):
            a = Fake(*args)
            created.append(a)
            return a
        s = BrokerConnection(factory, retry_delays=(.001,.002,.003), quote_seconds=15)
        await s.connect(BrokerEndpoint())
        old = created[0]
        test = asyncio.create_task(s.test_market(2))
        await until(lambda: old.subscriptions == 1)
        old.lost()
        await until(lambda: len(created)==2 and s.account_status=='Synchronized')
        await test
        assert old.closes == 1 and s.test_status=='Test interrupted'
        old.notice(1100,'late')
        assert s.account_status == 'Synchronized'
        created[1].lost()
        s.disconnect()
        await asyncio.sleep(.02)
        assert len(created) == 2 and s.state == 'Disconnected'
        await s.connect(BrokerEndpoint())
        failures = []
        def refused(*args):
            failures.append(True)
            raise ConnectionRefusedError()
        s.factory = refused
        created[-1].lost()
        await until(lambda: 'exhausted' in s.detail)
        assert len(failures)==3
        await s.connect(BrokerEndpoint())
        assert len(failures)==4 and s.state=='Connection failed'
        s.factory = factory
        await s.connect(BrokerEndpoint())
        created[-1].notice(1300, 'Port has changed')
        assert s.state == 'Settings required' and '1300' in s.detail
    asyncio.run(scenario())


def test_partial_summary_and_missing_dependency(monkeypatch):
    import sys
    class Partial(Fake):
        async def synchronize(self, initial=False):
            raise TimeoutError()
    async def scenario():
        s = BrokerConnection(Partial)
        await s.connect(BrokerEndpoint())
        assert s.state == 'Connected' and s.account_status == 'Incomplete' and not s.sync_time
        s.disconnect()
        monkeypatch.setitem(sys.modules, 'ib_async', None)
        s = BrokerConnection()
        await s.connect(BrokerEndpoint())
        assert s.state == 'Connection failed' and 'uv sync --extra ibkr' in s.detail
    asyncio.run(scenario())


def test_observations_do_not_change_history(tmp_path):
    from engine.broker_sources import BrokerSources
    from test_broker_sources import StableEvidence, analytics, backup, sample_files

    sources = BrokerSources(tmp_path/'snapshot.sqlite', tmp_path/'broker.sqlite', tmp_path/'user.sqlite')
    backup(sources.snapshot, *sample_files())
    view = sources.view()
    def results():
        current = sources.view()
        assert current.revision == view.revision and current.through == view.through
        return StableEvidence(current.history).normalize(analytics(current.history, sources.user))
    baseline = results()
    original = [path.read_bytes() for path in (sources.snapshot, sources.user)]
    async def scenario():
        session = BrokerConnection(Fake)
        await session.connect(BrokerEndpoint())
        session.book.balances['PAPER-A','BuyingPower','EUR'] = (Decimal('9.99'), utcnow())
        assert results() == baseline
        session._adapter.notice(1100, 'lost')
        assert results() == baseline
        session.disconnect()
        assert results() == baseline
    asyncio.run(scenario())
    assert [path.read_bytes() for path in (sources.snapshot, sources.user)] == original


def test_shutdown_during_probe_and_settings_change_during_retry(tmp_path):
    async def scenario():
        session = BrokerConnection(Fake, retry_delays=(.01,), quote_seconds=30)
        await session.connect(BrokerEndpoint())
        adapter = session._adapter
        test = asyncio.create_task(session.test_market(2))
        await until(lambda: adapter.subscriptions == 1)
        await session.shutdown()
        await test
        assert adapter.closes == 1 and session.test_status == 'Test interrupted'
        await session.connect(BrokerEndpoint())
        session._adapter.lost()
        new = BrokerEndpoint(port=7497)
        await session.save_settings(tmp_path/'settings.sqlite', new)
        await asyncio.sleep(.03)
        assert session.state == 'Disconnected' and session.load_settings(tmp_path/'settings.sqlite') == new
        assert not session.book.accounts and not session.quotes
    asyncio.run(scenario())


def test_market_batch_shares_subscription_owner_and_excludes_account_book():
    async def scenario():
        session = BrokerConnection(Fake, quote_seconds=.08, batch_seconds=.08)
        assert (await session.market_batch(2)).status == 'Disconnected'
        await session.connect(BrokerEndpoint())
        adapter = session._adapter
        adapter.book.positions['PAPER-A', 2] = (Instrument.read(contract()), Decimal(7), utcnow())
        adapter.book.balances['PAPER-A', 'BuyingPower', 'USD'] = (Decimal(999), utcnow())
        original_subscribe = adapter.subscribe

        def subscribe(contracts, quotes, mode):
            original_subscribe(contracts, quotes, mode)
            stock, option = quotes
            stock.mode, option.mode = 1, 3
            stock.record('Bid', '', Decimal('9.90'), delayed=False)
            stock.record('Ask', '', Decimal('10.00'), delayed=False)
            option.record('Bid', '', Decimal('1.25'), delayed=True)
            option.error_code = 10090

        adapter.subscribe = subscribe
        request = asyncio.create_task(session.market_batch(2))
        await until(lambda: adapter.subscriptions == 1)
        assert not session.can_test
        assert (await session.market_batch(2)).status == 'Busy'
        await session.test_market(2)
        result = await request
        assert result.status == 'Partial' and 'permissions' in result.message
        assert adapter.cancellations == 1 and adapter.subscriptions == 1
        assert tuple(quote.contract.con_id for quote in result.quotes) == (1, 2)
        assert not hasattr(result, 'book')
        assert session.book.positions['PAPER-A', 2][1] == 7
        assert session.book.balances['PAPER-A', 'BuyingPower', 'USD'][0] == 999
        assert result.quotes[1].feed_mode == 3
        assert ('Delta', 'Model') not in result.quotes[1].values
        generation = result.generation
        adapter.notice(2103, 'Market data farm disconnected:us')
        assert session.market_generation != generation
        assert result.quotes[0].current_value('Bid', '', monotonic()) is None
        session.disconnect()

    asyncio.run(scenario())


def test_market_batch_invalidation_and_failure_paths():
    async def scenario():
        session = BrokerConnection(Fake, quote_seconds=.08, batch_seconds=.06)
        await session.connect(BrokerEndpoint())
        adapter = session._adapter
        request = asyncio.create_task(session.market_batch(2))
        await until(lambda: adapter.subscriptions == 1)
        adapter.notice(1100, 'Upstream lost')
        result = await request
        assert result.status == 'Interrupted' and len(result.quotes) == 2
        assert all(quote.generation > 0 for quote in result.quotes)
        assert adapter.cancellations == 1
        assert (await session.market_batch(2)).status == 'Unavailable'
        adapter.notice(1102, 'Upstream restored')
        await until(lambda: session.account_status == 'Synchronized')
        assert (await session.market_batch(2)).status == 'Timed out'
        assert adapter.cancellations == 2

        original_subscribe = adapter.subscribe

        def no_permission(contracts, quotes, mode):
            original_subscribe(contracts, quotes, mode)
            quotes[1].error_code = 354

        adapter.subscribe = no_permission
        assert (await session.market_batch(2)).status == 'Entitlement unavailable'
        assert adapter.cancellations == 3

        async def timed_out(option_id):
            raise TimeoutError

        adapter.resolve = timed_out
        assert 'contract lookup' in (await session.market_batch(2)).message
        assert adapter.cancellations == 4
        await session.test_market(2)
        assert session.test_status == 'Market-data test failed · Contract lookup timed out.'
        session.disconnect()

    asyncio.run(scenario())


def test_quote_provenance_rejects_mixed_modes_and_expired_observations():
    wrapper = SimpleNamespace(**{name: lambda *args: None for name in
                                ['marketDataType', 'priceSizeTick', 'tickSize', 'tickString']})
    wrapper.reqId2Ticker = {7: object()}
    q = Quote(Instrument.read(contract()))
    cb = _Callbacks(SimpleNamespace(streams={7: q}, market_available=True), wrapper)
    cb.priceSizeTick(7, 66, 1.25, 3)
    cb.tickString(7, 88, '1750000000')
    assert q.mode is None and q.feed_mode == 3 and q.delayed_ticks
    assert q.current_value('Bid', '', monotonic()).value == Decimal('1.25')
    cb.marketDataType(7, 4)
    assert q.current_value('Bid size', '', monotonic()).value == 3
    cb.marketDataType(7, 1)
    assert not q.delayed_ticks and q.last_trade_time is None
    assert q.current_value('Bid', '', monotonic()) is None
    cb.priceSizeTick(7, 67, 1.30, 5)
    assert q.current_value('Ask', '', monotonic()) is None
    cb.priceSizeTick(7, 2, 1.35, 6)
    ask = q.current_value('Ask', '', monotonic())
    assert ask.value == Decimal('1.35')
    assert q.current_value('Ask', '', ask.tick_time + 60) is None
    cb.tickSize(7, 3, 0)
    assert q.current_value('Ask', '', monotonic()) is None
    assert q.current_value('Ask size', '', monotonic()).value == 0
    cb.priceSizeTick(7, 2, 1.35, 6)
    cb.tickSize(7, 3, -1)
    assert q.current_value('Ask', '', monotonic()) is None
    assert q.current_value('Ask size', '', monotonic()) is None


def _comparison_adapter(strikes):
    adapter = object.__new__(IBKRAdapter)
    adapter._discovery_cache = {}
    stock, anchor = contract('STK', 1), contract()
    anchor.tradingClass = 'TEST'

    async def resolve(option_id):
        assert option_id == 2
        return stock, anchor

    async def chains(underlying):
        assert underlying is stock
        return [SimpleNamespace(exchange='SMART', underlyingConId='1', tradingClass='TEST',
                                multiplier='100', expirations=['20991215'], strikes=strikes)]

    adapter.resolve = resolve
    adapter._option_chains = chains
    return adapter


def test_comparison_keeps_completed_exact_matches_on_timeout(monkeypatch):
    async def scenario():
        adapter = _comparison_adapter([8, 9, 10, 11, 12])
        cancelled = []

        async def qualify(stock, anchor, expiry, strike):
            if strike == 9:
                result = contract(con_id=99)
                result.strike = strike
                return result
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(strike)

        adapter._comparison_contract = qualify
        contracts, message = await adapter.resolve_comparison(2)
        assert tuple(item.conId for item in contracts) == (1, 2, 99)
        assert sorted(cancelled) == [8, 11, 12]
        assert 'timed out' in message and '1 qualified' in message

    monkeypatch.setattr('repository.ibkr_api.COMPARISON_QUALIFICATION_SECONDS', .05)
    asyncio.run(scenario())


def test_comparison_probes_no_more_than_ten_exact_strikes_per_side():
    async def scenario():
        adapter = _comparison_adapter([strike / 10 for strike in range(1, 200)])
        probed = []

        async def qualify(stock, anchor, expiry, strike):
            probed.append(strike)
            return None

        adapter._comparison_contract = qualify
        contracts, message = await adapter.resolve_comparison(2)
        assert tuple(item.conId for item in contracts) == (1, 2)
        assert sorted(probed) == [strike / 10 for strike in range(90, 111) if strike != 100]
        assert 'qualified 0 of 4' in message

    asyncio.run(scenario())


def test_discovery_keeps_only_exact_unambiguous_contracts_and_reuses_verified_series():
    async def scenario():
        adapter = object.__new__(IBKRAdapter)
        adapter._discovery_cache = {}
        adapter._next_symbol_search = 0
        adapter._contract = SimpleNamespace
        expiry = date(2099, 12, 15)
        stock = contract('STK', 1)
        stock.primaryExchange, stock.description = 'PRIMARY', 'Test stock'
        requests = []

        async def symbols(text):
            assert text == 'TEST'
            return [SimpleNamespace(contract=sample, derivativeSecTypes=derivatives) for sample, derivatives in (
                (contract('IND', 7), ['OPT']), (contract('STK', 8), []), (stock, ['OPT']),
            )]

        def series(exchange, underlying_id, trading_class, multiplier, expirations):
            return SimpleNamespace(exchange=exchange, underlyingConId=underlying_id, tradingClass=trading_class,
                                   multiplier=multiplier, expirations=expirations, strikes={110, 120})

        async def chains(underlying):
            assert underlying is stock
            requests.append(('chains',))
            return [
                series('SMART', '1', 'TEST', '100', ['20991375', '20991215', '20001215']),
                series('SMART', 99, 'TEST', '100', ['20991216']),
                series('SMART', 1, 'TEST1', '100', ['20991217']),
                series('SMART', 1, 'TEST', '50', ['20991218']),
                series('OTHER', 1, 'TEST', '100', ['20991219']),
            ]

        def option(con_id, strike, under_id=1, **alternates):
            item = contract(con_id=con_id)
            item.strike, item.tradingClass, item.exchange = strike, 'TEST', 'SMART'
            item.__dict__.update(alternates)
            return SimpleNamespace(contract=item, underConId=under_id, validExchanges='SMART,OTHER')

        anchor = option(102, 12)

        async def details(request):
            if hasattr(request, 'conId'):
                requests.append(('id', request.conId))
                if request.conId == 102:
                    return [anchor]
                assert request.conId == 1
                return [SimpleNamespace(contract=stock)]
            requests.append(('series', request.right))
            assert request.lastTradeDateOrContractMonth == '20991215'
            assert request.right == 'P' and request.tradingClass == 'TEST'
            assert request.exchange == 'SMART' and request.currency == 'USD'
            assert request.symbol == 'TEST' and request.multiplier == '100' and request.secType == 'OPT'
            assert not hasattr(request, 'strike')
            return [
                option(101, 11), option(101, 11), anchor, option(103, 13, exchange='OTHER'),
                option(104, 14), option(105, 14), option(106, 10, 99), option(107, 9, currency='CAD'),
                option(108, 15, right='C'), option(109, 16, tradingClass='TEST1'),
                option(110, 17, multiplier='50'), option(111, 18, lastTradeDateOrContractMonth='20991216'),
                option(112, 19), option(112, 20),
            ]

        async def request(method, value):
            assert method == 'reqMatchingSymbols'
            return await symbols(value)

        adapter._metadata_request = request
        adapter._contract_details = details
        adapter._option_chains = chains
        assert await adapter.search_underlyings('TEST') == (UnderlyingChoice(1, 'TEST', 'USD', 'PRIMARY', 'Test stock'),)
        assert await adapter.option_expirations(1) == (expiry,)
        strikes = await adapter.option_strikes(1, expiry, 'P')
        assert [(item.con_id, item.underlying_id, item.strike) for item in strikes] == [
            (101, 1, '11'), (102, 1, '12'), (103, 1, '13'),
        ]
        assert requests == [('id', 1), ('chains',), ('series', 'P')]
        assert await adapter.option_strikes(1, expiry, 'P') == strikes
        compare, message = await adapter.resolve_comparison(102)
        assert not message and [item.conId for item in compare] == [1, 102, 101, 103]
        assert requests == [('id', 1), ('chains',), ('series', 'P'), ('id', 102), ('id', 1)]
        adapter.invalidate_contract_discovery()
        assert await adapter.option_expirations(1) == (expiry,)
        assert requests[-2:] == [('id', 1), ('chains',)]

    asyncio.run(scenario())


def test_discovery_excludes_other_requests_and_invalidates_on_disconnect():
    async def scenario():
        session = BrokerConnection(Fake)
        with pytest.raises(ValueError, match='Connect to IBKR'):
            await session.search_underlyings('TEST')
        await session.connect(BrokerEndpoint())
        started = asyncio.Event()

        async def slow_search(symbol):
            assert symbol == 'TEST'
            started.set()
            await asyncio.Event().wait()

        session._adapter.search_underlyings = slow_search
        pending = asyncio.create_task(session.search_underlyings(' TEST '))
        await asyncio.wait_for(started.wait(), 2)
        assert (await session.market_batch(2)).status == 'Busy'
        with pytest.raises(ValueError, match='Another IBKR request'):
            await session.option_expirations(1)
        with pytest.raises(ValueError, match='unexpired expiration'):
            await session.option_strikes(1, date(2000, 1, 1), 'P')
        adapter = session._adapter
        adapter.notice(2103, 'Market data farm disconnected:us')
        with pytest.raises(ValueError, match='connection changed'):
            await pending
        assert session._discovery is None and adapter.discovery_invalidations == 1
        with pytest.raises(ValueError, match='connection is unavailable'):
            await session.option_expirations(1)
        await session.shutdown()

    asyncio.run(scenario())


def test_discovery_timeout_releases_session(monkeypatch):
    async def scenario():
        session = BrokerConnection(Fake)
        await session.connect(BrokerEndpoint())

        async def blocked(_):
            await asyncio.Event().wait()

        session._adapter.search_underlyings = blocked
        with pytest.raises(ValueError, match='contract lookup in time'):
            await session.search_underlyings('TEST')
        assert session.can_test
        await session.shutdown()

    monkeypatch.setattr('engine.ibkr_connection.CONTRACT_DISCOVERY_SECONDS', .01)
    asyncio.run(scenario())


def test_price_and_size_ticks_ignore_cancelled_requests_and_keep_active_tickers():
    forwarded = []
    wrapper = SimpleNamespace(
        reqId2Ticker={7: object(), 8: object()},
        priceSizeTick=lambda req, *_: forwarded.append(('price', req)),
        tickSize=lambda req, *_: forwarded.append(('size', req)),
    )
    quote = Quote(Instrument.read(contract()))
    adapter = SimpleNamespace(streams={7: quote}, market_available=True)
    callbacks = _Callbacks(adapter, wrapper)

    callbacks.priceSizeTick(7, 1, 1.25, 3)
    callbacks.tickSize(7, 0, 2)
    del adapter.streams[7]
    del wrapper.reqId2Ticker[7]
    callbacks.priceSizeTick(7, 1, 1.30, 6)
    callbacks.tickSize(7, 0, 5)
    callbacks.priceSizeTick(8, 1, 1.40, 7)
    callbacks.tickSize(8, 0, 6)

    assert forwarded == [('price', 7), ('size', 7), ('price', 8), ('size', 8)]
    assert quote.values['Bid', ''].value == Decimal('1.25')
    assert quote.values['Bid size', ''].value == 2


@pytest.mark.parametrize("code", [354, 10089, 10168, 10186, 10197])
def test_hard_market_denial_retires_previous_and_inflight_ticks(code):
    quote = Quote(Instrument.read(contract()), mode=1)
    adapter = object.__new__(IBKRAdapter)
    adapter.streams = {7: quote}
    adapter.market_available = True
    adapter.on_notice = lambda *_: None
    wrapper = SimpleNamespace(reqId2Ticker={7: object()}, priceSizeTick=lambda *args: None)
    callbacks = _Callbacks(adapter, wrapper)

    callbacks.priceSizeTick(7, 1, 1.25, 4)
    original = quote.current_value("Bid", "", monotonic())
    assert original.value == Decimal("1.25")
    adapter._error(7, 10090, "Partial data", None)
    assert quote.current_value("Bid", "", monotonic()) is original

    adapter._error(7, code, "Market data unavailable", None)
    callbacks.priceSizeTick(7, 1, 1.50, 4)
    adapter._error(7, 10090, "Late partial-data message", None)
    assert quote.error_code == code
    assert original.stale(quote.generation, monotonic())
    assert quote.values["Bid", ""] is original
    assert quote.current_value("Bid", "", monotonic()) is None


def test_settings_market_test_does_not_subscribe_after_outage_during_qualification():
    async def scenario():
        session = BrokerConnection(Fake, quote_seconds=0)
        await session.connect(BrokerEndpoint())
        adapter = session._adapter
        started = asyncio.Event()
        ready = asyncio.Event()

        async def resolve(option_id):
            started.set()
            await ready.wait()
            return adapter.pair

        adapter.resolve = resolve
        pending = asyncio.create_task(session.test_market(2))
        try:
            await started.wait()
            adapter.notice(2103, "Market data farm disconnected: TEST")
            ready.set()
            await pending
            assert not session.can_test
            assert adapter.subscriptions == 0
            assert session.test_status == "Test interrupted"
        finally:
            await session.shutdown()

    asyncio.run(scenario())
