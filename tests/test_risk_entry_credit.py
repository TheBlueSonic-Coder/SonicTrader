from decimal import Decimal

from engine.risk_entry_credit import ENTRY_CREDIT_BANDS, first_entry_credits
from test_insights import load
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, THURSDAY, database, day, statement


def _credits(database, tmp_path, trades):
    statement(database, trades=trades)
    model = load(database, tmp_path, cutoff=day(NEXT_FRIDAY))
    return {key[-1]: item for key, item in first_entry_credits(model).items()}, model


def put(identifier, when, quantity, price, *, order="101", **options):
    return option(identifier, when, quantity, price, ibOrderID=order, put_call="P", **options)


def test_same_timestamp_combines_distinct_original_fills_and_excludes_later_fill(database, tmp_path):
    results, model = _credits(database, tmp_path, [
        put("a", MONDAY, "-2", "1", strike="100"),
        put("b", MONDAY, "-1", "3", strike="100"),
        put("c", MONDAY, "-1", "9", strike="100", clock="10:00:01"),
        put("split-a", THURSDAY, "1", "0.8", strike="100", event="Close"),
        put("split-b", FRIDAY, "3", "0.5", strike="100", event="Close"),
    ])
    row, = model.options
    assert len(row.entries) == 4  # The first execution appears in two FIFO slices.
    credit = results["101"]
    assert (credit.fill_count, credit.opening_cash, credit.strike_cash) == (2, 498, 30_000)
    assert credit.rate == Decimal(".0166")
    assert credit.band == ENTRY_CREDIT_BANDS[0]
    assert (credit.entry_day, credit.dte) == (day(MONDAY), 11)
    assert len(credit.references) == len(credit.source_versions) == 2
    assert credit.order_key == row.key


def test_exact_breakpoint_uses_original_fee_inclusive_execution_cash(database, tmp_path):
    results, _ = _credits(database, tmp_path, [
        put("a", MONDAY, "-2", "2.01", strike="100", commission="-2"),
        put("b", MONDAY, "-1", "3", strike="100", order="202", conid="501"),
        option("long", MONDAY, "1", "2", conid="502", ibOrderID="303"),
    ])
    exact = results["101"]
    assert exact.rate == Decimal(".02")
    assert (exact.band, exact.opening_cash, exact.strike_cash) == (ENTRY_CREDIT_BANDS[1], 400, 20_000)
    assert results["202"].rate == Decimal(".0299")
    assert "303" not in results


def test_missing_first_execution_is_not_replaced_with_later_verified_cash(database, tmp_path):
    results, _ = _credits(database, tmp_path, [
        put("a", MONDAY, "-1", "1", strike="100", ibCommissionCurrency="EUR"),
        put("b", MONDAY, "-1", "3", strike="100", clock="11:00:00"),
    ])
    credit = results["101"]
    assert credit.band == ENTRY_CREDIT_BANDS[2]
    assert credit.rate is None and credit.strike_cash is None
    assert "earliest execution" in credit.reason.lower()
    assert not credit.references


def test_unsupported_strike_deliverable_and_missing_order_identity(database, tmp_path):
    results, _ = _credits(database, tmp_path, [
        put("nonstandard", MONDAY, "-1", "1", order="101", strike="100", multiplier="50"),
        put("zero-strike", MONDAY, "-1", "1", order="202", strike="0", conid="501"),
        put("unknown", MONDAY, "-1", "1", order="", strike="100", conid="502"),
    ])
    assert len(results) == 3
    assert all(item.rate is None and item.band == ENTRY_CREDIT_BANDS[2] for item in results.values())
    assert "standard put strike" in results["101"].reason
    assert "standard put strike" in results["202"].reason
    assert any("order identity" in item.reason for item in results.values())
