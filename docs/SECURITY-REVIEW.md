# NexusCLI release security review

This document records the independent release review and reproducible checks. It is not a certification; an unexecuted check is not a passing check.

## Trust boundaries and required properties

| Boundary | Required behavior | Review procedure |
| --- | --- | --- |
| Local file crawling | Symlinks do not allow indexing files outside the selected root; VCS metadata, private-key files, environment files and obvious credential stores are excluded; overlapping roots, deleted files, malformed PDFs and large inputs do not corrupt unrelated data. | Temporary project trees: credential-shaped sentinel in ignored files, outbound symlink, malformed PDF, edit/delete, second root and repeated scan. |
| Local vector/query DB | SQL inputs are bound parameters; FTS syntax errors are handled; embeddings from different models or dimensions never compare silently; index writes are atomic; search is bounded. | Punctuation and FTS metacharacters, root restrictions, wrong dimension, missing vector extension, interrupted embedding. |
| Model providers | Default operation is local/offline. Cloud providers must be opted into explicitly; credentials are not persisted to config, rendered in diagnostics, or passed onward to MCP servers or plugins unnecessarily. Requests use bounded timeouts and model/endpoint-specific embedding identity. Provider failures produce actionable errors rather than internal traceback or fabricated results. | Fake transport failures and captured secrets; missing Ollama; lexical-only search; malformed response; optional cloud provider not invoked by default. |
| Git repositories and subprocesses | Treat repository-controlled text as data. Never execute external diff/textconv, shell commands from model output, Git hook commands, or automatically commit/push. Disable filesystem monitor hooks for untrusted repos, sanitize inherited Git variables as practical, avoid transmitting secrets from sensitive paths. Bound subprocess output and execution duration. | Temporary Git repository/config, malicious diff driver and changed private file, staged vs worktree changes, invalid path, subprocess timeout. |
| Plugin and MCP execution | No plugin discovery action imports arbitrary user code automatically. Configuration is explicitly trusted, and subprocess commands/tools are allowlisted; no shell interpolation or dynamic arguments from model output. Inherited environment is limited; explicit user approval is required to execute unknown configured code. Python plugins are not a security sandbox. | Local plugin whose import writes sentinel, list without import, wrong command or tool rejected, literal arguments tested, MCP fake local server fixture, env inspection and process cleanup on cancel/timeout. |
| Dashboard | Observing processes is read-only. Process termination and container restart require explicit confirmation; PID identity is rechecked to avoid reuse; self and critical/system processes are blocked. Process/port/Docker permission failures are non-fatal. Refresh stays bounded and does not create unbounded concurrent jobs. | Mock collectors and action paths; denied permission, disappeared PID, mismatched start time, absent Docker, headless TUI keyboard interaction. Never terminate actual user processes as a test. |
| Release and supply chain | Built wheel and source artifact install cleanly; published package name does not pretend unclaimed namespace. CI uses minimal permissions, test/build matrix and release artifact publishing only from authorized release tags. No secrets, real user indexes, sessions, caches, virtual environments, or history in archive. | Build, wheel install + CLI help smoke, pytest, inspect archive members, lint and scan dependencies when feasible. |

## Threat model and residual risks

NexusCLI is a local executable trusted by its operator. It is not a sandbox for downloaded Python plugins or MCP servers. A configured server or plugin with local OS permissions may access files, credentials, or network independently of NexusCLI. Local retrieval and model output are untrusted data; model responses are recommendations only, never commands. Cloud model opt-in may transfer project content; operators must choose an appropriate data policy before enabling it. An explicit local provider endpoint could itself expose data if configured to relay remotely. Repository review is advisory and does not guarantee absence of bugs, vulnerabilities, or leaked secrets. Avoid treating lexical fallback as semantic retrieval.

## Reusable release smoke checklist

Run these checks against the final source and packaged artifacts for every
release; the evidence for this review follows.

- Build sdist and wheel, inspect members, install into a fresh Python 3.12 environment without editable sources.
- Run CLI help/version, config diagnostics, empty and populated index/search, missing provider, Git diff/review/commit message/PR output, plugin list/run, local MCP list/call, and Textual headless test.
- Run all unit and integration tests and record exact counts and command line.
- Verify missing optional dependencies and broken local model/Docker degrade gracefully.
- Check dependency declarations against upstream versions and optional extras; do not claim vulnerability-free if no vulnerability scan was possible.
- Inspect secret patterns, subprocess execution, model-input boundaries, unsafe deserialization, archive contents, and resource bounds.
- Verify CLI help and README examples match exact implemented syntax.
- Verify MIT license, contributing guide, architecture, and release workflow permissions.
- Record known limitations, open findings, and what was not exercised on Windows/macOS or external services.

## Review evidence

### Independent verification (Python 3.12.16 on Linux)

- Cross-module adversarial regressions in `tests/test_security.py`: **10 passed in 3.86 s** in the later review snapshot.
- A combined run covering provider, CLI, Git, indexing and local MCP/plugin tests:
  **88 passed in 29.21 s**. Command:
  `PYTHONPATH=src python -m pytest -q tests/test_security.py tests/test_provider.py tests/test_rag.py tests/test_git_tools.py tests/test_extensions.py tests/test_cli.py`.
