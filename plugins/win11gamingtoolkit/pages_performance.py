"""Win11GamingToolkit performance meter: per-process gaming performance dashboard.

The core app calls ``render_monitor`` (an HTML page) and the three JSON
handlers declared in plugin.json. Sampling uses only the standard library:
PowerShell/CIM and the GPU Engine WMI perf class for CPU, RAM, GPU and
CPU temperature, nvidia-smi for GPU temperature, and PresentMon (when
installed) for real frame times. Nothing from an HTTP request is ever passed
to a shell; the PID is validated as an integer and sent as a separate argv
item. All actions are refused off Windows.
"""

from __future__ import annotations

import csv
import html
import io
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CONTROL_PANEL = ROOT / "control_panel"
if str(CONTROL_PANEL) not in sys.path:
    sys.path.insert(0, str(CONTROL_PANEL))
import host  # noqa: E402

HERE = Path(__file__).resolve().parent
# Runtime state lives outside the plugin folder so marketplace updates cannot
# delete it; old in-folder files are copied on first load.
_DATA_OVERRIDE = os.environ.get("ZBCP_DATA_DIR", "").strip()
DATA_DIR = (
    Path(_DATA_OVERRIDE).resolve() if _DATA_OVERRIDE else ROOT / "runtime"
) / "plugin_data" / "win11gamingtoolkit"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
SETTINGS_FILE = DATA_DIR / "monitor.json"
_LEGACY_SETTINGS = HERE / "monitor.json"
if _LEGACY_SETTINGS.is_file() and not SETTINGS_FILE.is_file():
    try:
        shutil.copy2(_LEGACY_SETTINGS, SETTINGS_FILE)
    except OSError:
        pass
COLLECTOR = HERE / "collect.ps1"

PAGE_PATH = "/win11-gaming-performance"
PROCESSES_PATH = "/api/gaming-performance/processes"
SAMPLE_PATH = "/api/gaming-performance/sample"
SETTINGS_PATH = "/api/gaming-performance/settings"

# Only this fixed package ID is ever passed to winget; no request data is used.
# Intel.PresentMon is the UI bundle; only Intel.PresentMon.Console ships the
# standalone CSV console application that the collector can drive.
PRESENTMON_PACKAGE = "Intel.PresentMon.Console"
PRESENTMON_COMMAND = (
    f"winget install --id {PRESENTMON_PACKAGE} -e "
    "--accept-source-agreements --accept-package-agreements"
)

INTERVALS = (1, 2, 3, 5, 10)
MAX_HISTORY = 60
SESSION_PREFIX = "ZerrtikaPerfMeter"
# Monitoring runs only while a Performance Meter page is open: the page sends a
# heartbeat every few seconds and sampling stops once it goes quiet.
PRESENCE_TIMEOUT = 12.0
_CMD_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if host.IS_WINDOWS else 0

# key, label, unit, explanation, daisyUI semantic color
METRICS = (
    ("fps", "FPS", "fps", "Frames per second, from PresentMon frame times.", "primary"),
    ("frametime_ms", "Frametime", "ms", "Average time between presented frames.", "secondary"),
    ("cpu_percent", "CPU", "%", "CPU time used by the selected process.", "accent"),
    ("cpu_timing_ms", "CPU Timing", "ms", "CPU time inside the Present API, per frame.", "info"),
    ("memory_percent", "RAM", "%", "Share of system physical memory in use.", "success"),
    ("gpu_percent", "GPU", "%", "GPU engines used by the process (or the whole GPU).", "warning"),
    ("cpu_temp_c", "CPU Temperature", "°C", "WMI/ACPI thermal zone, if exposed.", "error"),
    ("gpu_temp_c", "GPU Temperature", "°C", "NVIDIA GPU sensor, if available.", "error"),
)
METRIC_KEYS = tuple(item[0] for item in METRICS)

DEFAULTS: dict[str, Any] = {"enabled": False, "pid": 0, "process_name": "", "interval": 2}

_LOCK = threading.RLock()
_STATE: dict[str, Any] = {"sample": None, "at": 0.0, "clients": {}}
_HISTORY: dict[int, deque[dict[str, Any]]] = {}
_PROCESS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])


# --- helpers ---------------------------------------------------------------------

def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _q(query: dict[str, list[str]] | None, name: str, limit: int = 120) -> str:
    if not query:
        return ""
    values = query.get(name)
    return str(values[0]).strip()[:limit] if values else ""


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return round(result, 2) if math.isfinite(result) else None


def _run(argv: list[str], timeout: float = 10.0) -> tuple[int, str]:
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, creationflags=_CMD_FLAGS,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def _notice(ok: bool, text: str) -> str:
    kind = "success" if ok else "warning"
    return f'<div role="status" class="alert alert-{kind} mb-4"><span>{_esc(text)}</span></div>'


# --- persisted settings -----------------------------------------------------------

def _load_settings() -> dict[str, Any]:
    config = dict(DEFAULTS)
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return config
    if not isinstance(data, dict):
        return config
    config["enabled"] = bool(data.get("enabled", False))
    try:
        pid = int(data.get("pid", 0))
    except (TypeError, ValueError):
        pid = 0
    config["pid"] = pid if pid > 0 else 0
    name = data.get("process_name", "")
    config["process_name"] = str(name)[:120] if isinstance(name, str) else ""
    interval = data.get("interval", 2)
    config["interval"] = interval if interval in INTERVALS else 2
    return config


