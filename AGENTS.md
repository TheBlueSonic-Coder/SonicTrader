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

## Live Broker Safety Policy

The operational SonicTrade installation may connect to the investor's live IBKR account for strictly read-only portfolio and market-data access.

Development agents must:

- Never connect to the investor's live IBKR session without separate, explicit authorisation.
- Use simulated broker fixtures for automated regression testing.
- Use paper Gateway only for authorised real-world broker integration tests.
- Verify account environment before performing broker integration tests.
- Never inherit live connection settings from the operational investor installation.
- Never submit, modify or cancel broker orders.
- Never disable IBKR's Read-Only API setting.
- Never restart or interrupt the operational live Gateway session.
- Stop broker integration testing if the account environment cannot be established.

Development previews must default to disconnected or simulated mode.

Live account verification must be a separate, explicitly authorised acceptance activity performed after development and regression testing.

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

## Specialists and independent review

Codex discovers the native custom agents in [`.codex/agents/`](.codex/agents/) for a trusted checkout. When delegating to one of these specialists, use its registered name.

| Registered agent name | Responsibility |
| --- | --- |
| `Analytics Reporter` | Establish the verified trading sample and reproduce economic measures with explicit denominators, exclusions and assumptions. |
| `Data Visualization Engineer` | Choose chart encodings, scales, units and interactions that answer a trader's question and remain interpretable without colour or hover. |
| `Evidence Collector` | Exercise actual NiceGUI routes in local Chromium and pair screenshots with assertions or recorded outcomes. Report reproducible issues and untested scope. |
| `Reality Checker` | Independently reproduce calculations, challenge evidence and coverage assumptions, and verify implementation boundaries and reported results. |
| `Performance Benchmarker` | Measure cold projection, warm aggregation and browser latency separately against comparable baselines. Report sample counts, medians and observed ranges. |
| `Brand Guardian` | Maintain brand identity and consistency across products and materials. |
| `Experiment Tracker` | Plan and track experiments, define hypotheses and success measures, and record results and decisions. |
| `Grant Writer` | Research funding opportunities and draft proposals, budget narratives and grant reports. |
| `Image Prompt Engineer` | Develop and refine prompts for image generation. |
| `Inclusive Visuals Specialist` | Review and guide culturally accurate, inclusive representation in imagery. |
| `Persona Walkthrough Specialist` | Walk through a digital journey from a defined persona's perspective and identify friction. |
| `Prompt Engineer` | Design, test and refine prompts and instructions for language models. |
| `Software Architect` | Evaluate system boundaries, integration design and architectural trade-offs. |
| `UI Designer` | Design accessible interface components, layouts and design systems. |
| `UI Finish-Gate Reviewer` | Review an implemented interface against its design contract and concrete product evidence. |
| `UX Architect` | Specify interaction structure and implementation guidance for layouts, CSS and components. |
| `UX Researcher` | Plan user research and interpret usability findings. |
| `Visual Storyteller` | Structure visual narratives and communicate findings through presentations and multimedia. |
| `Whimsy Injector` | Design playful interactions and moments of delight where they serve the product. |

The coordinating Codex agent may use none, one or several specialists according to the assignment. For any delegation, give the agent the question, allowed sources, file ownership, expected evidence and scope of review.

Where practical, have someone other than the implementer independently verify material calculation, behaviour or performance claims. Use controlled fixtures or independently computed expected results and record what the review covered. If roles must overlap, describe the verification that was performed and identify any remaining gaps.

Separate original broker observations, derived figures and assumptions. State the relevant dates, accounts, currencies and sample limits. Account for overlapping positions or correlated trades when interpreting results, and use descriptive findings when the evidence cannot support stronger inference.

Keep real investor evidence local and use read-only access to original broker data. Use fictional browser fixtures for shareable screenshots and traces. Keep investor data, credentials and machine-specific paths out of reusable briefs and tracked evidence.
