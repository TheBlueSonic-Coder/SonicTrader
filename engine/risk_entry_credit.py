"""Opening credit observed at the first verified execution time of a written put."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from engine.execution import EXECUTION_CONTEXT, trade_moment
from engine.insight_metrics import Observation
from engine.insights import EntryFacts, Insights
from engine.option_contracts import nonstandard_deliverable
from engine.strategy_options import strike_requirement
from repository.sonictax_snapshot import Occurrence


ENTRY_CREDIT_BREAKPOINT = Decimal("0.02")
ENTRY_CREDIT_BANDS = ("Under 2%", "2% or more", "Unavailable")


@dataclass(frozen=True)
class FirstEntryCredit:
    band: str
    entry_day: date | None
    rate: Decimal | None
    dte: int | None
    opening_cash: Decimal | None
    strike_cash: Decimal | None
    fill_count: int
    reason: str
    source_versions: tuple[int, ...] = field(repr=False)
    references: tuple[Occurrence, ...] = field(repr=False)
    order_key: tuple = field(repr=False)


def first_entry_credits(model: Insights) -> dict[tuple, FirstEntryCredit]:
    """Classify original, distinct opening executions, even when FIFO splits their quantities."""
    fills = {fill.source_version: fill for fill in model.entry_fills}
    return {
        row.key: _first_entry_credit(row, fills)
        for row in model.options
        if row.side == "Short" and row.right == "Put"
    }


def _first_entry_credit(row: Observation, fills: dict[int, EntryFacts]) -> FirstEntryCredit:
    sources = {item.execution.source.version_id: item.execution.source for item in row.entries}
    entry_day = row.opened if row.entries else None

    def unavailable(reason: str) -> FirstEntryCredit:
        return FirstEntryCredit(
            ENTRY_CREDIT_BANDS[-1], entry_day, None, None, None, None, 0, reason, (), (), row.key,
        )

    if not row.identifiable:
        return unavailable("A verified broker opening-order identity is unavailable.")
    times = {version: trade_moment(source.attributes) for version, source in sources.items()}
    if not times or any(moment is None for moment in times.values()):
        return unavailable("The earliest execution time is unavailable.")
    first_time = min(times.values())
    first_versions = tuple(sorted(version for version, moment in times.items() if moment == first_time))
    if any(version not in fills or not sources[version].occurrences for version in first_versions):
        return unavailable("The earliest execution cash or source evidence is unavailable.")

    batch = tuple(fills[version] for version in first_versions)
    contract = batch[0].contract
    if any(
        fill.account != row.account or fill.order != row.key[-1] or fill.currency != row.currency
        or fill.side != "Short" or fill.contract != contract or fill.moment != first_time or fill.quantity <= 0
        for fill in batch
    ):
        return unavailable("The earliest executions disagree on the opening order or original contract terms.")
    if (
        contract is None or contract.put_call != "P" or contract.multiplier != 100 or contract.strike <= 0
        or any(nonstandard_deliverable(sources[version].attributes) for version in first_versions)
    ):
        return unavailable("The earliest executions lack a supported standard put strike.")
    references = tuple(dict.fromkeys(
        item for version in first_versions for item in sources[version].occurrences
    ))
    contracts = sum((Fraction(fill.quantity) for fill in batch), Fraction())
    with localcontext(EXECUTION_CONTEXT):
        strike_cash = strike_requirement(contract, contracts)
        opening_cash = sum((fill.net_opening_cash for fill in batch), Decimal())
        rate = opening_cash / strike_cash
        band = ENTRY_CREDIT_BANDS[int(opening_cash >= strike_cash * ENTRY_CREDIT_BREAKPOINT)]
    return FirstEntryCredit(
        band, first_time.date(), rate, (contract.expiry - first_time.date()).days, opening_cash, strike_cash,
        len(batch), "", first_versions, references, row.key,
    )
