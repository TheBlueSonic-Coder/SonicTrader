"""Read-only IBKR socket adapter. The optional client is loaded on the running UI loop."""

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Callable

from repository.user_store import BrokerEndpoint


BALANCE_LABELS = {
    'TotalCashValue': 'Total cash value', 'SettledCash': 'Settled cash',
    'CashBalance': 'Currency cash balance', 'BuyingPower': 'Buying power',
    'AvailableFunds': 'Available funds', 'InitMarginReq': 'Initial margin requirement',
    'MaintMarginReq': 'Maintenance margin requirement', 'ExcessLiquidity': 'Excess liquidity',
    'NetLiquidation': 'Net liquidation',
}
FEED_MODES = {1: 'Live', 2: 'Frozen', 3: 'Delayed', 4: 'Delayed frozen'}
LEDGER_LABELS = {'$LEDGER-CashBalance': 'Currency cash balance', '$LEDGER-SettledCash': 'Settled cash'}
PRICE_TICKS = {1: 'Bid', 2: 'Ask', 4: 'Last', 66: 'Bid', 67: 'Ask', 68: 'Last'}
SIZE_TICKS = {0: 'Bid', 3: 'Ask', 69: 'Bid', 70: 'Ask'}
MAX_COMPARISON_NEIGHBOURS = 2
MAX_COMPARISON_PROBES_PER_SIDE = 10
COMPARISON_QUALIFICATION_SECONDS = 7
DISCOVERY_CACHE_SECONDS = 120
DISCOVERY_CACHE_ENTRIES = 16
DISCOVERY_SERIES_LIMIT = 1024
COMPETING_MARKET_SESSION = 10197
MARKET_DATA_DENIALS = frozenset({354, 10089, 10168, 10186, COMPETING_MARKET_SESSION})
GREEK_TICKS = {10: 'Bid', 11: 'Ask', 12: 'Last', 13: 'Model',
               80: 'Bid', 81: 'Ask', 82: 'Last', 83: 'Model'}


def utcnow():
    return datetime.now(timezone.utc)