def _save_settings(config: dict[str, Any]) -> bool:
    with _LOCK:
        try:
            SETTINGS_FILE.write_text(
                json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            return True
        except OSError:
            return False


def _reset_samples() -> None:
    with _LOCK:
        _HISTORY.clear()
        _STATE["sample"] = None
        _STATE["at"] = 0.0


# --- process list -----------------------------------------------------------------

def _processes(force: bool = False) -> list[dict[str, Any]]:
    global _PROCESS_CACHE
    now = time.monotonic()
    if not force and now - _PROCESS_CACHE[0] < 3:
        return list(_PROCESS_CACHE[1])

    found: list[dict[str, Any]] = []
    if host.IS_WINDOWS:
        code, output = _run(["tasklist", "/FO", "CSV", "/NH"], timeout=12)
        if code == 0:
            for row in csv.reader(io.StringIO(output)):
                if len(row) < 2:
                    continue
                name = row[0].strip().strip('"')
                try:
                    pid = int(row[1].strip().strip('"'))
                except ValueError:
                    continue
                if pid > 0 and name:
                    found.append({"pid": pid, "name": name[:120]})

    unique: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in sorted(found, key=lambda entry: (entry["name"].lower(), entry["pid"])):
        if item["pid"] in seen:
            continue
        seen.add(item["pid"])
        unique.append(item)
    _PROCESS_CACHE = (now, unique)
    return list(unique)


# --- data sources -----------------------------------------------------------------

def _powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("powershell.exe")


def _collect(pid: int) -> tuple[dict[str, Any], str | None]:
    """Run the fixed PowerShell collector with a validated integer PID."""
    shell = _powershell()
    if not shell or not COLLECTOR.is_file():
        return {}, "PowerShell or the collector script is unavailable."
    code, output = _run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(COLLECTOR), "-ProcessId", str(pid)],
        timeout=12,
    )
    data: dict[str, Any] = {}
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                data = parsed
                break
    error = str(data.get("error") or "").strip() if data else ""
    if not error and code != 0:
        error = output.strip()[:200] or f"Collector exited with code {code}."
    return data, error or None


