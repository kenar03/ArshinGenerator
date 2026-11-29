# Repository Guidelines

## Project Structure & Module Organization

- `arshin_generator/` — application source. Core logic: `domain.py`, `validation.py`, `normalization.py`, `registry.py`, `verification.py`, `public_registry.py`, `storage.py` (SQLite), `arshin.py` (XML), `export_plan.py`.
- `arshin_generator/readers/` — protocol readers registered in `READERS`. Each reader defines `VERSION`, `DISPLAY_NAME`, `matches()`, `read()`, and optional `prepare_pdf()`.
- `arshin_generator/ui/` — PySide6 interface; `arshin_generator/assets/` — icons; `arshin_generator/schemas/` — XSD files.
- `tests/` — unittest suite; `tests/other_reader.py` is a second test format for multi-reader checks.
- `docs/`, `packaging/`, `Файлы для задания/` (sample workbooks), `build/`, `release/` (generated artifacts).

## Build, Test, and Development Commands

- `.\build.ps1 -Python <path-to-python312> -IsccPath <ISCC.exe>` — builds portable archive and installer (Python 3.12 x64, Inno Setup 6 required).
- `.\build.ps1 -Python ... -PortableOnly` — portable archive only; `-UseExistingEnvironment` reuses a prepared venv.
- `.\.venv\Scripts\python.exe -m unittest -v` — run the full test suite.
- `.\.venv\Scripts\python.exe -m arshin_generator` — run from sources.

## Coding Style & Naming Conventions

- PEP 8, 4-space indentation; `snake_case` functions and files, `CamelCase` classes.
- UI strings, log messages, and comments are in Russian.
- Keep general logic independent of Excel cells and reader-specific details; route formats through the `READERS` registry.

## Testing Guidelines

- Framework: standard `unittest`; classes end with `Tests`, methods start with `test_`.
- Reuse helpers: `fixture`/`seed_lab` (`tests/test_workflow.py`), `registry_http` (`tests/test_public_registry.py`).
- GUI tests run headless (`QT_QPA_PLATFORM=offscreen`). Use synthetic workbooks and `TemporaryDirectory` databases — never production data.
- Every feature change requires tests; do not weaken existing checks to pass.

## Commit & Pull Request Guidelines

- Commit subjects are short Russian task labels or versions, e.g. `задание 6`, `task7`, `2.6.0`. One task per commit.
- Run the full test suite before submitting; describe what changed and what was tested.
- Preserve `README.md` and `docs/` when user-visible behavior changes.

## Architecture Notes

- XML generation and PDF printing stay format-agnostic; readers only supply the domain model.
- Export history and the repeat-export warning use only local SQLite (`exports`, `export_items`, `audit`) — no background file or network access.
