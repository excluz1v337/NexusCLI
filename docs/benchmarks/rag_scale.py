#!/usr/bin/env python3
"""Offline NexusCLI RAG scaling benchmark; deterministic 384-D vectors, no inference."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import resource
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

import psutil

from nexuscli.rag import Index

DIM = 384


class FixtureEmbedder:
    def __init__(self) -> None:
        self.calls = 0
        self.items = 0
        self.seconds = 0.0

    def __call__(self, texts: list[str]) -> list[list[float]]:
        now = time.perf_counter()
        self.calls += 1
        self.items += len(texts)
        vectors = []
        for text in texts:
            seed = int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest(), "big")
            rng = random.Random(seed)
            vectors.append([rng.uniform(-1.0, 1.0) for _ in range(DIM)])
        self.seconds += time.perf_counter() - now
        return vectors

    def snapshot(self) -> dict:
        return {"calls": self.calls, "items": self.items, "provider_seconds": self.seconds}


def docs(root: Path, i: int, modified: bool = False) -> Path:
    suffix = [".py", ".md", ".toml"][i % 3]
    path = root / f"part-{i // 100:03}" / f"doc-{i:06}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    label = f"updatedtoken{i:06}" if modified else f"documenttoken{i:06}"
    text = (
        f"# {label}\n"
        + "\n".join(
            f"field_{j} = 'synthetic local project group-{i % 113} item-{i} value-{j}'"
            for j in range(13)
        )
        + "\n"
    )
    path.write_text(text, encoding="utf-8")
    return path


def timed(call):
    start = time.perf_counter()
    result = call()
    return result, time.perf_counter() - start


def snapshot(process: psutil.Process) -> dict:
    return {
        "rss_bytes": process.memory_info().rss,
        "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "fd_count": process.num_fds() if hasattr(process, "num_fds") else None,
    }


def phase(index: Index, root: Path, provider: FixtureEmbedder, process: psutil.Process) -> dict:
    initial = provider.snapshot()
    result, elapsed = timed(lambda: index.scan(root))
    after = provider.snapshot()
    return {
        "seconds": elapsed,
        "stats": result,
        "provider": {key: after[key] - initial[key] for key in after},
        "process": snapshot(process),
    }


def query_phase(
    index: Index, root: Path, ids: list[int], repetitions: int, process: psutil.Process
) -> dict:
    durations = []
    top1 = 0
    hit = 0
    modes = set()
    for i in range(repetitions):
        doc_id = ids[i % len(ids)]
        result, elapsed = timed(
            lambda: index.search(f"documenttoken{doc_id:06}", root=root, limit=10)
        )
        durations.append(elapsed)
        target = f"doc-{doc_id:06}."
        top1 += bool(result and Path(result[0]["path"]).name.startswith(target))
        hit += any(Path(row["path"]).name.startswith(target) for row in result)
        modes.update(row["search_mode"] for row in result)
    ordered = sorted(durations)
    return {
        "queries": repetitions,
        "p50_ms": statistics.median(durations) * 1000,
        "p95_ms": ordered[min(repetitions - 1, int(0.95 * repetitions))] * 1000,
        "min_ms": min(durations) * 1000,
        "max_ms": max(durations) * 1000,
        "sum_seconds": sum(durations),
        "target_top1": top1,
        "target_in_top10": hit,
        "modes": sorted(modes),
        "process": snapshot(process),
    }


def size_snapshot(db: Path) -> dict:
    return {
        path.name: path.stat().st_size for path in db.parent.glob(db.name + "*") if path.is_file()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=7500)
    parser.add_argument("--queries", type=int, default=150)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    n = args.files
    process = psutil.Process()
    metrics = {
        "files_requested": n,
        "vector_dim": DIM,
        "platform": os.uname().sysname,
        "python": os.sys.version,
        "initial_process": snapshot(process),
    }
    with tempfile.TemporaryDirectory(prefix="nexus-rag-scale-") as directory:
        base = Path(directory)
        root = base / "corpus"
        root.mkdir()
        metrics["corpus_generation_seconds"] = timed(lambda: [docs(root, i) for i in range(n)])[1]
        db = base / "nexus.db"
        provider = FixtureEmbedder()
        fd_baseline = process.num_fds()
        with Index(db, provider, "offline-deterministic-384d") as index:
            assert index.vector_available
            metrics["initial_scan"] = phase(index, root, provider, process)
            assert metrics["initial_scan"]["stats"]["indexed"] == n
            assert metrics["initial_scan"]["stats"]["embedded"] == n
            metrics["unchanged_scan"] = phase(index, root, provider, process)
            assert metrics["unchanged_scan"]["stats"]["unchanged"] == n
            assert metrics["unchanged_scan"]["provider"]["calls"] == 0
            modified_count, deleted_count, added_count = 100, 100, 50
            for i in range(modified_count):
                docs(root, i, modified=True)
            for i in range(modified_count, modified_count + deleted_count):
                suffix = [".py", ".md", ".toml"][i % 3]
                (root / f"part-{i // 100:03}" / f"doc-{i:06}{suffix}").unlink()
            for i in range(n, n + added_count):
                docs(root, i)
            metrics["incremental_scan"] = phase(index, root, provider, process)
            stats = metrics["incremental_scan"]["stats"]
            assert (stats["indexed"], stats["deleted"], stats["unchanged"]) == (
                modified_count + added_count,
                deleted_count,
                n - modified_count - deleted_count,
            )
            assert index.search("updatedtoken000000", root=root)[0]["path"].endswith(
                "doc-000000.py"
            )
            metrics["size_while_open"] = size_snapshot(db)
            ids = random.Random(427).sample(range(200, n), min(100, n - 200))
            metrics["hybrid_queries"] = query_phase(index, root, ids, args.queries, process)
            with Index(db) as lexical:
                metrics["lexical_queries"] = query_phase(lexical, root, ids, args.queries, process)
                assert lexical.search("documenttoken000100", root=root) == []
                assert lexical.search("documenttoken000000", root=root) == []
                assert lexical.search("updatedtoken000000", root=root)[0]["path"].endswith(
                    "doc-000000.py"
                )
                assert lexical.search(f"documenttoken{n:06}", root=root)
                with index._scan_lock():
                    lock_start = time.perf_counter()
                    try:
                        lexical.scan(root)
                    except RuntimeError as error:
                        metrics["lock_contention"] = {
                            "rejected": True,
                            "seconds": time.perf_counter() - lock_start,
                            "message": str(error),
                        }
                    else:
                        raise AssertionError("parallel writer not rejected")
                    assert lexical.search("updatedtoken000000", root=root)
            metrics["after_lexical_close"] = snapshot(process)
        metrics["size_after_close"] = size_snapshot(db)
        metrics["after_close"] = snapshot(process)
        metrics["fd_delta_after_close"] = process.num_fds() - fd_baseline
        with sqlite3.connect(db) as conn:
            metrics["sqlite"] = {
                "page_count": conn.execute("PRAGMA page_count").fetchone()[0],
                "freelist_count": conn.execute("PRAGMA freelist_count").fetchone()[0],
                "integrity_check": conn.execute("PRAGMA quick_check").fetchone()[0],
            }
        metrics["provider_total"] = provider.snapshot()
    args.output.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