def number(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    if result.is_finite() and abs(result) < Decimal('1e307'):
        return result
    return None


def standard_equity_series(stock_symbol: str, trading_class: str) -> bool:
    stock = ''.join(c for c in stock_symbol.upper() if c.isascii() and c.isalnum())
    option = ''.join(c for c in trading_class.upper() if c.isascii() and c.isalnum())
    return bool(stock) and stock == option


def _expiry_day(value):
    if isinstance(value, str) and len(value) == 8 and value.isascii() and value.isdigit():
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


@dataclass(frozen=True)
class UnderlyingChoice:
    con_id: int
    symbol: str
    currency: str
    exchange: str
    name: str = ''

    @property
    def label(self) -> str:
        return ' · '.join(filter(None, (self.symbol, self.exchange, self.currency, self.name)))


@dataclass(frozen=True)
class Instrument:
    con_id: int
    kind: str
    symbol: str
    currency: str
    expiry: str
    right: str
    strike: str
    multiplier: str
    trading_class: str = ''
    underlying_id: int | None = None

    @classmethod
    def read(cls, contract, *, underlying_id=None):
        return cls(contract.conId, contract.secType, contract.localSymbol or contract.symbol,
                   contract.currency, contract.lastTradeDateOrContractMonth, contract.right,
                   str(contract.strike) if contract.secType == 'OPT' else '', contract.multiplier,
                   getattr(contract, 'tradingClass', ''), underlying_id)


@dataclass
class AccountBook:
    accounts: tuple[str, ...] = ()
    balances: dict[tuple[str, str, str], tuple[Decimal | None, datetime]] = field(default_factory=dict)
    positions: dict[tuple[str, int], tuple[Instrument, Decimal | None, datetime]] = field(default_factory=dict)
    positions_complete: bool = False
    summary_complete: bool = False

    def position(self, row):
        contract = Instrument.read(row.contract)
        if contract.kind in ('STK', 'OPT'):
            key = (row.account, contract.con_id)
            quantity = number(row.position)
            if quantity == 0:
                self.positions.pop(key, None)
            else:
                self.positions[key] = (contract, quantity, utcnow())


@dataclass(frozen=True)
class MarketValue:
    value: Decimal | None
    received: datetime
    tick_time: float
    generation: int
    delayed: bool | None = None

    def stale(self, generation, now):
        return self.generation != generation or now - self.tick_time >= 60


@dataclass
class Quote:
    contract: Instrument
    mode: int | None = None
    values: dict[tuple[str, str], MarketValue] = field(default_factory=dict)
    last_trade_time: datetime | None = None
    message: str = ''
    generation: int = 0
    error_code: int | None = None
    delayed_trade_time: bool = False

    @property
    def delayed_ticks(self):
        return self.delayed_trade_time or any(
            obs.delayed and obs.generation == self.generation for obs in self.values.values()
        )

    @property
    def feed_mode(self):
        """Use the reported feed, or infer the delayed family from its tick types."""
        return self.mode if self.mode is not None else 3 if self.delayed_ticks else None

    def invalidate(self):
        self.generation += 1
        self.last_trade_time, self.delayed_trade_time = None, False

    def record(self, label, source, value, *, delayed=None):
        self.values[label, source] = MarketValue(value, utcnow(), monotonic(), self.generation, delayed)

    def current_value(self, label, source, now):
        if self.error_code in MARKET_DATA_DENIALS:
            return None
        obs = self.values.get((label, source))
        if obs is None or obs.value is None or obs.stale(self.generation, now):
            return None
        if obs.delayed is not None and self.feed_mode in FEED_MODES:
            if obs.delayed != (self.feed_mode in (3, 4)):
                return None
        return obs


class _Callbacks:
    """Observe per-request receipts before ib_async merges them into cached Tickers."""

    def __init__(self, adapter, wrapper):
        self.adapter = adapter
        self.wrapper = wrapper

    def __getattr__(self, name):
        return getattr(self.wrapper, name)

    def contractDetails(self, req, details):
        if req in self.wrapper._futures:
            self.wrapper.contractDetails(req, details)

    bondContractDetails = contractDetails

    def securityDefinitionOptionParameter(self, req, *args):
        if req in self.wrapper._futures:
            self.wrapper.securityDefinitionOptionParameter(req, *args)

    def _quote_for_receipt(self, req):
        quote = self.adapter.streams.get(req)
        if quote and self.adapter.market_available and quote.error_code not in MARKET_DATA_DENIALS:
            return quote
        return None

    def accountSummary(self, req, account, tag, value, currency):
        if req == self.adapter.summary_id and (tag in BALANCE_LABELS or tag in LEDGER_LABELS):
            self.adapter.book.balances[account, tag, currency] = (number(value), utcnow())

    def accountSummaryEnd(self, req):
        if req == self.adapter.summary_id:
            self.adapter.book.summary_complete = True
        self.wrapper.accountSummaryEnd(req)

    def positionEnd(self):
        self.adapter.book.positions_complete = True
        self.wrapper.positionEnd()

    def marketDataType(self, req, mode):
        self.wrapper.marketDataType(req, mode)
        if quote := self.adapter.streams.get(req):
            if quote.mode is not None and mode != quote.mode:
                quote.invalidate()
            quote.mode = mode

    def priceSizeTick(self, req, tick, price, size):
        # A tick already on the socket can arrive after the ticker has been cancelled.
        if req not in self.wrapper.reqId2Ticker:
            return
        self.wrapper.priceSizeTick(req, tick, price, size)
        quote = self._quote_for_receipt(req)
        if quote and tick in PRICE_TICKS:
            name = PRICE_TICKS[tick]
            value = number(price)
            size = number(size)
            if value is not None and (value < 0 or (name in ('Bid', 'Ask') and (size is None or size <= 0))):
                value = None
            quote.record(name, '', value, delayed=tick >= 66)
            if name in ('Bid', 'Ask'):
                quote.record(f'{name} size', '', size if size is not None and size >= 0 else None,
                             delayed=tick >= 66)

    def tickSize(self, req, tick, size):
        if req not in self.wrapper.reqId2Ticker:
            return
        self.wrapper.tickSize(req, tick, size)
        quote = self._quote_for_receipt(req)
        if quote and tick in SIZE_TICKS:
            name, value = SIZE_TICKS[tick], number(size)
            value = value if value is not None and value >= 0 else None
            quote.record(f'{name} size', '', value, delayed=tick >= 69)
            if value is None or value == 0:
                quote.record(name, '', None, delayed=tick >= 69)

    def tickString(self, req, tick, value):
        self.wrapper.tickString(req, tick, value)
        quote = self._quote_for_receipt(req)
        if quote and tick in (45, 88):
            try:
                quote.last_trade_time = datetime.fromtimestamp(int(value), timezone.utc)
                quote.delayed_trade_time = tick == 88
            except (OSError, OverflowError, ValueError):
                pass

    def tickOptionComputation(self, req, tick, attrib, iv, delta, opt, dividend, gamma, vega, theta, under):
        self.wrapper.tickOptionComputation(req, tick, attrib, iv, delta, opt, dividend, gamma, vega, theta, under)
        quote = self._quote_for_receipt(req)
        if quote and tick in GREEK_TICKS:
            source = GREEK_TICKS[tick]
            for label, raw in (('Underlying price', under), ('Delta', delta), ('Implied volatility', iv)):
                value = number(raw)
                if value is not None and (not -1 <= value <= 1 if label == 'Delta' else value < 0):
                    value = None
                quote.record(label, source, value, delayed=tick >= 80)


class IBKRAdapter:
    def __init__(self, on_lost: Callable[[], None], on_notice: Callable[[int, str], None]):
        try:
            from ib_async import IB, Contract, StartupFetchNONE
        except ImportError as exc:
            raise RuntimeError('IBKR client unavailable. Install the ibkr extra with uv sync --extra ibkr.') from exc
        self._ib = IB()
        self._ib.RaiseRequestErrors = True
        self._contract = Contract
        self._startup = StartupFetchNONE
        # The engine manages resynchronization, including the account subscription on 1102.
        self._ib.errorEvent -= self._ib._onError
        self._ib.errorEvent += self._error
        self._ib.disconnectedEvent += on_lost
        self._ib.positionEvent += self._position
        self._ib.client.decoder.wrapper = _Callbacks(self, self._ib.wrapper)
        self.on_notice = on_notice
        self.book = AccountBook()
        self.summary_id = None
        self.streams = {}
        self._contracts = {}
        self._discovery_cache = {}
        self._next_symbol_search = 0.0
        self.market_available = True

    def _position(self, row):
        self.book.position(row)

    @staticmethod
    def _quote_error(quote, code, message):
        if quote.error_code in MARKET_DATA_DENIALS:
            return
        quote.error_code = code
        quote.message = f'IBKR {code} · {message}'
        if code in MARKET_DATA_DENIALS:
            quote.invalidate()

    def _error(self, req, code, message, contract):
        if code == COMPETING_MARKET_SESSION:
            # The paper feed can be displaced for every instrument, even when IBKR names one request.
            for quote in self.streams.values():
                self._quote_error(quote, code, message)
            self.on_notice(code, message)
        elif quote := self.streams.get(req):
            self._quote_error(quote, code, message)
        elif not (code == 200 and contract is not None and contract.secType == 'OPT' and not contract.conId):
            self.on_notice(code, message)

    async def open(self, endpoint: BrokerEndpoint):
        await self._ib.connectAsync(endpoint.host, endpoint.port, clientId=endpoint.client_id,
                                    timeout=6, readonly=True, fetchFields=self._startup)
        self.book.accounts = tuple(self._ib.managedAccounts())
        return self._ib.client.serverVersion()

    async def synchronize(self, initial=False):
        client = self._ib.client
        if self.summary_id is not None:
            client.cancelAccountSummary(self.summary_id)
            self.summary_id = None
        if not initial:
            client.cancelPositions()
            self.book = AccountBook(tuple(self._ib.managedAccounts()))
            await self._ib.reqPositionsAsync()
        self.summary_id = client.getReqId()
        done = self._ib.wrapper.startReq(self.summary_id)
        tags = ','.join(tag for tag in BALANCE_LABELS if tag != 'CashBalance')
        client.reqAccountSummary(self.summary_id, 'All', tags + ',$LEDGER:ALL')
        await done
        if not (self.book.positions_complete and self.book.summary_complete):
            raise RuntimeError('IBKR did not complete the initial positions and account summary.')

    async def _metadata_request(self, method, *args, contract=None):
        client, wrapper = self._ib.client, self._ib.wrapper
        request_id = client.getReqId()
        completion = wrapper.startReq(request_id, contract)
        try:
            getattr(client, method)(request_id, *args)
            return await completion
        finally:
            # The pinned wrapper retains accumulators after cancellation and explicit results.
            if not completion.done():
                completion.cancel()
            wrapper._endReq(request_id)
            wrapper._results.pop(request_id, None)

    def _contract_details(self, contract):
        return self._metadata_request('reqContractDetails', contract, contract=contract)

    def _option_chains(self, stock):
        return self._metadata_request('reqSecDefOptParams', stock.symbol, '', stock.secType, stock.conId)

    async def _contract_by_id(self, con_id, kind):
        rows = await self._contract_details(self._contract(conId=con_id, exchange='SMART'))
        matches = [row for row in rows if row.contract.conId == con_id and row.contract.secType == kind]
        if len(matches) != 1:
            raise ValueError(f'Expected one {kind} contract for conId {con_id}. Check the IBKR contract ID.')
        return matches[0]

    async def search_underlyings(self, symbol: str) -> tuple[UnderlyingChoice, ...]:
        wait = self._next_symbol_search - monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._next_symbol_search = monotonic() + 1.1
        async with asyncio.timeout(4):
            matches = await self._metadata_request('reqMatchingSymbols', symbol)
        choices = {}
        for sample in matches:
            contract = sample.contract
            if contract.secType == 'STK' and contract.conId > 0 and 'OPT' in sample.derivativeSecTypes:
                choices[contract.conId] = UnderlyingChoice(
                    contract.conId, contract.symbol, contract.currency,
                    contract.primaryExchange, getattr(contract, 'description', ''),
                )
        return tuple(sorted(choices.values(), key=lambda item: (item.symbol.upper() != symbol.upper(), item.label)))

    def _discovery_cached(self, key):
        cached = self._discovery_cache.get(key)
        if cached is not None and monotonic() - cached[0] < DISCOVERY_CACHE_SECONDS:
            return cached[1]
        self._discovery_cache.pop(key, None)
        return None

    def _remember_discovery(self, key, result):
        if len(self._discovery_cache) >= DISCOVERY_CACHE_ENTRIES:
            self._discovery_cache.pop(next(iter(self._discovery_cache)))
        self._discovery_cache[key] = monotonic(), result

    def invalidate_contract_discovery(self):
        self._discovery_cache.clear()

    async def _standard_option_expirations(self, underlying_id: int):
        key = ('expirations', underlying_id)
        cached = self._discovery_cached(key)
        if cached is not None:
            return cached
        stock = (await self._contract_by_id(underlying_id, 'STK')).contract
        chains = await self._option_chains(stock)
        classes_by_day = {}
        for chain in chains:
            if (chain.exchange != 'SMART' or str(chain.underlyingConId) != str(stock.conId)
                    or chain.multiplier != '100' or not standard_equity_series(stock.symbol, chain.tradingClass)):
                continue
            for item in chain.expirations:
                day = _expiry_day(item)
                if day is not None:
                    classes_by_day.setdefault(day, set()).add(chain.tradingClass)
        result = stock, {day: next(iter(classes)) for day, classes in classes_by_day.items() if len(classes) == 1}
        self._remember_discovery(key, result)
        return result

    async def option_expirations(self, underlying_id: int) -> tuple[date, ...]:
        _, classes_by_day = await self._standard_option_expirations(underlying_id)
        today = date.today()
        return tuple(sorted(day for day in classes_by_day if day >= today))

    async def option_strikes(self, underlying_id: int, expiry: date, right: str) -> tuple[Instrument, ...]:
        expiry_code = expiry.strftime('%Y%m%d')
        key = ('strikes', underlying_id, expiry_code, right)
        contracts = self._discovery_cached(key)
        if contracts is None:
            stock, classes_by_day = await self._standard_option_expirations(underlying_id)
            trading_class = classes_by_day.get(expiry)
            if trading_class is None:
                raise ValueError('Choose an available expiration for this underlying.')
            request = self._contract(symbol=stock.symbol, secType='OPT', exchange='SMART', currency=stock.currency,
                                     lastTradeDateOrContractMonth=expiry_code, right=right, multiplier='100',
                                     tradingClass=trading_class)
            try:
                rows = await self._contract_details(request)
            except Exception as exc:
                if getattr(exc, 'code', None) != 200:
                    raise
                rows = []
            if len(rows) > DISCOVERY_SERIES_LIMIT:
                raise ValueError('This expiration returned too many strikes. Choose a different expiration.')

            by_strike = {}
            con_id_strikes = {}
            for row in rows:
                if not self._matches_option_series(row, request, underlying_id):
                    continue
                contract = row.contract
                strike = number(contract.strike)
                if strike is None or strike <= 0:
                    continue
                by_strike.setdefault(strike, {})[contract.conId] = contract
                con_id_strikes.setdefault(contract.conId, set()).add(strike)
            unique = (next(iter(items.values())) for _, items in sorted(by_strike.items()) if len(items) == 1)
            contracts = tuple(contract for contract in unique if len(con_id_strikes[contract.conId]) == 1)
            for contract in contracts:
                contract.exchange = 'SMART'
            self._remember_discovery(key, contracts)
        return tuple(Instrument.read(contract, underlying_id=underlying_id) for contract in contracts)

    async def resolve(self, option_id):
        option = await self._contract_by_id(option_id, 'OPT')
        expiry = option.contract.lastTradeDateOrContractMonth[:8]
        if len(expiry) != 8 or not expiry.isascii() or not expiry.isdigit() or expiry < date.today().strftime('%Y%m%d'):
            raise ValueError('Choose an unexpired option with a known expiry date.')
        if option.underConId <= 0:
            raise ValueError('IBKR did not identify an underlying contract.')
        stock = await self._contract_by_id(option.underConId, 'STK')
        return stock.contract, option.contract

    async def resolve_comparison(self, option_id):
        async with asyncio.timeout(8):
            stock, anchor = await self.resolve(option_id)
        pair = (stock, anchor)
        if not anchor.tradingClass:
            return pair, 'IBKR omitted the anchor trading class. Showing the anchor contract.'
        expiry = anchor.lastTradeDateOrContractMonth[:8]
        cached = self._discovery_cached(('strikes', stock.conId, expiry, anchor.right))
        if cached is not None and any(
            contract.conId == option_id and Instrument.read(contract) == Instrument.read(anchor)
            for contract in cached
        ):
            return (*pair, *self._nearby_contracts(cached, anchor.strike)), ''
        try:
            async with asyncio.timeout(5):
                chains = await self._option_chains(stock)
        except Exception:
            return pair, 'IBKR option-series lookup did not complete. Showing the anchor contract.'
        matching = [chain for chain in chains
                    if (chain.exchange, str(chain.underlyingConId), chain.tradingClass, chain.multiplier)
                    == ('SMART', str(stock.conId), anchor.tradingClass, anchor.multiplier)
                    and expiry in chain.expirations]
        if len(matching) != 1:
            return pair, 'IBKR did not identify one exact SMART series for this anchor. Showing the anchor contract.'
        strikes = sorted({strike for strike in matching[0].strikes if number(strike) is not None and strike > 0})
        lower = list(reversed([strike for strike in strikes if strike < anchor.strike]))
        higher = [strike for strike in strikes if strike > anchor.strike]
        if not (lower or higher):
            return pair, 'IBKR did not list nearby strikes for this series. Showing the anchor contract.'
        lower_matches, higher_matches = {}, {}
        timed_out = False
        try:
            async with asyncio.timeout(COMPARISON_QUALIFICATION_SECONDS):
                await asyncio.gather(
                    self._comparison_side(stock, anchor, expiry, lower, lower_matches),
                    self._comparison_side(stock, anchor, expiry, higher, higher_matches),
                )
        except TimeoutError:
            timed_out = True
        neighbours = self._nearby_contracts((*lower_matches.values(), *higher_matches.values()), anchor.strike)
        expected = min(len(lower), MAX_COMPARISON_NEIGHBOURS) + min(len(higher), MAX_COMPARISON_NEIGHBOURS)
        if timed_out:
            message = f'Nearby qualification timed out. Showing {len(neighbours)} qualified nearby strikes.'
        elif len(neighbours) < expected:
            message = f'IBKR qualified {len(neighbours)} of {expected} nearby strikes within the search limit.'
        else:
            message = ''
        return (*pair, *neighbours), message

    @staticmethod
    def _nearby_contracts(contracts, anchor_strike):
        ordered = sorted(contracts, key=lambda contract: contract.strike)
        lower = [contract for contract in ordered if contract.strike < anchor_strike][-MAX_COMPARISON_NEIGHBOURS:]
        higher = [contract for contract in ordered if contract.strike > anchor_strike][:MAX_COMPARISON_NEIGHBOURS]
        return (*lower, *higher)

    async def _comparison_side(self, stock, anchor, expiry, strikes, matches):
        """Probe only exact projected terms, nearest first, retaining partial results."""
        async def qualify(strike):
            contract = await self._comparison_contract(stock, anchor, expiry, strike)
            if contract is not None:
                matches[contract.conId] = contract

        pending = strikes[:MAX_COMPARISON_PROBES_PER_SIDE]
        offset = 0
        while offset < len(pending) and len(matches) < MAX_COMPARISON_NEIGHBOURS:
            remaining = MAX_COMPARISON_NEIGHBOURS - len(matches)
            candidates = pending[offset:offset + remaining]
            offset += len(candidates)
            await asyncio.gather(*(qualify(strike) for strike in candidates))

    async def _comparison_contract(self, stock, anchor, expiry, strike):
        requested = self._contract(symbol=anchor.symbol, secType='OPT', exchange='SMART', currency=anchor.currency,
                                   lastTradeDateOrContractMonth=expiry, right=anchor.right, strike=strike,
                                   multiplier=anchor.multiplier, tradingClass=anchor.tradingClass)
        try:
            rows = await self._contract_details(requested)
        except Exception:
            return None
        matches = [row.contract for row in rows if row.contract.conId != anchor.conId
                   and row.contract.strike == strike and self._matches_option_series(row, requested, stock.conId)]
        if len(matches) != 1:
            return None
        matches[0].exchange = 'SMART'
        return matches[0]

    @staticmethod
    def _matches_option_series(row, requested, underlying_id):
        contract = row.contract
        return (
            row.underConId == underlying_id and contract.conId > 0 and contract.conId != underlying_id
            and contract.secType == requested.secType and contract.symbol == requested.symbol
            and contract.currency == requested.currency and contract.right == requested.right
            and contract.lastTradeDateOrContractMonth[:8] == requested.lastTradeDateOrContractMonth
            and contract.multiplier == requested.multiplier and contract.tradingClass == requested.tradingClass
            and (contract.exchange == 'SMART' or 'SMART' in (row.validExchanges or '').split(','))
        )

    def subscribe(self, pair, quotes, mode):
        self._ib.reqMarketDataType(mode)
        for contract, quote in zip(pair, quotes, strict=True):
            ticker = self._ib.reqMktData(contract)
            req = self._ib.wrapper.ticker2ReqId['mktData'][ticker]
            self.streams[req] = quote
            self._contracts[req] = contract

    def cancel_quotes(self, *, subscriptions_lost=False):
        for req, contract in self._contracts.items():
            if subscriptions_lost:
                ticker = self._ib.ticker(contract)
                if ticker:
                    self._ib.wrapper.endTicker(ticker, 'mktData')
            elif self._ib.isConnected():
                self._ib.cancelMktData(contract)
            self._ib.wrapper.reqId2Ticker.pop(req, None)
            self._ib.wrapper.tickers.pop(hash(contract), None)
        self.streams.clear()
        self._contracts.clear()

    def close(self):
        self.cancel_quotes()
        if self._ib.isConnected():
            self._ib.disconnect()
        else:
            self._ib.client.disconnect()
