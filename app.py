from pathlib import Path

from nicegui import app, ui

from engine.ibkr_connection import broker_connection
from ui.broker_activity import broker_activity_page
from ui.broker_source import import_page, settings_page, setup_page
from ui.dashboard import dashboard_page
from ui.income import income_page
from ui.insights import insights_page
from ui.options_pnl import options_pnl_page
from ui.realised_pnl import realised_pnl_page
from ui.risk import risk_page
from ui.strategies import strategies_page

app.add_static_files("/brand", Path(__file__).resolve().parent / "ui" / "assets")
app.on_shutdown(broker_connection.shutdown)

ui.page("/", response_timeout=10.0)(dashboard_page)
ui.page("/broker-activity", response_timeout=10.0)(broker_activity_page)
ui.page("/income", response_timeout=10.0)(income_page)
ui.page("/insights", response_timeout=10.0)(insights_page)
ui.page("/risk", response_timeout=10.0)(risk_page)
ui.page("/equities", response_timeout=10.0)(realised_pnl_page)
ui.page("/realised-pnl", response_timeout=10.0)(realised_pnl_page)
ui.page("/options", response_timeout=10.0)(options_pnl_page)
ui.page("/options-pnl", response_timeout=10.0)(options_pnl_page)
ui.page("/strategies", response_timeout=10.0)(strategies_page)
ui.page("/setup", response_timeout=10.0)(setup_page)
ui.page("/settings", response_timeout=10.0)(settings_page)
ui.page("/import-flex", response_timeout=10.0)(import_page)

if __name__ == "__main__":
    ui.run(title="SonicTrade", host="127.0.0.1", reload=False)
