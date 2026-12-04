"""Position, payoff and investor review views for Strategies."""

from collections import defaultdict
from dataclasses import replace
from datetime import date

from nicegui import run, ui

from engine.broker_sources import sources
from engine.execution import Cash
from engine.live_market import strategy_market_anchor, wheel_reference
from engine.strategy_holdings import CoveredCall, Holding, HoldingLot
from engine.strategy_management import Management, Position, available_quantity, prepare_grouping
from engine.strategies import Execution
from repository.strategy_decisions import StrategyDecisionError
from ui.live_market import show_market
from ui.activity_controls import (
    DetailScope, chart_options, instrument_scope, investor_table, money, panel, quantity_amount,
    related_views, share_price as _share_entry, source_reference,
)


def _table(fields, rows, inspect=None, action="Details"):
    sortable = {"instrument", "kind", "currency", "opened", "through", "status", "expiry", "open", "completed", "incomplete"}
    columns = [{"name": key, "field": key, "label": label, "align": align, "sortable": key in sortable}
               for key, label, align in fields]
    return investor_table(columns, rows, action=inspect, label=action)


def _net(items, measure=None):
    cash = [item.cash for item in items if (item.measure == measure if measure else item.measure != "premium")]
    return sum(cash, Cash()).net if cash else None


def _entry(position: Position) -> str:
    if position.entry is None:
        return "—"
    net = position.entry.net
    return f"{money(abs(net), position.currency)} {'credit' if net > 0 else 'debit'}" if net else money(net, position.currency)


def _date_label(day) -> str:
    return f"{day.day} {day:%b %Y}" if day is not None else "—"


def _position_status(position: Position) -> str:
    if position.status == "Open":
        cutoffs = {day for _, day in position.open_observations}
        if len(cutoffs) == 1:
            return f"Open through {_date_label(next(iter(cutoffs)))}"
        return "Open · mixed cutoffs" if cutoffs else "Open · cutoff unavailable"
    if position.status == "Completed":
        return f"Completed · {_date_label(position.through)}"
    return position.status


def _remaining(position: Position) -> str:
    labels = [f"{quantity_amount(quantity)} {side.lower()}" for side, quantity in sorted(position.remaining_options.items())]
    if position.held_shares:
        labels.append(f"{quantity_amount(position.held_shares)} shares")
    return " · ".join(labels) or "—"


def _choice_label(opening, available):
    row = opening.row
    return f"{row.instrument} · {row.day} · {opening.claim.broker_key[4]} · {quantity_amount(available)} available"


def _stock_evidence(row, render_evidence):
    for issue in row.issues:
        ui.label(issue.reason).classes("st-attention")
        for source in issue.sources:
            source_reference(source)
    for item in row.executions:
        render_evidence(item)
    for source in row.references:
        source_reference(source)


def _stock_slice(row, render_evidence):
    title = f"{row.kind} · {quantity_amount(row.shares)} shares · {row.through}"
    with ui.expansion(title).classes("w-full"):
        ui.label(f"Acquisition cost {money(row.stock_cost, row.currency)}")
        if row.effective_entry is not None:
            ui.label(f"Premium-adjusted entry {row.effective_entry:,.4f} {row.currency} per original share")
        realised = _net(row.contributions, "equity")
        if realised is not None:
            ui.label(f"Realised equity P&L {money(realised, row.currency)}")
        _stock_evidence(row, render_evidence)


def _holding_values(holding: Holding | HoldingLot, currency: str):
    return (
        ("Stock acquisition cost", money(holding.stock_cost, currency)),
        ("Allocated net put premium", money(holding.net_put_premium, currency)),
        ("Premium-adjusted cost", money(holding.adjusted_cost, currency)),
        ("Stock entry per share", _share_entry(holding.stock_entry, currency)),
        ("Premium-adjusted entry per share", _share_entry(holding.adjusted_entry, currency)),
    )


def _wheel_status(holding: Holding | HoldingLot, currency: str) -> str:
    if holding.adjusted_entry is None:
        return "Unavailable"
    if holding.wheel_entry is None:
        return "Unconfirmed"
    return _share_entry(holding.wheel_entry, currency)


