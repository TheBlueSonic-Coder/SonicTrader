"""One optional, process-local observer of the active Gateway/TWS session."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import date
from time import monotonic

from repository.ibkr_api import (
    AccountBook, BALANCE_LABELS, COMPETING_MARKET_SESSION, FEED_MODES, LEDGER_LABELS,
    IBKRAdapter, Instrument, Quote, UnderlyingChoice, utcnow,
)
from repository.user_store import BrokerEndpoint, load_broker_endpoint, save_broker_endpoint

MARKET_ENTITLEMENT_ERRORS = {354, 10089, 10090, 10167, 10168, 10186}
CONTRACT_DISCOVERY_SECONDS = 20


def _valid_contract_id(con_id):
    return type(con_id) is int and 0 < con_id <= 2147483647


@dataclass(frozen=True)
class MarketBatch:
    quotes: tuple[Quote, ...] = ()
    message: str = ''
    generation: int = 0
    status: str = 'Received'


class BrokerConnection:
    def __init__(self, factory=IBKRAdapter, *, retry_delays=(2, 5, 15), quote_seconds=15, batch_seconds=5):
        self.factory = factory
        self.retry_delays = retry_delays
        self.quote_seconds = quote_seconds
        self.batch_seconds = batch_seconds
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
        self.market_generation = 0
        self._batch = None
        self._discovery = None
        self._batch_quotes = ()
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

    def _invalidate_quote_snapshots(self):
        self.market_generation += 1
        for quote in (*self.quotes, *self._batch_quotes):
            quote.invalidate()

    def _invalidate_market(self):
        self._invalidate_quote_snapshots()
        if self._adapter is not None:
            self._adapter.invalidate_contract_discovery()
        for task in (self._batch, self._discovery):
            if task is not None and not task.done():
                task.cancel()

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
        tasks = [task for task in (self._test, self._batch, self._discovery, self._sync, self._attempt, self._recovery)
                 if task]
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
        if code == COMPETING_MARKET_SESSION:
            self._invalidate_quote_snapshots()
            self.detail = f'IBKR {code} · {message}'
        elif code == 1100:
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
        return (self.state == 'Connected' and self._upstream and not self._farms_down
                and self._batch is None and self._discovery is None and not (self._test and not self._test.done()))

    async def search_underlyings(self, symbol: str) -> tuple[UnderlyingChoice, ...]:
        symbol = symbol.strip() if isinstance(symbol, str) else ''
        if not (1 <= len(symbol) <= 48 and symbol.isprintable() and any(c.isalnum() for c in symbol)):
            raise ValueError('Enter a ticker or company name to find an underlying.')
        return await self._discover('search_underlyings', symbol)

    async def option_expirations(self, underlying_id: int) -> tuple[date, ...]:
        if not _valid_contract_id(underlying_id):
            raise ValueError('Select an underlying before loading expirations.')
        return await self._discover('option_expirations', underlying_id)

    async def option_strikes(self, underlying_id: int, expiry: date, right: str) -> tuple[Instrument, ...]:
        if not _valid_contract_id(underlying_id) or type(expiry) is not date or expiry < date.today():
            raise ValueError('Choose an underlying and an unexpired expiration date.')
        if right not in ('P', 'C'):
            raise ValueError('Select Put or Call before loading strikes.')
        return await self._discover('option_strikes', underlying_id, expiry, right)

    async def _discover(self, method, *args):
        if self.state != 'Connected':
            raise ValueError('Connect to IBKR in Settings to look up contracts.')
        if not self._upstream or self._farms_down:
            raise ValueError('The IBKR connection is unavailable. Try again when it reconnects.')
        if not self.can_test:
            raise ValueError('Another IBKR request is running. Try again when it finishes.')
        generation = self.market_generation
        task = self._discovery = asyncio.create_task(getattr(self._adapter, method)(*args))
        try:
            async with asyncio.timeout(CONTRACT_DISCOVERY_SECONDS):
                result = await task
            if generation != self.market_generation:
                raise ValueError('The IBKR connection changed during this lookup. Try again.')
            return result
        except asyncio.CancelledError:
            if generation != self.market_generation:
                raise ValueError('The IBKR connection changed during this lookup. Try again.') from None
            raise
        except TimeoutError:
            raise ValueError('IBKR did not finish the contract lookup in time. Try again.') from None
        except ValueError:
            raise
        except Exception:
            raise ValueError('IBKR could not complete the contract lookup. Try again.') from None
        finally:
            if self._discovery is task:
                self._discovery = None

    async def market_batch(self, option_id: int, mode=3, *, compare=False) -> MarketBatch:
        """Collect one bounded quote batch on the read-only session."""
        if not _valid_contract_id(option_id) or mode not in FEED_MODES:
            raise ValueError('Enter a positive option conId and select a market-data mode.')
        generation = self.market_generation
        if self.state != 'Connected':
            return MarketBatch(message='Connect to IBKR in Settings to request market data.',
                               generation=generation, status='Disconnected')
        if not self._upstream or self._farms_down:
            return MarketBatch(message='The IBKR market-data connection is unavailable. Try again when it reconnects.',
                               generation=generation, status='Unavailable')
        if not self.can_test:
            return MarketBatch(message='Another IBKR request is running. Try again when it finishes.',
                               generation=generation, status='Busy')
        self._batch_quotes = ()
        task = self._batch = asyncio.create_task(self._collect_market_batch(option_id, mode, compare))
        try:
            return await task
        except asyncio.CancelledError:
            if generation == self.market_generation:
                raise
            return MarketBatch(self._batch_quotes, 'The IBKR market-data connection changed during this request.',
                               generation, 'Interrupted')
        finally:
            if self._batch is task:
                self._batch = None

    async def _collect_market_batch(self, option_id, mode, compare):
        adapter, connection = self._adapter, self._generation
        generation = self.market_generation
        quotes = ()
        try:
            if compare:
                contracts, qualification = await adapter.resolve_comparison(option_id)
            else:
                async with asyncio.timeout(12):
                    contracts, qualification = await adapter.resolve(option_id), ''
            quotes = self._batch_quotes = tuple(self._market_quotes(contracts))
            adapter.subscribe(contracts, quotes, mode)
            await asyncio.sleep(self.batch_seconds)
            return self._market_batch_result(quotes, qualification, generation)
        except TimeoutError:
            return MarketBatch(quotes, 'IBKR did not finish the contract lookup in time.', generation, 'Timed out')
        except ValueError as exc:
            return MarketBatch(quotes, str(exc), generation, 'Unavailable')
        except Exception:
            return MarketBatch(quotes, 'IBKR could not complete the market-data request.', generation, 'Unavailable')
        finally:
            if connection == self._generation:
                adapter.cancel_quotes()

    @staticmethod
    def _market_quotes(contracts):
        underlying_id = contracts[0].conId
        return [Quote(Instrument.read(contract, underlying_id=underlying_id if contract.secType == 'OPT' else None))
                for contract in contracts]

    @staticmethod
    def _market_batch_result(quotes, qualification, generation):
        now = monotonic()
        pairs = [(quote.current_value('Bid', '', now), quote.current_value('Ask', '', now)) for quote in quotes]
        complete = sum(bid is not None and ask is not None and bid.value <= ask.value for bid, ask in pairs)
        observed = any(bid is not None or ask is not None for bid, ask in pairs)
        errors = {quote.error_code for quote in quotes if quote.error_code is not None}
        if COMPETING_MARKET_SESSION in errors:
            message = 'IBKR reported a competing market-data session.'
            status = 'Unavailable'
        elif errors & MARKET_ENTITLEMENT_ERRORS:
            message = 'IBKR reported limited or unavailable market-data permissions.'
            status = 'Partial' if observed else 'Entitlement unavailable'
        elif errors:
            message = 'IBKR could not supply all requested quote data.'
            status = 'Partial' if observed else 'Unavailable'
        elif complete == len(quotes) and not qualification:
            message = 'Received bid and ask for every requested instrument.'
            status = 'Received'
        elif observed:
            message = f'Received two-sided prices for {complete} of {len(quotes)} requested instruments.'
            status = 'Partial'
        elif any(q.current_value('Delta', 'Model', now) is not None or q.feed_mode is not None for q in quotes):
            message = 'IBKR returned market-data information without a usable bid or ask.'
            status = 'Unavailable'
        else:
            message = 'IBKR returned no usable bid or ask during the quote window.'
            status = 'Timed out'
        return MarketBatch(quotes, ' '.join(filter(None, (qualification, message))), generation, status)

    async def test_market(self, option_id, mode=3, on_resolved=None):
        if not self.can_test:
            return
        if not _valid_contract_id(option_id) or mode not in FEED_MODES:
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
            if not self._upstream or self._farms_down or generation != self._generation:
                self.test_status = 'Test interrupted'
                return
            self.quotes = self._market_quotes(pair)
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
