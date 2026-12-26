# Architecture and trust boundaries

The application is a Python package with a small Typer entrypoint. Commands
select one capability; they do not initialize every component or contact an AI
provider at startup.

- **Settings:** OS-specific data directory, explicit overrides and environment
  provider selection. No automatic import of repository-local plugin config.
- **RAG:** content extraction and bounded chunks with source locations, local
  SQLite storage and FTS5 BM25 retrieval. sqlite-vec supplies exact cosine
  similarity for same-model embeddings. Reciprocal rank fusion combines
  candidates. The lexical path is useful when embeddings fail or are disabled.
  Each database serializes active scans via a persistent advisory lock file;
  WAL readers can still search. Missing same-model vectors are backfilled in
  bounded cross-file batches after stale-file removal, within the selected root.
  POSIX locking was tested, Windows remains
  unverified. Local filesystem directory and lock paths must be trusted.
- **Providers:** fixed OpenAI-compatible endpoints; explicit remote consent,
  environment API keys, no automatic redirection, bounded request/response
  data and timeouts. Responses must be unambiguous JSON (duplicate object
  keys and nonstandard constants are rejected); embedding batches and aggregate
  vector output are bounded. Generation requests are not tools or permissions.
- **Git:** subprocess argument vectors, bounded diff collection, external helper
  restrictions, deterministic heuristic findings and optional model drafts.
  No mutation of repository history or working tree.
- **Dashboard:** Textual presents real sampled psutil and Docker CLI data.
  Only the visible pane is materialized; other panes refresh on activation.
  A dirty pane cannot initiate a destructive action until it is refreshed and
  the user selects again. Permission failures are ordinary UI states. Destructive operations are explicit,
  inspectable and require confirmation.
- **Extensions:** explicitly selected configuration, named plugins and allowlisted
  MCP tools; local subprocess/session boundaries, time limits and cleanup.
  A plugin or server can still exercise its OS permissions.

## Data flow

The database remains on the user's machine and stores source excerpts in
plaintext. Local model input goes to the loopback Ollama service; remote model
input goes only to the selected provider with `--allow-remote`. Tool data is
not automatically reintroduced into AI prompts. Untrusted text is escaped for
terminal rendering; model output is advisory.

## Scale and compatibility

The vector design uses a bounded exact scan over stored vectors matching the
selected embedding model and scope, not an ANN service. Large corpora increase
latency and disk use. File format, byte, extraction and chunk limits prevent
some resource exhaustion but cannot make arbitrary hostile input safe. PDF
image-only text is not extracted without OCR. Platform capabilities vary:
FTS5 and sqlite-vec depend on the SQLite build; Docker and port inspection
require appropriate OS credentials.

See [research](RESEARCH.md) for dependency selection and [security review](SECURITY-REVIEW.md) for actual checks.