def _payoff(position, dark):
    payoff = position.payoff
    with panel("Original expiry payoff"):
        with ui.row().classes("gap-x-6 gap-y-1"):
            ui.label(f"Maximum profit {money(payoff.maximum_profit, position.currency)}")
            ui.label(f"Maximum loss {money(payoff.maximum_loss, position.currency)}")
            if payoff.breakeven is None:
                ui.label("No breakeven")
            else:
                label = "Zero-payoff boundary" if payoff.zero_plateau else "Breakeven"
                ui.label(f"{label} {money(payoff.breakeven, position.currency)}")
        options = chart_options(dark, position.currency, "value", legend=False)
        options["xAxis"].update({"name": f"Underlying price ({position.currency})", "nameLocation": "middle",
                                 "nameGap": 28, "min": float(payoff.points[0][0]),
                                 "nameTextStyle": {"color": options["xAxis"]["axisLabel"]["color"]}})
        options["grid"]["bottom"] = 52
        options["tooltip"][":valueFormatter"] = (
            f"(value) => '{position.currency} ' + Number(value[1] ?? value).toLocaleString(undefined, "
            "{maximumFractionDigits: 2})"
        )
        options["series"] = [{
            "type": "line", "name": "P&L at expiry", "data": [[float(x), float(y)] for x, y in payoff.points],
            "markLine": {"symbol": "none", "label": {"show": False}, "data": [{"yAxis": 0}]},
        }]
        options["dataZoom"] = [{"type": "inside", "xAxisIndex": 0, "zoomOnMouseWheel": "shift"}]
        ui.echart(options).classes("st-chart w-full min-h-[240px]")
        ui.label("Includes recorded opening costs. Hypothetical expiry values exclude future charges.").classes("st-muted")


