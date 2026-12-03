"""Descriptive statistics on completed observations and their exact supporting populations."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import cached_property

from engine.execution import Cash, EXECUTION_CONTEXT, fraction_decimal
from engine.market_research import BANDS, DIMENSION, MIXED, UNKNOWN
from engine.statement_coverage import DateRange
from engine.strategies import Contribution, Execution, StrategyRow


DTE_BANDS = ("0–7", "8–14", "15–21", "22–30", "31–45", "46+")
DIMENSIONS = ("Entry DTE", "Underlying", "Strategy", "Holding days", "Calendar month", "Calendar year",
              "Opening premium / strike capital", "Terminal outcome")


def day_band(days):
    if days is None or days < 0:
        return "Unavailable"
    return DTE_BANDS[sum(days > edge for edge in (7, 14, 21, 30, 45))]


@dataclass(frozen=True)
class EntryFill:
    execution: Execution
    day: date
    quantity: Fraction
    expiry: date | None = None
    premium: Cash | None = None
    capital: Decimal | None = None


@dataclass
class Observation:
    key: tuple
    account: int
    currency: str
    underlying: str
    symbol: str
    strategy: str
    side: str
    right: str
    entries: list[EntryFill] = field(default_factory=list)
    flows: list[Contribution] = field(default_factory=list)
    terminals: Counter = field(default_factory=Counter)
    evidence: list[Execution] = field(default_factory=list)
    allocations: list[str] = field(default_factory=list)
    remaining: Fraction = Fraction()
    issues: set[str] = field(default_factory=set)
    identifiable: bool = True
    through: date | None = None
    capital_days: Decimal | None = None
    stocks: list[StrategyRow] = field(default_factory=list)
    delivery_ids: set[int] = field(default_factory=set)
    confirmations: set[str] = field(default_factory=set)
    references: list = field(default_factory=list)

    @property
    def status(self):
        if self.issues or not self.identifiable:
            return "Incomplete"
        return "Ongoing" if self.remaining or not self.flows else "Completed"

    @property
    def opened(self):
        return min(e.day for e in self.entries)

    @property
    def dte(self):
        expiries = {e.expiry for e in self.entries}
        if len(expiries) == 1 and (expiry := expiries.pop()) is not None:
            days = (expiry - self.opened).days
            return days if days >= 0 else None
        return None

    @property
    def days(self):
        return (self.through - self.opened).days if self.status == "Completed" else None

    @property
    def execution_ids(self):
        return {e.source.version_id for e in self.evidence if e.transaction.kind == "trade"}

    @property
    def outcome(self):
        if self.status != "Completed":
            return self.status
        return next(iter(self.terminals)) if len(self.terminals) == 1 else "Mixed"

    @cached_property
    def pnl(self):
        return sum((c.cash for c in self.flows), Cash()).net

    @property
    def strategies_subtotal(self):
        return sum((c.cash for c in self.flows if c.measure != "confirmed covered call"), Cash()).net

    @cached_property
    def contracts(self):
        if self.right in ("Put", "Call") and self.side in ("Long", "Short") and self.strategy != "Wheel":
            return fraction_decimal(sum((e.quantity for e in self.entries), Fraction()))
        return None

    @cached_property
    def premium(self):
        if self.contracts and all(e.premium is not None for e in self.entries):
            return sum((e.premium for e in self.entries), Cash()).net
        return None

    @cached_property
    def capital(self):
        if self.entries and all(e.capital is not None for e in self.entries):
            return sum(e.capital for e in self.entries)
        return None

    def bucket(self, dimension):
        if dimension == "Entry DTE":
            return day_band(self.dte)
        if dimension == "Holding days":
            return day_band(self.days)
        if dimension == "Opening premium / strike capital":
            if not self.capital or self.premium is None:
                return "Unavailable"
            ratio = self.premium / self.capital
            return ("Under 1%", "1–<2%", "2–<4%", "4%+")[sum(ratio >= edge for edge in
                                                              (Decimal(".01"), Decimal(".02"), Decimal(".04")))]
        return {"Underlying": self.underlying, "Strategy": self.strategy, "Terminal outcome": self.outcome,
                "Calendar month": str(self.through)[:7], "Calendar year": str(self.through)[:4]}[dimension]


@dataclass(frozen=True)
class Metric:
    value: Decimal | int | None
    rows: tuple[Observation, ...]
    unit: str
    denominator: Decimal | int | None = None
    reason: str = ""
    numerator: Decimal | int | None = None
    excluded_count: int = 0


def statistics(rows):
    """All input rows are fully completed. Ratios retain their actual eligible population."""
    rows = tuple(rows)
    wins = tuple(r for r in rows if r.pnl > 0)
    losses = tuple(r for r in rows if r.pnl < 0)
    even = tuple(r for r in rows if not r.pnl)

    def ratio(sample, numerator, denominator, unit, reason="No eligible denominator", *, population=None):
        return Metric(numerator / Decimal(denominator) if denominator else None, sample, unit, denominator,
                      "" if denominator else reason, numerator,
                      len(population) - len(sample) if population is not None else 0)

    def average(sample, attr, unit):
        eligible = tuple(r for r in sample if getattr(r, attr) is not None)
        return ratio(eligible, sum(getattr(r, attr) for r in eligible), len(eligible), unit, population=sample)

    with localcontext(EXECUTION_CONTEXT):
        total = sum((r.pnl for r in rows), Decimal())
        gross_wins = sum((r.pnl for r in wins), Decimal())
        gross_losses = -sum((r.pnl for r in losses), Decimal())
        metrics = {"Completed": Metric(len(rows), rows, "positions"), "Wins": Metric(len(wins), wins, "positions"),
                   "Losses": Metric(len(losses), losses, "positions"), "Breakeven": Metric(len(even), even, "positions"),
                   "Completed net P&L": Metric(total if rows else None, rows, "cash"),
                   "Win rate": ratio(rows, len(wins), len(rows), "rate"),
                   "Expectancy": ratio(rows, total, len(rows), "cash"),
                   "Profit factor": ratio(wins + losses, gross_wins, gross_losses, "ratio", "No losing outcomes"),
                   "Average win": average(wins, "pnl", "cash"), "Average loss": average(losses, "pnl", "cash"),
                   "Average entry DTE": average(rows, "dte", "days"),
                   "Average days held": average(rows, "days", "days"),
                   "Average contracts": average(rows, "contracts", "contracts"),
                   "Average strike capital": average(rows, "capital", "cash")}
        for name, sample, func in (("Largest win", wins, max), ("Largest loss", losses, min)):
            value = func((r.pnl for r in sample), default=None)
            metrics[name] = Metric(value, tuple(r for r in sample if r.pnl == value), "cash")
        premium = tuple(r for r in rows if r.premium is not None)
        metrics["Opening premium / contract"] = ratio(premium, sum(r.premium for r in premium),
                                                     sum(r.contracts for r in premium), "cash/contract", population=rows)
        for event, name in (("Assignment", "Assignment"), ("Expiry", "Expiration")):
            sample = tuple(r for r in rows if r.contracts and (event == "Expiry" or r.side == "Short"))
            metrics[name + " frequency"] = ratio(sample, sum(event in r.terminals for r in sample), len(sample), "rate",
                                                 population=rows)
            metrics[name + " contract share"] = ratio(sample, fraction_decimal(sum((r.terminals[event] for r in sample),
                                                                                  Fraction())),
                                                      sum(r.contracts for r in sample), "contract rate", population=rows)
        capital = tuple(r for r in rows if r.capital)
        yield_orders = tuple(r for r in capital if r.premium is not None)
        metrics["Mean opening yield per order"] = ratio(
            yield_orders, sum(r.premium / r.capital for r in yield_orders), len(yield_orders), "rate", population=rows)
        for name, attr in (("P&L / strike capital", "pnl"), ("Premium / strike capital", "premium")):
            eligible = tuple(r for r in capital if getattr(r, attr) is not None)
            metrics[name] = ratio(eligible, sum(getattr(r, attr) for r in eligible), sum(r.capital for r in eligible),
                                  "rate", population=rows)
        timed = tuple(r for r in capital if r.capital_days is not None)
        metrics["Capital-days"] = Metric(sum(r.capital_days for r in timed) if timed else None, timed, "capital-days")
        timed = tuple(r for r in timed if r.capital_days > 0)
        metrics["P&L / capital-day"] = ratio(timed, sum(r.pnl for r in timed), sum(r.capital_days for r in timed),
                                             "per capital-day", population=rows)
    return metrics


@dataclass(frozen=True)
class Filters:
    currency: str
    scope: str = "Written puts"
    period: DateRange = DateRange()
    account: int | None = None
    underlying: str | None = None
    side: str | None = None
    right: str | None = None
    dte: str | None = None
    outcome: str | None = None
    market_band: str | None = None


@dataclass
class InsightReport:
    filters: Filters
    observations: tuple
    completed: tuple
    ledger: dict
    coverage: dict
    diagnostics: tuple
    as_of: date
    wheels: tuple
    contexts: dict = field(default_factory=dict)
    eligible_orders: int = 0
    matched_orders: int = 0
    wheel_contexts: tuple = ()
    research_status: str = ""
    filter_unavailable: bool = False

    @cached_property
    def metrics(self):
        return statistics(self.completed)

    @cached_property
    def comparison(self):
        return {key: statistics(self.metrics[key].rows) for key in ("Wins", "Losses")}

    def comparison_distribution(self, dimension):
        groups = defaultdict(lambda: {"Wins": [], "Losses": []})
        for name in ("Wins", "Losses"):
            for row in self.metrics[name].rows:
                groups[row.bucket(dimension)][name].append(row)
        return dict(sorted(groups.items()))

    @property
    def partial(self):
        return bool(self.diagnostics) or any(r.issues for r in self.observations) or any(
            c.through is None or c.through < (self.filters.period.end or self.as_of) for c in self.coverage.values())

    @property
    def booked_metric(self):
        if self.filter_unavailable:
            return Metric(None, (), "cash", reason=self.research_status)
        pairs = self.ledger["Booked in period"]
        observed = any(c.through and (not self.filters.period.start or c.through >= self.filters.period.start)
                       and (not self.filters.period.end or c.opened <= self.filters.period.end) for c in self.coverage.values())
        positions = tuple({r.key: r for r, _ in pairs}.values())
        if not pairs and (not observed or self.partial):
            return Metric(None, positions, "cash", reason="Insufficient evidence")
        return Metric(self.amount("Booked in period"), positions, "cash", reason="Verified subtotal" if self.partial else "")

    @property
    def assignment_outcomes(self):
        puts = tuple(r for r in self.completed if r.strategy == "Written put")
        traced = {key for wheel in self.wheels for key in wheel.delivery_ids}
        return {
            "Expired without assignment": tuple(r for r in puts if r.outcome == "Expiry"),
            "Closed before expiry": tuple(r for r in puts if r.outcome == "Voluntary closure"
                                          and r.dte is not None and r.days < r.dte),
            "Assigned · shares subsequently sold": tuple(w for w in self.wheels if w.status == "Completed"),
            "Assigned · shares still held": tuple(w for w in self.wheels if w.status == "Ongoing"),
            "Incomplete wheels": tuple(w for w in self.wheels if w.status == "Incomplete"),
            "Assigned puts awaiting stock lineage": tuple(r for r in puts if "Assignment" in r.terminals
                                                         and r.delivery_ids - traced),
        }

    @property
    def linked_wheel_result(self):
        eligible = tuple(w for w in self.wheels if w.flows)
        return Metric(sum((c.cash for w in eligible for c in w.flows), Cash()).net if eligible else None,
                      eligible, "cash", excluded_count=len(self.wheels) - len(eligible))

    @cached_property
    def market_wheels(self):
        """Whole-wheel attribution and remaining FIFO lots use distinct denominators."""
        result = {}
        with localcontext(EXECUTION_CONTEXT):
            for band in (*BANDS[:-1], MIXED, UNKNOWN):
                contexts = tuple(w for w in self.wheel_contexts if w.band == band)
                groups = {s: tuple(w.wheel for w in contexts if w.wheel.status == s)
                          for s in ("Completed", "Ongoing", "Incomplete")}
                closed = groups["Completed"]
                lots = tuple(lot for w in contexts for lot in w.lots)
                dated = tuple(lot for lot in lots if lot.row.start and lot.row.through
                              and lot.row.start <= lot.row.through)
                days = sum((lot.row.through - lot.row.start).days for lot in dated)
                holdings = {}
                for underlying in sorted({lot.row.underlying for lot in lots}):
                    members = tuple(lot for lot in lots if lot.row.underlying == underlying)
                    costed = tuple(lot for lot in members if lot.stock_cost is not None)
                    holdings[underlying] = (
                        Metric(fraction_decimal(sum(lot.row.shares for lot in members)), members, "shares"),
                        Metric(sum(lot.stock_cost for lot in costed) if costed else None, costed, "cash",
                               excluded_count=len(members) - len(costed)))
                result[band] = (groups, Metric(sum(w.pnl for w in closed) if closed else None, closed, "cash"),
                                Metric(Decimal(days) / len(dated) if dated else None, dated, "days", len(dated),
                                       "" if dated else "No eligible remaining lots", days, len(lots) - len(dated)), holdings)
        return result

    def grouped(self, dimension):
        if dimension == DIMENSION:
            if self.filters.scope != "Written puts":
                raise ValueError("Market Safety is available for Written puts.")
            return {band: statistics(r for r in self.completed if self.contexts[r.key].band == band)
                    for band in BANDS}
        groups = defaultdict(list)
        for row in self.completed:
            groups[row.bucket(dimension)].append(row)
        order = DTE_BANDS if dimension in ("Entry DTE", "Holding days") else ()
        if dimension == "Opening premium / strike capital":
            order = ("Under 1%", "1–<2%", "2–<4%", "4%+")
        return {k: statistics(groups[k]) for k in dict.fromkeys((*order, *sorted(groups)))}

    def amount(self, name):
        return sum((flow.cash for _, flow in self.ledger[name]), Cash()).net