- A separate dashboard suite passed **41 tests in 15.89 s** after the Textual field-name collision was fixed. This included keyboard navigation, confirm/cancel, mocked action paths and slow refresh responsiveness.
- `ruff check src tests`: passed at the review snapshot.
- Review searched source, tests and example plugins for standalone placeholder
  statements and unfinished markers; no standalone no-op placeholder found at the review snapshot.
- A bounded synthetic hybrid retrieval stress probe created 250 small source
  files, 750 chunks and 750 deterministic embeddings; 50 repeated searches
  returned 20 expected results each. Including initial indexing and warmup,
  the hardened snapshot took 3.61 s on the review machine. Python
  `tracemalloc` retained allocation delta: −96 bytes; peak traced allocations:
  2,164,534 bytes; process RSS delta: +139,264 bytes; open descriptors: 7 → 7.
  This is a short diagnostic, not proof of no native, long-duration or cross-platform leaks.
- A separate headless Textual stress probe used the maximum displayed synthetic
  data (250 processes, 300 ports, 120 containers). A traced 20-refresh sample
  showed +2.68 MB traced allocations and +20.78 MB RSS (tracing overhead
  included), with descriptor count stable at 7. A follow-up without tracing
  measured RSS and GC-tracked objects after 5, 25, 45 and 65 refreshes:
  45,363,200 / 47,837,184 / 48,525,312 / 48,525,312 bytes and
  88,966 / 89,560 / 89,562 / 89,559 objects. Descriptor count remained 7.
  The final two phases plateaued in this run; no unbounded growth was observed
  over 65 synthetic updates. Elapsed 33.47 s including headless pilot pauses.
  This does not certify hours-long operation or native allocator behavior.

### Findings and verified mitigations

| Finding | Mitigation / evidence |
| --- | --- |
| A Git worktree diff can execute repository-configured clean/process filters even when external diff and textconv are disabled. | Confirmed with a harmless sentinel in a temporary repository before mitigation. The implementation disables filter commands and fsmonitor, strips inherited Git control variables, and bounds output/timeout; regression checks verify the marker is never created and the intended diff is returned. |
| A raw terminal UI string can be interpreted as Rich markup, including malformed path components. | Reproduced a `doctor` failure with a valid POSIX path containing `[/]`. User-derived table cells now use plain `Text`; regression passes. |
| A slow-drip HTTP response, compressed response or deeply nested malformed JSON could exceed intended resource limits. | Provider has explicit per-request timeout, a monotonic response budget checked on streamed chunks, compression rejection, byte budgets and JSON error handling. Mock-transport regressions exercise slow-drip, compressed, oversized and malformed responses. |
| Repeated incomplete private-key markers could cause quadratic redaction scans and leave an incomplete key unredacted. | Confirmed: 3,000 incomplete markers took about 3.17 s with the former regex. The pattern now ends at a matching end marker **or** end of input; regression verifies incomplete material is redacted. Input size is checked before redaction. |
| Git content scanning could take quadratic time on repeated identifier-like fragments; a high gate also blocked deleting tracked sensitive files. | Cheap opaque-token detection precedes narrower patterns, the expensive nested prefix pattern is simplified, and large lines are conservatively withheld. A subprocess-bounded regression checks 100,000 repetitive characters. High gate no longer blocks a staged removal of a sensitive file; old values remain redacted. |
| An unrelated SQLite database could be mistaken for an empty NexusCLI schema. | Database application ID and existing-object check reject unrelated files before journal mode changes. New databases are created with owner-only permissions on POSIX; existing permissions are not silently changed. |
| Ordinary file path checks alone cannot stop directory substitutions, links or malicious PDF parser resource use. | POSIX opens through verified directory descriptors using no-follow; singly linked regular files only; Windows performs containment and identity checks. PDF parsing runs in a bounded worker subprocess with timeout, output cap and best-effort POSIX resource controls. The parser is not an OS sandbox. |
| Automatic extension import or model-driven tool calls could execute unintended code or inherit secrets. | Explicit trusted configuration and named invocation; list reads metadata only; MCP exact allowlists and filtered environment. Local integration tests use a test-owned stdio server with forbidden-tool, timeout and credential-inheritance checks. |
| A dashboard instance could shadow Textual internal application state. | The original subclass field `_filters` collided with Textual rendering state. Independent headless tests reproduced the failure; renaming to `_table_filters` restored the dashboard, and the 41-test module suite passed. Packaging must use the corrected source. |
| Dashboard actions could terminate a reused PID or redirect restart to a changed Docker context. | Code inspection verifies captured row identity, explicit confirmation, ownership/critical-process checks, Linux pidfd when available, and pinned local Docker endpoint plus full container ID; action tests use mocks rather than real system mutation. |

### Archive recovery follow-up

The independent portability review also found that Git lookup could consult
implicit/relative CWD entries, even if the target repository was elsewhere.
Git now only searches directory-qualified commands in absolute PATH entries,
and still refuses an executable resolving into the target worktree. The
regression confirms an inert fake Git in a different untrusted working
directory is not selected. Absolute PATH directories remain a trust boundary.

