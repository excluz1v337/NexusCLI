"""Synthetic max-row headless dashboard benchmark; never mutates OS or Docker."""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import statistics
import threading
import time
from pathlib import Path

import psutil
from textual.widgets import DataTable, Input, TabbedContent

import nexuscli.dashboard as d


def percentile(values, p):
    ordered = sorted(values)
    return (
        round(ordered[min(len(ordered) - 1, max(0, int(len(ordered) * p + 0.999) - 1))], 2)
        if ordered
        else None
    )


def stats(values):
    return (
        {
            "n": len(values),
            "min": round(min(values), 2),
            "median": round(statistics.median(values), 2),
            "p95": percentile(values, 0.95),
            "max": round(max(values), 2),
        }
        if values
        else {"n": 0}
    )


def fake_snapshot(sequence=0):
    shift = sequence % d.MAX_PROCESSES
    process_rows = [
        d.ProcessInfo(
            12000 + i,
            f"{'python' if i % 2 else 'node'}-worker-{i:03d}",
            float((i + sequence) % 100),
            3.7 + (i % 11) * 0.02,
            "running" if i % 3 == 0 else "sleeping",
            "bench",
            1700000000.0 + i,
        )
        for i in range(d.MAX_PROCESSES)
    ]
    process_rows = process_rows[shift:] + process_rows[:shift]
    ports = tuple(
        d.PortInfo(
            "TCP" if i % 3 else "UDP",
            f"127.0.{i // 250}.{i % 250 + 1}",
            2000 + i,
            12000 + (i % d.MAX_PROCESSES),
            f"proc-{i}",
        )
        for i in range(d.MAX_PORTS)
    )
    containers = tuple(
        d.ContainerInfo(
            f"{i:064x}",
            f"worker-{i:03d}",
            f"registry.local/image-{i % 14}:test",
            "running" if i % 4 else "exited",
            f"Status {sequence % 20}",
        )
        for i in range(d.MAX_CONTAINERS)
    )
    return d.DashboardSnapshot(
        d.ResourceInfo(
            45.1,
            62.2,
            8 * 1024**3,
            16 * 1024**3,
            65,
            123 * 1024**3,
            210 * 1024**3,
            "/",
            sequence * 1000,
            sequence * 500,
            1000,
        ),
        tuple(process_rows),
        ports,
        containers,
        "benchmark synthetic processes",
        "benchmark synthetic ports",
        "benchmark synthetic containers",
        d.DockerTarget("/usr/bin/docker", "unix:///var/run/docker.sock"),
        time.monotonic(),
    )


def mutation_forbidden(*args):
    raise AssertionError("No real process/container mutation permitted in benchmark")


class TimedDashboard(d.Dashboard):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.render_times = []

    def _render_tables(self, *args, **kwargs):
        pane = (args[0] if args else kwargs.get("pane")) or self.query_one(
            "#panes", TabbedContent
        ).active
        records = getattr(self, "_dirty_panes", None)
        does_render = self._snapshot is not None and (records is None or pane in records)
        start = time.perf_counter()
        super()._render_tables(*args, **kwargs)
        if does_render:
            self.render_times.append((time.perf_counter() - start) * 1000)


def resources():
    gc.collect()
    p = psutil.Process()
    return {
        "rss_mib": round(p.memory_info().rss / 1024**2, 3),
        "fds": p.num_fds() if hasattr(p, "num_fds") else p.num_handles(),
        "threads": p.num_threads(),
    }


