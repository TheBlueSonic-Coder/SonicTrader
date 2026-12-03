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

    @classmethod
    def read(cls, contract):
        return cls(contract.conId, contract.secType, contract.localSymbol or contract.symbol,
                   contract.currency, contract.lastTradeDateOrContractMonth, contract.right,
                   str(contract.strike) if contract.secType == 'OPT' else '', contract.multiplier)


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

    def stale(self, generation, now):
        return self.generation != generation or now - self.tick_time >= 60


@dataclass
class Quote:
    contract: Instrument
    mode: int | None = None
    delayed_ticks: bool = False
    values: dict[tuple[str, str], MarketValue] = field(default_factory=dict)
    last_trade_time: datetime | None = None
    message: str = ''
    generation: int = 0

    def record(self, label, source, value):
        self.values[label, source] = MarketValue(value, utcnow(), monotonic(), self.generation)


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
                quote.generation += 1
            quote.mode = mode

    def priceSizeTick(self, req, tick, price, size):
        self.wrapper.priceSizeTick(req, tick, price, size)
        quote = self.adapter.streams.get(req)
        if quote and tick in PRICE_TICKS and self.adapter.market_available:
            name = PRICE_TICKS[tick]
            value = number(price)
            if value is not None and (value < 0 or (name in ('Bid', 'Ask') and size <= 0)):
                value = None
            quote.delayed_ticks |= tick >= 66
            quote.record(name, '', value)

    def tickString(self, req, tick, value):
        self.wrapper.tickString(req, tick, value)
        quote = self.adapter.streams.get(req)
        if quote and tick in (45, 88) and self.adapter.market_available:
            try:
                quote.last_trade_time = datetime.fromtimestamp(int(value), timezone.utc)
            except (OSError, OverflowError, ValueError):
                pass

    def tickOptionComputation(self, req, tick, attrib, iv, delta, opt, dividend, gamma, vega, theta, under):
        self.wrapper.tickOptionComputation(req, tick, attrib, iv, delta, opt, dividend, gamma, vega, theta, under)
        quote = self.adapter.streams.get(req)
        if quote and tick in GREEK_TICKS and self.adapter.market_available:
            quote.delayed_ticks |= tick >= 80
            source = GREEK_TICKS[tick]
            for label, raw in (('Underlying price', under), ('Delta', delta), ('Implied volatility', iv)):
                value = number(raw)
                if value is not None and (not -1 <= value <= 1 if label == 'Delta' else value < 0):
                    value = None
                quote.record(label, source, value)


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
            quote.message = f'IBKR {code} · {message}'
        else:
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

    async def resolve(self, option_id):
        async def detail(con_id, kind):
            rows = await self._ib.reqContractDetailsAsync(self._contract(conId=con_id, exchange='SMART'))
            if len(rows) != 1 or rows[0].contract.conId != con_id or rows[0].contract.secType != kind:
                raise ValueError(f'Expected one {kind} contract for conId {con_id}. Check the IBKR contract ID.')
            return rows[0]

        option = await detail(option_id, 'OPT')
        expiry = option.contract.lastTradeDateOrContractMonth[:8]
        if len(expiry) != 8 or not expiry.isdigit() or expiry < date.today().strftime('%Y%m%d'):
            raise ValueError('Choose an unexpired option with a known expiry date.')
        if option.underConId <= 0:
            raise ValueError('IBKR did not identify an underlying contract.')
        stock = await detail(option.underConId, 'STK')
        return stock.contract, option.contract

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
