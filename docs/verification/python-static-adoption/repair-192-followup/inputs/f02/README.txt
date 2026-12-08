F02 reading-copy notes

- unused.py probe sources are ZIP-only (avoid repository Ruff on intentional unused imports).
- empty_pyproject/pyproject.toml has no [tool.pyright] table (not an empty table).
- no_tool/out.json was captured against the repository production Source tree, not an
  isolated same-directory sample; do not treat it as an independent isolated control.
- Repository Check preflight for missing [tool.pyright] is under
  dagger/f02-gate-missing-tool-pyright/ (outer exit 1, scan not started).
