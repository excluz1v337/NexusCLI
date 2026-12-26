"""Local system dashboard with read-only sampling and confirmed process actions.

The UI never asks for administrator privileges. Docker is optional, uses the
installed CLI and is deliberately limited to local Unix sockets/named pipes.
"""

from __future__ import annotations

import asyncio
import errno
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import psutil
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Input, Static, TabbedContent, TabPane
from textual.widgets.data_table import CellDoesNotExist, RowDoesNotExist

MAX_PROCESSES = 250
MAX_PORTS = 300
MAX_CONTAINERS = 120
MAX_DOCKER_OUTPUT = 1024 * 1024
MAX_DOCKER_ERRORS = 64 * 1024
REFRESH_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class ProcessInfo:
    pid: int
    name: str
    cpu_percent: float | None
    memory_percent: float | None
    status: str
    username: str
    created_at: float | None

    @property
    def key(self) -> str:
        return f"{self.pid}:{self.created_at!r}"


@dataclass(frozen=True, slots=True)
class PortInfo:
    protocol: str
    address: str
    port: int
    pid: int | None
    process: str


@dataclass(frozen=True, slots=True)
class ContainerInfo:
    id: str
    name: str
    image: str
    state: str
    status: str


@dataclass(frozen=True, slots=True)
class DockerTarget:
    executable: str
    endpoint: str


@dataclass(frozen=True, slots=True)
class ResourceInfo:
    cpu: float | None = None
    memory_percent: float | None = None
    memory_used: int | None = None
    memory_total: int | None = None
    disk_percent: float | None = None
    disk_used: int | None = None
    disk_total: int | None = None
    disk_path: str = ""
    bytes_received: int | None = None
    bytes_sent: int | None = None
    uptime: int | None = None


@dataclass(frozen=True, slots=True)
class DashboardSnapshot:
    resources: ResourceInfo
    processes: tuple[ProcessInfo, ...] = ()
    ports: tuple[PortInfo, ...] = ()
    containers: tuple[ContainerInfo, ...] = ()
    process_note: str = ""
    port_note: str = ""
    docker_note: str = ""
    docker_target: DockerTarget | None = None
    sampled_at: float = 0.0


@dataclass(frozen=True, slots=True)
class ActionResult:
    ok: bool
    message: str


def _clean(value: object, limit: int = 120) -> str:
    """Never interpret process/container names as Rich markup or terminal escapes."""
    if value is None:
        return "—"
    text = "".join(c if c.isprintable() else " " for c in str(value)[:limit])
    return text if text else "—"


def _number(value: object) -> float | None:
    try:
        result = float(value)  # type: ignore[arg-type]
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def collect_resources() -> ResourceInfo:
    cpu = memory_percent = memory_used = memory_total = None
    disk_percent = disk_used = disk_total = rx = tx = uptime = None
    disk_path = str(Path.home().anchor or os.sep)
    try:
        # A short sample is meaningful even on the first frame; runs off the UI thread.
        cpu = _number(psutil.cpu_percent(interval=0.1))
    except (psutil.Error, OSError, NotImplementedError):
        cpu = None
    try:
        memory = psutil.virtual_memory()
        memory_percent = _number(memory.percent)
        memory_used, memory_total = memory.total - memory.available, memory.total
    except (psutil.Error, OSError, NotImplementedError):
        memory_percent = None
    try:
        disk = psutil.disk_usage(disk_path)
        disk_percent = _number(disk.percent)
        disk_used, disk_total = disk.used, disk.total
    except (psutil.Error, OSError, NotImplementedError):
        disk_percent = None
    try:
        counters = psutil.net_io_counters()
        if counters is not None:
            rx, tx = counters.bytes_recv, counters.bytes_sent
    except (psutil.Error, OSError, NotImplementedError):
        rx = tx = None
    try:
        uptime = max(0, int(time.time() - psutil.boot_time()))
    except (psutil.Error, OSError, NotImplementedError, ValueError, OverflowError):
        uptime = None
    return ResourceInfo(cpu, memory_percent, memory_used, memory_total, disk_percent,
                        disk_used, disk_total, disk_path, rx, tx, uptime)


