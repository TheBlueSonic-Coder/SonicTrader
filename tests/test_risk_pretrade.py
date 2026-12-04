from datetime import datetime
from decimal import Decimal

import pytest

from engine.risk_pretrade import PutProposal, review_pretrade
from test_risk_expiry import read_crowding
from test_options_pnl import option
from test_realised_pnl import FRIDAY, MONDAY, NEXT_FRIDAY, NEXT_MONDAY, THURSDAY, database, day, statement


def _proposal(**overrides):
    terms = dict(currency="USD", expiry=day(NEXT_MONDAY), strike=Decimal("20"), contracts=2,
                 underlying_conid="100", premium_per_share=Decimal("1.25"))
    return PutProposal(**(terms | overrides))


def test_scenario_preserves_exact_identity_and_currency_and_adds_only_strike_cash(database):
    statement(database, trades=[
        option("same-expiry-and-identity", MONDAY, "-3", strike="10", put_call="P", underlying="100",
               expiry=NEXT_MONDAY, underlyingSymbol="SHARED"),
        option("verified-partial-close", THURSDAY, "1", strike="10", put_call="P", underlying="100",
               expiry=NEXT_MONDAY, event="Close"),
        option("later-same-identity", MONDAY, "-1", strike="30", put_call="P", conid="501", underlying="100",
               underlyingSymbol="SHARED"),
        option("same-label-not-identity", MONDAY, "-1", strike="25", put_call="P", conid="502", underlying="200",
               expiry=NEXT_MONDAY, underlyingSymbol="SHARED"),
        option("same-identity-different-currency", MONDAY, "-1", strike="42", put_call="P", conid="503",
               underlying="100", expiry=NEXT_MONDAY, currency="EUR", ibCommissionCurrency="EUR"),
    ])
    exposure = read_crowding(database, FRIDAY)
    result = review_pretrade(exposure, _proposal())
    assert result.as_of == day(FRIDAY) and result.currency == "USD"
    assert (result.strike_cash, result.shares, result.expected_gross_premium, result.expected_credit_rate) == (
        4_000, 200, 250, Decimal(".0625"),
    )
    assert (result.portfolio.before, result.portfolio.added, result.portfolio.after) == (7_500, 4_000, 11_500)
    assert (result.underlying.before, result.underlying.after) == (5_000, 9_000)
    assert (result.expiry.before, result.expiry.after) == (4_500, 8_500)
    assert result.expiry.share_before == Decimal(".6")
    assert result.expiry.share_after.quantize(Decimal(".0001")) == Decimal(".7391")
    assert result.underlying.share_after.quantize(Decimal(".0001")) == Decimal(".7826")
    assert result.portfolio.status == result.underlying.status == result.expiry.status == "Verified"
    earlier, later = result.expiries
    assert (earlier.expiry, earlier.exposure) == (day(NEXT_MONDAY), result.expiry)
    assert (later.expiry, later.exposure.added, later.exposure.before, later.exposure.after) == (day(NEXT_FRIDAY), 0, 3000, 3000)
    assert later.exposure.share_before == Decimal(".4")
    assert later.exposure.share_after.quantize(Decimal(".0001")) == Decimal(".2609")
    new_expiry = day("2026-01-14")
    shifted = review_pretrade(exposure, _proposal(expiry=new_expiry, contracts=3))
    assert [item.expiry for item in shifted.expiries] == [day(NEXT_MONDAY), new_expiry, day(NEXT_FRIDAY)]
    assert max(shifted.expiries, key=lambda item: item.exposure.before).expiry == day(NEXT_MONDAY)
    assert max(shifted.expiries, key=lambda item: item.exposure.after).expiry == new_expiry
    assert shifted.expiry.before == 0 and shifted.expiry.after == 6000
    assert shifted.expiry.share_after.quantize(Decimal(".0001")) == Decimal(".4444")
    eur = read_crowding(database, FRIDAY, currency="EUR")
    assert review_pretrade(eur, _proposal(currency="EUR")).portfolio.before == 4_200
    with pytest.raises(ValueError, match="same currency"):
        review_pretrade(eur, _proposal())


