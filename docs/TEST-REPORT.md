# NexusCLI 0.1.0 — verification report

## Environment

- Python 3.12.16, Python 3.13.5 and managed Python 3.14.11 on Linux (cloud test environment).
- SQLite 3.55.0, FTS5, sqlite-vec 0.1.9; Git 2.56.1.
- Textual 8.2.8, Rich 15.0.0, Typer 0.29.5, MCP SDK 1.30.0.
- The exact 70-package development environment is listed in
  [TESTED-DEPENDENCIES.txt](TESTED-DEPENDENCIES.txt); `uv.lock` records a
  resolved dependency graph and hashes. The lock is not evidence that every
  supported platform has been executed.

## Tests executed during preparation

```text
PYTHONPATH=src python -m pytest -q --cov=nexuscli --cov-report=term
142 passed in 107.99s
Total branch-aware coverage: 83%
```

The full suite including the new socket-level integration test was subsequently
executed together: **143 passed in 30.03s**, zero failures or skips. An
independent Python 3.13.5 full source run also passed **143 tests in 45.67s**,
and Python 3.14.11 passed **143 tests in 29.73s**.
`tests/test_integration_local.py` also passed independently in 3.39s. It starts a controlled loopback HTTP server, exercises
actual OpenAI-compatible requests via the Ollama adapter, indexes documents
into real SQLite, searches semantic/lexical results and returns a grounded
answer. This is a local service fixture, not a real language model.

- **Ruff:** no findings in `src`, `tests` and `plugins`.
- **Source install:** `uv tool install .` succeeded in a clean tool
  directory (44 packages); installed `nexuscli --version` and
  `nexuscli doctor` exited successfully from outside the source tree.
- **Dependency audit snapshot:** pip-audit checked all 70 listed runtime and
  development packages; no known vulnerabilities were reported, none skipped.
  See [AUDIT-DEPENDENCIES.json](AUDIT-DEPENDENCIES.json). This result depends on
  vulnerability database coverage and the versions checked; it does not
  certify the project as secure.
- **Lock check:** `uv lock --check` succeeded.
- **Build:** a fresh wheel and sdist passed Twine metadata checks. All nine
  Python module files in the new wheel were byte-for-byte identical to
  current source. An earlier installed-wheel smoke revealed a stale
  dashboard revision, which was corrected and rebuilt. Independent fresh
  installed-wheel smoke passed on Linux Python 3.12.16, 3.13.5 and 3.14.11:
  version, doctor, source/PDF index, search, ask, Git gate and drafts, plugin,
  real local MCP stdio list/call, and headless Textual dashboard. The CI package
  job also runs the test suite against the installed wheel. The independently
installed Python 3.12 wheel was tested with the full suite: **143 passed in
33.26s**, importing the package from site-packages, not the source tree.

## Clean archive recovery and release-candidate installation

The first scheduled quality gate independently recovered the saved ZIP into
a fresh cloud environment, verified its SHA-256, ZIP integrity and the
per-file manifest, then installed the project using `uv sync --python 3.12
--extra dev --locked`. The freshly installed environment ran **143 tests,
zero failures or skips (91.89s with coverage)**; combined branch-aware
coverage remained **83%**. Ruff and the lock check passed again.

The packaged sdist was extracted into a different directory and installed
into a new virtual environment, resolving the declared dependency ranges
without reusing the checkout or its virtual environment. The full suite
run against that installed copy passed **143/143 in 49.59s**.
`nexuscli --version` and `nexuscli doctor` succeeded, including real FTS5
and sqlite-vec probes. Twine rechecked both saved distributions. All source
modules in the wheel and all modules, tests, docs, README, pyproject and
lockfile in the sdist matched the recovered source byte for byte before
this report update.

### Portability changes in this quality gate

A static independent review identified a Git executable lookup vulnerability:
relative or implicit current-working-directory PATH searches could select a
binary outside the target repository but inside another untrusted project.
Git discovery now uses directory-qualified absolute PATH entries only. The
new regression uses an inert executable fixture in a different current
directory. Local provider integration now runs both hybrid and forced lexical
paths; vector-only fixtures probe actual SQLite extension loadability,
instead of treating the import as proof. Linux CI explicitly requires vector
functionality, including the installed-wheel job; other platforms can exercise
lexical fallback when their SQLite build cannot load extensions.

A subprocess with strict CP1252 output reproduced Unicode filename/content
failures in review, doctor, search and ask. Both installed command and
`python -m nexuscli` now set the text stream error policy to backslash escape
without changing the configured encoding. A regression covers the real
CLI subprocess under that legacy encoding with Cyrillic paths and content.

The updated wheel was built and installed in another fresh environment.
With `NEXUS_REQUIRE_VECTOR=1`, the full installed-package suite passed
**146/146 in 75.17s**, zero failures or skips. Its measured in-process
branch-aware coverage is **82%** (the legacy-console subprocess is tested,
but its coverage is not collected by the parent run). The installed
`nexuscli --version` and `nexuscli doctor` also ran successfully under strict
CP1252 encoding. Independent review repeated the new subprocess regression.
Native Windows/macOS CI remains unexecuted.