def collect_processes() -> tuple[tuple[ProcessInfo, ...], str]:
    rows: list[ProcessInfo] = []
    inaccessible = 0
    attrs = ["pid", "name", "cpu_percent", "memory_percent", "status", "username", "create_time"]
    try:
        for process in psutil.process_iter(attrs=attrs, ad_value=None):
            try:
                if not process.is_running():
                    continue  # psutil evicts reused PIDs from its cache on the next sample.
            except (psutil.Error, OSError):
                inaccessible += 1
                continue
            info = process.info
            # No command lines or environment variables are collected.
            if info.get("name") is None:
                inaccessible += 1
            rows.append(ProcessInfo(int(info["pid"]), _clean(info.get("name")),
                                    _number(info.get("cpu_percent")), _number(info.get("memory_percent")),
                                    _clean(info.get("status")), _clean(info.get("username")),
                                    _number(info.get("create_time"))))
    except (psutil.Error, OSError, NotImplementedError):
        return tuple(rows[:MAX_PROCESSES]), "Process listing partly unavailable (permissions or platform)."
    rows.sort(key=lambda p: (-(p.cpu_percent or 0), -(p.memory_percent or 0), p.pid))
    note = f"{min(len(rows), MAX_PROCESSES)} of {len(rows)} processes · highest CPU first"
    if inaccessible:
        note += f" · {inaccessible} restricted"
    return tuple(rows[:MAX_PROCESSES]), note


def collect_ports(processes: tuple[ProcessInfo, ...] = ()) -> tuple[tuple[PortInfo, ...], str]:
    names = {p.pid: p.name for p in processes}
    rows: list[PortInfo] = []
    try:
        for conn in psutil.net_connections(kind="inet"):
            if not conn.laddr:
                continue
            if conn.type == socket.SOCK_STREAM:
                if conn.status != psutil.CONN_LISTEN:
                    continue
                protocol = "TCP"
            elif conn.type == socket.SOCK_DGRAM:
                protocol = "UDP"
            else:
                continue
            address, port = conn.laddr
            rows.append(PortInfo(protocol, _clean(address, 80), int(port), conn.pid,
                                 names.get(conn.pid, "—") if conn.pid is not None else "—"))
    except (psutil.Error, OSError, NotImplementedError):
        return tuple(rows[:MAX_PORTS]), "Ports unavailable or incomplete (OS permissions). No elevated access requested."
    rows.sort(key=lambda row: (row.port, row.protocol, row.address, row.pid or 0))
    restricted = sum(row.pid is None for row in rows)
    note = f"{min(len(rows), MAX_PORTS)} of {len(rows)} sockets · TCP listeners + bound UDP"
    if restricted:
        note += f" · {restricted} owner IDs unavailable"
    return tuple(rows[:MAX_PORTS]), note


def _local_socket(endpoint: str) -> bool:
    if len(endpoint) > 1024 or any(not c.isprintable() for c in endpoint):
        return False
    try:
        url = urlsplit(endpoint)
    except ValueError:
        return False
    if url.scheme == "unix":
        return endpoint.startswith("unix:///") and not url.netloc and url.path.startswith("/") and not url.query and not url.fragment
    # Never accept a remote UNC host or a TCP/SSH context.
    return endpoint.casefold().startswith("npipe:////./pipe/") and not url.query and not url.fragment


def _docker_binary() -> str | None:
    path_entries = [entry for entry in os.get_exec_path() if Path(entry).is_absolute()]
    executable = shutil.which("docker", path=os.pathsep.join(path_entries))
    if executable is None:
        return None
    path = Path(executable)
    # Windows can prepend CWD in executable lookup. Accept only an absolute PATH directory.
    try:
        if path.is_absolute() and any(path.parent.resolve() == Path(entry).resolve() for entry in path_entries):
            resolved = path.resolve()
            if os.name == "nt" and (path.suffix.lower() != ".exe" or resolved.suffix.lower() != ".exe"):
                return None  # Batch wrappers can be interpreted by cmd.exe even without shell=True.
            return str(resolved)
    except (OSError, RuntimeError):
        return None
    return None


def _docker_run(executable: str, *args: str, timeout: float = 4.0,
                endpoint: str | None = None) -> str:
    argv = [executable]
    env = os.environ.copy()
    if not Path(executable).is_absolute():
        raise ValueError("Docker executable must be an absolute path.")
    if endpoint is not None:
        if not _local_socket(endpoint):
            raise ValueError("Only local Docker sockets are supported.")
        # Explicitly pin the endpoint so a context switch cannot redirect an action.
        for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            env.pop(key, None)
        argv.extend(("--host", endpoint))
    argv.extend(args)
    # Bounded reads keep oversized or invalid daemon replies out of memory.
    # docker ps is also capped by --last below and all calls have deadlines.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                   env=env, shell=False)
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if os.fstat(output.fileno()).st_size > MAX_DOCKER_OUTPUT or os.fstat(errors.fileno()).st_size > MAX_DOCKER_ERRORS:
                    raise ValueError("Docker reply exceeded the dashboard size limit.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                time.sleep(min(remaining, 0.02))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
        output.seek(0)
        data = output.read(MAX_DOCKER_OUTPUT + 1)
        if len(data) > MAX_DOCKER_OUTPUT or os.fstat(errors.fileno()).st_size > MAX_DOCKER_ERRORS:
            raise ValueError("Docker reply exceeded the dashboard size limit.")
        if process.returncode:
            errors.seek(0)
            message = errors.read(4096).decode("utf-8", "replace").strip()
            raise OSError(_clean(message or f"Docker exited with code {process.returncode}.", 180))
    return data.decode("utf-8", "replace")


def _resolve_docker() -> DockerTarget:
    executable = _docker_binary()
    if executable is None:
        raise FileNotFoundError("Docker CLI not found; optional feature.")
    host = os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
    if not host:
        raw = _docker_run(executable, "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}")
        host = json.loads(raw.strip())
    if not isinstance(host, str) or not _local_socket(host):
        raise ValueError("Remote Docker contexts are not used; select a local socket.")
    return DockerTarget(executable, host)


_DOCKER_FORMAT = ('{"id":{{json .ID}},"name":{{json .Names}},"image":{{json .Image}},'
                  '"state":{{json .State}},"status":{{json .Status}}}')
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}\Z")


