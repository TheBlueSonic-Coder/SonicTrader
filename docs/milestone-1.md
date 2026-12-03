# Milestone 1 — Foundation and broker activity

## Local setup

Use Python 3.12 or later. The milestone was developed on Python 3.14.7.
From the project directory, run:

```powershell
uv sync
uv run python app.py
uv run pytest
```

Open [SonicTrade locally](http://127.0.0.1:8080/). The server binds to loopback.
Both database paths are resolved from the SonicTrade installation, regardless of the working directory.

## Data boundary

- `data/sonictax.sqlite` is a standalone SonicTax schema 3 snapshot. The adapter uses an absolute SQLite URI with `mode=ro` and `immutable=1`, rejects journal sidecars, and validates only the five tables and columns it reads.
- Use Settings to refresh the installed copy from a consistent standalone backup with committed changes included. See the [broker data source guide](broker-data-sources.md).
- `data/sonictrade.sqlite` is the designated writable store. Creation is deferred until a feature needs persistence.
- Keep local databases, broker files, credentials and sidecars out of Git.

## Activity and source versions

The repository reads canonical broker identities, versions and statement references. The engine projects them into an activity list, coverage counts and inclusive account and date filters. The page shows trades, cash entries and corporate-action legs. Source details identify the canonical transaction, broker transaction, variant IDs, original statement hash and locator for each occurrence.

A single source version is effective, even when it appears in multiple statements. Trade versions whose only difference is the `rtn` execution metadata field use a representative chosen by stable version content. Every variant and occurrence remains traceable. Materially different versions appear as unresolved candidates and stay unresolved across different statement import orders.

Rows with distinct broker identities remain separate, including linked cancellations, replacements and cash adjustments. SonicTrade displays source links where present. It applies no netting or lifecycle reconstruction. Orders and other records available only inside the stored Flex XML are outside the activity projection.

Date coverage is the earliest and latest available activity date in the displayed evidence, including unresolved candidates where present. Trades prefer the reported trade date. Other activity uses its broker timestamp, with the reporting date as a fallback. Undated rows remain available without date filters. The date range by itself establishes no continuity of statements or completeness of positions.