def _nvidia() -> dict[str, Any]:
    """GPU temperature and whole-GPU utilisation from nvidia-smi, if present."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        system_root = os.environ.get("SystemRoot", "C:\\Windows")
        candidate = Path(system_root) / "System32" / "nvidia-smi.exe"
        if candidate.is_file():
            exe = str(candidate)
    if not exe:
        return {}
    code, output = _run(
        [exe, "--query-gpu=temperature.gpu,utilization.gpu",
         "--format=csv,noheader,nounits"],
        timeout=5,
    )
    if code != 0:
        return {}
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2:
            continue
        temperature = _number(parts[0])
        utilisation = _number(parts[1])
        if temperature is not None or utilisation is not None:
            return {"gpu_temp_c": temperature, "gpu_util": utilisation}
    return {}


def _presentmon() -> str | None:
    """Path to the standalone console exe, not the Intel.PresentMon UI bundle."""
    candidates: list[Path] = []
    for name in ("presentmon", "presentmon-console", "PresentMon-2.6.0-x64.exe", "PresentMon.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    local = os.environ.get("LOCALAPPDATA")
    if local:
        packages = Path(local) / "Microsoft" / "WinGet" / "Packages"
        if packages.is_dir():
            candidates.extend(packages.rglob("PresentMon-*.exe"))
        apps = Path(local) / "Microsoft" / "WindowsApps"
        if apps.is_dir():
            candidates.extend(apps.glob("presentmon*.exe"))
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            for folder in (Path(base) / "Intel" / "PresentMon", Path(base) / "PresentMon"):
                if folder.is_dir():
                    candidates.extend(folder.rglob("PresentMon-*.exe"))

    for exe in candidates:
        # The UI bundle also ships a PresentMon.exe, but it cannot capture CSV.
        if (exe.parent / "PresentMonUI.exe").exists():
            continue
        if exe.is_file():
            return str(exe)
    return None


def _parse_presentmon(output: str) -> dict[str, Any]:
    lines = [
        line.strip().lstrip("\ufeff") for line in output.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    header_index = next(
        (index for index, line in enumerate(lines) if "msbetweenpresents" in line.lower()), None
    )
    if header_index is None:
        return {}
    # PresentMon 2.x headers are MsBetweenPresents / MsInPresentAPI; older
    # releases used a lowercase m. Compare case-insensitively for both.
    columns = [column.strip().strip('"').lower() for column in lines[header_index].split(",")]
    frame_index = columns.index("msbetweenpresents")
    cpu_index = columns.index("msinpresentapi") if "msinpresentapi" in columns else -1

    frame_times: list[float] = []
    cpu_times: list[float] = []
    for row in lines[header_index + 1:]:
        parts = [part.strip().strip('"') for part in row.split(",")]
        if len(parts) > frame_index:
            value = _number(parts[frame_index])
            if value is not None and 0 < value < 1000:
                frame_times.append(value)
        if cpu_index >= 0 and len(parts) > cpu_index:
            value = _number(parts[cpu_index])
            if value is not None and 0 <= value < 1000:
                cpu_times.append(value)
    if not frame_times:
        return {}

    recent = frame_times[-30:]
    average = sum(recent) / len(recent)
    result: dict[str, Any] = {
        "fps": round(1000 / average, 1) if average > 0 else None,
        "frametime_ms": round(average, 2),
        "frames": len(frame_times),
    }
    if cpu_times:
        last = cpu_times[-30:]
        result["cpu_timing_ms"] = round(sum(last) / len(last), 2)
    return result


def _stop_stale_sessions() -> None:
    """Stop leftover PresentMon trace sessions when monitoring is launched."""
    if not host.IS_WINDOWS:
        return
    code, output = _run(["logman", "query", "-ets"], timeout=8)
    if code != 0:
        return
    for line in output.splitlines():
        parts = line.split()
        if not parts:
            continue
        name = parts[0]
        if name.startswith(SESSION_PREFIX) or name == "PresentMon":
            _run(["logman", "stop", "-ets", name], timeout=5)


def _capture_presentmon(exe: str, pid: int) -> tuple[str, str]:
    """Collect ~2 s of PresentMon 2.x CSV; return (csv, diagnostic)."""
    # A fresh name per capture avoids the "session already running" warning and
    # lets overlapping captures coexist without stopping each other.
    session = f"{SESSION_PREFIX}_{uuid.uuid4().hex[:8]}"
    argv = [
        exe, "--process_id", str(pid), "--output_stdout",
        "--timed", "2", "--terminate_after_timed",
        "--session_name", session, "--stop_existing_session",
    ]
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=5, creationflags=_CMD_FLAGS,
        )
        diagnostic = " ".join(
            line.strip() for line in (result.stderr or "").splitlines()
            if line.strip() and "warning: --no_console_stats" not in line
        )[:200]
        return result.stdout or "", diagnostic
    except (OSError, subprocess.SubprocessError) as exc:
        return "", str(exc)[:200]


# --- bottleneck detection ---------------------------------------------------------

def _bottleneck(sample: dict[str, Any]) -> dict[str, str]:
    cpu = sample.get("cpu_percent")
    gpu = sample.get("gpu_percent")
    memory = sample.get("memory_percent")
    cpu_temp = sample.get("cpu_temp_c")
    gpu_temp = sample.get("gpu_temp_c")

    if (cpu_temp is not None and cpu_temp >= 90) or (gpu_temp is not None and gpu_temp >= 85):
        parts = [f"CPU {cpu_temp:.0f} °C" if cpu_temp is not None else "",
                 f"GPU {gpu_temp:.0f} °C" if gpu_temp is not None else ""]
        return {
            "label": "Thermally limited",
            "kind": "warning",
            "detail": (", ".join(part for part in parts if part)
                       + ". Check cooling and airflow; clocks may be throttled."),
        }
    if cpu is not None and gpu is not None:
        if cpu >= 80 and gpu <= 70:
            return {
                "label": "CPU bound",
                "kind": "warning",
                "detail": (f"CPU is at {cpu:.0f}% while the GPU is at {gpu:.0f}%. "
                           "Lower graphics settings or cap the frame rate to shift load to the GPU."),
            }
        if gpu >= 85 and cpu <= 80:
            return {
                "label": "GPU bound",
                "kind": "info",
                "detail": (f"GPU is at {gpu:.0f}% while the CPU is at {cpu:.0f}%. "
                           "Lower resolution or graphics quality to gain frames."),
            }
    if memory is not None and memory >= 85:
        return {
            "label": "Memory bound",
            "kind": "warning",
            "detail": f"RAM usage is at {memory:.0f}% of system memory. Close other apps or reduce texture quality.",
        }
    if cpu is None and gpu is None:
        return {
            "label": "Not enough data",
            "kind": "ghost",
            "detail": "CPU and GPU counters are unavailable; run as Administrator and check that the game is still running.",
        }
    available = (f"CPU {cpu:.0f}%, GPU {gpu:.0f}%" if cpu is not None and gpu is not None
                 else "Partial counters available")
    missing = [
        label for label, value in (
            ("FPS", sample.get("fps")),
            ("frametime", sample.get("frametime_ms")),
            ("CPU %", cpu),
            ("CPU timing", sample.get("cpu_timing_ms")),
            ("RAM %", memory),
            ("GPU %", gpu),
            ("CPU temperature", cpu_temp),
            ("GPU temperature", gpu_temp),
        ) if value is None
    ]
    detail = f"{available}; unavailable: {', '.join(missing)}" if missing else available
    return {
        "label": "Balanced",
        "kind": "success",
        "detail": f"No single resource is saturated ({detail}).",
    }


def _bottleneck_feed(history: list[dict[str, Any]], limit: int = 10) -> list[dict[str, Any]]:
    """Last `limit` verdicts, newest first; consecutive repeats are grouped."""
    feed: list[dict[str, Any]] = []
    for sample in reversed(history):
        verdict = sample.get("bottleneck")
        if not isinstance(verdict, dict) or not verdict.get("label"):
            continue
        key = (verdict.get("label"), verdict.get("kind"))
        if feed and feed[-1]["_key"] == key:
            feed[-1]["count"] += 1
            feed[-1]["time"] = sample.get("time") or feed[-1]["time"]
            feed[-1]["detail"] = verdict.get("detail") or ""
        else:
            feed.append({
                "_key": key,
                "label": str(verdict.get("label")),
                "kind": str(verdict.get("kind") or "ghost"),
                "detail": str(verdict.get("detail") or ""),
                "count": 1,
                "time": sample.get("time") or "",
            })
        if len(feed) >= limit:
            break
    return [{key: value for key, value in item.items() if key != "_key"} for item in feed]


# --- sampling ---------------------------------------------------------------------

def _take_sample(pid: int, name: str) -> dict[str, Any]:
    presentmon = _presentmon()
    if presentmon:
        frame_csv, frame_error = _capture_presentmon(presentmon, pid)
        frame_data = _parse_presentmon(frame_csv)
    else:
        frame_data, frame_error = {}, "PresentMon console app not found"
    raw, error = _collect(pid)
    nvidia = _nvidia()

    gpu = _number(raw.get("gpu_percent"))
    gpu_source = "GPU Engine (WMI)"
    if gpu is None:
        gpu = nvidia.get("gpu_util")
        gpu_source = "nvidia-smi (whole GPU)" if gpu is not None else "unavailable"

    sample: dict[str, Any] = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "pid": pid,
        "name": name,
        "fps": frame_data.get("fps"),
        "frametime_ms": frame_data.get("frametime_ms"),
        "cpu_percent": _number(raw.get("cpu_percent")),
        "cpu_timing_ms": frame_data.get("cpu_timing_ms"),
        "memory_percent": _number(raw.get("memory_percent")),
        "memory_mb": _number(raw.get("memory_mb")),
        "gpu_percent": gpu,
        "cpu_temp_c": _number(raw.get("cpu_temp_c")),
        "gpu_temp_c": nvidia.get("gpu_temp_c"),
        "frame_error": frame_error or None,
        "sources": {
            "fps": "PresentMon" if frame_data else "unavailable",
            "cpu": "PowerShell" if raw.get("cpu_percent") is not None else "unavailable",
            "memory": "PowerShell" if raw.get("memory_percent") is not None else "unavailable",
            "gpu": gpu_source,
            "cpu_temp": "WMI thermal zone" if raw.get("cpu_temp_c") is not None else "unavailable",
            "gpu_temp": "nvidia-smi" if nvidia.get("gpu_temp_c") is not None else "unavailable",
        },
        "error": error,
    }
    sample["bottleneck"] = _bottleneck(sample)
    return sample


# --- handlers called by the core web app ------------------------------------------

def api_processes(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    if not host.IS_WINDOWS:
        return {"ok": False, "message": "Windows-only plugin.", "processes": []}
    return {
        "ok": True,
        "processes": _processes(force=_q(query, "refresh") == "1"),
    }


def _page_open() -> bool:
    """True while at least one Performance Meter tab has sent a recent ping."""
    now = time.monotonic()
    with _LOCK:
        stale = [key for key, seen in _STATE["clients"].items()
                 if now - seen >= PRESENCE_TIMEOUT]
        for key in stale:
            _STATE["clients"].pop(key, None)
        return bool(_STATE["clients"])


def nav_status(query: dict[str, list[str]] | None = None) -> list[dict[str, str]]:
    """Navbar warning while monitoring is on in any open Performance Meter tab."""
    config = _load_settings()
    if not config["enabled"] or not _page_open():
        return []
    name = config["process_name"] or str(config["pid"])
    return [{
        "label": "Perf meter on",
        "kind": "warning",
        "title": f"Monitoring {name} (PID {config['pid']}).",
    }]


def _sample_response(common: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {**common, "bottleneck_feed": _bottleneck_feed(common["history"]), **extra}


def api_sample(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    config = _load_settings()
    with _LOCK:
        history = list(_HISTORY.get(config["pid"], []))
    common: dict[str, Any] = {
        "settings": config,
        "history": history,
        "presentmon": _presentmon() is not None,
    }
    if not host.IS_WINDOWS:
        return _sample_response(common, ok=False, message="Windows-only plugin.",
                                monitoring=False, sample=None)
    if not config["enabled"]:
        return _sample_response(common, ok=True, monitoring=False,
                                sample=_STATE["sample"], message="Monitoring is paused.")
    if not _page_open():
        return _sample_response(common, ok=True, monitoring=False, sample=None,
                                message="Performance Meter page is not open.")
    if not config["pid"]:
        return _sample_response(common, ok=False, message="Select a process to monitor first.",
                                monitoring=False, sample=None)

    now = time.monotonic()
    with _LOCK:
        fresh = (_STATE["sample"] is not None
                 and now - _STATE["at"] < max(0.6, config["interval"] * 0.75))
    if not fresh:
        sample = _take_sample(config["pid"], config["process_name"] or str(config["pid"]))
        with _LOCK:
            _STATE["sample"] = sample
            _STATE["at"] = now
            if sample["error"] and all(sample.get(key) is None for key in METRIC_KEYS):
                return _sample_response(common, ok=False, message=sample["error"],
                                        monitoring=True, sample=sample)
            bucket = _HISTORY.setdefault(config["pid"], deque(maxlen=MAX_HISTORY))
            bucket.append(sample)
            common["history"] = list(bucket)
    return _sample_response(common, ok=True, monitoring=True, sample=_STATE["sample"])


def api_settings(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    if not host.IS_WINDOWS:
        return {"ok": False, "message": "Windows-only plugin: no changes were made."}
    action = _q(query, "action")
    if action == "install_presentmon":
        return _install_presentmon()
    client = _q(query, "client", 80) or "default"
    if action == "presence":
        with _LOCK:
            _STATE["clients"][client] = time.monotonic()
        return {"ok": True, "message": "Active"}
    if action == "leave":
        with _LOCK:
            _STATE["clients"].pop(client, None)
            if not _STATE["clients"]:
                _STATE["sample"] = None
                _STATE["at"] = 0.0
        return {"ok": True, "message": "Monitoring stopped"}
    config = _load_settings()
    message = ""

    if action == "toggle":
        value = _q(query, "enabled", 8)
        if value not in ("0", "1"):
            return {"ok": False, "message": "Invalid monitor state."}
        config["enabled"] = value == "1"
        with _LOCK:
            if config["enabled"]:
                _STATE["clients"][client] = time.monotonic()
                _STATE["at"] = 0.0
            else:
                _STATE["clients"].clear()
                _STATE["sample"] = None
                _STATE["at"] = 0.0
        if config["enabled"]:
            _stop_stale_sessions()
        message = "Monitoring started." if config["enabled"] else "Monitoring paused."
    elif action == "process":
        raw_pid = _q(query, "pid", 12)
        if not raw_pid.isdigit() or not 0 < int(raw_pid) < 2 ** 31:
            return {"ok": False, "message": "Invalid process ID."}
        pid = int(raw_pid)
        if pid not in {item["pid"] for item in _processes()}:
            return {"ok": False, "message": "That process is no longer running."}
        config["pid"] = pid
        config["process_name"] = _q(query, "name", 120) or str(pid)
        message = f"Now monitoring {config['process_name']} (PID {pid})."
    elif action == "interval":
        raw_interval = _q(query, "interval", 8)
        if not raw_interval.isdigit() or int(raw_interval) not in INTERVALS:
            return {"ok": False, "message": "Choose an interval of 1, 2, 3, 5 or 10 seconds."}
        config["interval"] = int(raw_interval)
        message = f"Reading every {config['interval']} seconds."
    else:
        return {"ok": False, "message": "Unknown action."}

    if not _save_settings(config):
        return {"ok": False, "message": "Could not save the monitor settings."}
    _reset_samples()
    return {"ok": True, "message": message, "settings": config}


def _install_presentmon() -> dict[str, Any]:
    """Start PresentMon's winget install in its own console; no request data is used."""
    if not host.IS_WINDOWS:
        return {"ok": False, "message": "Windows-only plugin: no changes were made."}
    if _presentmon() is not None:
        return {"ok": True, "message": "PresentMon is already installed."}
    if shutil.which("winget") is None:
        return {"ok": False, "message": "winget is not on PATH. Run " + PRESENTMON_COMMAND}
    try:
        subprocess.Popen(
            ["winget", "install", "--id", PRESENTMON_PACKAGE, "-e",
             "--accept-source-agreements", "--accept-package-agreements"],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            close_fds=True,
        )
    except OSError as exc:
        return {"ok": False, "message": f"Could not start winget: {exc}"}
    return {
        "ok": True,
        "message": "Started PresentMon install in a new console. Refresh this page when it finishes.",
    }