def collect_containers() -> tuple[tuple[ContainerInfo, ...], str, DockerTarget | None]:
    try:
        target = _resolve_docker()
        output = _docker_run(target.executable, "ps", "--all", "--no-trunc", "--last", str(MAX_CONTAINERS),
                             "--format", _DOCKER_FORMAT, endpoint=target.endpoint)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as error:
        return (), f"Docker unavailable · {_clean(error, 110)}", None
    rows: list[ContainerInfo] = []
    malformed = 0
    seen: set[str] = set()
    for line in output.splitlines()[:MAX_CONTAINERS]:
        try:
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError("Expected an object")
            identity = item.get("id")
            if not isinstance(identity, str) or not _CONTAINER_ID.fullmatch(identity) or identity in seen:
                raise ValueError("Invalid or duplicated container ID")
            rows.append(ContainerInfo(identity, _clean(item.get("name")), _clean(item.get("image")),
                                      _clean(item.get("state")), _clean(item.get("status"))))
            seen.add(identity)
        except (ValueError, TypeError, RecursionError):
            malformed += 1
    rows.sort(key=lambda row: (row.state != "running", row.name.casefold(), row.id))
    note = f"{len(rows)} containers · local daemon · up to {MAX_CONTAINERS} most recent"
    if malformed:
        note += f" · {malformed} malformed rows skipped"
    return tuple(rows), note, target


def collect_snapshot() -> DashboardSnapshot:
    resources = collect_resources()
    processes, process_note = collect_processes()
    ports, port_note = collect_ports(processes)
    containers, docker_note, target = collect_containers()
    return DashboardSnapshot(resources, processes, ports, containers, process_note,
                             port_note, docker_note, target, time.monotonic())


_CRITICAL_NAMES = {
    "system", "system idle process", "registry", "secure system", "memory compression",
    "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe",
    "lsaiso.exe", "svchost.exe", "fontdrvhost.exe", "dwm.exe", "explorer.exe", "sihost.exe",
    "init", "systemd", "kthreadd", "kernel_task", "launchd", "windowserver", "loginwindow",
    "dockerd", "containerd", "dbus-daemon", "sshd", "udevd", "systemd-journald",
}


def _stop_identity(process: psutil.Process, expected_created_at: float) -> None:
    """Signal via a pinned Linux process descriptor; elsewhere use psutil's PID check."""
    if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        try:
            fd = os.pidfd_open(process.pid)
        except OSError as error:
            if error.errno not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise
        else:
            try:
                fresh = psutil.Process(process.pid)
                if fresh.create_time() != expected_created_at or not fresh.is_running():
                    raise psutil.NoSuchProcess(process.pid, msg="Process identity changed.")
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            finally:
                os.close(fd)
            return
    # psutil.terminate() itself pre-checks PID reuse, unlike os.kill(pid, ...).
    process.terminate()