class StrategyWorkspace:
    def __init__(self, source, reload, evidence, technical_detail, is_dark):
        self.source = source
        self.reload = reload
        self.evidence = evidence
        self.technical_detail = technical_detail
        self.is_dark = is_dark
        self.model: Management | None = None
        self.account = self.underlying = self.currency = self.start = self.end = None
        self.members = None
        self.scope = DetailScope(None, None, None, None, "", frozenset())
        self.status = "Open"
        self.structure = "All strategies"

    def update(self, model, *, account, underlying, currency, start, end, members, scope):
        self.model = model
        self.account, self.underlying, self.currency, self.start, self.end = account, underlying, currency, start, end
        self.members, self.scope = members, scope
        self.overview.refresh()
        self.positions.refresh()
        self.wheel.refresh()
        self.review.refresh()

    def _matches(self, row):
        return ((self.account is None or self.account in row.accounts)
                and (self.underlying is None or row.underlying == self.underlying)
                and (self.members is None or any((account, row.underlying) in self.members
                                                  for account in row.accounts if self.account in (None, account)))
                and (self.currency is None or row.currency == self.currency))

    def detail_scope(self, account, currency, label, members):
        return instrument_scope(self.scope, account, currency, label, self.model.identity.expand(members))

    @ui.refreshable_method
    def overview(self):
        if self.model is None:
            return
        model = self.model
        with panel("Performance by strategy"):
            performance = model.performance(account=self.account, underlying=self.underlying, currency=self.currency,
                                            start=self.start, end=self.end, members=self.members)
            counts = defaultdict(lambda: defaultdict(int))
            for position in (*model.positions, *model.wheel):
                if self._matches(position):
                    counts[position.kind, position.currency][position.status] += 1
            rows = []
            for kind, currency in sorted(performance.keys() | counts.keys()):
                values = performance.get((kind, currency))
                status = counts[kind, currency]
                rows.append({
                    "id": f"{kind}/{currency}", "kind": kind, "currency": currency, "open": status["Open"],
                    "completed": status["Completed"], "incomplete": status["Incomplete"],
                    "options": money(values.options.net, currency) if values else "—",
                    "equity": money(values.equity.net, currency) if values else "—",
                    "total": money(values.combined.net, currency) if values else "—",
                })
            _table([
                ("kind", "Strategy", "left"), ("currency", "Currency", "left"), ("open", "Open", "right"),
                ("completed", "Completed", "right"), ("incomplete", "Incomplete", "right"),
                ("options", "Options P&L", "right"), ("equity", "Equity P&L", "right"),
                ("total", "Realised P&L", "right"),
            ], rows)
        with panel("Capital and expiry risk"):
            for (account, currency), capital in model.analysis.secured_capital(self.account, members=self.members).items():
                if self.currency is None or self.currency == currency:
                    suffix = " · Partial evidence" if capital.uncertain else ""
                    ui.label(f"{model.analysis.accounts[account]} · Gross written-put exposure at cutoff "
                             f"{money(capital.at_verified_cutoff, currency)}{suffix}")
            ui.label("Defined expiry risk is shown on each spread. Actual broker margin is unavailable.").classes("st-muted")

    @ui.refreshable_method
    def positions(self):
        if self.model is None:
            return
        with panel("Option positions"):
            with ui.row().classes("items-end gap-3"):
                ui.toggle(["Open", "Completed", "Incomplete", "All"], value=self.status,
                          on_change=lambda event: self._position_filter("status", event.value)).props("no-caps")
                ui.select(["All strategies", "Vertical spreads", "Ungrouped options"], value=self.structure,
                          label="Structure", on_change=lambda event: self._position_filter("structure", event.value)
                          ).props("outlined dense").classes("w-44")
            selected = {row.id: row for row in self.model.positions if self._matches(row)
                        and (self.status == "All" or row.status == self.status)
                        and (self.structure == "All strategies" or
                             bool(row.payoff) == (self.structure == "Vertical spreads"))}
            self._position_table(selected)
        if self.status in ("Incomplete", "All") and self.structure != "Vertical spreads":
            diagnostics = {index: row for index, row in enumerate(self.model.analysis.rows)
                           if row.issues and row.stock_origin is None and row.option_slice is None and self._matches(row)}
            if diagnostics:
                with panel("Unmatched evidence"):
                    _table([("instrument", "Underlying", "left"), ("kind", "Activity", "left"),
                            ("issue", "Issue", "left")],
                           [{"id": index, "instrument": row.instrument, "kind": row.kind,
                             "issue": row.issues[0].reason} for index, row in diagnostics.items()],
                           lambda index: self.technical_detail(diagnostics[index]))

    def _position_filter(self, field, value):
        if value is not None:
            setattr(self, field, value)
            self.positions.refresh()

    @ui.refreshable_method
    def wheel(self):
        if self.model is None:
            return
        with panel("Premium-adjusted holdings"):
            holdings = self.model.holdings(account=self.account, underlying=self.underlying, currency=self.currency,
                                           members=self.members)
            if not holdings:
                ui.label("No remaining wheel holdings for these filters.").classes("st-muted")
            else:
                rows = [{
                    "id": index, "instrument": holding.instrument, "currency": holding.currency,
                    "shares": quantity_amount(holding.shares), "lots": len(holding.lots),
                    "cost": money(holding.stock_cost, holding.currency),
                    "entry": _share_entry(holding.stock_entry, holding.currency),
                    "adjusted": _share_entry(holding.adjusted_entry, holding.currency) if holding.adjusted_entry is not None else "Unavailable",
                    "wheel": _wheel_status(holding, holding.currency),
                    "through": self._holding_cutoff(holding),
                } for index, holding in enumerate(holdings)]
                _table([("instrument", "Underlying", "left"), ("currency", "Currency", "left"),
                        ("shares", "Shares remaining", "right"), ("lots", "Lots", "right"),
                        ("cost", "Acquisition cost", "right"), ("entry", "Average entry", "right"),
                        ("adjusted", "Premium-adjusted entry", "right"), ("wheel", "Confirmed wheel break-even", "right"),
                        ("through", "Coverage", "left")], rows, lambda index: self._holding(holdings[index]), "View lots")
        with panel("Wheel history"):
            self._position_table({row.id: row for row in self.model.wheel
                                  if not row.held_shares and self._matches(row)}, wheel=True)
        with panel("Potential wheel entries"):
            self._position_table({row.id: row for row in self.model.positions if row.kind == "Written put"
                                  and row.open_legs and self._matches(row)})

    @staticmethod
    def _holding_cutoff(holding: Holding) -> str:
        dates = holding.cutoffs
        if len(dates) > 1:
            return f"Mixed cutoffs · {_date_label(dates[0])} to {_date_label(dates[-1])}"
        if not dates:
            return "Cutoff unavailable"
        qualifier = "Last observed" if any(lot.row.issues for lot in holding.lots) else "Verified through"
        return f"{qualifier} {_date_label(dates[0])}"

    def _holding(self, holding: Holding):
        currency = holding.currency
        model = self.model
        lot_ids = {id(lot.row) for lot in holding.lots}
        calls = {call.decision.id: call for call in model.covered_calls
                 if any(id(row) in lot_ids for row, _ in call.allocations)}
        by_origin = {row.stock[0].stock_origin.source.version_id: row for row in model.wheel}
        with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-5xl"):
            ui.label(f"{holding.instrument} · Wheel lots").classes("text-lg font-semibold")
            ui.label(f"{currency} · {self._holding_cutoff(holding)}").classes("st-muted")
            _table([("opened", "Acquired", "left"), ("account", "Account", "left"), ("shares", "Shares remaining", "right"),
                    ("cost", "Acquisition cost", "right"), ("premium", "Allocated put premium", "right"),
                    ("adjusted", "Premium-adjusted entry", "right"), ("wheel", "Confirmed wheel break-even", "right"),
                    ("through", "Coverage", "left")], [{
                        "id": index, "opened": _date_label(lot.row.start), "account": model.analysis.accounts[lot.row.account],
                        "shares": quantity_amount(lot.row.shares), "cost": money(lot.stock_cost, currency),
                        "premium": money(lot.net_put_premium, currency),
                        "adjusted": _share_entry(lot.adjusted_entry, currency) if lot.adjusted_entry is not None else "Unavailable",
                        "wheel": _wheel_status(lot, currency),
                        "through": f"{'Last observed' if lot.row.issues else 'Verified through'} {_date_label(lot.row.through)}",
                    } for index, lot in enumerate(holding.lots)],
                   lambda index: self._holding_lot(holding.lots[index], by_origin), "View evidence")
            if calls:
                ui.label("Covered-call allocations").classes("font-semibold")
                _table([("closed", "Realised on", "left"), ("realised", "Net realised P&L", "right"), ("status", "Status", "left")],
                       [{"id": key, "closed": _date_label(call.decision.closed), "realised": money(call.realised.net, currency),
                         "status": self._covered_call_status(model, call)} for key, call in calls.items()],
                       lambda key: self._show_covered_call(model, calls[key], parent=dialog), "Review covered calls")
            scope = self.detail_scope(self.account, currency, holding.instrument,
                                      {(lot.row.account, lot.row.underlying) for lot in holding.lots})
            related_views(scope, active=("/strategies", "wheel"), wheel=True)
            ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

    def _holding_lot(self, lot: HoldingLot, by_origin) -> None:
        row = lot.row
        currency = row.currency
        with ui.dialog() as dialog, ui.card().classes("st-panel st-detail-dialog max-w-3xl"):
            ui.label(f"{row.instrument} · Assigned lot evidence").classes("text-lg font-semibold")
            ui.label(f"{_date_label(row.start)} · {quantity_amount(row.shares)} shares · {self.model.analysis.accounts[row.account]}")
            for label, value in _holding_values(lot, currency):
                ui.label(f"{label} · {value}").classes("st-number")
            if lot.covered_call_pnl is not None:
                ui.label(f"Confirmed covered-call P&L · {money(lot.covered_call_pnl, currency)}")
                ui.label(f"Effective strategy cost · {money(lot.wheel_cost, currency)}")
            with ui.expansion("Broker evidence").classes("w-full"):
                _stock_evidence(row, self.evidence)
            reference = wheel_reference(lot, self.model.analysis.accounts[row.account], today=date.today())
            if reference:
                ui.button("Compare call strikes", on_click=lambda: show_market(wheel=reference), icon="compare_arrows"
                          ).props("outline no-caps")
            if position := by_origin.get(row.stock_origin.source.version_id):
                ui.button("View wheel lifecycle", on_click=lambda: self._show_position(position)).props("flat no-caps")
            ui.button("Close", on_click=dialog.close).props("flat no-caps").classes("self-end")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

    def _position_table(self, selected, wheel=False):
        rows = [{
            "id": row.id, "instrument": row.instrument, "kind": row.kind, "opened": str(row.opened),
            "status": _position_status(row), "remaining": _remaining(row),
            "expiry": str(row.expiry or "—"), "entry": _entry(row),
            "realised": money(_net(row.contributions), row.currency), "evidence": row.evidence,
        } for row in selected.values()]
        columns = [("instrument", "Underlying", "left"), ("kind", "Strategy", "left"),
                   ("status", "Status", "left"), ("opened", "Opened", "left"), ("remaining", "Remaining", "right")]
        if not wheel:
            columns.extend([("expiry", "Expiry", "left"), ("entry", "Net entry", "right")])
        columns.extend([("realised", "Realised P&L", "right"), ("evidence", "Relationship", "left")])
        _table(columns, rows, lambda key: self._show_position(selected[key]))

    def _show_position(self, position):
        model = self.model
        decision = next((item for item in model.store.decisions if item.id == position.id), None)
        with ui.dialog() as dialog, ui.card().classes("st-strategy-dialog w-full max-w-4xl max-h-[90vh] overflow-auto"):
            ui.label(f"{position.instrument} · {position.kind}").classes("text-xl font-semibold")
            ui.label(f"{_position_status(position)} · {position.evidence} · {model.analysis.accounts[position.account]}")
            duration = f" · {position.holding_days} elapsed days" if len({d for _, d in position.open_observations}) <= 1 else ""
            last = f" · Last observation {_date_label(position.through)}" if position.status == "Incomplete" else ""
            ui.label(f"Opened {_date_label(position.opened)}{last}{duration}")
            if len({day for _, day in position.open_observations}) > 1:
                for account, day in position.open_observations:
                    label = "Verified through" if position.status == "Open" else "Observed through"
                    ui.label(f"{model.analysis.accounts[account]} · {label} {_date_label(day)}").classes("st-muted")
            if position.entry is not None:
                ui.label(f"Net entry {_entry(position)}")
            if position.expiry:
                ui.label(f"Original expiry {position.expiry}")
            ui.label(f"Realised options P&L {money(_net(position.contributions, 'options'), position.currency)} · "
                     f"Realised equity P&L {money(_net(position.contributions, 'equity'), position.currency)}")
            if position.issue:
                ui.label(position.issue).classes("st-attention")
            market = strategy_market_anchor(position, model.analysis, today=date.today())
            if market:
                ui.button("Check market", on_click=lambda: show_market(initial=market), icon="monitoring"
                          ).props("outline no-caps")
            if position.payoff:
                _payoff(position, self.is_dark())
            with panel("Remaining exposure"):
                ui.label(_remaining(position) if position.open_legs or position.held_shares else "No verified remaining exposure")
                if position.payoff:
                    matched = position.matched_units
                    if matched:
                        ui.label(f"{quantity_amount(matched)} matched vertical units")
                    for side, quantity in sorted(position.remaining_options.items()):
                        if quantity > matched:
                            ui.label(f"{quantity_amount(quantity - matched)} residual {side.lower()} contracts")
                    for leg in position.open_legs:
                        ui.label(f"{leg.side} {quantity_amount(leg.quantity)} · {leg.contract.put_call} "
                                 f"{leg.contract.strike:f} · {leg.contract.expiry} · through {leg.end}")
            if position.legs:
                with panel("Legs and executions"):
                    for leg in position.legs:
                        outcome = (f"{leg.terminal.label} · {_date_label(leg.end)}" if leg.terminal
                                   else f"{'Observed' if leg.issue else 'Open'} through {_date_label(leg.end)}")
                        with ui.expansion(f"{leg.side} {quantity_amount(leg.quantity)} · {leg.contract.put_call} "
                                          f"{leg.contract.strike:f} · {outcome}").classes("w-full"):
                            if leg.cash is not None:
                                ui.label(f"Realised leg P&L {money(leg.cash.net, position.currency)}")
                            if leg.quantity != leg.original_quantity:
                                ui.label(f"Original-equivalent quantity {quantity_amount(leg.original_quantity)}")
                            if leg.issue:
                                ui.label(leg.issue.reason).classes("st-attention")
                                for source in leg.issue.sources:
                                    source_reference(source)
                            for execution in (leg.opening, leg.terminal, leg.delivery, *leg.related):
                                if execution:
                                    self.evidence(execution)
            if position.stock:
                with panel("Stock lots and exits"):
                    for row in position.stock:
                        _stock_slice(row, self.evidence)
            wheel = any(row.id == position.id for row in model.wheel)
            account = self.account if self.account in position.accounts else position.account
            members = {(position.account, position.underlying), *((row.account, row.underlying) for row in position.stock)}
            related_views(self.detail_scope(account, position.currency, position.instrument, members),
                          active=("/strategies", "wheel" if wheel else "positions"), wheel=wheel)
            with ui.row().classes("self-end"):
                if decision:
                    ui.button("Edit grouping", on_click=lambda: self._edit(model, decision, dialog)).props("flat no-caps")
                    ui.button("Revoke grouping", on_click=lambda: self._revoke(model, decision, dialog)).props("flat no-caps")
                ui.button("Close", on_click=dialog.close).props("flat no-caps")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

    @ui.refreshable_method
    def review(self):
        if self.model is None:
            return
        model = self.model
        self._covered_call_review(model)
        candidates = {}
        for item in model.candidates:
            first = model.openings[item.decision.claims[0].broker_key].row
            account = first.transaction.account_id
            underlying = model.identity(account, first.event.contract.underlying)
            if ((self.account is None or self.account == account)
                    and (self.underlying is None or self.underlying == underlying)
                    and (self.members is None or (account, underlying) in self.members)
                    and (self.currency is None or self.currency == first.currency)):
                candidates[item.decision.id] = item
        with panel("Vertical spread candidates"):
            ui.button("Create grouping", on_click=lambda: self._edit(model)).props("unelevated no-caps")
            _table([("instrument", "Underlying", "left"), ("kind", "Structure", "left"),
                    ("opened", "Opened", "left"), ("reason", "Evidence", "left")], [{
                        "id": key, "kind": item.kind,
                        "instrument": (opening.row.event.source.attributes.get("underlyingSymbol") or opening.contract.underlying),
                        "opened": str(opening.row.day), "reason": item.reason,
                    } for key, item in candidates.items()
                    for opening in (model.openings[item.decision.claims[0].broker_key],)],
                   lambda key: self._candidate(model, candidates[key]), "Review")
        if model.review:
            entries = {item.decision.id: item for item in model.review}
            with panel("Saved decisions requiring review"):
                _table([("fills", "Opening fills", "left"), ("reason", "Status", "left")], [{
                    "id": key, "fills": ", ".join(dict.fromkeys(claim.broker_key[4] for claim in item.decision.claims)),
                    "reason": item.reason,
                } for key, item in entries.items()], lambda key: self._saved(model, entries[key]), "Review")
        other = {index: row for index, row in enumerate(model.analysis.rows)
                 if "Inferred" in row.evidence and self._matches(row)}
        with panel("Roll and call-coverage candidates"):
            _table([("instrument", "Underlying", "left"), ("kind", "Relationship", "left"),
                    ("through", "Through", "left")], [{
                        "id": index, "kind": row.evidence, "instrument": row.instrument,
                        "through": str(row.through or "—"),
                    } for index, row in other.items()], lambda index: self.technical_detail(other[index]))

    @staticmethod
    def _covered_call_status(model: Management, call: CoveredCall) -> str:
        decision = next((item for item in model.store.covered_calls if item.id == call.decision.id), None)
        return decision.disposition.capitalize() if decision else "Inferred"

    def _covered_call_review(self, model: Management) -> None:
        calls = {call.decision.id: call for call in model.covered_calls
                 if (self.account is None or self.account == call.account)
                 and (self.underlying is None or self.underlying == call.underlying)
                 and (self.members is None or (call.account, call.underlying) in self.members)
                 and (self.currency is None or self.currency == call.currency)}
        current = {call.decision.id for call in model.covered_calls}
        stale = [decision for decision in model.store.covered_calls if decision.id not in current
                 and decision.closed <= model.analysis.as_of]
        if not calls and not stale:
            return
        with panel("Covered-call allocations"):
            if calls:
                _table([("instrument", "Underlying", "left"), ("closed", "Realised on", "left"),
                        ("shares", "Covered shares", "right"), ("realised", "Net realised P&L", "right"),
                        ("status", "Relationship", "left")], [{
                            "id": key, "instrument": call.decision.instrument, "closed": _date_label(call.decision.closed),
                            "shares": quantity_amount(call.shares), "realised": money(call.realised.net, call.currency),
                            "status": self._covered_call_status(model, call),
                        } for key, call in calls.items()], lambda key: self._show_covered_call(model, calls[key]), "Review")
            for decision in stale:
                with ui.row().classes("items-center"):
                    ui.label(f"{decision.instrument} · {_date_label(decision.closed)} · Evidence unavailable")
                    ui.button("Revoke saved decision", on_click=lambda _, item=decision: self._revoke(
                        model, item, None, covered_call=True
                    )).props("flat dense no-caps")

    def _show_covered_call(self, model: Management, call: CoveredCall, parent=None) -> None:
        decision = call.decision
        status = self._covered_call_status(model, call)
        with ui.dialog() as dialog, ui.card().classes("st-strategy-dialog w-full max-w-3xl max-h-[85vh] overflow-auto"):
            ui.label(f"{decision.instrument} · Covered-call allocation").classes("text-xl font-semibold")
            ui.label(f"{status} · {_date_label(decision.closed)} · {quantity_amount(call.shares)} shares")
            ui.label(f"Net realised P&L {money(call.realised.net, call.currency)}").classes("st-number font-semibold")
            if status == "Inferred":
                ui.label("Broker evidence supports continuing coverage by these assigned shares. "
                         "Confirm their strategy relationship to include the result in wheel break-even.").classes("st-muted")
            with panel("Call executions"):
                for part in call.parts:
                    ui.label(f"{part.opening.instrument} · {quantity_amount(part.exposure[0].contracts)} contracts · "
                             f"{money(part.realised.net, call.currency)}")
                    start, end = part.opening.event, part.terminal.event
                    self.evidence(Execution("Option opening", start.transaction, start.source))
                    self.evidence(Execution("Option " + end.kind.lower(), end.transaction, end.source))
            with panel("Assigned share lots"):
                for stock, quantity in call.lots:
                    ui.label(f"{quantity_amount(quantity)} shares")
                    self.evidence(stock)
            related_views(self.detail_scope(call.account, call.currency, decision.instrument,
                                            {(call.account, call.underlying)}), active=("/strategies", "wheel"), wheel=True)
            error = ui.label().classes("st-attention").props('role="alert"')
            with ui.row().classes("self-end"):
                if status == "Inferred":
                    ui.button("Confirm covered calls", on_click=lambda: save(decision)).props("unelevated no-caps")
                    ui.button("Reject candidate", on_click=lambda: save(replace(decision, disposition="rejected"))
                              ).props("flat no-caps")
                else:
                    ui.button("Revoke decision", on_click=lambda: self._revoke(model, decision, dialog, covered_call=True, after=parent)
                              ).props("flat no-caps")
                ui.button("Close", on_click=dialog.close).props("flat no-caps")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

        async def save(proposed):
            await self._save(model, proposed.id, proposed, dialog, error, parent, covered_call=True)

    def _claim_evidence(self, model, decision):
        for claim in decision.claims:
            opening = model.openings.get(claim.broker_key)
            ui.label(f"{quantity_amount(claim.quantity)} contracts · broker execution {claim.broker_key[4]}")
            if opening and opening.claim.version == claim.version:
                self.evidence(self._execution(opening))
            else:
                for digest, locator in claim.references:
                    ui.label(f"{digest} · {locator}").classes("st-muted break-all")

    def _candidate(self, model, candidate):
        decision = candidate.decision
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl max-h-[85vh] overflow-auto"):
            ui.label(candidate.kind).classes("text-xl font-semibold")
            ui.label(f"Inferred · {candidate.reason}")
            self._claim_evidence(model, decision)
            error = ui.label().classes("st-attention").props('role="alert"')
            with ui.row().classes("self-end"):
                ui.button("Confirm grouping", on_click=lambda: save(decision)).props("unelevated no-caps")
                ui.button("Reject candidate", on_click=lambda: save(replace(decision, disposition="rejected"))).props("flat no-caps")
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

        async def save(proposed):
            await self._save(model, proposed.id, proposed, dialog, error)

    def _saved(self, model, review):
        decision = review.decision
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl max-h-[85vh] overflow-auto"):
            ui.label(review.reason).classes("text-lg font-semibold")
            self._claim_evidence(model, decision)
            with ui.row().classes("self-end"):
                if decision.disposition == "confirmed":
                    ui.button("Edit grouping", on_click=lambda: self._edit(model, decision, dialog)).props("flat no-caps")
                ui.button("Revoke decision", on_click=lambda: self._revoke(model, decision, dialog)).props("flat no-caps")
                ui.button("Close", on_click=dialog.close).props("flat no-caps")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

    @staticmethod
    def _execution(opening):
        return Execution("Option opening", opening.row.transaction, opening.row.event.source)

    def _edit(self, model, decision=None, parent=None):
        key = decision.id if decision else ""
        quantities = defaultdict(int)
        identifiers = dict(enumerate(model.openings))
        reverse = {identity: index for index, identity in identifiers.items()}
        if decision:
            for claim in decision.claims:
                opening = model.openings.get(claim.broker_key)
                if opening and opening.claim.version == claim.version:
                    quantities[reverse[claim.broker_key]] += claim.quantity
        initial = next(iter(quantities), None)
        account_value = model.openings[identifiers[initial]].row.transaction.account_id if initial is not None else self.account
        if account_value is None and len(model.analysis.accounts) == 1:
            account_value = next(iter(model.analysis.accounts))
        editing_fields = {}
        with ui.dialog() as dialog, ui.card().classes("w-full max-w-3xl max-h-[90vh] overflow-auto"):
            ui.label("Edit grouping" if decision else "Create vertical grouping").classes("text-xl font-semibold")
            if decision and not quantities:
                ui.label("Select current opening evidence to replace the saved fills.").classes("st-muted")
            account = ui.select(model.analysis.accounts, value=account_value, label="Account").classes("w-full")
            long = ui.select({}, multiple=True, with_input=True, label="Long opening fills").props("use-chips").classes("w-full")
            short = ui.select({}, multiple=True, with_input=True, label="Short opening fills").props("use-chips").classes("w-full")
            fields = ui.column().classes("w-full")
            error = ui.label().classes("st-attention").props('role="alert"')
            with ui.row().classes("self-end"):
                ui.button("Save grouping", on_click=lambda: save()).props("unelevated no-caps")
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps")

        def show_quantities():
            for index, field in editing_fields.items():
                quantities[index] = field.value
            editing_fields.clear()
            fields.clear()
            with fields:
                for index in [*(long.value or []), *(short.value or [])]:
                    identity = identifiers[index]
                    opening = model.openings[identity]
                    available = available_quantity(model, identity, key)
                    with ui.row().classes("items-center justify-between w-full"):
                        with ui.column().classes("min-w-0"):
                            ui.label(_choice_label(opening, available)).classes("break-all")
                            self.evidence(self._execution(opening))
                        editing_fields[index] = ui.number("Contracts", value=quantities.get(index, available),
                                                          min=1, max=available, step=1).classes("w-28")

        def show_fills(initial_selection=False):
            choices = {"Long": {}, "Short": {}}
            for index, identity in identifiers.items():
                opening = model.openings[identity]
                if account.value == opening.row.transaction.account_id:
                    available = available_quantity(model, identity, key)
                    if available > 0:
                        choices[opening.row.position][index] = _choice_label(opening, available)
            for side, select in (("Long", long), ("Short", short)):
                options = choices[side]
                select.set_options(options, value=[value for value in quantities if value in options] if initial_selection else [])
            show_quantities()

        async def save():
            try:
                selected = {}
                for index, field in editing_fields.items():
                    value = field.value
                    if value is None or value != int(value):
                        raise StrategyDecisionError("Choose a whole number of contracts for each fill.")
                    selected[identifiers[index]] = int(value)
                proposed = prepare_grouping(model, selected, key)
            except (StrategyDecisionError, ValueError, OverflowError) as exc:
                error.set_text(str(exc))
                return
            await self._save(model, proposed.id, proposed, dialog, error, parent)

        show_fills(initial_selection=True)
        account.on_value_change(lambda _: show_fills())
        for select in (long, short):
            select.on_value_change(lambda _: show_quantities())
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

    def _revoke(self, model, decision, parent, *, covered_call=False, after=None):
        with ui.dialog() as dialog, ui.card():
            ui.label("Revoke this strategy decision?").classes("text-lg font-semibold")
            error = ui.label().classes("st-attention").props('role="alert"')
            with ui.row().classes("self-end"):
                ui.button("Revoke", on_click=lambda: revoke()).props("unelevated no-caps")
                ui.button("Cancel", on_click=dialog.close).props("flat no-caps")
        dialog.on("hide", lambda: dialog.delete())
        dialog.open()

        async def revoke():
            if await self._save(model, decision.id, None, dialog, error, parent, covered_call=covered_call) and after:
                after.close()

    async def _save(self, model, key, decision, dialog, error, parent=None, *, covered_call=False):
        try:
            await run.io_bound(sources.change_strategy_decision, self.source.revision, model.store.revision, key,
                               decision, covered_call=covered_call)
        except (OSError, ValueError) as exc:
            error.set_text(str(exc))
            return False
        dialog.close()
        if parent is not None:
            parent.close()
        await self.reload()
        return True
