# SonicTrade

SonicTrade is a local trading journal and risk analysis app for Interactive Brokers (IBKR) equity and options traders. It uses broker statements to show what you traded, how positions and strategies performed, and what exposure was open at a given statement date.

**In active development.** Screens and calculations may change. Check statement coverage and reconcile important figures with your broker records before relying on them.

## What you can do

- **Review trading activity and P&L.** Inspect broker executions, equity holdings, realised gains and losses, and open and closed options. Review dividends, interest, and other cash activity in Income.
- **Track options strategies.** Follow written options through closure, expiry, or assignment, and review wheel positions and their break-even calculations.
- **Explore risk and trading outcomes.** View short-put exposure by expiry, investigate historical results, and test a proposed trade with a manually entered premium.
- **Compare option strikes with IBKR market data.** The optional read-only connection can retrieve quotes for contract comparisons and pre-trade review. Historical analytics use the selected statement source and show its coverage separately.

## Run locally

You’ll need Git, Python 3.12 or later, and [uv](https://docs.astral.sh/uv/getting-started/installation/). In a terminal, run the following commands. The repository is named `SonicTrader` on GitHub.

```sh
git clone https://github.com/TheBlueSonic-Coder/SonicTrader.git
cd SonicTrader
uv run --no-dev python app.py
```

`uv` creates a local virtual environment and installs the app’s dependencies on first run. Open [http://127.0.0.1:8080](http://127.0.0.1:8080) in your browser. Press `Ctrl+C` in the terminal to stop the app.

### Load your trading history

A fresh checkout opens the setup screen with an empty trading history. You can import statements while the broker API is disconnected.

1. Select **Standalone mode**, then choose **Continue**.
2. Open **Import Flex** and upload your **IBKR Activity Flex Query** export in XML format.
3. Return to the **Dashboard** to check the imported accounts and statement coverage.

If you already use SonicTax, setup also offers a read-only connection to a compatible local SonicTax database or an upload of a compatible SQLite snapshot. The [broker data sources guide](docs/broker-data-sources.md) lists the required Flex sections and explains each setup option. Keep broker exports, databases, and credentials local.

### Optional IBKR API connection

Use the `ibkr` extra when starting the app to install the IBKR client dependency.

```sh
uv run --no-dev --extra ibkr python app.py
```

Configure the connection under **Settings → IBKR API connection**. For development testing, use paper IB Gateway with **Read-Only API** enabled. SonicTrade defaults to `127.0.0.1:4002` and performs read-only broker requests. See the [market data guide](docs/live-market-intelligence.md) for supported workflows and quote handling.

## Development

SonicTrade uses Python, NiceGUI, and SQLite. Run the test suite from the repository root. The `ibkr` extra includes the client needed to exercise the simulated broker protocol tests.

```sh
uv run --extra ibkr pytest
```