def terminate_process(row: ProcessInfo) -> ActionResult:
    if row.pid <= 4 or row.created_at is None or not math.isfinite(row.created_at) or row.created_at <= 0:
        return ActionResult(False, "Protected or unverifiable process; no signal sent.")
    try:
        current = psutil.Process()
        protected = {current.pid, *(p.pid for p in current.parents()),
                     *(p.pid for p in current.children(recursive=True))}
        if row.pid in protected:
            return ActionResult(False, "NexusCLI and its process tree are protected.")
        target = psutil.Process(row.pid)
        if target.create_time() != row.created_at or not target.is_running():
            return ActionResult(False, "Process identity changed since sampling; refresh and select again.")
        name = target.name().casefold()
        if target.ppid() == 0 or name in _CRITICAL_NAMES or name.startswith(("kworker/", "ksoftirqd/", "rcu_", "migration/", "watchdog/")):
            return ActionResult(False, "Critical system process is protected.")
        if os.name == "posix":
            uid = current.uids().real
            if uid == 0:
                return ActionResult(False, "Process termination is disabled when dashboard runs as root.")
            target_uids = target.uids()
            same_owner = target_uids.real == uid and target_uids.effective == uid
        else:
            same_owner = target.username().casefold() == current.username().casefold()
        if not target.exe() or not same_owner:
            return ActionResult(False, "Only identifiable processes owned by the current user can be terminated.")
        _stop_identity(target, row.created_at)
    except (psutil.Error, OSError, NotImplementedError, ValueError) as error:
        return ActionResult(False, f"Unable to terminate PID {row.pid}: {_clean(error, 130)}")
    return ActionResult(True, f"Termination requested for PID {row.pid} (no forced retry).")


def restart_container(row: ContainerInfo, target: DockerTarget) -> ActionResult:
    if not _CONTAINER_ID.fullmatch(row.id):
        return ActionResult(False, "Invalid container identity; refresh and select again.")
    try:
        _docker_run(target.executable, "restart", "--time", "10", row.id,
                    timeout=25.0, endpoint=target.endpoint)
    except subprocess.TimeoutExpired:
        return ActionResult(False, "Docker restart timed out; state is unknown, refresh before retrying.")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return ActionResult(False, f"Restart failed: {_clean(error, 150)}")
    return ActionResult(True, f"Docker confirmed restart of {_clean(row.name)}.")


def _bytes(n: int | float | None) -> str:
    if n is None:
        return "—"
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size:.0f} B"
        size /= 1024
    return "—"  # finite unit loop above always returns


def _percent(number: float | None) -> str:
    return "—" if number is None else f"{number:5.1f}%"


def _usage_pair(used: int | None, total: int | None) -> str:
    if used is None or total is None:
        return "— / —"
    scale = 1
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if total / scale < 1024 or unit == "TiB":
            precision = 0 if scale == 1 else 1
            return f"{used / scale:.{precision}f} / {total / scale:.{precision}f} {unit}"
        scale *= 1024
    return "— / —"


