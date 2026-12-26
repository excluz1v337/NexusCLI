# Performance & resource probes

These measurements are local Linux cloud-environment observations, not SLA
targets or estimates of model inference performance. All workloads use
synthetic inputs and no external network credentials. Memory figures describe
observed resident memory and Python-tracked allocations, not proof of no leaks.
The project prioritizes explicit trust boundaries and bounded operations.

## Provider response boundary

Run from a development installation with Python 3.12+ on Linux:

```bash
python docs/benchmarks/provider_boundaries.py
```

The benchmark uses HTTPX's in-process mock transport and deterministic numeric
vectors. Four consecutive calls each request 1,024 vectors of dimension 768
(32 batches of 32; 128 requests in total), validate the returned shape, and
discard the results with GC between calls. No Ollama installation, network
connection or hosted model is used. Tracemalloc was enabled during measurement.

| Observation | Result |
| --- | ---: |
| Median call | 1.596 s |
| Durations | 1.570 / 2.051 / 1.536 / 1.623 s |
| Resident memory after discard + GC | 110.1 → 125.2 → 126.1 → 126.1 MiB |
| Open file descriptors | 4 → 4 → 4 → 4 |
| Peak Python-tracked allocations | 25.6 MiB |
| Retained Python allocations at end (rounded) | 0.0 MiB |

The finite probe showed an allocator high-water plateau, no descriptor growth
and no material retained Python allocation in the measured interval. Actual
API latency, service behavior, TLS and model memory are outside this fixture.

## Incremental hybrid retrieval

```bash
python docs/benchmarks/rag_scale.py --files 7500 --queries 150 --output /tmp/nexus-rag.json
```

A generated corpus of 7,500 small code/Markdown/TOML files created one
chunk per file. The fixture generated deterministic 384-dimensional vectors.
The incremental workload modified 100 files, deleted 100, and added 50.
The same probe ran before and after the change to batch missing vectors across
files of the same selected root, up to 16 chunks per request. Lexical indexing
and stale-file deletion happen before semantic backfill. Untouched embeddings
are reused; a failed batch leaves completed batches and lexical data intact,
and a later scan can fill only missing vectors. Concurrent filesystem changes
may require another scan; the index is a snapshot, not an atomic filesystem
backup.

| Operation | Prior implementation | Revised implementation |
| --- | ---: | ---: |
| Initial scan | 10.757 s | 8.866 s |
| Embedding calls, initial | 7,500 | 469 |
| Unchanged rescan | 1.343 s | 0.471 s |
| Embedding calls, unchanged | 0 | 0 |
| Incremental scan | 1.921 s | 0.957 s |
| Embedding calls, incremental | 150 | 10 |
| Hybrid query p50 / p95 | 54.38 / 125.88 ms | 21.85 / 77.44 ms |
| Lexical query p50 / p95 | 0.116 / 2.392 ms | 0.267 / 3.936 ms |
| Final database size | 27,664,384 bytes | 27,369,472 bytes |
| Peak RSS | 25,128 KiB | 24,604 KiB |
| File descriptors after close | 4 → 4 | 4 → 4 |

The initial request count fell **93.75%**, independent of inference latency.
All 150 unique-token queries returned the target at rank one in both retrieval
modes; this is a retrieval plumbing check, not an assessment of semantic model
quality. The query algorithm did not change, and variation in measured latency
also reflects shared cloud load. The second writer was rejected, readers
remained usable and SQLite's quick check returned `ok`.

Raw results: [before](benchmarks/rag_before.json),
[after](benchmarks/rag_after.json), [provider](benchmarks/provider_results.json).

## Terminal dashboard under maximum displayed rows

```bash
python docs/benchmarks/dashboard_refresh.py --refresh 60 --filters 24 --output /tmp/nexus-dashboard.json
```

A headless Textual fixture used a 112×32 terminal, 250 process rows, 300 port
rows and 120 Docker rows. It sampled 60 times with a synthetic 15 ms collector
delay and applied 24 filters per tab (72 total). The initial implementation
recreated every table when data or filter changed. The revised one
materializes the visible pane only, marks other panes dirty and loads them
when selected. The compact-terminal check verified horizontal scroll
preservation. If a rapid action reaches a dirty pane, it refreshes and asks
the user to select and retry without opening a stale-action confirmation.

| Observation | Before | After |
| --- | ---: | ---: |
| Refresh render median / p95 | 82.11 / 187.69 ms | 24.29 / 66.09 ms |
| Filter render median / p95 | 36.35 / 324.87 ms | 8.63 / 25.37 ms |
| Filter end-to-end median / p95 | 82.08 / 360.85 ms | 25.90 / 168.83 ms |
| Event-loop lag median / p95 | 50.62 / 407.76 ms | 21.93 / 214.76 ms |
| RSS warmup → end | 51.418 → 52.723 MiB | 42.609 → 47.242 MiB |
| File descriptors / threads | 7 / 2 (stable) | 7 / 2 (stable) |

The after-run includes two pane-activation renders in its filter-render
statistics. Under a separately blocked mock sampler at 50×18, the port tab
could still activate and 100 duplicate refresh requests started no further
collector. Maximum concurrent collectors remained one. Process selection was
preserved across reorderings. No real process or container was modified.
These are finite synthetic headless measurements on a shared cloud host;
they do not guarantee terminal frame rates or collector latency on other OSes.

Raw results: [before](benchmarks/dashboard_before.json),
[after](benchmarks/dashboard_after.json).
