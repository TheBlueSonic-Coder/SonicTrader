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

    @classmethod
    def read(cls, contract):
        return cls(contract.conId, contract.secType, contract.localSymbol or contract.symbol,
                   contract.currency, contract.lastTradeDateOrContractMonth, contract.right,
                   str(contract.strike) if contract.secType == 'OPT' else '', contract.multiplier,
                   getattr(contract, 'tradingClass', ''))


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
        quote = self.adapter.streams.get(req)
        if quote and tick in PRICE_TICKS and self.adapter.market_available:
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
        quote = self.adapter.streams.get(req)
        if quote and tick in SIZE_TICKS and self.adapter.market_available:
            name, value = SIZE_TICKS[tick], number(size)
            value = value if value is not None and value >= 0 else None
            quote.record(f'{name} size', '', value, delayed=tick >= 69)
            if value is None or value == 0:
                quote.record(name, '', None, delayed=tick >= 69)

    def tickString(self, req, tick, value):
        self.wrapper.tickString(req, tick, value)
        quote = self.adapter.streams.get(req)
        if quote and tick in (45, 88) and self.adapter.market_available:
            try:
                quote.last_trade_time = datetime.fromtimestamp(int(value), timezone.utc)
                quote.delayed_trade_time = tick == 88
            except (OSError, OverflowError, ValueError):
                pass

    def tickOptionComputation(self, req, tick, attrib, iv, delta, opt, dividend, gamma, vega, theta, under):
        self.wrapper.tickOptionComputation(req, tick, attrib, iv, delta, opt, dividend, gamma, vega, theta, under)
        quote = self.adapter.streams.get(req)
        if quote and tick in GREEK_TICKS and self.adapter.market_available:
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
        self.market_available = True

    def _position(self, row):
        self.book.position(row)

    def _error(self, req, code, message, contract):
        if quote := self.streams.get(req):
            quote.error_code = code
            quote.message = f'IBKR {code} · {message}'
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

    async def _contract_by_id(self, con_id, kind):
        rows = await self._ib.reqContractDetailsAsync(self._contract(conId=con_id, exchange='SMART'))
        matches = [row for row in rows if row.contract.conId == con_id and row.contract.secType == kind]
        if len(matches) != 1:
            raise ValueError(f'Expected one {kind} contract for conId {con_id}. Check the IBKR contract ID.')
        return matches[0]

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
        try:
            async with asyncio.timeout(5):
                chains = await self._ib.reqSecDefOptParamsAsync(stock.symbol, '', stock.secType, stock.conId)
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
        nearby = (*sorted(lower_matches.values(), key=lambda item: item.strike, reverse=True)[:MAX_COMPARISON_NEIGHBOURS],
                  *sorted(higher_matches.values(), key=lambda item: item.strike)[:MAX_COMPARISON_NEIGHBOURS])
        neighbours = tuple(sorted(nearby, key=lambda item: item.strike))
        expected = min(len(lower), MAX_COMPARISON_NEIGHBOURS) + min(len(higher), MAX_COMPARISON_NEIGHBOURS)
        if timed_out:
            message = f'Nearby qualification timed out. Showing {len(neighbours)} qualified nearby strikes.'
        elif len(neighbours) < expected:
            message = f'IBKR qualified {len(neighbours)} of {expected} nearby strikes within the search limit.'
        else:
            message = ''
        return (*pair, *neighbours), message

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
            rows = await self._ib.reqContractDetailsAsync(requested)
        except Exception:
            return None
        matches = []
        for row in rows:
            contract = row.contract
            if (row.underConId == stock.conId and contract.conId > 0
                    and contract.conId not in (stock.conId, anchor.conId) and contract.secType == requested.secType
                    and contract.symbol == requested.symbol
                    and contract.currency == requested.currency and contract.right == requested.right
                    and contract.lastTradeDateOrContractMonth[:8] == expiry and contract.strike == strike
                    and contract.multiplier == requested.multiplier and contract.tradingClass == requested.tradingClass
                    and (contract.exchange == 'SMART' or 'SMART' in row.validExchanges.split(','))):
                matches.append(contract)
        if len(matches) != 1:
            return None
        matches[0].exchange = 'SMART'
        return matches[0]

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
