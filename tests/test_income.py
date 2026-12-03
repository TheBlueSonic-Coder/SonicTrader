from collections import Counter
from decimal import Decimal

from engine.dashboard import load_dashboard
from engine.income import Category, DateRange, load_income
from test_realised_pnl import database, day, statement, trade


def cash(identifier, kind, amount, event="2026-01-05", **fields):
    return {"transactionID": identifier, "type": kind, "amount": amount, "currency": "USD",
            "dateTime": event, "reportDate": event, "settleDate": event, **fields}


def funds(identifier, code, amount, event, description, **fields):
    return {"transactionID": identifier, "activityCode": code, "amount": amount, "date": event,
            "activityDescription": description, "currency": "USD", "levelOfDetail": "BaseCurrency", **fields}


def test_canonical_cash_groups_corrections_and_instrument_cash_reconcile(database):
    dividend = cash("div", "Dividends", "50", conid="123", symbol="DEMO", actionID="A",
                    description="Broker distribution (Return of Capital)")
    pil = cash("pil", "Payment In Lieu Of Dividends", "10", conid="123", symbol="DEMO", actionID="A")
    withholding = cash("charge", "Withholding Tax", "-8", conid="123", actionID="A")
    refund = cash("refund", "Withholding Tax", "8", "2026-02-01", conid="123", actionID="A",
                  reportDate="2026-02-02", settleDate="2026-02-03")
    replacement = cash("replacement", "Withholding Tax", "-5", "2026-02-01", conid="123", actionID="A")
    unmatched = cash("unmatched", "Withholding Tax", "-1", conid="999", actionID="A")
    wrong_currency = cash("wrongccy", "Withholding Tax", "-2", conid="123", actionID="A", currency="GBP")
    different_account = cash("div", "Withholding Tax", "-3", conid="123", actionID="A")
    statement(database, "2026-01-05", "2026-02-28", cash=[dividend, pil, withholding, refund, replacement,
                                                          unmatched, wrong_currency],
              trades=[trade("reinvest", "2026-01-05", "1", "50", conid="123")])
    statement(database, "2026-01-05", "2026-01-31", cash=[dividend])
    statement(database, "2026-01-05", "2026-02-28", account="OTHER", cash=[different_account])
    data = load_income(database, as_of=day("2026-02-28"))
    full = data.report(None, "USD", DateRange())
    assert full.summary.status == "Covered"
    assert full.summary.totals.net_distributions == 55
    assert full.summary.totals.return_of_capital == 50
    assert full.summary.totals.get(Category.UNLINKED) == -4
    assert data.report(None, "GBP", DateRange()).summary.totals.get(Category.UNLINKED) == -2
    assert sum(bucket.totals.net_distributions for bucket in full.monthly.values()) == 55
    assert sum(bucket.totals.net_distributions for bucket in full.yearly.values()) == 55
    assert sum(bucket.totals.net_distributions for bucket in full.instruments.values()) == 55
    assert full.instruments[""].totals.get(Category.UNLINKED) == -4
    assert len(full.summary.postings) == len({p.transaction.transaction_id for p in full.summary.postings}) == 7

    feb = data.report(1, "USD", DateRange(day("2026-02-01"), day("2026-02-28")), {(1, "123")})
    assert feb.summary.totals.net_distributions == 3
    assert feb.summary.totals.get(Category.DIVIDEND) == 0
    row = next(p for p in feb.summary.postings if p.transaction.broker_id == "refund")
    relatives = {p.transaction.broker_id: p for p in data.related(row)}
    assert set(relatives) == {"div", "pil", "charge", "replacement"}
    assert len(relatives["div"].source.occurrences) == 2
    assert (row.report_day, row.settle_day) == (day("2026-02-02"), day("2026-02-03"))