def test_partial_baselines_show_only_verified_subtotals_and_unavailable_stays_blank(database):
    statement(database, account="ACTIVE", trades=[
        option("known", MONDAY, "-1", put_call="P", underlying="100"),
        option("unsupported", MONDAY, "-1", put_call="P", conid="501", multiplier="50"),
        option("unknown", MONDAY, "-1", put_call="P", conid="502", strike=""),
    ])
    statement(database, account="STALE", end=THURSDAY, trades=[
        option("old", MONDAY, "-3", put_call="P", underlying="100", conid="503"),
    ])
    exposure = read_crowding(database, FRIDAY)
    result = review_pretrade(exposure, _proposal())
    assert (result.excluded_count, result.unknown_count) == (1, 1)
    assert (result.portfolio.before, result.portfolio.after) == (1_000, 5_000)
    assert (result.underlying.before, result.underlying.after) == (1_000, 5_000)
    assert result.expiry.before is None and result.expiry.after is None
    assert result.expiry.share_before is None and result.expiry.share_after is None
    assert result.expiry.status == "Unavailable"
    assert result.portfolio.status == result.underlying.status == "Verified subtotal"
    assert [row.expiry for row in result.expiries] == [day(NEXT_MONDAY), day(NEXT_FRIDAY)]
    assert result.expiries[1].exposure.share_after == Decimal(".2")
    no_match = review_pretrade(exposure, _proposal(underlying_conid="999"))
    assert no_match.underlying.status == "Unavailable" and no_match.underlying.before is None

    stale_id = next(row.account_id for row in exposure.coverage if not row.eligible)
    stale_exposure = read_crowding(database, FRIDAY, account_id=stale_id)
    unavailable = review_pretrade(stale_exposure, _proposal(premium_per_share=None))
    assert unavailable.strike_cash == 4_000
    assert unavailable.expected_gross_premium is None and unavailable.expected_credit_rate is None
    for comparison in (unavailable.portfolio, unavailable.underlying, unavailable.expiry):
        assert comparison.status == "Unavailable" and comparison.added == 4_000
        assert comparison.before is None and comparison.after is None
        assert comparison.share_before is None and comparison.share_after is None


def test_verified_zero_allows_after_shares_and_manual_unlinked_underlying_stays_unknown(database):
    statement(database, trades=[option("call-only", MONDAY, "-1", put_call="C")])
    exposure = read_crowding(database, FRIDAY)
    unlinked = review_pretrade(exposure, _proposal(underlying_conid=None, premium_per_share=Decimal(0)))
    assert unlinked.underlying.status == "Unavailable"
    assert unlinked.underlying.before is None and unlinked.underlying.after is None
    for comparison in (unlinked.portfolio, unlinked.expiry):
        assert comparison.status == "Verified" and comparison.before == 0 and comparison.after == 4_000
        assert comparison.share_before is None and comparison.share_after == 1
    assert unlinked.expected_gross_premium == 0 and unlinked.expected_credit_rate == 0
    assert len(unlinked.expiries) == 1 and unlinked.expiries[0].exposure == unlinked.expiry


def test_partial_scope_with_no_eligible_balance_cannot_imply_zero(database):
    statement(database, trades=[option("excluded", MONDAY, "-1", put_call="P", multiplier="50")])
    result = review_pretrade(read_crowding(database, FRIDAY), _proposal())
    assert result.excluded_count == 1
    assert all(row.status == "Unavailable" and row.before is None and row.after is None
               for row in (result.portfolio, result.underlying, result.expiry))
    assert result.expiries[0].exposure.added == result.strike_cash == 4_000


@pytest.mark.parametrize(("overrides", "message"), [
    ({"contracts": 0}, "positive whole"),
    ({"contracts": Decimal("1.5")}, "positive whole"),
    ({"contracts": True}, "positive whole"),
    ({"strike": Decimal("0")}, "finite positive strike"),
    ({"strike": Decimal("Infinity")}, "finite positive strike"),
    ({"strike": Decimal("NaN")}, "finite positive strike"),
    ({"premium_per_share": Decimal("-1")}, "finite nonnegative premium"),
    ({"premium_per_share": Decimal("NaN")}, "finite nonnegative premium"),
    ({"underlying_conid": "SHARED"}, "underlying conid"),
    ({"currency": "USDX"}, "native currency"),
    ({"expiry": datetime.fromisoformat(NEXT_FRIDAY)}, "valid expiry date"),
])
def test_invalid_manual_terms_are_rejected(overrides, message):
    with pytest.raises(ValueError, match=message):
        _proposal(**overrides)


def test_proposal_cannot_expire_on_or_before_the_position_cutoff(database):
    statement(database, trades=[option("existing", MONDAY, "-1", put_call="P")])
    exposure = read_crowding(database, FRIDAY)
    for expiry in (day(THURSDAY), day(FRIDAY)):
        with pytest.raises(ValueError, match="after the end-of-day"):
            review_pretrade(exposure, _proposal(expiry=expiry))
