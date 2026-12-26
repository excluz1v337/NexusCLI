"""Dashboard tests: no Docker daemon, elevated access or real process signals."""

from __future__ import annotations

import asyncio
import errno
import json
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import psutil
import pytest
from textual.widgets import DataTable, Input, TabbedContent

from nexuscli import dashboard as d


@pytest.fixture
def example_process():
    return d.ProcessInfo(8123, "python", 12.5, 3.2, "running", "dev", 1234.5)


@pytest.fixture
def example_container():
    return d.ContainerInfo("a" * 64, "web", "nginx:stable", "running", "Up 4 minutes")


def test_resources_recover_when_platform_denies_telemetry(monkeypatch):
    def denied(*args, **kwargs):
        raise psutil.AccessDenied()
    for key in ("cpu_percent", "virtual_memory", "disk_usage", "net_io_counters", "boot_time"):
        monkeypatch.setattr(d.psutil, key, denied)
    resources = d.collect_resources()
    assert resources.cpu is None
    assert resources.memory_percent is None
    assert resources.disk_percent is None
    assert resources.bytes_received is None
    assert resources.uptime is None


def test_process_listing_limits_and_orders_by_cpu(monkeypatch):
    def proc(pid, cpu, memory, name, running=True):
        info = {"pid": pid, "cpu_percent": cpu, "memory_percent": memory, "name": name,
                "status": "running", "username": "dev", "create_time": 1234}
        return SimpleNamespace(info=info, is_running=lambda: running)
    monkeypatch.setattr(d.psutil, "process_iter", lambda **kw: iter([
        proc(123, 6, 8, "server"), proc(456, 25, 2, "python"), proc(789, None, 4, None),
        proc(999, 300, 10, "gone", running=False),
    ]))
    monkeypatch.setattr(d, "MAX_PROCESSES", 2)
    rows, note = d.collect_processes()
    assert [r.pid for r in rows] == [456, 123]
    assert "2 of 3" in note and "restricted" in note


def test_ports_tcp_listeners_and_bound_udp_only(monkeypatch, example_process):
    def conn(kind, status, addr, pid):
        return SimpleNamespace(type=kind, status=status, laddr=addr, pid=pid)
    monkeypatch.setattr(d.psutil, "net_connections", lambda **kwargs: [
        conn(socket.SOCK_STREAM, psutil.CONN_ESTABLISHED, ("127.0.0.1", 49100), 8123),
        conn(socket.SOCK_STREAM, psutil.CONN_LISTEN, ("127.0.0.1", 8000), 8123),
        conn(socket.SOCK_DGRAM, psutil.CONN_NONE, ("::", 53), None),
        conn(socket.SOCK_STREAM, psutil.CONN_LISTEN, (), None),
    ])
    rows, note = d.collect_ports((example_process,))
    assert [(r.protocol, r.port) for r in rows] == [("UDP", 53), ("TCP", 8000)]
    assert rows[1].process == "python"
    assert "owner IDs unavailable" in note


def test_ports_unavailable_without_privileges(monkeypatch):
    def denied(**_kwargs):
        raise psutil.AccessDenied()
    monkeypatch.setattr(d.psutil, "net_connections", denied)
    rows, note = d.collect_ports()
    assert rows == ()
    assert "unavailable" in note and "No elevated access requested" in note


@pytest.mark.parametrize("endpoint,expected", [
    ("unix:///var/run/docker.sock", True), ("unix:///home/dev/.docker/run/docker.sock", True),
    ("npipe:////./pipe/docker_engine", True), ("tcp://localhost:2375", False),
    ("ssh://dev@example.com", False), ("npipe:////remote/pipe/docker_engine", False),
    ("unix://evilhost/path", False), ("unix:/path", False), ("unix:///bad\npath", False),
])
def test_docker_endpoint_is_local_only(endpoint, expected):
    assert d._local_socket(endpoint) is expected


def test_missing_docker_is_optional(monkeypatch):
    monkeypatch.setattr(d, "_docker_binary", lambda: None)
    rows, note, target = d.collect_containers()
    assert rows == () and target is None
    assert "CLI not found" in note