async def until(condition, timeout=8.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise TimeoutError("condition timed out")
        await asyncio.sleep(0.005)


async def rounds(args):
    seq = 0
    collector_active = 0
    max_concurrent = 0
    lock = threading.Lock()

    def collector():
        nonlocal seq, collector_active, max_concurrent
        with lock:
            collector_active += 1
            max_concurrent = max(max_concurrent, collector_active)
            seq += 1
            n = seq
        try:
            time.sleep(0.015)
            return fake_snapshot(n)
        finally:
            with lock:
                collector_active -= 1

    app = TimedDashboard(
        collector=collector, terminate=mutation_forbidden, restart=mutation_forbidden, interval=999
    )
    refresh_times = []
    filter_times = []
    event_lag = []
    snapshots = []

    async def lag_probe():
        while True:
            start = time.perf_counter()
            await asyncio.sleep(0.01)
            event_lag.append(max(0, (time.perf_counter() - start - 0.01) * 1000))

    async with app.run_test(size=(112, 32)) as pilot:
        await until(lambda: app._snapshot is not None and not app._refreshing)
        # Warm up Textual caches and max-size tables.
        for i in range(10):
            app.action_refresh()
            await until(lambda: not app._refreshing)
            await asyncio.sleep(0.01)
        app.query_one("#process-table", DataTable).move_cursor(row=100)
        selected = app._selected_key(app.query_one("#process-table", DataTable))
        snapshots.append({"stage": "warmup", **resources()})
        probe = asyncio.create_task(lag_probe())
        await asyncio.sleep(0.03)
        before = len(app.render_times)
        for i in range(args.refresh):
            started = time.perf_counter()
            app.action_refresh()
            await until(lambda: not app._refreshing)
            refresh_times.append((time.perf_counter() - started) * 1000)
            if app._selected_key(app.query_one("#process-table", DataTable)) != selected:
                raise AssertionError("process selection not preserved across reorder")
            await asyncio.sleep(0.01)
            if (i + 1) % max(1, args.refresh // 3) == 0 or i + 1 == args.refresh:
                snapshots.append({"stage": f"refresh_{i + 1}", **resources()})
        refresh_render = app.render_times[before:]
        field = app.query_one("#filter", Input)
        before = len(app.render_times)
        patterns = {
            "processes": ("python", "worker-12", ""),
            "ports": ("TCP", "127.0.0", ""),
            "docker": ("running", "worker-01", ""),
        }
        for tab, queries in patterns.items():
            app._select_tab(tab)
            app.action_filter()
            for i in range(args.filters):
                query = queries[i % len(queries)]
                started = time.perf_counter()
                field.value = query
                await until(lambda: app._table_filters[tab] == query)
                filter_times.append((time.perf_counter() - started) * 1000)
                await asyncio.sleep(0.005)
            field.value = ""
            await until(lambda: app._table_filters[tab] == "")
            snapshots.append({"stage": f"filter_{tab}", **resources()})
        filter_render = app.render_times[before:]
        app.action_focus_table()
        await pilot.pause(0.3)
        snapshots.append({"stage": "end", **resources()})
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)
        assert [app._table(t).row_count for t in ("processes", "ports", "docker")] == [
            d.MAX_PROCESSES,
            d.MAX_PORTS,
            d.MAX_CONTAINERS,
        ]
        assert app._action_pending is False and app._action_message is None
    # separate slow collector scenario. No real Docker/process action.
    slow_starts = []
    slow_concurrent = 0
    slow_max = 0
    gate = threading.Event()

    def slow():
        nonlocal slow_concurrent, slow_max
        slow_concurrent += 1
        slow_max = max(slow_max, slow_concurrent)
        slow_starts.append(time.monotonic())
        try:
            gate.wait(4)
            return fake_snapshot(0)
        finally:
            slow_concurrent -= 1

    slow_app = TimedDashboard(
        collector=slow, terminate=mutation_forbidden, restart=mutation_forbidden, interval=0.1
    )
    async with slow_app.run_test(size=(50, 18)) as pilot:
        try:
            await until(lambda: len(slow_starts) > 0)
            start = time.perf_counter()
            await pilot.press("2")
            tab_switch_ms = (time.perf_counter() - start) * 1000
            assert (
                slow_app._refreshing
                and slow_app.query_one("#panes", TabbedContent).active == "ports"
            )
            # Call refresh repeatedly while worker remains busy; no additional worker.
            for i in range(100):
                slow_app.action_refresh()
            assert len(slow_starts) == 1
            slow_app.action_pause()
            gate.set()
            await until(lambda: not slow_app._refreshing)
            await pilot.pause(0.1)
            assert slow_app._table("ports").row_count == d.MAX_PORTS
            assert len(slow_starts) == 1
        finally:
            gate.set()
    return {
        "rows": [d.MAX_PROCESSES, d.MAX_PORTS, d.MAX_CONTAINERS],
        "dimensions": [112, 32],
        "refresh_cycles": args.refresh,
        "filters_per_pane": args.filters,
        "sampler_delay_ms": 15,
        "refresh_elapsed_ms": stats(refresh_times),
        "refresh_render_ms": stats(refresh_render),
        "filter_elapsed_ms": stats(filter_times),
        "filter_render_ms": stats(filter_render),
        "event_loop_lag_ms": stats(event_lag),
        "resource_checkpoints": snapshots,
        "max_concurrent_collectors": max_concurrent,
        "slow_sampler": {
            "terminal": [50, 18],
            "tab_pilot_press_ms": round(tab_switch_ms, 2),
            "duplicate_refresh_requests": 100,
            "collector_starts": len(slow_starts),
            "max_concurrent_collectors": slow_max,
            "tab_switch_while_collecting_verified": True,
        },
        "selection_preserved": True,
        "real_mutating_actions": 0,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", type=int, default=60)
    parser.add_argument("--filters", type=int, default=24)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(rounds(args))
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))