### Malformed input and protocol follow-up

- Provider configuration rejects invalid runtime types and non-boolean remote
  consent. A malformed message role, oversized later batch, invalid explicit
  model name, duplicate JSON key or non-standard numeric constant no longer
  falls through to a raw Python exception or ambiguous interpretation. The
  embedding API caps input count and total returned vector values. Tests use
  in-process mock transports; no external credentials or requests are needed.
- CLI plugin/MCP arguments reject duplicate keys, non-finite numbers and
  excessive JSON nesting before invocation. A sentinel plugin verifies it
  does not execute with malformed arguments. Terminal formatting also
  escapes Unicode line/paragraph separators.

- A real staged sensitive file containing non-LF separators and fake patch
  headers exposed content through the former broad line splitter. Git now
  uses LF-only record framing and validates hunk offsets/counts, relative
  paths and old/new path agreement before reviewing content. Six control
  separator fixtures, malformed hunk/path fixtures, binary/mode-only cases,
  CRLF and real separated hunks verify correct withholding and line numbers.
  An additional deterministic randomized probe inspected 800 real Git
  patches across four context lengths; all were accepted by strict hunk
  validation. Unsupported content is withheld rather than sent for AI review.
- Deeply nested malformed TOML previously raised a raw recursion exception.
  Extension loading now reports controlled errors; file plugin execution uses
  current bounded source rather than a stale timestamp-valid bytecode cache.
  The worker uses the validated configuration snapshot. JSON validation is
  bounded and rejects duplicates and non-finite numbers. MCP pagination
  errors survive nested task-group exceptions instead of reporting only a
  generic failure. Local fixture tests cover these cases, including repeating
  cursors and stale bytecode. The explicit trust boundary remains unchanged.

- Existing malformed, oversized or excessively complex .gitignore files
  formerly could be silently discarded or truncated. The scanner now fails
  closed for the affected subtree and removes stale indexed rows. LF-only
  framing and escaped glob handling match a 17-case real Git ignore-pattern
  comparison. Invalid UTF-8 POSIX names are skipped; common unquoted
  credential literals and bearer tokens receive additional redaction.
- PDF worker result structure, coordinates, page counts and length are
  validated before indexing. Hard-linked database files are rejected and
  schema creation is transactional. A persistent per-database advisory
  scan lock rejects competing writers while WAL readers continue to work;
  POSIX tests verify lock release after failure. The Windows implementation
  uses the standard library but has not been executed on native Windows.
- Embedding requests now preflight exact serialized wire bodies for all batches,
  so a later input that expands through JSON escaping is rejected before
  initiating requests. Exponent-overflow numbers are disallowed in provider
  responses, and local as well as remote chat sends only supported fields.
  Path-expansion errors in CLI startup produce a sanitized actionable message.

### Residual limitations

- No secret detector can recognize arbitrary credentials, encoded values,
  private documents or all sensitive paths. Remote opt-in is still required.
- Local concurrent adversarial modification, an explicitly trusted plugin,
  downloaded databases and malicious MCP servers are not security-sandboxed.
  MCP SDK messages are parsed before the application can check serialized
  result size; configure only trusted executable paths and servers. Child
  processes or local socket proxies can have permissions beyond the client.
- Git filter override and path controls defend against tested cases, not a
  general sandbox for hostile Git stores, config includes, races or exotic
  repository layouts.
- Python/provider and PDF byte/time limits bound normal input; OS behavior,
  transport read deadlines, parser native allocations and malicious executable
  behavior can still affect resource usage. No indefinite, adversarial load
  certification has been performed.
- Runtime verification occurred on Linux. Windows/macOS, real external cloud
  keys, a real Ollama model and a real Docker daemon are not claimed tested.
  The included GitHub matrix is a future test, not evidence of a published CI
  run. See the project test report for build/package and full-suite evidence.


## Scale-related trust boundaries (third quality gate)

Semantic backfill now batches missing vectors across files of exactly the
selected root after lexical indexing and stale-file deletion. Tests confirm
that ignored/stale rows and rows from another root never enter the embedding
batch, and that a failed later batch does not destroy earlier committed
vectors or lexical retrieval. A later unchanged scan fills only missing
vectors. As before, concurrent filesystem changes may require rescan: the
index does not promise a fully atomic filesystem snapshot.

The dashboard no longer rebuilds hidden tables for every refresh. Lazy
materialization introduces a potential stale-selection boundary when a tab
activation event is queued. A dirty active pane now materializes its latest
sample and declines the immediate action, requiring the user to select and
retry. The regression changes both Docker container ID and daemon endpoint,
confirms that the first attempted action has no side effect, and confirms
that a subsequent explicit mocked action uses the latest pair. It also checks
that keyboard focus returns to the table after the modal. The existing
process ownership/creation-time and explicit local-daemon checks remain
unchanged. All mutating fixture operations are mocks.

The reproducible [performance probes](PERFORMANCE.md) add evidence of bounded
resource behavior under their specific synthetic workloads, not a proof of
memory safety for arbitrary inputs or a certification of security.
