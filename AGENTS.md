Project Overview

Python desktop/web application built with NiceGUI, structured with clear separation between UI (ui/), business logic (engine/), data access (repository/), and SQLite storage (data/).
## Architecture & Layer Boundaries

- app.py: NiceGUI application entry point (ui.run(...)). Keep startup configuration here, not business logic.
- ui/: NiceGUI pages, layouts, and interactive components (ui.page, cards, tables, dialogs).
  - Never write SQL queries or open database connections directly in ui/.
  - Delegate all actions and data fetching to engine/.
  - Keep long-running or blocking DB calls out of the main UI event loop (use async/background tasks where appropriate so the UI stays responsive).

- engine/: Core domain logic, validation, and orchestration between ui/ and repository/.
- repository/: SQLite data access layer. All SQL queries, connections, and row-mapping live here.
- tests/: Automated pytest suite.

## Database Rules (Critical)
- data/application.sqlite: Read-only reference snapshot. Never write to, migrate, delete, or alter this file. Open it in read-only mode (file:data/application.sqlite?mode=ro with uri=True)
- data/sonictrade.sqlite: Read/write user database. All inserts, updates, deletes, and user migrations belong here.

## Commands & Verification
- Run all tests: pytest
- Run targeted tests: pytest tests/test_<module>.py
- Run NiceGUI app: python app.py
- Verification rules:
  - Run pytest after any change in engine/ or repository/.
  - Never modify or commit accidental changes to data/application.sqlite or data/sonictrade.sqlite during test runs (use temporary SQLite files or tmp_path fixtures in pytest).

## SonicTax Technical Reference

Consult docs/sonictax_reference.md before implementing functionality involving broker data, transaction reconciliation, options, corporate actions, transfers, commissions or currency conversion.

Reuse validated broker evidence rules and regression scenarios where applicable.

Distinguish broker transaction mechanics from UK tax treatment. SonicTrade must independently define its economic performance calculations.

Do not introduce runtime dependencies on SonicTax or modify its application or database.

Avoid repeating completed investigations unless existing evidence is insufficient or contradictory.

 ## Project Structure and Development Rules

- Treat the established folder structure and layer boundaries as authoritative.
- Do not introduce new top-level directories or change established architectural boundaries without explicit approval. New Python modules may be created within existing directories where justified by their responsibilities. Avoid unnecessary fragmentation, duplication and overengineering
- Organise new functionality within the existing architectural layers.
- Do not duplicate existing logic, database access methods, styling or utility functions.
- Inspect existing implementations before creating new modules.
- Keep `app.py` limited to application startup and configuration.
- Do not reorganise unrelated code while implementing a feature.
- All SonicTax database access must pass through a dedicated repository adapter with explicit schema compatibility checks.
- Never introduce a runtime dependency on the SonicTax application without approval.
- Keep generated calculations separate from original broker evidence and user-entered data.
- Never commit real investor databases, broker statements, credentials or SQLite journal files to Git.
- Create a descriptive Git commit after each completed development milestone once its regression checks pass. Stage only the reviewed files for that milestone.
- Document significant architectural decisions in `docs/`.
- Report any proposed architectural changes before implementing them.
