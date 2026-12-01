"""System Monitor plugin: resource pages, process list and app usage badge.

Reports host-wide CPU/memory/disk, the control panel process itself, per-plugin
process usage, and a sortable process list. Windows data comes from CIM through
a fixed PowerShell query, Linux (Debian, Ubuntu, Fedora, Alpine and others)
reads /proc, and macOS combines ``ps`` with ``sysctl`` / ``vm_stat``. No
third-party tools or distro-specific packages are needed. Samples are cached
briefly so opening a page does not run a query per click.

The core app calls the ``render_*`` / ``app_usage`` handlers declared in the
plugin manifest; this module is only loaded when the plugin is enabled.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONTROL_PANEL = ROOT / "control_panel"
if str(CONTROL_PANEL) not in sys.path:
    sys.path.insert(0, str(CONTROL_PANEL))
import host
import services
CACHE_SECONDS = 2.0
MAX_PROCESSES = 500
UNKNOWN_STARTED = "—"

_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_prev: dict[str, Any] | None = None


def _human_command(*parts: str) -> list[str] | None:
    """First available command from a list of alternatives."""
    for command in parts:
        if shutil.which(command):
            return [command]
    return None


def _run(argv: list[str], timeout: float = 8.0) -> str:
    # The GUI runs without a console; hide helper shells so the 5-second live
    # poll never flashes an empty PowerShell/cmd window on the desktop.
    result = subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout, check=False,
        **host.hidden_process_kwargs(),
    )
    return result.stdout


def _parse_iso(text: str) -> float:
    """Epoch seconds from a timestamp produced by a collector."""
    try:
        return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").timestamp()
    except (TypeError, ValueError):
        try:
            return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except (TypeError, ValueError):
            return 0.0


def _percent(delta: float, elapsed: float, cpu_count: int) -> float:
    if elapsed <= 0 or cpu_count <= 0:
        return 0.0
    return round(max(0.0, delta / elapsed / cpu_count * 100), 1)


def _sysconf(name: str, default: int) -> int:
    """sysconf value with a safe default (musl/Alpine lacks some names)."""
    try:
        value = int(os.sysconf(name))
        return value if value > 0 else default
    except (AttributeError, OSError, ValueError):
        return default


# --- Windows collection ---------------------------------------------------------

_WINDOWS_SCRIPT = r"""
$os = Get-CimInstance Win32_OperatingSystem
$load = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
$procs = @(Get-CimInstance Win32_Process | ForEach-Object {
    [PSCustomObject]@{
        pid = [int]$_.ProcessId
        name = [string]$_.Name
        rss = [double]$_.WorkingSetSize
        cpu = [double]$_.KernelModeTime + [double]$_.UserModeTime
        started = $_.CreationDate.ToString('yyyy-MM-ddTHH:mm:ss')
    }
})
[PSCustomObject]@{
    cpu_percent = [double]$load
    mem_total = [double]$os.TotalVisibleMemorySize * 1024
    mem_available = [double]$os.FreePhysicalMemory * 1024
    boot = $os.LastBootUpTime.ToString('yyyy-MM-ddTHH:mm:ss')
    processes = $procs
} | ConvertTo-Json -Compress -Depth 4
"""


def _windows_collection() -> dict[str, Any]:
    import json

    command = _human_command("powershell", "pwsh")
    if command is None:
        raise RuntimeError("PowerShell is not available")
    raw = _run([*command, "-NoProfile", "-Command", _WINDOWS_SCRIPT])
    data = json.loads(raw)
    cpu_count = os.cpu_count() or 1
    wall = time.time()
    prior = _prev or {}
    prior_wall = float(prior.get("wall", 0))
    processes: list[dict[str, Any]] = []
    current_cpu: dict[int, float] = {}
    for item in data.get("processes") or []:
        try:
            pid = int(item.get("pid", 0))
        except (TypeError, ValueError):
            continue
        if pid == 0:  # Windows' idle "process" is not useful in a process list.
            continue
        cpu_seconds = float(item.get("cpu", 0)) / 10_000_000  # 100 ns ticks
        current_cpu[pid] = cpu_seconds
        started = str(item.get("started") or UNKNOWN_STARTED).replace("T", " ")
        started_epoch = _parse_iso(started)
        if prior_wall and pid in prior.get("cpu", {}) and wall - prior_wall >= 0.1:
            cpu = _percent(cpu_seconds - prior["cpu"][pid], wall - prior_wall, cpu_count)
        else:
            cpu = _percent(cpu_seconds, max(wall - started_epoch, 1), cpu_count)
        processes.append(
            _process_row(
                pid,
                str(item.get("name") or "unknown"),
                cpu,
                int(float(item.get("rss", 0))),
                started,
                started_epoch,
            )
        )
    _set_prev({"wall": wall, "cpu": current_cpu, "system": None})
    return {
        "cpu_count": cpu_count,
        "cpu_percent": round(float(data.get("cpu_percent") or 0), 1),
        "mem_total": int(float(data.get("mem_total", 0))),
        "mem_available": int(float(data.get("mem_available", 0))),
        "boot": str(data.get("boot") or ""),
        "uptime_seconds": max(0.0, wall - _parse_iso(str(data.get("boot") or "")))
        if data.get("boot") else None,
        "processes": processes,
    }


# --- Linux / macOS collection ---------------------------------------------------

def _read_proc_stat_cpu() -> tuple[int, int] | None:
    try:
        first = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return None
    values = [int(part) for part in first.split()[1:9]]
    if len(values) < 8:
        return None
    idle = values[3] + values[4]
    return sum(values), idle


def _boot_time() -> float:
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except OSError:
        pass
    return 0.0


def _linux_collection() -> dict[str, Any]:
    cpu_count = os.cpu_count() or 1
    clock = _sysconf("SC_CLK_TCK", 100)
    boot = _boot_time()
    wall = time.time()
    prior = _prev or {}
    prior_wall = float(prior.get("wall", 0))
    current_cpu: dict[int, float] = {}
    processes: list[dict[str, Any]] = []

    for entry in sorted(
        (item for item in Path("/proc").iterdir() if item.name.isdigit()),
        key=lambda item: int(item.name),
    ):
        pid = int(entry.name)
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
            fields = stat[stat.rfind(")") + 2 :].split()
            name = stat[stat.find("(") + 1 : stat.rfind(")")]
            cpu_seconds = (int(fields[11]) + int(fields[12])) / clock
            start_epoch = boot + int(fields[19]) / clock
            status = (entry / "status").read_text(encoding="utf-8")
            match = re.search(r"^VmRSS:\s+(\d+)\s+kB", status, re.MULTILINE)
            rss = int(match.group(1)) * 1024 if match else 0
        except (OSError, ValueError, IndexError):
            continue
        current_cpu[pid] = cpu_seconds
        started = datetime.fromtimestamp(start_epoch).strftime("%Y-%m-%d %H:%M:%S") if start_epoch else UNKNOWN_STARTED
        if prior_wall and pid in prior.get("cpu", {}) and wall - prior_wall >= 0.1:
            cpu = _percent(cpu_seconds - prior["cpu"][pid], wall - prior_wall, cpu_count)
        else:
            cpu = _percent(cpu_seconds, max(wall - start_epoch, 1), cpu_count)
        processes.append(
            _process_row(pid, name or "unknown", cpu, rss, started, start_epoch)
        )

    cpu_sample = _read_proc_stat_cpu()
    cpu_percent = 0.0
    if cpu_sample and prior.get("system"):
        total_delta = cpu_sample[0] - prior["system"][0]
        idle_delta = cpu_sample[1] - prior["system"][1]
        if total_delta > 0:
            cpu_percent = round(100 * (1 - idle_delta / total_delta), 1)

    mem: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            if key in {"MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached"}:
                mem[key] = int(rest.split()[0]) * 1024
    except OSError:
        pass
    available = mem.get("MemAvailable")
    if available is None:
        # Older kernels (and minimal Alpine images) may omit MemAvailable.
        available = mem.get("MemFree", 0) + mem.get("Buffers", 0) + mem.get("Cached", 0)
    try:
        uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        uptime = max(0.0, wall - boot) if boot else None
    _set_prev({"wall": wall, "cpu": current_cpu, "system": cpu_sample})
    return {
        "cpu_count": cpu_count,
        "cpu_percent": cpu_percent,
        "mem_total": mem.get("MemTotal", 0),
        "mem_available": available,
        "boot": datetime.fromtimestamp(boot).strftime("%Y-%m-%d %H:%M:%S") if boot else "",
        "uptime_seconds": uptime,
        "processes": processes,
    }


_PS_LINE = re.compile(r"^\s*(\d+)\s+(\S+)\s+([\d.]+)\s+(\d+)\s+(.+?)\s*$")
_CPU_TIME = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$")


def _parse_ps_start(text: str) -> tuple[str, float]:
    """Parse a BSD ``ps lstart`` value, with or without a timezone."""
    value = text.strip()
    candidates = [value]
    parts = value.split()
    if len(parts) == 6:  # "Mon Dec  1 10:00:00 TZ 2025" — drop the zone token.
        candidates.append(" ".join(parts[:4] + parts[5:]))
    for candidate in candidates:
        try:
            started_dt = datetime.strptime(candidate, "%a %b %d %H:%M:%S %Y")
            return started_dt.strftime("%Y-%m-%d %H:%M:%S"), started_dt.timestamp()
        except ValueError:
            continue
    return UNKNOWN_STARTED, 0.0


def _macos_sysctl(name: str) -> str:
    try:
        return _run(["sysctl", "-n", name]).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _macos_int(name: str) -> int:
    try:
        return int(_macos_sysctl(name).split()[0])
    except (IndexError, ValueError):
        return 0


def _macos_cpu_sample() -> tuple[int, int] | None:
    """Total and idle ticks from ``kern.cp_time`` for a delta-based CPU reading."""
    match = _CPU_TIME.match(_macos_sysctl("kern.cp_time"))
    if not match:
        return None
    values = [int(part) for part in match.groups()]
    return sum(values), values[3]


def _macos_memory() -> tuple[int, int]:
    total = _macos_int("hw.memsize")
    available = 0
    try:
        vm = _run(["vm_stat"])
        page = re.search(r"page size of\s+(\d+)\s+bytes", vm)
        if page:
            size = int(page.group(1))

            def pages(label: str) -> int:
                found = re.search(rf"^{re.escape(label)}:\s+(\d+)", vm, re.MULTILINE)
                return int(found.group(1)) if found else 0

            available = (pages("Pages free") + pages("Pages inactive")) * size
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return total, available


def _macos_collection() -> dict[str, Any]:
    cpu_count = os.cpu_count() or 1
    wall = time.time()
    processes: list[dict[str, Any]] = []
    lines: list[str] = []
    # -axo is the classic form; -Ao is accepted by newer BSD ps builds.
    for flags in ("-axo", "-Ao"):
        try:
            lines = _run(
                ["ps", flags, "pid=,comm=,%cpu=,rss=,lstart="], timeout=10
            ).splitlines()
        except (OSError, subprocess.SubprocessError):
            lines = []
        if lines:
            break
    for line in lines:
        match = _PS_LINE.match(line)
        if not match:
            continue
        started, start_epoch = _parse_ps_start(match.group(5))
        # macOS `comm` is an absolute path; show just the executable name.
        name = Path(match.group(2)).name or match.group(2)
        processes.append(
            _process_row(
                int(match.group(1)), name, float(match.group(3)),
                int(match.group(4)) * 1024, started, start_epoch,
            )
        )
    cpu_sample = _macos_cpu_sample()
    prior = _prev or {}
    cpu_percent: float | None = None
    if cpu_sample:
        cpu_percent = 0.0
        if prior.get("system"):
            total_delta = cpu_sample[0] - prior["system"][0]
            idle_delta = cpu_sample[1] - prior["system"][1]
            if total_delta > 0:
                cpu_percent = round(100 * (1 - idle_delta / total_delta), 1)
    boot_raw = _macos_sysctl("kern.boottime")
    boot_match = re.search(r"sec\s*=\s*(\d+)", boot_raw)
    boot = int(boot_match.group(1)) if boot_match else 0
    mem_total, mem_available = _macos_memory()
    _set_prev({"wall": wall, "cpu": {}, "system": cpu_sample})
    return {
        "cpu_count": cpu_count,
        "cpu_percent": cpu_percent,
        "mem_total": mem_total,
        "mem_available": mem_available,
        "boot": datetime.fromtimestamp(boot).strftime("%Y-%m-%d %H:%M:%S") if boot else "",
        "uptime_seconds": max(0.0, wall - boot) if boot else None,
        "processes": processes,
    }


def _set_prev(sample: dict[str, Any]) -> None:
    global _prev
    _prev = sample


def _host_label() -> str:
    """Friendly OS / distro label for the Resources page."""
    if host.IS_LINUX:
        try:
            values: dict[str, str] = {}
            for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
                key, sep, value = line.partition("=")
                if sep:
                    values[key] = value.strip().strip('"')
            pretty = values.get("PRETTY_NAME") or values.get("NAME")
            if pretty:
                return f"Linux · {pretty}"
        except OSError:
            pass
        return "Linux"
    if host.IS_MACOS:
        version = _macos_sysctl("kern.osproductversion")
        return f"macOS {version}" if version else "macOS"
    return host.display_name()


def _process_row(
    pid: int, name: str, cpu: float, rss: int, started: str, start_epoch: float
) -> dict[str, Any]:
    return {
        "pid": pid,
        "name": name,
        "cpu_percent": cpu,
        "memory_bytes": rss,
        "started": started,
        "start_epoch": start_epoch,
    }


# --- public API -----------------------------------------------------------------

def snapshot(force: bool = False) -> dict[str, Any]:
    """Cached system + process sample."""
    global _cache
    now = time.monotonic()
    with _lock:
        if _cache and not force and now - _cache["at"] < CACHE_SECONDS:
            return _cache["data"]
        if host.IS_WINDOWS:
            data = _windows_collection()
        elif host.IS_LINUX:
            data = _linux_collection()
        else:
            data = _macos_collection()
        usage = shutil.disk_usage(ROOT)
        data.update(
            {
                "disk_total": usage.total,
                "disk_used": usage.used,
                "disk_free": usage.free,
                "host_os": host.display_name(),
                "host_label": _host_label(),
                "sampled_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "process_count": len(data["processes"]),
            }
        )
        _cache = {"at": now, "data": data}
        return data


def app_usage_data() -> dict[str, Any]:
    """Resource use of this control panel process."""
    data = snapshot()
    pid = os.getpid()
    row = next((item for item in data["processes"] if item["pid"] == pid), None)
    return {
        "pid": pid,
        "name": row["name"] if row else Path(__file__).name,
        "cpu_percent": row["cpu_percent"] if row else 0.0,
        "memory_bytes": row["memory_bytes"] if row else 0,
        "started": row["started"] if row else UNKNOWN_STARTED,
    }


def plugin_usage() -> dict[str, dict[str, Any]]:
    """Resource use grouped by enabled service plugin."""
    data = snapshot()
    by_pid = {item["pid"]: item for item in data["processes"]}
    listeners = services.listening_pids() if host.IS_WINDOWS else {}
    result: dict[str, dict[str, Any]] = {}
    for item in services.statuses():
        spec = services.get_service(item["key"])
        pids = services.process_pids(spec, listeners) if spec else []
        rows = [by_pid[pid] for pid in pids if pid in by_pid]
        result[item["key"]] = {
            "name": item["name"],
            "running": bool(item["running"]),
            "pids": [row["pid"] for row in rows],
            "cpu_percent": round(sum(row["cpu_percent"] for row in rows), 1),
            "memory_bytes": sum(row["memory_bytes"] for row in rows),
            "processes": rows,
        }
    return result


SORT_FIELDS = {
    "pid": "pid",
    "name": "name",
    "cpu": "cpu_percent",
    "memory": "memory_bytes",
    "started": "start_epoch",
}


def sort_processes(
    rows: list[dict[str, Any]], field: str = "pid", descending: bool = False
) -> list[dict[str, Any]]:
    """Sort processes by one of the exposed columns."""
    key = SORT_FIELDS.get(field, "pid")
    return sorted(
        rows,
        key=lambda row: (str(row[key]).casefold() if key == "name" else row[key], row["pid"]),
        reverse=descending,
    )


# --- handlers called by the core web app ---------------------------------------

def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _duration(seconds: float | int | None) -> str:
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "—"
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {sec}s"


def _pct_label(value: float | None) -> str:
    return "—" if value is None else f"{value:.1f}%"


def _sort_options(query: dict[str, list[str]]) -> tuple[str, bool]:
    sort = query.get("sort", ["pid"])[0]
    if sort not in SORT_FIELDS:
        sort = "pid"
    return sort, query.get("dir", ["asc"])[0].lower() == "desc"


def render_resources(query: dict[str, list[str]]) -> dict[str, str]:
    """Return template replacements for the Resources page."""
    data = snapshot(force="refresh" in query)
    total = int(data.get("mem_total") or 0)
    available = int(data.get("mem_available") or 0)
    used = max(0, total - available)
    mem_pct = (used / total * 100) if total else 0.0
    disk_pct = (
        int(data["disk_used"]) / int(data["disk_total"]) * 100
        if data.get("disk_total") else 0.0
    )
    system_rows = [
        ("Host", html.escape(str(data.get("host_label") or data.get("host_os") or "—"))),
        ("CPU threads", str(data.get("cpu_count") or "—")),
        ("CPU usage", _pct_label(data.get("cpu_percent"))),
        ("Memory", f"{_human_size(used)} used of {_human_size(total)} ({mem_pct:.0f}%)"),
        ("Memory available", _human_size(available)),
        ("Disk", f"{_human_size(int(data['disk_used']))} used of "
                 f"{_human_size(int(data['disk_total']))} ({disk_pct:.0f}%)"),
        ("Uptime", _duration(data.get("uptime_seconds"))),
        ("Sampled", html.escape(str(data.get("sampled_at") or "—"))),
    ]
    app = app_usage_data()
    app_rows = [
        ("PID", str(app["pid"])),
        ("Process", html.escape(str(app["name"]))),
        ("CPU usage", _pct_label(app.get("cpu_percent"))),
        ("Memory (RAM)", _human_size(int(app.get("memory_bytes") or 0))),
        ("Started", html.escape(str(app.get("started") or "—"))),
    ]
    plugin_rows: list[str] = []
    for key, item in plugin_usage().items():
        name = html.escape(str(item.get("name") or key))
        state = (
            '<span class="badge badge-soft badge-success badge-sm">Running</span>'
            if item["running"] else
            '<span class="badge badge-soft badge-error badge-sm">Stopped</span>'
        )
        if item["pids"]:
            pids = html.escape(", ".join(str(pid) for pid in item["pids"]))
            cpu = _pct_label(item["cpu_percent"])
            ram = _human_size(item["memory_bytes"])
        else:
            pids = cpu = ram = '<span class="text-base-content/50">—</span>'
        plugin_rows.append(
            f"<tr><td>{name}</td><td>{state}</td><td><code>{pids}</code></td>"
            f"<td>{cpu}</td><td>{ram}</td></tr>"
        )
    plugin_table = "\n".join(plugin_rows) or (
        '<tr><td colspan="5" class="text-base-content/60">No enabled service plugins.</td></tr>'
    )
    content = f"""    <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-xl font-semibold">Resources</h2>
        <p class="text-sm text-base-content/60">
          Host-wide totals, this app's footprint and each enabled plugin's processes.
        </p>
      </div>
      <a class="btn btn-sm" href="/resources?refresh=1">Refresh</a>
    </div>

    <div class="grid gap-4 lg:grid-cols-2">
      <section class="card card-border bg-base-100">
        <div class="card-body gap-3">
          <h3 class="card-title text-base">System wide</h3>
          <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            {''.join(f'<dt class="text-base-content/60">{label}</dt><dd>{value}</dd>' for label, value in system_rows)}
          </dl>
          <p class="text-xs text-base-content/60">
            CPU usage is sampled over a short interval; RAM is physical memory.
          </p>
        </div>
      </section>
      <section class="card card-border bg-base-100">
        <div class="card-body gap-3">
          <h3 class="card-title text-base">Control panel</h3>
          <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            {''.join(f'<dt class="text-base-content/60">{label}</dt><dd>{value}</dd>' for label, value in app_rows)}
          </dl>
          <p class="text-xs text-base-content/60">
            This is the web server process that serves the panel itself.
          </p>
        </div>
      </section>
    </div>

    <section class="card card-border bg-base-100 mt-4">
      <div class="card-body gap-3">
        <h3 class="card-title text-base">Per plugin</h3>
        <div class="overflow-x-auto">
          <table class="table table-sm table-zebra">
            <thead><tr><th>Plugin</th><th>State</th><th>PID(s)</th><th>CPU</th><th>RAM</th></tr></thead>
            <tbody>{plugin_table}</tbody>
          </table>
        </div>
        <p class="text-xs text-base-content/60">
          Usage is shown only for running services; plugin folders without a process show a dash.
        </p>
      </div>
    </section>"""
    return {"{{RESOURCES}}": content}


def render_processes(query: dict[str, list[str]]) -> dict[str, str]:
    """Return template replacements for the sortable process list."""
    data = snapshot(force="refresh" in query)
    sort, descending = _sort_options(query)
    rows = sort_processes(
        data["processes"][:MAX_PROCESSES], sort, descending
    )

    def header(label: str, key: str) -> str:
        active = key == sort
        arrow = (" \u2193" if descending else " \u2191") if active else ""
        next_dir = "asc" if active and descending else "desc"
        return (
            f'<a class="link link-hover" '
            f'href="/processes?sort={key}&amp;dir={next_dir}">{label}{arrow}</a>'
        )

    body: list[str] = []
    for row in rows:
        started = html.escape(str(row.get("started") or "—"))
        body.append(
            "<tr>"
            f"<td class=\"font-mono\">{int(row['pid'])}</td>"
            f"<td class=\"break-all\">{html.escape(str(row['name']))}</td>"
            f"<td>{row['cpu_percent']:.1f}%</td>"
            f"<td>{_human_size(int(row['memory_bytes']))}</td>"
            f"<td>{started}</td>"
            "</tr>"
        )
    shown = "\n".join(body) or (
        '<tr><td colspan="5" class="text-base-content/60">No processes found.</td></tr>'
    )
    total = int(data.get("process_count") or 0)
    limit_note = (
        f"Showing the first {MAX_PROCESSES} of {total} processes."
        if total > MAX_PROCESSES else f"{total} processes."
    )
    content = f"""    <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-xl font-semibold">Processes</h2>
        <p class="text-sm text-base-content/60">
          {limit_note} Click a column heading to sort; click again to reverse.
        </p>
      </div>
      <a class="btn btn-sm" href="/processes?sort={sort}&amp;dir={'desc' if descending else 'asc'}&amp;refresh=1">Refresh</a>
    </div>

    <div class="overflow-x-auto rounded-box border border-base-300 bg-base-100">
      <table class="table table-sm table-zebra">
        <thead>
          <tr>
            <th>{header('PID', 'pid')}</th>
            <th>{header('Name', 'name')}</th>
            <th>{header('CPU', 'cpu')}</th>
            <th>{header('RAM', 'memory')}</th>
            <th>{header('Launched', 'started')}</th>
          </tr>
        </thead>
        <tbody>{shown}</tbody>
      </table>
    </div>"""
    return {"{{PROCESSES}}": content}


def live_data(
    sections: set[str] | list[str], query: dict[str, list[str]] | None = None
) -> dict[str, Any]:
    """Payload for the shared ``/api/live`` endpoint.

    Sections are driven by the page being viewed, so a page only pays for the
    data it actually renders.
    """
    selected = set(sections)
    query = query or {}
    result: dict[str, Any] = {}
    if "usage" in selected:
        result["app_usage"] = app_usage(query)
    if "processes" in selected:
        result["processes"] = {
            "html": render_processes(query)["{{PROCESSES}}"],
            "sort": _sort_options(query)[0],
            "dir": "desc" if _sort_options(query)[1] else "asc",
        }
    return result


def app_usage(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """JSON payload for the navbar CPU/RAM badge."""
    usage = app_usage_data()
    return {
        "pid": usage["pid"],
        "name": usage["name"],
        "cpu_percent": usage["cpu_percent"],
        "memory_bytes": usage["memory_bytes"],
        "started": usage["started"],
    }


def navbar_usage(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    """Initial tokens for the navbar hook template."""
    usage = app_usage_data()
    return {
        "{{USAGE}}": (
            f"CPU {_pct_label(usage['cpu_percent'])} · RAM "
            f"{_human_size(int(usage['memory_bytes']))}"
        ),
        "{{TITLE}}": f"Control panel PID {usage['pid']} — CPU and RAM usage",
    }

