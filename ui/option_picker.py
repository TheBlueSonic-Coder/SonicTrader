"""Shared stock-option contract controls for quote and Risk dialogs."""

import asyncio
from datetime import date

from nicegui import ui

from engine.ibkr_connection import broker_connection
from repository.ibkr_api import Instrument, Quote, number
from ui.activity_controls import quantity_amount


class ContractPicker:
    def __init__(self, on_change, *, fixed_underlying=None, underlying_label="", right=None):
        self.on_change = on_change
        self.fixed_underlying = fixed_underlying
        self.underlying_id = fixed_underlying
        self.listings = {}
        self.strikes = {}
        self.active = None
        self.enabled = True
        self.closed = False

        with ui.column().classes("st-contract-picker w-full gap-2") as self.root:
            with ui.row().classes("st-contract-search w-full items-start"):
                if fixed_underlying:
                    self.symbol = None
                    ui.label(underlying_label).classes("st-contract-fixed font-semibold")
                    self.lookup = ui.button("Load expirations", icon="event", on_click=self._load_expirations)
                else:
                    self.symbol = ui.input("Underlying symbol", placeholder="e.g. SPY").props(
                        'outlined dense autocomplete="off" maxlength="24"'
                    ).classes("st-contract-symbol")
                    self.lookup = ui.button("Find underlying", icon="search", on_click=self._lookup)
                self.lookup.props("outline no-caps").classes("st-market-secondary")
            self.listing = ui.select({}, label="Underlying listing").props("outlined dense").classes("w-full")
            self.listing.set_visibility(False)
            with ui.row().classes("st-contract-terms w-full"):
                self.expiry = ui.select({}, label="Expiration").props("outlined dense").classes("st-contract-expiry")
                self.right = ui.select({"P": "Put", "C": "Call"}, value=right or "P", label="Option type").props(
                    "outlined dense"
                ).classes("st-contract-right")
                self.strike = ui.select({}, label="Strike", with_input=True).props("outlined dense").classes(
                    "st-contract-strike"
                )
            self.feedback = ui.label().props('role="status" aria-live="polite"').classes("st-muted text-sm empty:hidden")
            with ui.expansion("Advanced · IBKR conId", icon="tag").classes("st-contract-advanced w-full"):
                self.advanced = ui.input("IBKR option conId").props(
                    'outlined dense inputmode="numeric" maxlength="10"'
                ).classes("st-market-id")
        self.fixed_right = right
        if self.symbol is not None:
            self.symbol.on_value_change(self._symbol_changed)
            self.symbol.on("keydown.enter", self._lookup)
        self.listing.on_value_change(self._listing_changed)
        self.expiry.on_value_change(self._terms_changed)
        self.right.on_value_change(self._terms_changed)
        self.strike.on_value_change(self._strike_changed)
        self.advanced.on_value_change(self._advanced_changed)
        self._update_enabled()

    @property
    def option_id(self):
        text = (self.advanced.value or "").strip()
        if text:
            return int(text) if (len(text) <= 10 and text.isascii() and text.isdecimal()
                                 and 0 < int(text) <= 2_147_483_647) else None
        option = self.strikes.get(self.strike.value)
        expiry = (self.expiry.value or "").replace("-", "")
        if (option and option.expiry[:8] == expiry and option.right == self.right.value
                and option.underlying_id == self.underlying_id
                and (not self.listing.visible or self.listing.value == self.underlying_id)):
            return option.con_id
        return None

    @property
    def selected_quotes(self):
        """Return the qualified identity without claiming that prices were received."""
        option = self.strikes.get(self.option_id)
        stock = self.listings.get(self.underlying_id)
        if option is None or stock is None or option.underlying_id != stock.con_id:
            return None
        underlying = Instrument(stock.con_id, "STK", stock.symbol, stock.currency, "", "", "", "")
        return Quote(option), Quote(underlying)

    def set_enabled(self, enabled):
        self.enabled = enabled
        self._update_enabled()

    def close(self):
        self.closed = True
        if self.active is not None:
            self.active.cancel()

    def _update_enabled(self):
        enabled = self.enabled and self.active is None and not self.closed
        if self.symbol is not None:
            self.symbol.set_enabled(enabled)
        self.lookup.set_enabled(enabled)
        self.listing.set_enabled(enabled and bool(self.listings))
        self.expiry.set_enabled(enabled and bool(self.expiry.options))
        self.right.set_enabled(enabled and self.fixed_right is None)
        self.strike.set_enabled(enabled and bool(self.strikes))
        self.advanced.set_enabled(enabled)

    def _clear_strikes(self):
        self.strikes.clear()
        self.strike.set_options({}, value=None)
        self.on_change()

    def _clear_expirations(self):
        self.expiry.set_options({}, value=None)
        self._clear_strikes()

    def _symbol_changed(self, _):
        self.underlying_id = None
        self.listings.clear()
        self.listing.set_options({}, value=None)
        self.listing.set_visibility(False)
        self._clear_expirations()
        if self.advanced.value:
            self.advanced.set_value("")
        self.feedback.set_text("")
        self._update_enabled()

    def _strike_changed(self, event):
        if event.value is not None and self.advanced.value:
            self.advanced.set_value("")
        self.on_change()

    def _advanced_changed(self, event):
        if event.value and self.strike.value is not None:
            self.strike.set_value(None)
        valid = self.option_id is not None
        self.feedback.set_text("" if not event.value or valid else "Enter a positive IBKR option conId.")
        self.on_change()

    async def _request(self, request, caption):
        if not self.enabled or self.active is not None or self.closed:
            return None
        self.active = asyncio.current_task()
        self._update_enabled()
        self.feedback.set_text(caption)
        generation = broker_connection.market_generation
        try:
            rows = await request()
            if self.closed:
                return None
            if generation != broker_connection.market_generation:
                self.feedback.set_text("The IBKR session changed. Try the lookup again.")
                return None
            self.feedback.set_text("")
            return rows
        except (RuntimeError, ValueError, TimeoutError) as exc:
            if not self.closed:
                self.feedback.set_text(str(exc) or "IBKR contract lookup is unavailable.")
            return None
        finally:
            self.active = None
            if not self.closed:
                self._update_enabled()

    async def _lookup(self):
        if self.active is not None or not self.enabled or self.closed:
            return
        symbol = (self.symbol.value or "").strip()
        if not symbol:
            self.feedback.set_text("Enter a stock or ETF symbol.")
            return
        self._symbol_changed(None)
        listings = await self._request(
            lambda: broker_connection.search_underlyings(symbol), "Finding stock or ETF listings…"
        )
        if listings is None:
            return
        self.listings = {item.con_id: item for item in listings}
        if len(listings) == 1:
            self.underlying_id = listings[0].con_id
            await self._load_expirations()
        elif listings:
            self.listing.set_options({item.con_id: item.label for item in listings}, value=None)
            self.listing.set_visibility(True)
            self.feedback.set_text("Choose the listing you want to review.")
        else:
            self.feedback.set_text("IBKR returned no matching SMART stock or ETF listing.")
        self._update_enabled()

    async def _listing_changed(self, event):
        self.underlying_id = event.value
        if event.value in self.listings:
            await self._load_expirations()
        else:
            self._clear_expirations()
            self._update_enabled()

    async def _load_expirations(self):
        self._clear_expirations()
        expirations = await self._request(
            lambda: broker_connection.option_expirations(self.underlying_id),
            "Loading listed expirations…",
        )
        if expirations is None:
            return
        self.expiry.set_options({day.isoformat(): day.strftime("%d %b %Y") for day in expirations}, value=None)
        if not expirations:
            self.feedback.set_text("IBKR returned no supported unexpired option series for this listing.")
        self._update_enabled()

    async def _terms_changed(self, _):
        self._clear_strikes()
        expiry, right = self.expiry.value, self.right.value
        underlying_id = self.underlying_id
        if underlying_id is None or expiry is None:
            return
        strikes = await self._request(
            lambda: broker_connection.option_strikes(underlying_id, date.fromisoformat(expiry), right),
            "Loading qualified strikes for this expiration…",
        )
        if strikes is None or (underlying_id, expiry, right) != (self.underlying_id, self.expiry.value, self.right.value):
            return
        self.strikes = {item.con_id: item for item in strikes}
        self.strike.set_options({item.con_id: f"{quantity_amount(number(item.strike))} {item.currency}"
                                 for item in strikes}, value=None)
        if not strikes:
            self.feedback.set_text("IBKR returned no qualified strikes for this expiration and option type.")
        self._update_enabled()