## Malformed-input and trust-boundary quality gate

The second independent review added 66 test cases beyond the preceding
146-test checkpoint: strict provider and extension JSON, exact serialized
batch preflight, malformed configuration/path handling, stale plugin bytecode
and configuration replacement, MCP cursor errors, LF-only Git patch framing,
strict hunk validation, malformed .gitignore handling, scan serialization,
malformed PDF worker output and filesystem edge cases. Details and limits are
recorded in [SECURITY-REVIEW.md](SECURITY-REVIEW.md).

A new wheel was built and installed into independent Linux environments;
each suite imported the package from its environment's site-packages, with
`PYTHONPATH` unset and `NEXUS_REQUIRE_VECTOR=1`. All three runs passed the
entire **212-test** suite, without failures or skips:

| Python | Tests | Elapsed (parallel runs) |
| --- | ---: | ---: |
| 3.12.16 | 212 passed | 127.09 s (with coverage) |
| 3.13.5 | 212 passed | 103.81 s |
| 3.14.11 | 212 passed | 110.83 s |

Measured in-process branch-aware coverage: **84%**. The Linux invalid-name
fixture was additionally rerun successfully after adding a conditional skip
only for filesystems that refuse non-UTF-8 raw POSIX filenames. Ruff and the
resolved dependency lock check passed. The distributions passed Twine checks
and matching source verification. Native Windows/macOS CI, real external
inference and actual system-mutating operations remain unverified.

## Scale and responsiveness quality gate

A 7,500-file / 384-dimensional deterministic-vector corpus identified a
one-request-per-small-file bottleneck. A bounded cross-file batching change
reduced the initial provider calls from 7,500 to 469 and incremental calls
from 150 to 10. New regressions cover bounded batch size, unchanged scans,
partial failure/backfill, and exclusion of ignored and out-of-root text.
SQLite quick check and writer exclusion passed; descriptors returned to their
baseline. Hybrid and lexical fixture queries ranked all 150 exact targets first.

A 670-row headless dashboard stress run identified unnecessary hidden-pane
rebuilds. Only the visible pane now updates on sample/filter changes, hidden
panes update on activation, and compact horizontal scroll is restored. A
queued tab event cannot trigger an action on a dirty pane; a mock test verifies
that an obsolete container ID and changed daemon endpoint are not mixed.
Keyboard focus returns to the selected table after the confirmation modal
closes. No real process/container mutation was performed.

The provider was also exercised with 4 × 1,024 vectors × 768 dimensions via
controlled HTTPX mock transport, with stable descriptors and bounded observed
Python allocations. Reproduction scripts and raw before/after measurements
are in [PERFORMANCE.md](PERFORMANCE.md). The scripts were additionally smoke
tested after packaging-format cleanup. No actual model inference was measured.

The revised wheel was verified byte-for-byte against the current source
modules and installed in three fresh environments with `PYTHONPATH` unset.
All **216 tests** passed on Linux with `NEXUS_REQUIRE_VECTOR=1`:
Python 3.12.16 (103.63 s, 84% branch-aware coverage), Python 3.13.5
(77.59 s), and Python 3.14.11 (83.84 s). There were no failures or skips.
Ruff (including the benchmark scripts), the dependency lock, Twine and
distribution source matching passed. Timings are parallel-run observations,
not a performance ranking between Python versions.

## Release UX and installation verification

An independent reviewer tested the help pages, offline index/search/ask,
example plugin and doctor with a disposable data directory. Both documented
source installation methods were independently exercised in isolated Linux
tool environments: `uv tool install .` (44 runtime packages) and
`pipx install .` using Python 3.12.16. Both installed executable entrypoints
reported NexusCLI 0.1.0; doctor confirmed FTS5 and sqlite-vec v0.1.9.
The new README quickstart indexed the repository's own documentation using an
explicit separate demo DB (18 supported files, 96 chunks in that snapshot,
zero indexing errors), returned lexical evidence with source references, and
ran the example plugin (`hello` → 5 characters, 1 word, 1 line).
The exact document count can change as the release documentation grows.

The local pre-commit integration was verified using two disposable Git
repositories: one containing the release source, one consuming its hook with
Python 3.12. A safe staged change passed; a staged unsafe-deserialization
fixture failed the NexusCLI hook with its expected exit code 2 and a HIGH
finding on the actual changed line. The consumer-facing pre-commit process
returned 1. This was static analysis of synthetic code, not execution of the
fixture. No user's repository, commit history or remote was modified.