# --- page rendering ---------------------------------------------------------------

_SCRIPT = """
(function () {
  var toggle = document.getElementById('pm-toggle');
  var processInput = document.getElementById('pm-process');
  var processOptions = document.getElementById('pm-process-options');
  var intervalSelect = document.getElementById('pm-interval');
  if (!toggle || !processInput || !intervalSelect) return;
  var status = document.getElementById('pm-status');
  var meta = document.getElementById('pm-meta');
  var bottle = document.getElementById('pm-bottleneck');
  var bottleText = document.getElementById('pm-bottleneck-text');
  var bottleFeed = document.getElementById('pm-bottleneck-feed');
  var metrics = [
    { key: 'fps', unit: 'fps' },
    { key: 'frametime_ms', unit: 'ms' },
    { key: 'cpu_percent', unit: '%' },
    { key: 'cpu_timing_ms', unit: 'ms' },
    { key: 'memory_percent', unit: '%' },
    { key: 'gpu_percent', unit: '%' },
    { key: 'cpu_temp_c', unit: '°C' },
    { key: 'gpu_temp_c', unit: '°C' }
  ];
  var timer = null;
  var clientId = 'pm-' + Math.random().toString(36).slice(2) + '-' + Date.now().toString(36);

  function setStatus(text, kind) {
    if (!status) return;
    status.className = 'badge badge-soft badge-' + (kind || 'ghost');
    status.textContent = text;
  }

  function fmt(value, unit) {
    if (value === null || value === undefined || !isFinite(value)) return '—';
    var text = String(Math.round(value * 10) / 10);
    return unit ? text + ' ' + unit : text;
  }

  function escapeText(value) {
    var node = document.createElement('div');
    node.textContent = String(value);
    return node.innerHTML;
  }

  function processEntries() {
    var entries = [];
    if (!processOptions) return entries;
    Array.prototype.forEach.call(processOptions.options, function (option) {
      var pid = parseInt(option.getAttribute('data-pid'), 10);
      if (isFinite(pid) && pid > 0) {
        entries.push({
          pid: pid,
          name: option.getAttribute('data-name') || '',
          label: option.value
        });
      }
    });
    return entries;
  }

  function findProcess(text) {
    var value = String(text || '').trim();
    if (!value) return null;
    var entries = processEntries();
    if (/^[0-9]+$/.test(value)) {
      var wanted = parseInt(value, 10);
      for (var i = 0; i < entries.length; i++) {
        if (entries[i].pid === wanted) return entries[i];
      }
      return { pid: wanted, name: '', label: value };
    }
    var lower = value.toLowerCase();
    var matches = entries.filter(function (entry) {
      return entry.label.toLowerCase() === lower || entry.name.toLowerCase() === lower;
    });
    if (matches.length === 1) return matches[0];
    matches = entries.filter(function (entry) {
      return entry.name.toLowerCase().indexOf(lower) === 0;
    });
    return matches.length === 1 ? matches[0] : null;
  }

  function draw(key, values) {
    var host = document.getElementById('pm-graph-' + key);
    if (!host) return;
    var clean = values.filter(function (value) {
      return typeof value === 'number' && isFinite(value) && value >= 0;
    });
    if (!clean.length) {
      host.innerHTML = '<span class="text-xs text-base-content/50">No data yet</span>';
      return;
    }
    var range = Math.max.apply(null, clean) * 1.15 || 1;
    var points = clean.map(function (value, index) {
      var x = clean.length === 1 ? 0 : (index / (clean.length - 1)) * 100;
      var y = 28 - (Math.min(value, range) / range) * 26;
      return x.toFixed(2) + ',' + y.toFixed(2);
    }).join(' ');
    host.innerHTML = '<svg class="h-8 w-full" viewBox="0 0 100 30" preserveAspectRatio="none" '
      + 'aria-hidden="true"><polyline fill="none" stroke="currentColor" stroke-width="1.5" '
      + 'vector-effect="non-scaling-stroke" points="' + points + '"></polyline></svg>';
  }

  function update(data) {
    var sample = data.sample || {};
    var history = data.history || [];
    metrics.forEach(function (metric) {
      var value = document.getElementById('pm-value-' + metric.key);
      if (value) value.textContent = fmt(sample[metric.key], metric.unit);
      draw(metric.key, history.map(function (row) { return row[metric.key]; }));
    });
    var limit = sample.bottleneck;
    if (limit && bottle) {
      bottle.className = 'badge badge-soft badge-' + limit.kind;
      bottle.textContent = limit.label;
      if (bottleText) bottleText.textContent = limit.detail;
    }
    if (bottleFeed) {
      var feed = data.bottleneck_feed || [];
      if (!feed.length) {
        bottleFeed.innerHTML = '<li class="text-xs text-base-content/50">No verdicts yet.</li>';
      } else {
        bottleFeed.innerHTML = feed.map(function (item) {
          var times = item.count > 1
            ? ' <span class="badge badge-xs badge-ghost">&times;' + item.count + '</span>' : '';
          return '<li class="flex flex-wrap items-baseline gap-x-1 text-xs">'
            + '<span class="text-base-content/50">' + escapeText(item.time || '') + '</span>'
            + '<span class="badge badge-soft badge-' + escapeText(item.kind || 'ghost')
            + ' badge-xs">' + escapeText(item.label || '') + '</span>'
            + times + '<span class="text-base-content/60">' + escapeText(item.detail || '')
            + '</span></li>';
        }).join('');
      }
    }
    if (meta) {
      meta.textContent = (data.presentmon ? 'PresentMon active' : 'PresentMon not detected')
        + ' · ' + (sample.time ? 'last sample ' + sample.time : 'no samples yet');
      if (sample.frame_error && !sample.fps) {
        meta.textContent += ' · no frames: ' + sample.frame_error;
      }
    }
    setStatus(data.monitoring ? 'Monitoring' : 'Paused',
              data.monitoring ? 'success' : 'ghost');
  }

  async function poll() {
    try {
      var response = await fetch('__SAMPLE_PATH__', { cache: 'no-store' });
      var data = await response.json();
      if (!data.ok) {
        setStatus('Unavailable', 'error');
        if (meta) meta.textContent = data.message || 'Could not read performance counters.';
        return;
      }
      update(data);
    } catch (error) {
      setStatus('Unavailable', 'error');
      if (meta) meta.textContent = 'Could not reach the control panel.';
    }
  }

  function schedule() {
    if (timer !== null) clearInterval(timer);
    var seconds = parseInt(intervalSelect.value, 10) || 2;
    timer = setInterval(poll, seconds * 1000);
  }

  // Sampling runs only while this page is open, not in the background. The
  // heartbeat survives Alt+Tab and works from another machine via Tailscale.
  function ping() {
    fetch('__SETTINGS_PATH__?action=presence&client=' + encodeURIComponent(clientId),
      { cache: 'no-store' }).catch(function () {});
  }

  function leave() {
    fetch('__SETTINGS_PATH__?action=leave&client=' + encodeURIComponent(clientId),
      { cache: 'no-store', keepalive: true }).catch(function () {});
  }
  window.addEventListener('pagehide', leave);

  async function changeSetting(action, params) {
    var url = '__SETTINGS_PATH__?action=' + encodeURIComponent(action);
    Object.keys(params || {}).forEach(function (key) {
      url += '&' + encodeURIComponent(key) + '=' + encodeURIComponent(params[key]);
    });
    try {
      var response = await fetch(url, { cache: 'no-store' });
      var data = await response.json();
      if (!data.ok) {
        window.zbcToast(data.message || 'Could not save the setting', false);
        return;
      }
      window.zbcToast(data.message || 'Setting saved', true);
      schedule();
      await poll();
    } catch (error) {
      window.zbcToast('Could not save the setting', false);
    }
  }

  toggle.addEventListener('change', function () {
    changeSetting('toggle', { enabled: toggle.checked ? '1' : '0', client: clientId });
  });
  processInput.addEventListener('change', function () {
    var found = findProcess(processInput.value);
    if (!found) {
      window.zbcToast('Choose a running process by name or PID', false);
      return;
    }
    changeSetting('process', { pid: found.pid, name: found.name || found.label });
  });
  intervalSelect.addEventListener('change', function () {
    changeSetting('interval', { interval: intervalSelect.value });
  });

  var refresh = document.getElementById('pm-refresh-list');
  if (refresh) {
    refresh.addEventListener('click', async function () {
      try {
        var response = await fetch('__PROCESSES_PATH__?refresh=1', { cache: 'no-store' });
        var data = await response.json();
        if (!data.ok) throw new Error(data.message || 'Failed');
        var current = processInput.value;
        if (processOptions) {
          processOptions.innerHTML = data.processes.map(function (item) {
            var name = escapeText(item.name).replace(/"/g, '&quot;');
            var label = name + ' (PID ' + item.pid + ')';
            return '<option value="' + label + '" data-pid="' + item.pid
              + '" data-name="' + name + '"></option>';
          }).join('');
        }
        processInput.value = current;
        window.zbcToast('Process list refreshed', true);
      } catch (error) {
        window.zbcToast('Could not refresh the process list', false);
      }
    });
  }

  var install = document.getElementById('pm-install-presentmon');
  if (install) {
    install.addEventListener('click', async function () {
      install.disabled = true;
      try {
        var response = await fetch('__SETTINGS_PATH__?action=install_presentmon', { cache: 'no-store' });
        var data = await response.json();
        window.zbcToast(data.message || (data.ok ? 'Install started' : 'Could not install PresentMon'), !!data.ok);
        if (data.ok) {
          install.textContent = 'Install running…';
        } else {
          install.disabled = false;
        }
      } catch (error) {
        window.zbcToast('Could not reach the control panel', false);
        install.disabled = false;
      }
    });
  }

  ping();
  setInterval(ping, 4000);
  schedule();
  poll();
})();
"""


