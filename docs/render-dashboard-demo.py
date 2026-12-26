"""Capture the real Textual dashboard as a plain-text terminal transcript.

Run from the repository root after installing NexusCLI:
    uv run --locked python docs/render-dashboard-demo.py

All rows and resource counters are synthetic. No actual processes, ports,
Docker daemon, model provider, or external network service are queried.
Neither termination nor restart is performed: both callbacks fail closed.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import time
from pathlib import Path
from typing import Never

from rich.console import Console
from textual.widgets import DataTable, Input, TabbedContent

from nexuscli.dashboard import (
    ConfirmScreen,
    ContainerInfo,
    Dashboard,
    DashboardSnapshot,
    DockerTarget,
    PortInfo,
    ProcessInfo,
    ResourceInfo,
)

WIDTH, HEIGHT = 100, 26


class DemoSampler:
    """Deterministic counter deltas and synthetic, relative process ages."""

    def __init__(self) -> None:
        self.samples = 0
        self.started_at = time.time()
        entries = (
            (8123, "python", 36.2, 5.1, "running", 3122),
            (9280, "node", 21.7, 2.4, "running", 5100),
            (6225, "postgres", 8.4, 6.2, "sleeping", 9410),
            (18724, "pytest", 5.7, 1.3, "running", 24),
            (10106, "redis-server", 3.3, 1.8, "sleeping", 12560),
            (12680, "ollama", 0.8, 12.1, "sleeping", 21780),
        )
        self.processes = tuple(
            ProcessInfo(pid, name, cpu, memory, status, "demo", self.started_at - age)
            for pid, name, cpu, memory, status, age in entries
        )
        self.ports = (
            PortInfo("TCP", "127.0.0.1", 3000, 9280, "node"),
            PortInfo("UDP", "::", 5353, None, "—"),
            PortInfo("TCP", "127.0.0.1", 5432, 6225, "postgres"),
            PortInfo("TCP", "127.0.0.1", 6379, 10106, "redis-server"),
            PortInfo("TCP", "127.0.0.1", 8000, 8123, "python"),
            PortInfo("TCP", "127.0.0.1", 11434, 12680, "ollama"),
        )
        self.containers = (
            ContainerInfo("a" * 64, "nexus-db", "postgres:16", "running", "Up 4 minutes"),
            ContainerInfo("b" * 64, "nexus-cache", "redis:7", "running", "Up 4 minutes"),
            ContainerInfo("c" * 64, "worker", "example/worker:dev", "exited", "Exited 2m ago"),
        )

    def __call__(self) -> DashboardSnapshot:
        self.samples += 1
        return DashboardSnapshot(
            resources=ResourceInfo(
                cpu=37.8,
                memory_percent=54.1,
                memory_used=int(8.7 * 1024**3),
                memory_total=16 * 1024**3,
                disk_percent=62.4,
                disk_used=int(49.9 * 1024**3),
                disk_total=80 * 1024**3,
                disk_path="/",
                bytes_received=1_000_000 + self.samples * 94_000,
                bytes_sent=500_000 + self.samples * 23_000,
                uptime=86217,
            ),
            processes=self.processes,
            ports=self.ports,
            containers=self.containers,
            process_note="6 of 6 processes · highest CPU first · DEMO DATA",
            port_note="6 of 6 sockets · TCP listeners + bound UDP · DEMO DATA",
            docker_note="3 containers · synthetic local daemon · DEMO DATA",
            docker_target=DockerTarget("/synthetic/docker", "unix:///var/run/docker.sock"),
            sampled_at=float(self.samples * 2),
        )


def terminal_text(app: Dashboard) -> str:
    """Use the same compositor render path as Textual App.export_screenshot().

    This is a release/demo helper tied to the locked Textual version, not a
    production dashboard API. Strip colors/control sequences with Rich's
    export_text; all visible glyphs originate in the running dashboard.
    """
    console = Console(
        width=app.size.width,
        height=app.size.height,
        file=io.StringIO(),
        force_terminal=False,
        color_system=None,
        record=True,
        legacy_windows=False,
    )
    console.print(
        app.screen._compositor.render_update(
            full=True,
            screen_stack=app._background_screens,
            simplify=True,
        )
    )
    # Trailing invisible cell padding is unnecessary in a plain-text document.
    text = "\n".join(line.rstrip() for line in console.export_text(styles=False).splitlines())
    assert "\x1b" not in text
    assert len(text.splitlines()) == HEIGHT
    assert max(map(len, text.splitlines())) <= WIDTH
    return text


async def capture_demo() -> str:
    sampler = DemoSampler()
    attempted_mutations: list[tuple[object, ...]] = []

    def reject_mutation(*args: object) -> Never:
        attempted_mutations.append(args)
        raise AssertionError("Real mutations are forbidden in the demo.")

    frames = [
        "NexusCLI \u00b7 terminal dashboard walkthrough",
        "Actual headless Textual render, 100 columns \u00d7 26 rows. Synthetic DEMO DATA only.",
        "Colors and control codes omitted (see dashboard.png for the full color UI).",
        "Bar fills and selected rows depend on terminal colors and are not discernible here.",
        "Regenerate: uv run --locked python docs/render-dashboard-demo.py",
        "Relative process ages can differ by a few seconds on each run; Q quits the live app.",
    ]

    def add_frame(label: str) -> str:
        screenshot = terminal_text(app)
        frames.extend(("", label, "=" * len(label), screenshot))
        return screenshot

    async def wait_for_sample(count: int) -> None:
        async with asyncio.timeout(10):
            while sampler.samples < count or app._refreshing:
                await asyncio.sleep(0.01)

    app = Dashboard(
        collector=sampler,
        terminate=reject_mutation,
        restart=reject_mutation,
        interval=100,
    )
    async with app.run_test(size=(WIDTH, HEIGHT)) as pilot:
        await wait_for_sample(1)
        await pilot.press("f5")  # get the second sample for network rate calculation
        await wait_for_sample(2)
        await pilot.pause(0.2)
        processes = app.query_one("#process-table", DataTable)
        assert processes.row_count == len(sampler.processes)
        first = add_frame("01 / Processes \u2014 F5 refreshes")
        assert "DEMO DATA" in first and "45.9 KiB/s" in first and "postgres" in first

        await pilot.press("slash", "r", "e", "d", "i", "s")
        await pilot.pause()
        field = app.query_one("#filter", Input)
        assert field.value == "redis" and processes.row_count == 1
        filtered = add_frame("02 / Filter \u2014 type redis")
        assert "1 match filter" in filtered and "redis-server" in filtered

        await pilot.press("escape", "2")
        await pilot.pause()
        assert field.value == "" and app.query_one("#panes", TabbedContent).active == "ports"
        assert app.query_one("#port-table", DataTable).row_count == len(sampler.ports)
        ports = add_frame("03 / Listening ports \u2014 press 2")
        assert "5432" in ports and "11434" in ports and "TCP" in ports and "UDP" in ports

        await pilot.press("3")
        await pilot.pause()
        assert app.query_one("#docker-table", DataTable).row_count == len(sampler.containers)
        docker = add_frame("04 / Local Docker \u2014 press 3")
        assert "nexus-db" in docker and "nexus-cache" in docker and "exited" in docker

        await pilot.press("r")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen) and app.focused.id == "cancel"
        dialog = add_frame("05 / Restart confirmation \u2014 press R on selected container")
        assert "RESTART CONTAINER?" in dialog and "nexus-db" in dialog and "Cancel" in dialog

        await pilot.press("escape")
        await pilot.pause()
        assert not attempted_mutations and not app._action_pending
        cancelled = add_frame("06 / Cancellation \u2014 press Esc; no action executed")
        assert "Action cancelled; nothing changed." in cancelled

    return "\n".join(frames) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("dashboard-demo.txt"))
    args = parser.parse_args()
    transcript = asyncio.run(capture_demo())
    args.output.write_text(transcript, encoding="utf-8", newline="\n")
    print(f"Captured six verified dashboard frames to {args.output}")


if __name__ == "__main__":
    main()