def test_cash_only_rebates_fees_funding_and_lending(database):
    rebate = cash("rebate", "Commission Adjustments", "4.50", "2026-01-06", currency="GBP",
                  description="COMMISSIONREBATE - 2026-01-05 FOR JAN 2026")
    refund = cash("refund", "Deposits/Withdrawals", "0.62", fxRateToBase="0.79533",
                  description="ADJUSTMENT: COMMISSION")
    rows = [
        rebate, refund,
        cash("fees", "Other Fees", "-1.02"),
        cash("credit", "Broker Interest Received", "3"),
        cash("debit", "Broker Interest Paid", "-2"),
        cash("syep", "Broker Interest Received", "2", description="USD IBKR MANAGED SECURITIES (SYEP) INTEREST FOR JAN-2026"),
        cash("ambiguous", "Broker Interest Received", "2", description="Unresolved securities lending"),
        cash("deposit", "Deposits/Withdrawals", "25"),
        cash("withdraw", "Deposits/Withdrawals", "-10"),
        cash("internal", "Deposits/Withdrawals", "-1", description="Internal Transfer"),
        cash("no-mirror", "Deposits/Withdrawals", "11"),
    ]
    mirrors = [
        funds("rebate", "ADJ", "4.50", "2026-01-06", "Commission Rebate for 2026-01-05", currency="GBP"),
        funds("refund", "DEP", "0.4931046", "2026-01-05",
              "Commission Adjustment (Consolidated Audit Trail Fee Refund)", currency="GBP"),
        funds("deposit", "DEP", "25", "2026-01-05", "Funding"),
        funds("withdraw", "WITH", "-10", "2026-01-05", "Funding"),
        funds("internal", "WITH", "-1", "2026-01-05", "Internal Transfer"),
    ]
    statement(database, cash=rows, funds=mirrors, base_currency="GBP", trades=[
        trade("fx", "2026-01-05", "1", "0.8", assetCategory="CASH"),
    ])
    statement(database, end="2026-01-15", cash=[rebate], funds=[mirrors[0]], base_currency="GBP")
    data = load_income(database)
    usd = data.report(None, "USD", DateRange())
    gbp = data.report(None, "GBP", DateRange())
    assert usd.summary.totals.amounts == {
        Category.FEE: Decimal("-0.40"), Category.INTEREST_IN: 3, Category.INTEREST_OUT: -2, Category.LENDING: 2,
    }
    assert usd.instruments[""].totals.get(Category.LENDING) == 2
    assert gbp.summary.totals.amounts == {Category.REBATE: Decimal("4.50")}
    rebate_row, = gbp.summary.postings
    assert len(rebate_row.corroboration) == 2
    assert Counter(row.category for row in data.excluded) == {Category.FUNDING: 2, Category.TRANSFER: 1}
    assert {issue.transaction.broker_id for issue in usd.issues} == {"ambiguous", "no-mirror"}


def test_coverage_gaps_conflicting_versions_and_rebate_mirrors(database):
    dividend = cash("div", "Dividends", "12", conid="123", actionID="A")
    rebate = cash("rebate", "Commission Adjustments", "4.50", "2026-03-06",
                  description="COMMISSIONREBATE - 2026-03-05 FOR MAR 2026")
    statement(database, "2026-01-05", "2026-01-31", cash=[dividend])
    statement(database, "2026-03-01", "2026-03-31",
              cash=[dict(dividend, amount="15"), rebate, cash("bad-date", "Other Fees", "-2", "invalid")],
              funds=[funds("rebate", "ADJ", "4.51", "2026-03-06", "Commission Rebate for 2026-03-05")])
    data = load_income(database, as_of=day("2026-03-31"))
    report = data.report(None, "USD", DateRange())
    assert report.summary.status == "Partial evidence"
    assert report.summary.value(report.summary.totals.net_distributions) is None
    assert not report.summary.postings
    assert report.coverage[0].gaps == (DateRange(day("2026-02-01"), day("2026-02-28")),)
    assert report.monthly[day("2026-02-01")].status == "Unavailable"
    assert len(report.issues) == 3
    assert len(next(issue for issue in report.issues if issue.transaction.broker_id == "div").transaction.versions) == 2
    assert data.report(None, "USD", DateRange(day("2026-04-01"), day("2026-04-30"))).summary.status == "Unavailable"
    clean = data.report(None, "GBP", DateRange(day("2026-03-10"), day("2026-03-11")))
    assert clean.summary.status == "Covered"
    assert clean.summary.value(clean.summary.totals.net_distributions) == 0


def test_dashboard_cash_is_separate_from_realised_trade_results(database):
    statement(database, trades=[trade("buy", "2026-01-05", "1", "10"), trade("sell", "2026-01-06", "-1", "15")],
              cash=[cash("paid", "Dividends", "2", conid="100", description="Return of Capital"),
                    cash("cash-only", "Dividends", "3", conid="200"),
                    cash("unassigned", "Dividends", "4"),
                    cash("jpy", "Dividends", "500", conid="300", currency="JPY")])
    data = load_dashboard(database, as_of=day("2026-01-16"))
    assert data.currencies(None) == ("JPY", "USD")
    usd = data.report(1, "USD", DateRange())
    assert usd.totals.performance.combined.net == 3
    assert usd.underlyings["100"].net_distributions == 2
    assert usd.income.instruments["100"].totals.return_of_capital == 2
    assert usd.underlyings["200"].net_distributions == 3
    assert usd.underlyings["200"].distribution_members == {(1, "200")}
    assert usd.income.summary.totals.net_distributions == 9
    jpy = data.report(1, "JPY", DateRange())
    assert jpy.underlyings["300"].net_distributions == 500
    assert jpy.totals.performance.combined.net == 0