The actual headless Textual compositor rendered six 100×26 terminal frames:
process/resource view, a filter, listening ports, Docker, the restart dialog
with Cancel selected, and Escape cancellation. The output was reproduced
twice with identical SHA-256
`52452dbc7961b7214a1f58b78ac50ce4a3ce3407f93c4535c365d9c1b57c27a5`
(180 lines, 19,810 UTF-8 bytes, no ANSI escapes, width ≤100). Relative process
ages can differ slightly on later runs. See [dashboard transcript](dashboard-demo.txt)
and [regeneration script](render-dashboard-demo.py). All data were synthetic;
the collector and mutation callbacks never touched a real Docker daemon or
process.

The pinned 70-package dependency audit was repeated using pip-audit and the
public PyPI vulnerability service; no known vulnerabilities or skipped
packages were reported, and the JSON was byte-identical to the earlier audit.
This is a point-in-time database check, not a proof of security. Documentation
now includes PATH recovery, a Windows checksum example, explicit pre-commit
Python selection, and a private vulnerability reporting setup instruction.
Native Windows/macOS instructions and GitHub workflow execution remain
unverified.

After the documentation changes, a new wheel was built and installed in
a fresh Python 3.12.16 environment with `PYTHONPATH` unset. All **216 tests**
passed again in 65.72 s with 84% branch-aware in-process coverage, including
the real sqlite-vec gate. The production modules, tests and example plugins
are byte-identical to the earlier checkpoint that passed Python 3.13 and
3.14 as well. The six-frame Textual demo script also ran against the
installed wheel; README relative links, Ruff, dependency lock and Twine
checks passed.

## Final distribution and publication gate

Starting from the verified ZIP rather than a live development checkout, all
60 archive entries and their source/distribution SHA-256 sums were checked.
A fresh Python 3.13.5 environment installed the packaged source distribution
(instead of an editable source tree); `nexuscli doctor` confirmed FTS5 and
sqlite-vec 0.1.9, and **216/216 tests passed in 47.83 s** with the native-vector
gate enabled and imports resolved from site-packages.

A separate local, temporary Git repository staged the release source. All
56 expected tracked files, including CI, docs and both terminal demo formats,
were staged; built distributions, the verification manifest, a test database,
scan lock and environment file were excluded. No remote was configured or
pushed. The independent final review found a README release-command glob
that would include the checksum text file. It was corrected to build in a
separate output directory and check only the wheel and sdist; the explicit
Twine globs passed. A harmless trailing-whitespace line was removed from
the SVG and the SVG parsed successfully. All local documentation links,
Ruff and the staged whitespace check passed. The executable modules and
tests are unchanged from the previously tested cross-Python builds.

## Coverage by capability

| Capability | Verified |
| --- | --- |
| Hybrid retrieval | Real FTS5/sqlite-vec queries; file updates/deletions; model and root isolation; PDF corruption handling; redaction; bounded scans and lexical fallback |
| Provider | Fixed endpoints, remote opt-in, valid and malformed responses, credential redaction, size limits, timeout/error paths, real loopback fixture |
| Git | Temporary repositories; staged/unstaged changes; Conventional Commit and PR drafts; malicious filter/fsmonitor fixture; credential removal; local pre-commit threshold |
| Dashboard | Headless Textual layout, keyboard navigation, process/port/container states, filtering, refresh and confirmed actions using mocks; bounded stress checks |
| Extensions | Explicit plugin listing and execution; JSON validation and timeout; MCP SDK stdio handshake, allowlist, local tool invocation and error paths |
| CLI | Real command dispatch, local index/search/ask, Git commands, plugin execution, remote consent, safe terminal text |

The rendered [dashboard preview](dashboard.png) uses actual widgets with
synthetic data clearly labeled. No real process or container was terminated
as a test.

## Independent review and stress checks

See [SECURITY-REVIEW.md](SECURITY-REVIEW.md) for reproduction notes,
trust-boundary fixes and residual risks. In particular:

- A synthetic 1,500 small-file corpus with 1,500 deterministic two-dimensional
  embeddings indexed in 0.450 s, unchanged rescan 0.048 s, exact query 1.5 ms.
  This is **not** a large-model, real-world repository benchmark.
- A separate 250-file / 750-chunk retrieval test ran repeated queries with
  stable file-descriptor count (7→7).
- A headless 65-refresh dashboard probe with maximum displayed rows
  plateaued at about 48.5 MB RSS and stable descriptors. It was a finite
  stress probe, not proof of no memory leaks.

## Not verified

- Windows and macOS native runs; the provided CI matrix is configured but
  has not been run on GitHub in this project.
- Real external OpenAI or OpenRouter credentials or hosted-model accuracy.
- Real Ollama model inference and actual Docker daemon restart.
- Real process termination, exhaustive hostile-file isolation or
  all possible workloads. The application is not a security sandbox.
- PyPI publication or GitHub Trending placement.

All test evidence is bounded to the actual fixture and environment. Passing
tests do not replace security review, real platform testing, or user consent
for external data transmission and system-modifying actions.
