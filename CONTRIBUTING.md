# Contributing to NexusCLI

We welcome small, focused contributions that make the CLI reliable, fast,
accessible and understandable.

1. Fork the repository, create a branch, and install Python 3.12+.
2. Run `uv sync --python 3.12 --extra dev --locked` and use
   `uv run --locked --extra dev pytest` (or use pip in an activated
   virtual environment).
3. Reproduce the problem with a minimal local fixture. Never include API keys,
   customer documents, real indexes, personal paths, or credentials.
4. Keep default operations offline and read-only. Add tests for changed logic;
   mock third-party APIs, and do not terminate actual user processes in tests.
5. Run `python -m pytest`, `ruff check src tests`, and `python -m build`.
6. Open a pull request with a concise description, the tests run, platform
   details and any limitations. Use Conventional Commits for commit subjects.

Report potential vulnerabilities privately according to [SECURITY.md](SECURITY.md).
By contributing, you agree to license contributions under the MIT license.