def test_remote_context_never_queries_daemon(monkeypatch):
    monkeypatch.setattr(d, "_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "ssh://external.example")
    def unexpected(*args, **kwargs):
        pytest.fail("must not run Docker commands against remote endpoint")
    monkeypatch.setattr(d, "_docker_run", unexpected)
    rows, note, target = d.collect_containers()
    assert rows == () and target is None
    assert "Remote Docker contexts" in note


def test_context_inspect_then_local_container_listing(monkeypatch, example_container):
    monkeypatch.setattr(d, "_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    calls = []
    valid = json.dumps({"id": example_container.id, "name": "web", "image": "nginx:stable",
                        "state": "running", "status": "Up 4 minutes"})
    def run(executable, *args, **kwargs):
        calls.append((executable, args, kwargs))
        if args[:2] == ("context", "inspect"):
            return json.dumps("unix:///var/run/docker.sock")
        return "\n".join([valid, "not-json", "[]", '{"id":"--help"}', valid])
    monkeypatch.setattr(d, "_docker_run", run)
    rows, note, target = d.collect_containers()
    assert rows == (example_container,)
    assert target == d.DockerTarget("/usr/bin/docker", "unix:///var/run/docker.sock")
    assert "4 malformed" in note
    assert "--all" in calls[1][1] and "--no-trunc" in calls[1][1] and "--last" in calls[1][1]
    assert calls[1][2]["endpoint"] == target.endpoint


def test_docker_context_timeout_and_corrupt_json(monkeypatch):
    monkeypatch.setattr(d, "_docker_binary", lambda: "/usr/bin/docker")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("docker", 1)
    monkeypatch.setattr(d, "_docker_run", timeout)
    assert d.collect_containers()[2] is None
    monkeypatch.setattr(d, "_docker_run", lambda *a, **k: "garbage")
    assert d.collect_containers()[2] is None
    monkeypatch.setattr(d, "_docker_run", lambda *a, **k: "[" * 5000 + "]" * 5000)
    assert d.collect_containers()[2] is None


def test_docker_subprocess_pins_endpoint_and_no_shell(monkeypatch):
    calls = []
    class FakePopen:
        returncode = 0
        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs))
            kwargs["stdout"].write(b"hello")
            kwargs["stdout"].flush()
        def poll(self):
            return 0
    monkeypatch.setattr(d.subprocess, "Popen", FakePopen)
    monkeypatch.setenv("DOCKER_HOST", "ssh://external.example")
    monkeypatch.setenv("DOCKER_CONTEXT", "unrelated")
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    result = d._docker_run("/usr/bin/docker" if d.os.name != "nt" else r"C:\Docker\docker.exe", "ps",
                           endpoint="unix:///var/run/docker.sock")
    assert result == "hello"
    argv, kwargs = calls[0]
    assert argv[1:] == ["--host", "unix:///var/run/docker.sock", "ps"]
    assert kwargs["shell"] is False
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert not {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY"}.intersection(kwargs["env"])


def test_docker_output_budget_kills_streaming_process(monkeypatch):
    stopped = []
    class FakePopen:
        returncode = None
        def __init__(self, argv, **kwargs):
            kwargs["stdout"].write(b"x" * (d.MAX_DOCKER_OUTPUT + 1))
            kwargs["stdout"].flush()
        def poll(self):
            return self.returncode
        def kill(self):
            stopped.append(True)
            self.returncode = 1
        def wait(self, timeout=None):
            return self.returncode
    monkeypatch.setattr(d.subprocess, "Popen", FakePopen)
    with pytest.raises(ValueError, match="size limit"):
        d._docker_run("/bin/docker" if d.os.name != "nt" else r"C:\Docker\docker.exe", "ps")
    assert stopped == [True]


def test_restart_explicit_full_container_identity(monkeypatch, example_container):
    sent = []
    def run(executable, *args, **kwargs):
        sent.append((executable, args, kwargs))
        return example_container.id
    monkeypatch.setattr(d, "_docker_run", run)
    target = d.DockerTarget("/usr/bin/docker", "unix:///var/run/docker.sock")
    assert d.restart_container(example_container, target).ok
    assert sent[0][1] == ("restart", "--time", "10", example_container.id)
    assert sent[0][2] == {"timeout": 25.0, "endpoint": target.endpoint}
    invalid = d.ContainerInfo("--help", "other", "", "", "")
    assert not d.restart_container(invalid, target).ok
    assert len(sent) == 1


def test_restart_timeout_never_retries(monkeypatch, example_container):
    calls = []
    def timeout(*args, **kwargs):
        calls.append(True)
        raise subprocess.TimeoutExpired("docker restart", 25)
    monkeypatch.setattr(d, "_docker_run", timeout)
    result = d.restart_container(example_container, d.DockerTarget("/usr/bin/docker", "unix:///var/run/docker.sock"))
    assert not result.ok and "unknown" in result.message
    assert calls == [True]


class FakeProcess:
    def __init__(self, pid=8123, created=1234.5, username="dev", name="python", uid=1000, executable="/python"):
        self.pid, self.created, self._username, self._name = pid, created, username, name
        self.uid, self.executable, self.signals = uid, executable, []
    def create_time(self):
        return self.created
    def is_running(self):
        return True
    def name(self):
        return self._name
    def username(self):
        return self._username
    def uids(self):
        return SimpleNamespace(real=self.uid, effective=self.uid)
    def exe(self):
        return self.executable
    def ppid(self):
        return 101
    def parents(self):
        return [SimpleNamespace(pid=200)]
    def children(self, recursive=False):
        return [SimpleNamespace(pid=456)]
    def terminate(self):
        self.signals.append("SIGTERM")


@pytest.fixture
def fake_processes(monkeypatch, example_process):
    current, target = FakeProcess(pid=123), FakeProcess(pid=example_process.pid)
    signals = []
    monkeypatch.setattr(d.psutil, "Process", lambda pid=None: current if pid is None else target)
    monkeypatch.setattr(d, "_stop_identity", lambda proc, created: signals.append((proc.pid, created)))
    return current, target, signals


def test_terminate_only_checked_owned_identity(fake_processes, example_process):
    _, _, signals = fake_processes
    result = d.terminate_process(example_process)
    assert result.ok
    assert signals == [(example_process.pid, example_process.created_at)]


@pytest.mark.parametrize("mutation", ["reused", "critical", "other-user", "no-exe", "not-running"])
def test_terminate_rejects_unsafe_target(fake_processes, example_process, mutation):
    _, target, signals = fake_processes
    if mutation == "reused":
        target.created += 1
    elif mutation == "critical":
        target._name = "systemd"
    elif mutation == "other-user":
        target.uid, target._username = 1234, "other"
    elif mutation == "no-exe":
        target.executable = ""
    elif mutation == "not-running":
        target.is_running = lambda: False
    assert not d.terminate_process(example_process).ok
    assert signals == []


@pytest.mark.parametrize("pid", [0, 1, 4, 123, 200, 456])
def test_terminate_protects_self_tree_and_system(fake_processes, pid):
    _, _, signals = fake_processes
    row = d.ProcessInfo(pid, "dev", None, None, "", "", 1234.5)
    assert not d.terminate_process(row).ok
    assert signals == []


def test_terminate_unavailable_identity(fake_processes, example_process):
    _, _, signals = fake_processes
    row = d.ProcessInfo(example_process.pid, "python", None, None, "", "", None)
    assert not d.terminate_process(row).ok
    assert signals == []


def test_terminate_permission_denial_fails_safe(monkeypatch, fake_processes, example_process):
    _, target, signals = fake_processes
    def denied():
        raise psutil.AccessDenied(example_process.pid)
    monkeypatch.setattr(target, "exe", denied)
    assert not d.terminate_process(example_process).ok
    assert signals == []


def test_pidfd_signals_pinned_identity_and_closes(monkeypatch):
    target = FakeProcess()
    sent, closed = [], []
    monkeypatch.setattr(d.os, "pidfd_open", lambda pid: 70, raising=False)
    monkeypatch.setattr(d.os, "close", lambda fd: closed.append(fd))
    monkeypatch.setattr(d.signal, "pidfd_send_signal", lambda fd, sig: sent.append((fd, sig)), raising=False)
    monkeypatch.setattr(d.psutil, "Process", lambda pid: target)
    d._stop_identity(target, target.created)
    assert sent == [(70, d.signal.SIGTERM)] and closed == [70]
    with pytest.raises(psutil.NoSuchProcess):
        d._stop_identity(target, target.created - 1)
    assert len(sent) == 1 and closed == [70, 70]


def test_pidfd_fallback_uses_psutil_terminate(monkeypatch):
    target = FakeProcess()
    def unavailable(pid):
        raise OSError(errno.ENOSYS, "not supported")
    monkeypatch.setattr(d.os, "pidfd_open", unavailable, raising=False)
    monkeypatch.setattr(d.signal, "pidfd_send_signal", lambda *args: pytest.fail("unexpected signal"), raising=False)
    d._stop_identity(target, target.created)
    assert target.signals == ["SIGTERM"]


def test_untrusted_display_literals_have_no_terminal_controls():
    assert "\x1b" not in d._clean("[bold]name\x1b[2J\u202e")
    assert "[bold]" in d._clean("[bold]name")  # passed as literal Rich Text to the UI
    assert len(d._clean("x" * 1000, 30)) == 30


def test_real_read_only_snapshot_without_docker(monkeypatch):
    # This exercises actual psutil, no destructive calls and no online services.
    monkeypatch.setattr(d, "_docker_binary", lambda: None)
    snapshot = d.collect_snapshot()
    assert isinstance(snapshot.resources, d.ResourceInfo)
    assert isinstance(snapshot.processes, tuple)
    assert len(snapshot.processes) <= d.MAX_PROCESSES
    assert len(snapshot.ports) <= d.MAX_PORTS
    assert len(snapshot.containers) <= d.MAX_CONTAINERS


def _sample(example_process, example_container):
    second = d.ProcessInfo(8124, "redis", 2.0, 0.1, "sleeping", "dev", 1235.5)
    return d.DashboardSnapshot(
        d.ResourceInfo(cpu=35.0, memory_percent=42.0, memory_used=4 * 1024**3, memory_total=10 * 1024**3),
        (example_process, second), (d.PortInfo("TCP", "127.0.0.1", 8000, example_process.pid, "python"),),
        (example_container,), "2 processes", "1 listener", "1 container", d.DockerTarget("/usr/bin/docker", "unix:///var/run/docker.sock"), time.monotonic())


def test_dashboard_pilot_keyboard_filter_and_confirmations(example_process, example_container):
    sample = _sample(example_process, example_container)
    actions = []
    def terminate(row):
        actions.append(("process", row))
        return d.ActionResult(True, "Mock termination")
    def restart(row, target):
        actions.append(("docker", row, target))
        return d.ActionResult(True, "Mock restart")
    async def scenario():
        app = d.Dashboard(collector=lambda: sample, terminate=terminate, restart=restart, interval=100)
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.pause(0.3)
            assert app._compact and app.query_one("#process-table", DataTable).row_count == 2
            await pilot.press("down", "slash", "p", "y", "t", "h", "o", "n")
            await pilot.pause()
            assert app.query_one("#process-table", DataTable).row_count == 1
            await pilot.press("escape", "x")
            await pilot.pause()
            assert isinstance(app.screen, d.ConfirmScreen)
            assert app.focused.id == "cancel"
            await pilot.press("enter")
            await pilot.pause()
            assert actions == [] and "cancelled" in app._action_message
            await pilot.press("x", "y")
            await pilot.pause(0.5)
            assert actions == [("process", example_process)]
            assert app._action_pending is False and "Mock termination" in app._action_message
            await pilot.press("2")
            await pilot.pause()
            assert app.query_one("#panes", TabbedContent).active == "ports"
            assert app.query_one("#port-table", DataTable).row_count == 1
            assert app.query_one("#filter", Input).value == ""
            await pilot.press("1")
            assert app.query_one("#filter", Input).value == "python"
            await pilot.press("3", "r")
            await pilot.pause()
            assert isinstance(app.screen, d.ConfirmScreen)
            await pilot.press("escape")
            await pilot.pause()
            assert len(actions) == 1
            await pilot.press("r", "y")
            await pilot.pause(0.5)
            assert actions[-1] == ("docker", example_container, sample.docker_target)
            await pilot.press("space")
            assert app._paused
            await pilot.press("?")
            assert isinstance(app.screen, d.HelpScreen)
            await pilot.press("escape")
            await pilot.press("space")
            assert not app._paused
            assert not isinstance(app.screen, d.ModalScreen)
    asyncio.run(scenario())


def test_slow_refresh_keeps_responsive_and_no_overlapping_workers(example_process, example_container):
    sample = _sample(example_process, example_container)
    gate = threading.Event()
    calls = []
    def collector():
        calls.append(time.monotonic())
        gate.wait(15)
        return sample
    async def scenario():
        app = d.Dashboard(collector=collector, interval=0.1)
        async with app.run_test(size=(80, 24)) as pilot:
            try:
                await pilot.pause(0.2)
                await pilot.press("2", "f5", "f5", "space")
                assert app.query_one("#panes", TabbedContent).active == "ports"
                assert len(calls) == 1 and app._paused
                gate.set()
                await pilot.pause(0.4)
                assert app.query_one("#port-table", DataTable).row_count == 1
                assert len(calls) == 1
            finally:
                gate.set()
    asyncio.run(scenario())


def test_refresh_and_filter_render_only_visible_pane_and_preserve_horizontal_view(monkeypatch, example_process, example_container):
    """Prevent a high-row refresh from rebuilding hidden tables or resetting scroll."""
    from dataclasses import replace

    first = _sample(example_process, example_container)
    changed_container = d.ContainerInfo("b" * 64, "new-web", "nginx:stable", "running", "Up 1 minute")
    newest = replace(first, processes=tuple(reversed(first.processes)), containers=(changed_container,),
                     docker_target=d.DockerTarget("/usr/bin/docker", "unix:///tmp/new.sock"), sampled_at=first.sampled_at + 1)
    active_sample = first
    clears: list[str] = []
    restart_calls = []

    def mock_restart(row, target):
        restart_calls.append((row, target))
        return d.ActionResult(True, "Mock restart of latest identity")
    original_clear = DataTable.clear

    def tracked_clear(table, columns=False):
        if table.id in {"process-table", "port-table", "docker-table"}:
            clears.append(table.id)
        return original_clear(table, columns=columns)

    monkeypatch.setattr(DataTable, "clear", tracked_clear)

    async def scenario():
        nonlocal active_sample
        app = d.Dashboard(collector=lambda: active_sample, restart=mock_restart, interval=100)
        async with app.run_test(size=(50, 18)) as pilot:
            await pilot.pause(0.3)
            await pilot.press("3")
            await pilot.pause()
            assert app._container_rows == {example_container.id: example_container}
            await pilot.press("1")
            table = app.query_one("#process-table", DataTable)
            table.move_cursor(row=0)
            table.scroll_to(x=28, animate=False, force=True, immediate=True)
            await pilot.pause(0.2)
            selected_key = app._selected_key(table)
            scroll_x = table.scroll_x
            assert scroll_x > 0
            clears.clear()
            active_sample = newest
            app.action_refresh()
            async with asyncio.timeout(5):
                while app._refreshing:
                    await asyncio.sleep(0.005)
            await pilot.pause(0.3)
            assert clears == ["process-table"]
            assert app._selected_key(table) == selected_key
            assert table.scroll_x == scroll_x
            # The hidden container table remains untouched until the user views it.
            assert app._container_rows == {example_container.id: example_container}
            clears.clear()
            # A rapid click + action can arrive before TabActivated is dispatched.
            app.query_one("#panes", TabbedContent).active = "docker"
            assert "docker" in app._dirty_panes
            app.action_restart()
            assert not app._action_pending and "select a row and retry" in app._action_message
            assert restart_calls == []
            await pilot.pause()
            assert clears == ["docker-table"]
            assert app._container_rows == {changed_container.id: changed_container}
            app.action_restart()
            await pilot.pause()
            assert isinstance(app.screen, d.ConfirmScreen)
            await pilot.press("y")
            await pilot.pause(0.3)
            assert restart_calls == [(changed_container, newest.docker_target)]
            async with asyncio.timeout(5):
                while app._refreshing:
                    await asyncio.sleep(0.005)
            await pilot.press("1", "slash")
            clears.clear()
            app.query_one("#filter", Input).value = "python"
            async with asyncio.timeout(5):
                while app._table_filters["processes"] != "python":
                    await asyncio.sleep(0.005)
            await pilot.pause()
            assert clears == ["process-table"]
            assert table.row_count == 1
    asyncio.run(scenario())
