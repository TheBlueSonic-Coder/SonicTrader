"""One optional, process-local observer of the active Gateway/TWS session."""

import asyncio
from contextlib import suppress

from repository.ibkr_api import AccountBook, BALANCE_LABELS, FEED_MODES, LEDGER_LABELS, IBKRAdapter, Instrument, Quote, utcnow
from repository.user_store import BrokerEndpoint, load_broker_endpoint, save_broker_endpoint


class BrokerConnection:
    def __init__(self, factory=IBKRAdapter, *, retry_delays=(2, 5, 15), quote_seconds=15):
        self.factory = factory
        self.retry_delays = retry_delays
        self.quote_seconds = quote_seconds
        self.endpoint = BrokerEndpoint()
        self.state = 'Disconnected'
        self.detail = ''
        self.sync_time = None
        self.protocol = None
        self.book = AccountBook()
        self.account_status = 'Disconnected'
        self.quotes = []
        self.test_status = ''
        self.requested_mode = None
        self._adapter = None
        self._attempt = self._recovery = self._sync = self._test = None
        self._generation = 0
        self._upstream = True
        self._farms_down = set()
        self._pair = None
        self._saved = asyncio.Lock()

    @staticmethod
    def load_settings(path):
        return load_broker_endpoint(path)

    async def save_settings(self, path, endpoint):
        async with self._saved:
            if self.endpoint != endpoint:
                self.disconnect()
                self.book, self.quotes, self.sync_time = AccountBook(), [], None
            await asyncio.to_thread(save_broker_endpoint, path, endpoint)
            self.endpoint = endpoint

    def _cancel(self, name):
        task = getattr(self, name)
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
        setattr(self, name, None)

    def _invalidate_market(self):
        for quote in self.quotes:
            quote.generation += 1

    def _release(self):
        self._generation += 1
        self._cancel('_test')
        self._cancel('_sync')
        self._cancel('_attempt')
        self._pair = None
        if self.test_status in ('Resolving contracts', 'Receiving market data'):
            self.test_status = 'Test interrupted'
        adapter, self._adapter = self._adapter, None
        if adapter:
            adapter.close()
        self._invalidate_market()
        self.account_status = 'Stale' if self.book.accounts else 'Disconnected'

    def disconnect(self):
        self._cancel('_recovery')
        self._release()
        self.state, self.detail = 'Disconnected', ''

    async def shutdown(self):
        tasks = [task for task in (self._test, self._sync, self._attempt, self._recovery) if task]
        self.disconnect()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def connect(self, endpoint):
        if (self.state in ('Connecting', 'Connected', 'Recovering') or self._saved.locked()
                or (self._attempt and not self._attempt.done())):
            return
        self.disconnect()
        if endpoint != self.endpoint:
            self.book, self.quotes, self.sync_time = AccountBook(), [], None
        self.endpoint = endpoint
        await self._start_attempt()

    async def _start_attempt(self):
        self._attempt = asyncio.create_task(self._open())
        with suppress(asyncio.CancelledError):
            await self._attempt

    async def _open(self):
        self.state, self.detail, self.protocol = 'Connecting', '', None
        self._upstream, self._farms_down = True, set()
        generation = self._generation
        try:
            adapter = self.factory(lambda: self._lost(generation),
                                   lambda code, msg: self._notice(generation, code, msg))
            self._adapter = adapter
            async with asyncio.timeout(15):
                self.protocol = await adapter.open(self.endpoint)
            if generation != self._generation:
                return
            self.state = 'Connected'
            self.book = adapter.book
            if self._upstream:
                await self._start_sync(initial=True)
        except Exception as exc:
            if generation == self._generation:
                self._release()
                self.state = 'Connection failed'
                self.detail = self._failure(exc)

    @staticmethod
    def _failure(exc):
        if isinstance(exc, TimeoutError):
            return 'Timed out. Check the socket port, API access prompt, and whether the client ID is already in use.'
        if isinstance(exc, ConnectionRefusedError):
            return 'Connection refused. Sign in to Gateway or TWS and check the configured API socket port.'
        return str(exc) or type(exc).__name__

    async def _start_sync(self, initial=False):
        self._sync = asyncio.create_task(self._synchronize(initial))
        with suppress(asyncio.CancelledError):
            await self._sync

    async def _synchronize(self, initial):
        generation, adapter = self._generation, self._adapter
        self.account_status = 'Synchronizing'
        try:
            async with asyncio.timeout(12):
                await adapter.synchronize(initial)
        except Exception as exc:
            if self._generation == generation and self._upstream:
                self.book = adapter.book
                self.account_status = 'Incomplete'
                reason = 'Timed out waiting for the broker snapshot.' if isinstance(exc, TimeoutError) else str(exc)
                self.detail = f'Account synchronization · {reason}'
            return
        if self._generation == generation and self._upstream:
            self.book, self.sync_time = adapter.book, utcnow()
            self.account_status = 'Synchronized'

    def _lost(self, generation):
        if generation != self._generation or self.state == 'Connecting':
            return  # connectAsync reports failures during the handshake.
        self._release()
        self.state, self.detail = 'Recovering', 'Gateway socket closed.'
        if self._recovery is None or self._recovery.done():
            self._recovery = asyncio.create_task(self._retry())

    async def _retry(self):
        for delay in self.retry_delays:
            self.state, self.detail = 'Recovering', f'Retrying the same endpoint in {delay} seconds.'
            await asyncio.sleep(delay)
            await self._start_attempt()
            if self.state in ('Connected', 'Settings required', 'Disconnected'):
                return
        self.state = 'Connection failed'
        self.detail = f'Automatic retries exhausted. {self.detail} Use Connect to retry.'

    def _notice(self, generation, code, message):
        if generation != self._generation:
            return
        if code in (326, 1300):
            self.disconnect()
            self.state, self.detail = 'Settings required', f'IBKR {code} · {message}'
            return
        adapter = self._adapter
        if code == 1100:
            self._upstream = adapter.market_available = False
            self._invalidate_market()
            self.account_status, self.detail = 'Stale', f'IBKR {code} · {message}'
        elif code in (1101, 1102):
            if self._upstream and code == 1102:
                return
            if self._upstream:
                self._invalidate_market()
            self._upstream = True
            adapter.market_available = not self._farms_down
            self.detail = f'IBKR {code} · upstream restored'
            if self.state == 'Connecting':
                return
            # Position callbacks have no request ID. A second outage during an
            # unfinished snapshot needs a new socket to isolate the two snapshots.
            if self._sync and not self._sync.done():
                self._lost(generation)
                return
            if code == 1101 and self._pair:
                try:
                    adapter.cancel_quotes(subscriptions_lost=True)
                    adapter.subscribe(self._pair, self.quotes, self.requested_mode)
                except Exception as exc:
                    self._cancel('_test')
                    self.test_status = f'Market-data recovery failed · {exc}'
            self._sync = asyncio.create_task(self._synchronize(False))
        elif code in (2103, 2104):
            farm = message.rsplit(':', 1)[-1].strip().lower()
            if code == 2103:
                self._farms_down.add(farm)
                self._invalidate_market()
                self.detail = f'IBKR {code} · {message}'
            else:
                self._farms_down.discard(farm)
                if not self._farms_down and self.detail.startswith('IBKR 2103'):
                    self.detail = ''
            adapter.market_available = self._upstream and not self._farms_down
        elif code not in (2106, 2107, 2108, 2158):
            self.detail = f'IBKR {code} · {message}'

    @property
    def connection_status(self):
        if self.state == 'Connected' and not self._upstream:
            return 'Gateway connected · IBKR upstream unavailable'
        return self.state

    @property
    def can_test(self):
        return self.state == 'Connected' and self._upstream and not (self._test and not self._test.done())

    async def test_market(self, option_id, mode=3, on_resolved=None):
        if not self.can_test:
            return
        if type(option_id) is not int or not 0 < option_id <= 2147483647 or mode not in FEED_MODES:
            raise ValueError('Enter a positive option conId and select a market-data mode.')
        self._test = asyncio.create_task(self._market(option_id, mode, on_resolved))
        with suppress(asyncio.CancelledError):
            await self._test

    async def _market(self, option_id, mode, on_resolved):
        adapter, generation = self._adapter, self._generation
        self.quotes, self.requested_mode, self.test_status = [], mode, 'Resolving contracts'
        try:
            async with asyncio.timeout(12):
                pair = await adapter.resolve(option_id)
            if not self._upstream or generation != self._generation:
                self.test_status = 'Test interrupted'
                return
            self.quotes = [Quote(Instrument.read(contract)) for contract in pair]
            self._pair, self.test_status = pair, 'Receiving market data'
            if on_resolved:
                on_resolved()
            adapter.subscribe(pair, self.quotes, mode)
            await asyncio.sleep(self.quote_seconds)
            self.test_status = 'Test finished'
        except Exception as exc:
            reason = 'Contract lookup timed out.' if isinstance(exc, TimeoutError) else str(exc)
            self.test_status = f'Market-data test failed · {reason}'
        finally:
            if self._generation == generation:
                self._pair = None
                adapter.cancel_quotes()


broker_connection = BrokerConnection()