def _uptime(seconds: int | None) -> str:
    if seconds is None:
        return "—"
    days, remaining = divmod(seconds, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes = remaining // 60
    return (f"{days}d " if days else "") + f"{hours:02}:{minutes:02}"


def _age(created_at: float | None) -> str:
    if created_at is None:
        return "—"
    seconds = max(0, int(time.time() - created_at))
    if seconds >= 86400:
        days, remaining = divmod(seconds, 86400)
        return f"{days}d {remaining // 3600}h"
    hours, remaining = divmod(seconds, 3600)
    minutes, seconds = divmod(remaining, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def _matches(query: str, *fields: object) -> bool:
    return not query or any(query in str(field).casefold() for field in fields)


class ConfirmScreen(ModalScreen[bool]):
    """Default focus and Escape both cancel; the exact sampled identity is shown."""

    BINDINGS = [("escape", "cancel", "Cancel"), ("n", "cancel", "Cancel"), ("y", "confirm", "Confirm")]
    CSS = """
    ConfirmScreen { align: center middle; background: #070d18 83%; }
    #confirm-box { width: 66; max-width: 95%; height: auto; max-height: 95%; overflow-y: auto; padding: 1 2; background: #162438; border: heavy #ffb350; }
    #confirm-title { color: #ffb350; text-style: bold; height: auto; margin-bottom: 1; }
    #confirm-message { height: auto; color: #eef3fa; }
    #confirm-actions { height: 3; align-horizontal: right; margin-top: 1; }
    #confirm-actions Button { width: auto; min-width: 12; margin-left: 1; }
    """

    def __init__(self, title: str, body: str, verb: str) -> None:
        super().__init__()
        self.heading, self.body, self.verb = title, body, verb

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Static(Text(self.heading), id="confirm-title")
            yield Static(Text(self.body), id="confirm-message")
            with Horizontal(id="confirm-actions"):
                yield Button("Cancel", id="cancel", variant="default")
                yield Button(self.verb, id="confirm", variant="error")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    @on(Button.Pressed, "#cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#confirm")
    def action_confirm(self) -> None:
        self.dismiss(True)


class HelpScreen(ModalScreen[None]):
    BINDINGS = [("escape", "close", "Close"), ("q", "close", "Close"), ("question_mark", "close", "Close")]
    CSS = """
    HelpScreen { align: center middle; background: #070d18 83%; }
    #help-box { width: 70; max-width: 96%; height: auto; max-height: 95%; overflow-y: auto; padding: 1 2; background: #162438; border: heavy #42d9c8; }
    #help-title { color: #42d9c8; text-style: bold; margin-bottom: 1; }
    #help-body { color: #eef3fa; height: auto; margin-bottom: 1; }
    #help-close { width: auto; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="help-box"):
            yield Static("NEXUS / DASHBOARD KEYMAP", id="help-title")
            yield Static(Text(
                "1 / 2 / 3   Processes / Ports / Docker\n"
                "↑ ↓ ← →    Select or scroll table\n"
                "/          Filter current table (each tab has its own search)\n"
                "Esc        Return from filter to the table\n"
                "F5         Refresh once\n"
                "Space      Pause / resume automatic sampling\n"
                "X          Terminate selected process (confirm first)\n"
                "R          Restart selected container (confirm first)\n"
                "?          Show help     Q   Quit\n\n"
                "No modifying actions are executed until confirmation.\n"
                "Only local Docker sockets and current-user processes are managed.\n"
                "Restricted or inaccessible data is shown as unavailable."
            ), id="help-body")
            yield Button("Close", id="help-close", variant="primary")

    @on(Button.Pressed, "#help-close")
    def action_close(self) -> None:
        self.dismiss(None)


class Dashboard(App[None]):
    """Keyboard-first, bounded-refresh system dashboard for NexusCLI."""

    TITLE = "NexusCLI · System dashboard"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("1", "processes", "Processes"), Binding("2", "ports", "Ports"),
        Binding("3", "docker", "Docker"), Binding("slash", "filter", "Filter", key_display="/"),
        Binding("escape", "focus_table", "Table", show=False),
        Binding("f5", "refresh", "Refresh"), Binding("space", "pause", "Pause"),
        Binding("x", "terminate", "Terminate"), Binding("r", "restart", "Restart"),
        Binding("question_mark", "help", "Help", key_display="?"), Binding("q", "quit", "Quit"),
    ]
    CSS = """
    Screen { background: #0c1421; color: #dce8f6; }
    #masthead { height: 3; background: #132339; border-bottom: solid #2e465d; padding: 0 1; }
    #brand { width: 1fr; color: #42d9c8; content-align: left middle; text-style: bold; }
    #uptime { width: 20; color: #8ca9c4; content-align: right middle; }
    #metrics { height: 5; margin: 0 1; }
    .metric { width: 1fr; height: 5; border: solid #294158; padding: 0 1; background: #101e2e; }
    #filter { height: 3; margin: 0 1; border: solid #294158; background: #122235; }
    #filter:focus { border: solid #42d9c8; }
    #panes { height: 1fr; margin: 0 1; }
    #panes ContentSwitcher { height: 1fr; }
    TabPane { height: 1fr; padding: 0; }
    .note { height: 1; color: #8ca9c4; background: #142337; padding: 0 1; }
    DataTable { height: 1fr; background: #101b29; color: #dce8f6; scrollbar-size: 1 1; }
    DataTable > .datatable--header { background: #20394c; color: #a6dddc; text-style: bold; }
    DataTable > .datatable--cursor { background: #205e68; color: #ffffff; }
    DataTable > .datatable--odd-row { background: #122032; }
    DataTable > .datatable--even-row { background: #101b29; }
    #status { height: 1; background: #17283e; color: #c2d7e9; padding: 0 1; }
    Footer { background: #132339; color: #a7bfd5; }
    .compact #masthead { height: 2; }
    .compact #brand { content-align: left top; }
    .compact #uptime { content-align: right top; width: 13; }
    .compact #metrics { height: 3; margin: 0; }
    .compact .metric { height: 3; padding: 0; }
    .compact #filter { margin: 0; }
    .compact #panes { margin: 0; }
    """

    def __init__(self, collector: Callable[[], DashboardSnapshot] = collect_snapshot,
                 terminate: Callable[[ProcessInfo], ActionResult] = terminate_process,
                 restart: Callable[[ContainerInfo, DockerTarget], ActionResult] = restart_container,
                 interval: float = REFRESH_SECONDS) -> None:
        super().__init__()
        self.collector, self.terminate, self.restart = collector, terminate, restart
        self.interval = max(0.1, interval)
        self._snapshot: DashboardSnapshot | None = None
        self._previous: DashboardSnapshot | None = None
        self._refreshing = False
        self._paused = False
        self._action_pending = False
        self._action_message: str | None = None
        self._process_rows: dict[str, ProcessInfo] = {}
        self._container_rows: dict[str, ContainerInfo] = {}
        self._table_filters = {"processes": "", "ports": "", "docker": ""}
        self._dirty_panes = set(self._table_filters)
        self._filter_tab = "processes"
        self._compact = False

    def compose(self) -> ComposeResult:
        with Horizontal(id="masthead"):
            yield Static("NEXUS / SYSTEM   ● LIVE  [?]", id="brand")
            yield Static("UP —", id="uptime")
        with Horizontal(id="metrics"):
            for widget_id, label in (("cpu", "CPU"), ("ram", "MEMORY"), ("disk", "DISK"), ("net", "NETWORK")):
                yield Static(label + "\n—", id=widget_id, classes="metric")
        yield Input(placeholder="/  Filter current table by name, PID, port or status…", max_length=128, id="filter")
        with TabbedContent(initial="processes", id="panes"):
            with TabPane("1  PROCESSES", id="processes"):
                yield Static("Loading process sample…", id="process-note", classes="note")
                yield DataTable(id="process-table", cursor_type="row", zebra_stripes=True, show_row_labels=False, fixed_columns=1)
            with TabPane("2  PORTS", id="ports"):
                yield Static("Loading listening ports…", id="port-note", classes="note")
                yield DataTable(id="port-table", cursor_type="row", zebra_stripes=True, show_row_labels=False, fixed_columns=1)
            with TabPane("3  DOCKER", id="docker"):
                yield Static("Checking local Docker daemon…", id="docker-note", classes="note")
                yield DataTable(id="docker-table", cursor_type="row", zebra_stripes=True, show_row_labels=False, fixed_columns=1)
        yield Static("Initializing local dashboard…", id="status")
        yield Footer()

    def on_mount(self) -> None:
        table_columns = {
            "process-table": (("PID", 7), ("PROCESS", 22), ("CPU %", 8), ("MEM %", 8), ("STATUS", 12), ("OWNER", 18), ("AGE", 12)),
            "port-table": (("PROTO", 6), ("PORT", 7), ("LOCAL ADDRESS", 38), ("PID", 7), ("PROCESS", 24)),
            "docker-table": (("ID", 12), ("CONTAINER", 22), ("IMAGE", 27), ("STATE", 10), ("STATUS", 25)),
        }
        for table_id, columns in table_columns.items():
            table = self.query_one(f"#{table_id}", DataTable)
            for title, width in columns:
                table.add_column(title, width=width)
        self._resize_layout(self.size.width, self.size.height)
        self.action_focus_table()
        self.set_interval(self.interval, self._tick)
        self.action_refresh()

    def on_resize(self, event: events.Resize) -> None:
        self._resize_layout(event.size.width, event.size.height)
        if self._snapshot is not None and self.is_mounted:
            self._render_metrics()

    def _resize_layout(self, width: int, height: int) -> None:
        self._compact = height < 25 or width < 78
        self.default_screen.set_class(self._compact, "compact")

    def _tick(self) -> None:
        if not self._paused and not self._action_pending:
            self.action_refresh()

    def action_refresh(self) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        self._load_snapshot()

    @work(group="snapshot", exit_on_error=False)
    async def _load_snapshot(self) -> None:
        try:
            snapshot = await asyncio.to_thread(self.collector)
            self._previous, self._snapshot = self._snapshot, snapshot
            self._dirty_panes.update(self._table_filters)
            self._render_metrics()
            self._render_tables()
            self._render_status()
        except Exception as error:
            # Keep the last good sample on transient platform/daemon failure.
            self._action_message = f"Refresh failed · {_clean(error, 140)}"
            self._render_status()
        finally:
            self._refreshing = False

    def _metric(self, title: str, value: str, detail: str, number: float | None, color: str) -> Text:
        if self._compact:
            return Text(f"{title} {value.strip()}", style=f"bold {color}", overflow="ellipsis", no_wrap=True)
        text = Text(title + "\n", style="#8ca9c4", no_wrap=True, overflow="ellipsis")
        text.append(value, style=f"bold {color}")
        if number is not None:
            filled = min(8, max(0, round(number / 100 * 8)))
            text.append("  " + "━" * filled, style=color)
            text.append("━" * (8 - filled), style="#294158")
        text.append("\n" + detail, style="#8ca9c4")
        return text

    def _render_metrics(self) -> None:
        if self._snapshot is None:
            return
        data = self._snapshot.resources
        cpu = self._metric("CPU", _percent(data.cpu), "All logical cores", data.cpu, "#42d9c8")
        ram = self._metric("MEM", _percent(data.memory_percent),
                           _usage_pair(data.memory_used, data.memory_total), data.memory_percent, "#7cb7ff")
        disk = self._metric("DISK", _percent(data.disk_percent),
                            f"{data.disk_path} · {_usage_pair(data.disk_used, data.disk_total)}", data.disk_percent, "#ffbd73")
        rate_down = rate_up = None
        if self._previous:
            old = self._previous.resources
            elapsed = self._snapshot.sampled_at - self._previous.sampled_at
            if elapsed > 0 and data.bytes_received is not None and old.bytes_received is not None:
                rate_down = max(0, data.bytes_received - old.bytes_received) / elapsed
            if elapsed > 0 and data.bytes_sent is not None and old.bytes_sent is not None:
                rate_up = max(0, data.bytes_sent - old.bytes_sent) / elapsed
        speed = f"↓ {_bytes(rate_down)}/s" if rate_down is not None else "↓ —"
        upload = f"↑ {_bytes(rate_up)}/s" if rate_up is not None else "↑ —"
        net = self._metric("NET", speed, upload, None, "#ba9cff")
        for widget_id, renderable in (("cpu", cpu), ("ram", ram), ("disk", disk), ("net", net)):
            self.query_one(f"#{widget_id}", Static).update(renderable)
        self.query_one("#uptime", Static).update(f"UP {_uptime(data.uptime)}")

    @staticmethod
    def _selected_key(table: DataTable) -> str | None:
        if not table.row_count:
            return None
        try:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except (CellDoesNotExist, IndexError, KeyError, ValueError):
            return None

    @staticmethod
    def _restore_cursor(table: DataTable, key: str | None) -> None:
        if key is not None and table.row_count:
            try:
                table.move_cursor(row=table.get_row_index(key), animate=False)
            except (RowDoesNotExist, KeyError, ValueError):
                table.move_cursor(row=0, animate=False)

    def _table(self, pane: str | None = None) -> DataTable:
        active = pane or self.query_one("#panes", TabbedContent).active
        return self.query_one({"processes": "#process-table", "ports": "#port-table", "docker": "#docker-table"}[active], DataTable)

    def _render_tables(self, pane: str | None = None) -> None:
        """Materialize just the requested pane from the newest sampled data.

        Hidden panes keep their cursor and filter, and are refreshed when opened.
        This avoids rebuilding hundreds of hidden rows on every input event.
        """
        pane = pane or self.query_one("#panes", TabbedContent).active
        if self._snapshot is None or pane not in self._dirty_panes:
            return
        snapshot = self._snapshot
        query = self._table_filters[pane].casefold().strip()
        table = self._table(pane)
        selected = self._selected_key(table)
        scroll_x = table.scroll_x
        table.clear(columns=False)
        if pane == "processes":
            self._process_rows = {}
            for row in snapshot.processes:
                if _matches(query, row.pid, row.name, row.status, row.username):
                    self._process_rows[row.key] = row
                    table.add_row(Text(str(row.pid), style="#8ca9c4"), Text(_clean(row.name)),
                                  Text(_percent(row.cpu_percent), style="#42d9c8"), Text(_percent(row.memory_percent)),
                                  Text(_clean(row.status)), Text(_clean(row.username)), Text(_age(row.created_at), style="#8ca9c4"), key=row.key)
            note_id, note = "process-note", snapshot.process_note
        elif pane == "ports":
            for i, row in enumerate(snapshot.ports):
                if _matches(query, row.protocol, row.port, row.address, row.pid, row.process):
                    table.add_row(Text(row.protocol, style="#7cb7ff"), Text(str(row.port), style="bold #42d9c8"),
                                  Text(_clean(row.address)), Text(str(row.pid) if row.pid is not None else "—"),
                                  Text(_clean(row.process)), key=f"{row.protocol}:{row.address}:{row.port}:{row.pid}:{i}")
            note_id, note = "port-note", snapshot.port_note
        else:
            self._container_rows = {}
            for row in snapshot.containers:
                if _matches(query, row.id, row.name, row.image, row.state, row.status):
                    self._container_rows[row.id] = row
                    table.add_row(Text(row.id[:12], style="#8ca9c4"), Text(_clean(row.name)), Text(_clean(row.image)),
                                  Text(_clean(row.state), style="#42d9c8" if row.state == "running" else "#ffbd73"),
                                  Text(_clean(row.status)), key=row.id)
            note_id, note = "docker-note", snapshot.docker_note
        self._restore_cursor(table, selected)
        if scroll_x:
            # clear() resets scroll offsets. Restore the user's horizontal view
            # once Textual has recalculated the table's virtual width.
            table.call_after_refresh(table.scroll_to, x=scroll_x, animate=False, force=True, immediate=True)
        suffix = f" · {table.row_count} match filter" if query else ""
        self.query_one(f"#{note_id}", Static).update(Text(_clean(note, 190) + suffix, no_wrap=True, overflow="ellipsis"))
        self._dirty_panes.discard(pane)

    def _render_status(self) -> None:
        status = "PAUSED" if self._paused else "LIVE"
        context = self._action_message or "Local only · no command-line or environment data collected"
        self.query_one("#brand", Static).update("NEXUS / SYSTEM   ◉ " + status + "  [?]")
        self.query_one("#status", Static).update(Text(f" {status}  |  {context}", no_wrap=True, overflow="ellipsis"))

    @on(Input.Changed, "#filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        if event.value == event.input.value and self._table_filters[self._filter_tab] != event.value:
            # Discard queued stale/duplicate input events and rebuild only this pane.
            self._table_filters[self._filter_tab] = event.value
            self._dirty_panes.add(self._filter_tab)
            self._render_tables(self._filter_tab)

    def _sync_filter(self, pane: str) -> None:
        if pane not in self._table_filters or pane == self._filter_tab:
            return
        self._filter_tab = pane
        field = self.query_one("#filter", Input)
        with field.prevent(Input.Changed):
            field.value = self._table_filters[pane]

    @on(TabbedContent.TabActivated, "#panes")
    def _tab_changed(self, event: TabbedContent.TabActivated) -> None:
        pane = event.pane.id or "processes"
        self._sync_filter(pane)
        self._render_tables(pane)

    def _select_tab(self, pane: str) -> None:
        self.query_one("#panes", TabbedContent).active = pane
        self._sync_filter(pane)
        self._render_tables(pane)
        self._table(pane).focus()

    def action_processes(self) -> None:
        self._select_tab("processes")

    def action_ports(self) -> None:
        self._select_tab("ports")

    def action_docker(self) -> None:
        self._select_tab("docker")

    def action_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_focus_table(self) -> None:
        self._table().focus()

    def action_pause(self) -> None:
        self._paused = not self._paused
        self._action_message = "Automatic sampling paused. F5 refreshes once." if self._paused else None
        self._render_status()
        if not self._paused:
            self.action_refresh()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def _action_ready(self, pane: str) -> bool:
        if self._action_pending or self.query_one("#panes", TabbedContent).active != pane:
            return False
        if self._snapshot is not None and pane in self._dirty_panes:
            # A tab activation event can still be queued. Never act on a stale
            # row (or on its replacement if the selected identity disappeared).
            self._render_tables(pane)
            self._action_message = "Refreshed latest sample; select a row and retry."
            self._render_status()
            return False
        return True

    def action_terminate(self) -> None:
        if not self._action_ready("processes"):
            return
        row = self._process_rows.get(self._selected_key(self._table("processes")) or "")
        if row is None:
            self._action_message = "Select a process row first."
            self._render_status()
            return
        self._action_pending = True
        body = (f"Process: {_clean(row.name)} (PID {row.pid})\nOwner: {_clean(row.username)}\n\n"
                "This may lose unsaved work. NexusCLI rechecks process identity and ownership before sending a termination signal.")
        self.push_screen(ConfirmScreen("TERMINATE PROCESS?", body, "Terminate"),
                         lambda confirmed: self._confirmed(confirmed, lambda: self.terminate(row)))

    def action_restart(self) -> None:
        if not self._action_ready("docker"):
            return
        row = self._container_rows.get(self._selected_key(self._table("docker")) or "")
        target = self._snapshot.docker_target if self._snapshot is not None else None
        if row is None or target is None:
            self._action_message = "Select a container on an available local Docker daemon first."
            self._render_status()
            return
        self._action_pending = True
        body = (f"Container: {_clean(row.name)} ({row.id[:12]})\nLocal daemon: {_clean(target.endpoint)}\n\n"
                "Restart may interrupt running work. Docker receives the full sampled ID and the same local endpoint.")
        self.push_screen(ConfirmScreen("RESTART CONTAINER?", body, "Restart"),
                         lambda confirmed: self._confirmed(confirmed, lambda: self.restart(row, target)))

    def _confirmed(self, confirmed: bool | None, operation: Callable[[], ActionResult]) -> None:
        # Returning from a modal opened by a tab click must restore keyboard
        # navigation to the table, not fall back to the search input.
        self.action_focus_table()
        if confirmed:
            self._action_message = "Local action in progress…"
            self._render_status()
            self._perform(operation)
        else:
            self._action_pending = False
            self._action_message = "Action cancelled; nothing changed."
            self._render_status()

    @work(group="action", exit_on_error=False)
    async def _perform(self, operation: Callable[[], ActionResult]) -> None:
        try:
            result = await asyncio.to_thread(operation)
            self._action_message = ("OK · " if result.ok else "NOT COMPLETED · ") + _clean(result.message, 180)
        except Exception as error:
            self._action_message = f"Action failed · {_clean(error, 150)}"
        finally:
            self._action_pending = False
            self._render_status()
            self.action_refresh()


def run_dashboard() -> None:
    """Start the interactive Textual dashboard (blocks until the user quits)."""
    Dashboard().run()
