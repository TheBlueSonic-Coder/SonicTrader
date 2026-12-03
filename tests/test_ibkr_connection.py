"""Session and data-quality regressions. All broker and investor data are synthetic."""

import asyncio
from datetime import timedelta
from decimal import Decimal
import sqlite3
from types import SimpleNamespace

import pytest

from engine.ibkr_connection import BrokerConnection
from repository.ibkr_api import AccountBook, Instrument, Quote, _Callbacks, utcnow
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
