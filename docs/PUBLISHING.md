# Publish on GitHub

This archive is source code, not an already published repository or PyPI
distribution. Review the project before making it public, especially licensing,
the package name, security notes and real test evidence.

1. Sign in to GitHub and create an empty repository named `NexusCLI` under your
   own account. Set visibility to Public when you are ready; do not add a README
   or license yet (they are included).
2. Extract this archive into a new directory. Open a terminal there.
   On Linux, run `sha256sum -c SOURCE-SHA256SUMS.txt` from the extracted
   project root to verify the delivery before editing. The archive manifest
   and built `dist/` packages are intentionally ignored by Git; CI will
   create fresh distributions for the release.
3. Inspect the files and run the test suite. Set your Git identity if needed.
4. Initialize and push:

```bash
git init -b main
git add .
git status --short
git commit -m "feat: initial NexusCLI release"
git remote add origin https://github.com/YOUR_USERNAME/NexusCLI.git
git push -u origin main
```

The remote URL is an example: replace `YOUR_USERNAME` with your GitHub login.
Authenticate using GitHub CLI or Git's supported credential manager. Do not
paste access tokens into files or commit history.

5. Enable private vulnerability reporting in repository settings (under
   security settings) before announcing the project, so SECURITY.md has a
   real private reporting channel. Review the repository visibility and topics.
   Wait for the workflow to pass across the configured OS/Python matrix.
   Resolve any environment-specific failures before tagging the release.
6. Tag and push:

```bash
git tag -a v0.1.0 -m "NexusCLI 0.1.0"
git push origin v0.1.0
```

The tag-triggered CI job builds, verifies, and attaches the sdist and wheel to
a GitHub Release. It does not publish to PyPI. Recheck package-name availability
and configure a trusted publisher if you choose to add PyPI distribution later.
Until then, users can install from this checkout with `uv tool install .` or
`pipx install .`.

## Suggested announcement

**NexusCLI — your local-first AI developer cockpit.**

- Hybrid code/document search: SQLite FTS5 + sqlite-vec vector similarity,
  incremental indexing and source references.
- Offline-first workflow; optional local Ollama and explicitly selected
  OpenAI/OpenRouter providers.
- Git diff review, Conventional Commit suggestions and PR drafts.
- Interactive live terminal dashboard: resources, processes, ports and Docker.
- Trusted Python extension API and allowlisted local MCP tools.
- Open source under MIT; install from a checkout with uv or pipx.

Avoid promising GitHub Trending, universal OS compatibility before CI actually
passes, or vulnerability-free behavior. Add a real dashboard screenshot and
a short demo workflow to your launch post. Suggested GitHub topics:
`python`, `cli`, `terminal`, `tui`, `rag`, `ollama`, `mcp`, `developer-tools`.


## Optional pre-commit integration

Once your GitHub release exists, consumers can add the following to their
own repository's `.pre-commit-config.yaml` (replace the owner):

```yaml
repos:
  - repo: https://github.com/YOUR_USERNAME/NexusCLI
    rev: v0.1.0
    hooks:
      - id: nexuscli-review
        language_version: python3.12
```

Use an installed Python 3.12+ interpreter (adjust `language_version` if you
use a newer one). With the separately installed pre-commit tool, run
`pre-commit install`.
The hook checks staged diffs locally; it does not call an AI service or
install itself. High-level heuristic warnings stop the commit for review,
but passing the hook does not prove code is safe.