def _graph_cards() -> str:
    cards: list[str] = []
    for key, label, _unit, hint, color in METRICS:
        cards.append(f"""      <div class="card card-border bg-base-100">
        <div class="card-body gap-2">
          <div class="flex items-center justify-between gap-2">
            <span class="text-xs font-semibold text-base-content/70">{_esc(label)}</span>
            <span id="pm-value-{key}" class="badge badge-soft badge-{color}">—</span>
          </div>
          <div id="pm-graph-{key}" class="text-{color}">
            <span class="text-xs text-base-content/50">No data yet</span>
          </div>
          <p class="text-xs text-base-content/50">{_esc(hint)}</p>
        </div>
      </div>""")
    return "\n".join(cards)


def _control_card(config: dict[str, Any], processes: list[dict[str, Any]]) -> str:
    def label(item: dict[str, Any]) -> str:
        return f'{item["name"]} (PID {item["pid"]})'

    running = {item["pid"] for item in processes}
    selected_label = (
        label({"name": config["process_name"] or "Selected process", "pid": config["pid"]})
        if config["pid"] else ""
    )
    options = "\n".join(
        f'              <option value="{_esc(label(item))}" data-pid="{item["pid"]}" '
        f'data-name="{_esc(item["name"])}"></option>'
        for item in processes
    )
    process_hint = (
        '<p class="text-xs text-base-content/60">Saved process is no longer running — choose another.</p>'
        if config["pid"] and config["pid"] not in running else
        '<p class="text-xs text-base-content/60">Type a name or PID; suggestions come from the running list.</p>'
    )

    intervals = "\n".join(
        f'<option value="{value}"{" selected" if value == config["interval"] else ""}>'
        f'{value} s</option>'
        for value in INTERVALS
    )
    state = " checked" if config["enabled"] else ""
    return f"""    <section class="card card-border bg-base-100 mb-4">
      <div class="card-body gap-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h3 class="card-title text-base">Monitor controls</h3>
          <span id="pm-status" class="badge badge-soft badge-ghost">
            {'Monitoring' if config['enabled'] else 'Paused'}</span>
        </div>
        <div class="grid gap-3 sm:grid-cols-3">
          <fieldset class="fieldset min-w-0">
            <legend class="fieldset-legend">Monitor</legend>
            <label class="flex items-center gap-2">
              <input id="pm-toggle" type="checkbox" class="toggle toggle-primary"{state} />
              <span class="text-sm">Collect readings while on</span>
            </label>
            <p class="text-xs text-base-content/60">Turn off to freeze the current graphs.</p>
          </fieldset>
          <fieldset class="fieldset min-w-0">
            <legend class="fieldset-legend">Process</legend>
            <input id="pm-process" type="text" class="input input-sm"
                   list="pm-process-options" value="{_esc(selected_label)}"
                   placeholder="Process name or PID" autocomplete="off" />
            <datalist id="pm-process-options">
{options}
            </datalist>
            {process_hint}
          </fieldset>
          <fieldset class="fieldset min-w-0">
            <legend class="fieldset-legend">Interval</legend>
            <select id="pm-interval" class="select select-sm">
              {intervals}
            </select>
            <button id="pm-refresh-list" type="button" class="btn btn-xs mt-1 w-full">Refresh list</button>
          </fieldset>
        </div>
        <p id="pm-meta" class="text-xs text-base-content/60">Loading data sources…</p>
      </div>
    </section>"""


