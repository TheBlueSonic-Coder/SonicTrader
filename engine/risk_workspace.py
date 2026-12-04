"""Source-scoped orchestration for the production Risk workspace."""

from dataclasses import dataclass, replace
from datetime import date
from functools import lru_cache, partial

from engine.insight_metrics import Filters
from engine.insights import load_insights
from engine.live_market import MarketSelection
from engine.options_pnl import load_options_pnl
from engine.risk_assignment import AssignmentFollowThrough, assignment_followthrough
from engine.risk_behaviour import BehaviourWindow, behaviour_report
from engine.risk_expiry import expiry_crowding
from engine.risk_holdings import load_pretrade_holdings, pretrade_holdings
from engine.risk_performance import RiskIntelligence, risk_intelligence
from engine.risk_pretrade import PutProposal, review_pretrade
from engine.risk_pretrade_context import UnderlyingIdentity, resolve_underlying
from engine.risk_tail import summarize_tail
from engine.statement_coverage import DateRange, verified_account_closures, with_account_closures
from repository.user_store import load_account_closures


@dataclass(frozen=True)
class RiskOverview:
    performance: RiskIntelligence
    assignments: AssignmentFollowThrough
    overlap: tuple[BehaviourWindow, ...]
    credit: tuple[BehaviourWindow, ...]
    split: date


class RiskWorkspace:
    """Reuse projections for one loaded source without sharing them across revisions."""

    def __init__(self, *, history, ownership_path):
        self.history = history
        self._closed_accounts = verified_account_closures(history, load_account_closures(ownership_path))

        def load_risk_insights(*, as_of):
            model = load_insights(history=history, ownership_path=ownership_path, as_of=as_of)
            return replace(model, coverage=with_account_closures(model.coverage, self._closed_accounts))

        self._insights = lru_cache(maxsize=3)(load_risk_insights)
        self._options = lru_cache(maxsize=3)(partial(load_options_pnl, history=history))
        self._holdings = lru_cache(maxsize=3)(
            partial(load_pretrade_holdings, history=history, ownership_path=ownership_path,
                    closed_accounts=self._closed_accounts)
        )
        self._performance = lru_cache(maxsize=6)(self._risk_performance)
        self.expiry = lru_cache(maxsize=8)(self._expiry)
        self.research = lru_cache(maxsize=12)(self._research)
        self.overview = lru_cache(maxsize=4)(self._overview)

    def _expiry(self, day: date, currency: str):
        return expiry_crowding(self._options(as_of=day), as_of=day, currency=currency, statements=self.history[1],
                               closed_accounts=self._closed_accounts)

    def _risk_performance(self, day, currency, scope):
        return risk_intelligence(self._insights(as_of=day), currency=currency, scope=scope)

    def _research(self, day, currency, selected, scope, pattern, split):
        if selected in ("drawdown", "sizing"):
            return self._performance(day, currency, scope)
        model = self._insights(as_of=day)
        if selected == "tail":
            return summarize_tail(model.report(Filters(currency, scope, DateRange(end=day))))
        if selected == "assignments":
            return assignment_followthrough(model, currency=currency)
        if selected == "behaviour":
            return behaviour_report(model, currency=currency, pattern=pattern, split=split)
        raise ValueError("Choose a Risk research view.")

    def _overview(self, day: date, currency: str, split: date) -> RiskOverview:
        scope = "Written puts"
        return RiskOverview(
            self._performance(day, currency, scope),
            self.research(day, currency, "assignments", scope, "overlap", day),
            self.research(day, currency, "behaviour", scope, "overlap", split).windows(),
            self.research(day, currency, "behaviour", scope, "credit", split).windows(),
            split,
        )

    def pretrade(self, day, currency, entered, expiry, strike, contracts, premium,
                 market: MarketSelection | None = None):
        if market is None:
            identity = resolve_underlying(self.history, day, entered)
        else:
            option, stock = market.option.contract, market.underlying.contract
            if (option.right != "P" or not market.standard or market.expiry != expiry
                    or market.strike != strike or option.currency != currency or str(stock.con_id) != entered):
                raise ValueError("The proposal must match the selected standard put.")
            # Contract identity can come from qualification. All financial evidence still comes from Flex.
            identity = UnderlyingIdentity(str(stock.con_id), f"{stock.symbol} · IBKR {stock.con_id}")
        proposal = PutProposal(currency, expiry, strike, contracts, identity.conid, premium)
        review = review_pretrade(self.expiry(day, currency), proposal)
        holdings = None if identity.conid is None else pretrade_holdings(
            self._holdings(as_of=day), underlying=identity.conid, currency=currency,
        )
        return review, holdings, identity