def render_monitor(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    if not host.IS_WINDOWS:
        content = (
            '<div role="alert" class="alert alert-warning mb-4"><span>This plugin is '
            'Windows-only. The current host is ' + _esc(host.display_name())
            + '; no readings can be collected here.</span></div>\n'
            '<section class="card card-border bg-base-100"><div class="card-body">'
            '<h3 class="card-title text-base">Unavailable on this host</h3>'
            '<p class="text-sm text-base-content/60">Enable the plugin on Windows to '
            'select a process and view live performance graphs.</p></div></section>'
        )
        return {"{{MONITOR}}": content}

    # The saved on/off state is shared: a second tab or another machine sees
    # the same value and resumes sampling as soon as its heartbeat arrives.
    config = _load_settings()
    script = (_SCRIPT
              .replace("__SAMPLE_PATH__", SAMPLE_PATH)
              .replace("__SETTINGS_PATH__", SETTINGS_PATH)
              .replace("__PROCESSES_PATH__", PROCESSES_PATH))
    if _presentmon() is not None:
        presentmon_note = '<span class="badge badge-soft badge-success">PresentMon detected</span>'
    elif shutil.which("winget") is not None:
        presentmon_note = (
            '<button id="pm-install-presentmon" type="button" '
            'class="btn btn-sm btn-primary">Install PresentMon</button>'
        )
    else:
        presentmon_note = (
            '<span class="text-xs text-base-content/60">winget is not on PATH — '
            'install PresentMon manually with the command below.</span>'
        )
    content = f"""    <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-xl font-semibold">Win11GamingToolkit · Performance Meter</h2>
        <p class="text-sm text-base-content/60">Live per-process gaming metrics and bottleneck detection.</p>
      </div>
      <a class="btn btn-sm" href="{PAGE_PATH}?refresh=1">Refresh</a>
    </div>

{_control_card(config, _processes())}

    <section class="card card-border bg-base-100 mb-4">
      <div class="card-body gap-2">
        <div class="flex flex-wrap items-center gap-2">
          <h3 class="card-title text-base">Bottleneck</h3>
          <span id="pm-bottleneck" class="badge badge-soft badge-ghost">Unknown</span>
        </div>
        <p id="pm-bottleneck-text" class="text-sm text-base-content/70">
          Start monitoring to see which resource is limiting the game.
        </p>
        <div class="border-t border-base-300 pt-2">
          <p class="text-xs font-semibold text-base-content/70">Last 10 verdicts</p>
          <ul id="pm-bottleneck-feed" class="mt-1 space-y-1">
            <li class="text-xs text-base-content/50">No verdicts yet.</li>
          </ul>
        </div>
      </div>
    </section>

    <h3 class="mb-2 mt-6 text-lg font-semibold">Readings</h3>
    <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
{_graph_cards()}
    </div>

    <div class="alert alert-info mt-6">
      <div class="flex flex-wrap items-center gap-3">
        <span class="text-sm">FPS, Frametime and CPU Timing need the PresentMon <strong>console
        app</strong> (the UI bundle cannot capture CSV):
        <code>{_esc(PRESENTMON_COMMAND)}</code>. The panel must run as Administrator (or the
        user must be in Performance Log Users) or the trace session is denied. GPU temperature
        comes from nvidia-smi; CPU temperature needs a WMI/ACPI thermal zone. Missing
        counters stay empty.</span>
        {presentmon_note}
      </div>
    </div>

    <script>
{script}
    </script>
"""
    return {"{{MONITOR}}": content}
