"""Win11GamingToolkit tweaks: Windows 11 gaming tweaks as control-panel plugin pages.

The core app calls the five handlers declared in plugin.json (overview,
settings, libraries, services, telemetry). Handlers receive the request query
dict and may perform an explicit, validated action before rendering. Every
command is built from constants in this module: a request only ever supplies a
registry key and one of a fixed set of values. Nothing from HTTP is passed to a
shell, and no shell is ever used. DNS checking lives in the separate
Win11DNSChecker plugin.

Data collection uses the standard library plus reg, sc, powercfg, winget and
PowerShell. The plugin is Windows-only: elsewhere it renders an explanatory
notice and refuses every action.
"""

from __future__ import annotations

import html
import json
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

OVERVIEW_PATH = "/win11-gaming"
SETTINGS_PATH = "/win11-gaming/settings"
LIBRARIES_PATH = "/win11-gaming/libraries"
SERVICES_PATH = "/win11-gaming/services"
TELEMETRY_PATH = "/win11-gaming/telemetry"
STATE_CACHE_SECONDS = 2.0
_CMD_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if host.IS_WINDOWS else 0

_state_cache: dict[str, Any] | None = None
_state_lock = threading.Lock()
_info_cache: dict[str, Any] | None = None


# --- generic helpers ------------------------------------------------------------

def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _q(query: dict[str, list[str]] | None, name: str, limit: int = 120) -> str:
    if not query:
        return ""
    values = query.get(name)
    if not values:
        return ""
    return str(values[0]).strip()[:limit]


def _run(argv: list[str], timeout: float = 12.0) -> tuple[int, str]:
    """Run a fixed argv list; never uses a shell. Returns (exit_code, output)."""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True, errors="replace",
            timeout=timeout, check=False, creationflags=_CMD_FLAGS,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def _is_admin() -> bool:
    if not host.IS_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _clear_cache() -> None:
    global _state_cache, _info_cache
    with _state_lock:
        _state_cache = None
        _info_cache = None


def _notice(ok: bool, text: str) -> str:
    kind = "success" if ok else "warning"
    return (
        f'<div role="status" class="alert alert-{kind} mb-4">'
        f'<span>{_esc(text)}</span></div>'
    )


# --- Windows readers and writers -------------------------------------------------

def _reg_read(path: str, name: str) -> str | None:
    code, out = _run(["reg", "query", path, "/v", name])
    if code != 0:
        return None
    for line in out.splitlines():
        parts = line.split()
        if (
            len(parts) >= 3
            and parts[0].lower() == name.lower()
            and parts[1].upper().startswith("REG_")
        ):
            return parts[-1]
    return None


def _reg_value(path: str, name: str, unset: str = "Not set") -> str:
    raw = _reg_read(path, name)
    if raw is None:
        return unset
    if raw.lower().startswith("0x"):
        try:
            return str(int(raw, 16))
        except ValueError:
            return raw
    return raw


def _power_value(sub_guid: str, setting_guid: str) -> str:
    code, out = _run(["powercfg", "/query", "SCHEME_CURRENT", sub_guid, setting_guid])
    match = re.search(r"Current AC Power Setting Index:\s*(0x[0-9a-fA-F]+)", out)
    if code != 0 or not match:
        return "Unknown"
    return str(int(match.group(1), 16))


def _power_plan_short() -> str:
    code, out = _run(["powercfg", "/getactivescheme"])
    if code != 0:
        return "Unknown"
    name = out.strip().split("(", 1)[-1].rstrip(")") if "(" in out else ""
    lowered = name.lower()
    if "ultimate performance" in lowered:
        return "Ultimate Performance"
    if "high performance" in lowered:
        return "High performance"
    if "balanced" in lowered:
        return "Balanced"
    if "power saver" in lowered:
        return "Power saver"
    return name or "Custom"


def _power_plan_guid(label: str) -> str | None:
    code, out = _run(["powercfg", "/list"])
    if code != 0:
        return None
    needle = label.lower()
    for line in out.splitlines():
        match = re.search(r"Power Scheme GUID:\s*([0-9a-f-]{36})\s*\(([^)]+)\)", line, re.I)
        if match and needle in match.group(2).lower():
            return match.group(1)
    return None


def _apply_ops(ops: tuple[tuple[Any, ...], ...]) -> tuple[bool, str]:
    """Execute a fixed operation list. Ops are constants from the registries."""
    results: list[str] = []
    all_ok = True
    for op in ops:
        kind = op[0]
        if kind == "reg":
            _, path, name, value = op
            argv = ["reg", "add", path, "/v", name, "/t", "REG_DWORD", "/d", str(value), "/f"]
            code, out = _run(argv)
        elif kind == "regstr":
            _, path, name, value = op
            argv = ["reg", "add", path, "/v", name, "/t", "REG_SZ", "/d", str(value), "/f"]
            code, out = _run(argv)
        elif kind == "delete":
            _, path, name = op
            argv = ["reg", "delete", path, "/v", name, "/f"]
            code, out = _run(argv)
            if code != 0 and "unable to find" in out.lower():
                code = 0
        elif kind == "cmd":
            argv = list(op[1:])
            code, out = _run(argv, timeout=25)
        elif kind == "power":
            _, sub, setting, value = op
            argv = ["powercfg", "/setacvalueindex", "SCHEME_CURRENT", sub, setting, str(value)]
            code, out = _run(argv)
            code2, _ = _run(
                ["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", sub, setting, str(value)]
            )
            code = code or code2
        elif kind == "plan":
            label = str(op[1])
            guid = _power_plan_guid(label)
            if guid is None:
                code, out = -1, f"Power plan '{label}' was not found"
            else:
                code, out = _run(["powercfg", "/setactive", guid])
        elif kind == "windowed":
            _set_windowed_opt(int(op[1]))
            code, out = 0, "SwapEffectUpgradeEnable"
        else:
            continue
        all_ok = all_ok and code == 0
        target = " ".join(str(part) for part in op[1:4])
        results.append(f"{'OK' if code == 0 else 'FAILED'} {target}")
    return all_ok, "; ".join(results) or "No operation was run."


# --- host info ------------------------------------------------------------------

_INFO_SCRIPT = r"""
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$os  = Get-CimInstance Win32_OperatingSystem
$gpu = Get-CimInstance Win32_VideoController | Select-Object -First 1
$disks = @(Get-CimInstance Win32_LogicalDisk | Where-Object { $_.DriveType -eq 3 } | ForEach-Object {
    [PSCustomObject]@{ name = [string]$_.DeviceID; size = [double]$_.Size; free = [double]$_.FreeSpace }
})
# Win32_VideoController.AdapterRAM is a 32-bit WMI field and caps at 4 GB.
# The driver's qwMemorySize is a QWORD and reports the real frame buffer.
$classKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
$subs = @(Get-ChildItem $classKey -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -match '^\d{4}$' })
$gpuMem = 0
foreach ($sub in $subs) {
    if ([string]$sub.GetValue('DriverDesc', '') -eq [string]$gpu.Name) {
        $qw = $sub.GetValue('HardwareInformation.qwMemorySize', $null)
        if ($qw) { $gpuMem = [double]$qw }
    }
}
if ($gpuMem -eq 0) {
    foreach ($sub in $subs) {
        $qw = $sub.GetValue('HardwareInformation.qwMemorySize', $null)
        if ($qw -and [double]$qw -gt $gpuMem) { $gpuMem = [double]$qw }
    }
}
if ($gpuMem -eq 0) { $gpuMem = [double]$gpu.AdapterRAM }
[PSCustomObject]@{
    os_name = [string]$os.Caption
    os_version = [string]$os.Version
    os_build = [string]$os.BuildNumber
    cpu_name = [string]$cpu.Name
    cpu_cores = [int]$cpu.NumberOfCores
    cpu_threads = [int]$cpu.NumberOfLogicalProcessors
    cpu_mhz = [double]$cpu.MaxClockSpeed
    ram_total = [double]$os.TotalVisibleMemorySize * 1024
    ram_free = [double]$os.FreePhysicalMemory * 1024
    gpu_name = [string]$gpu.Name
    gpu_driver = [string]$gpu.DriverVersion
    gpu_vram = $gpuMem
    disks = $disks
} | ConvertTo-Json -Compress -Depth 4
"""


def _human_size(value: Any) -> str:
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _vram_label(value: Any) -> str:
    """Show VRAM the way GPU vendors advertise it, with the raw GiB figure."""
    try:
        gib = float(value) / (1024 ** 3)
    except (TypeError, ValueError):
        return "unknown"
    if gib <= 0:
        return "unknown"
    return f"~{gib:.0f} GB ({gib:.1f} GiB reported)"


def _rebar_status() -> str:
    """Report Resizable BAR state from the GPU driver when it exposes one.

    Windows has no single registry value for ReBAR: NVIDIA's ``nvidia-smi``
    reports the real BAR1 window, and a few drivers keep a preference flag
    under GraphicsDrivers. Otherwise we say so rather than guess.
    """
    if not host.IS_WINDOWS:
        return "Not available"
    if shutil.which("nvidia-smi"):
        code, out = _run(["nvidia-smi", "-q"], timeout=15)
        if code == 0:
            bar = re.search(r"BAR1 Memory Usage\s+Total\s*:\s*(\d+)\s*MiB", out)
            vram = re.search(r"FB Memory Usage\s+Total\s*:\s*(\d+)\s*MiB", out)
            if bar and vram:
                bar_mib, vram_mib = int(bar.group(1)), int(vram.group(1))
                if vram_mib:
                    label = "Enabled" if bar_mib >= vram_mib * 0.9 else "Likely disabled"
                    return f"{label} (BAR1 {bar_mib} MiB / VRAM {vram_mib} MiB, NVIDIA)"
    for name in ("RebarState", "RebarEnabled"):
        value = _reg_value(HAGS_PATH, name, "")
        if value:
            return f"{'Enabled' if value != '0' else 'Disabled'} (driver flag {name}={value})"
    return "Unknown — check NVIDIA Control Panel, AMD Adrenalin or GPU-Z"


def _info() -> dict[str, Any]:
    global _info_cache
    now = time.monotonic()
    if _info_cache and now - _info_cache["at"] < STATE_CACHE_SECONDS:
        return _info_cache["data"]
    data: dict[str, Any] = {
        "os_name": "—", "os_version": "—", "os_build": "—",
        "cpu_name": "—", "cpu_cores": 0, "cpu_threads": os.cpu_count() or 0,
        "cpu_mhz": 0, "ram_total": 0, "ram_free": 0,
        "gpu_name": "—", "gpu_driver": "—", "gpu_vram": 0, "disks": [],
        "rebar": "Not available",
    }
    if host.IS_WINDOWS:
        code, out = _run(["powershell", "-NoProfile", "-Command", _INFO_SCRIPT], timeout=20)
        if code == 0:
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict):
                    data.update({key: parsed[key] for key in data if key in parsed})
            except (ValueError, TypeError):
                pass
        data["power_plan"] = _power_plan_short()
        data["rebar"] = _rebar_status()
    else:
        data["power_plan"] = "Not available"
    if not data["disks"]:
        usage = shutil.disk_usage(ROOT)
        data["disks"] = [{"name": "This drive", "size": usage.total, "free": usage.free}]
    _info_cache = {"at": now, "data": data}
    return data


# --- tweak registry --------------------------------------------------------------

DRIVER_PATH = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\DriverSearching"
WU_POLICY = r"HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate"
MOUSE_PATH = r"HKCU\Control Panel\Mouse"
GAME_CONFIG = r"HKCU\System\GameConfigStore"
GAME_DVR = r"HKCU\Software\Microsoft\Windows\CurrentVersion\GameDVR"
GAMEBAR_PATH = r"HKCU\Software\Microsoft\GameBar"
DIRECTX_PREFS = r"HKCU\Software\Microsoft\DirectX\UserGpuPreferences"
HAGS_PATH = r"HKLM\SYSTEM\CurrentControlSet\Control\GraphicsDrivers"
HVCI_PATH = r"HKLM\SYSTEM\CurrentControlSet\Control\DeviceGuard\Scenarios\HypervisorEnforcedCodeIntegrity"
TCPIP_PATH = r"HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters"
PRIORITY_PATH = r"HKLM\SYSTEM\CurrentControlSet\Control\PriorityControl"
POWER_PATH = r"HKLM\SYSTEM\CurrentControlSet\Control\Power"
MMCSS_PATH = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
STORAGE_PATH = r"HKCU\Software\Microsoft\Windows\CurrentVersion\StorageSense\Parameters\StoragePolicy"
PERSONALIZE_PATH = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
TELEMETRY_POLICY = r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\DataCollection"
ACTIVITY_PATH = r"HKLM\SOFTWARE\Policies\Microsoft\Windows\System"
AD_PATH = r"HKCU\Software\Microsoft\Windows\CurrentVersion\AdvertisingInfo"
SUB_PCIE = "501a4d13-42af-4229-bdf6-378ac9c561d"
SET_PCIE = "e8f12f7c-29d4-4bde-a0cd-20ad5d2e69a9"
SUB_USB = "2a737441-1930-4402-8d77-b2bebba308a3"
SET_USB = "48e6b7a6-50f5-4782-a5d4-53bb8f07e226"


def _read_hibernation() -> str:
    return _reg_value(POWER_PATH, "HibernateEnabled", "Not set")


def _read_pcie() -> str:
    return _power_value(SUB_PCIE, SET_PCIE)


def _read_usb() -> str:
    return _power_value(SUB_USB, SET_USB)


def _windowed_opt_value() -> str:
    """Read SwapEffectUpgradeEnable from the value Settings itself writes."""
    raw = _reg_read(DIRECTX_PREFS, "DirectXUserGlobalSettings") or ""
    match = re.search(r"SwapEffectUpgradeEnable\s*=\s*([01])", raw)
    return match.group(1) if match else "Not set"


def _set_windowed_opt(enabled: int) -> None:
    """Update only the SwapEffectUpgradeEnable token, preserving other settings."""
    raw = _reg_read(DIRECTX_PREFS, "DirectXUserGlobalSettings") or ""
    token = re.compile(r"SwapEffectUpgradeEnable\s*=\s*[01]")
    if token.search(raw):
        value = token.sub(f"SwapEffectUpgradeEnable={enabled}", raw)
    else:
        value = f"{raw.rstrip(';')};SwapEffectUpgradeEnable={enabled};" if raw else (
            f"SwapEffectUpgradeEnable={enabled}"
        )
    _run([
        "reg", "add", DIRECTX_PREFS, "/v", "DirectXUserGlobalSettings",
        "/t", "REG_SZ", "/d", value, "/f",
    ])


# Each tweak: what it is, how to read it, the exact operations for the recommended
# and default states, and an honest risk note. Ops are fixed tuples; a request
# only selects "on"/"off" for a key that exists here.
TWEAKS: dict[str, dict[str, Any]] = {
    "block_driver_replacement": {
        "group": "Settings",
        "name": "Block driver replacement by Windows Update",
        "detail": "Stops Windows Update from replacing a manually installed GPU driver with a generic one.",
        "read": lambda: _reg_value(DRIVER_PATH, "SearchOrderConfig"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", DRIVER_PATH, "SearchOrderConfig", 0),
               ("reg", WU_POLICY, "ExcludeWUDriversInQualityUpdate", 1)),
        "off": (("reg", DRIVER_PATH, "SearchOrderConfig", 1),
                ("delete", WU_POLICY, "ExcludeWUDriversInQualityUpdate")),
        "risk": "Medium",
        "risk_detail": "Drivers no longer update automatically; OS security and quality updates still install. Check GPU drivers manually.",
        "restart": False, "note": "Group-policy value needs a policy refresh or sign-out.",
    },
    "enhance_pointer_precision": {
        "group": "Settings",
        "name": "Enhance pointer precision (mouse acceleration)",
        "detail": "Turns off Windows mouse acceleration so aim depends only on raw mouse movement.",
        "read": lambda: _reg_value(MOUSE_PATH, "MouseSpeed", "Unknown"),
        "on_value": "0", "off_value": "1",
        "on": (("regstr", MOUSE_PATH, "MouseSpeed", "0"),
               ("regstr", MOUSE_PATH, "MouseThreshold1", "0"),
               ("regstr", MOUSE_PATH, "MouseThreshold2", "0")),
        "off": (("regstr", MOUSE_PATH, "MouseSpeed", "1"),
                ("regstr", MOUSE_PATH, "MouseThreshold1", "6"),
                ("regstr", MOUSE_PATH, "MouseThreshold2", "10")),
        "risk": "Low",
        "risk_detail": "Pointer feel changes immediately; some people prefer acceleration for desktop use.",
        "restart": False, "note": "Sign out and back in if the mouse feels unchanged.",
    },
    "game_mode": {
        "group": "Settings",
        "name": "Game Mode",
        "detail": "Prioritizes the foreground game and can improve frame consistency on older CPUs.",
        "read": lambda: _reg_value(GAMEBAR_PATH, "AutoGameModeEnabled", "Not set"),
        "on_value": "1", "off_value": "0",
        "on": (("reg", GAMEBAR_PATH, "AutoGameModeEnabled", 1),),
        "off": (("reg", GAMEBAR_PATH, "AutoGameModeEnabled", 0),),
        "risk": "Low",
        "risk_detail": "May limit background tasks such as recording or downloads while a game runs.",
        "restart": False,
        "note": "Windows Settings reads HKCU\\Software\\Microsoft\\GameBar\\AutoGameModeEnabled. Reopen Settings to see the new state (default is On).",
    },
    "hags": {
        "group": "Settings",
        "name": "Hardware-accelerated GPU scheduling",
        "detail": "Lets the GPU manage its own memory scheduling; often helps low-latency play on modern GPUs.",
        "read": lambda: _reg_value(HAGS_PATH, "HwSchMode", "Not set"),
        "on_value": "2", "off_value": "1",
        "on": (("reg", HAGS_PATH, "HwSchMode", 2),),
        "off": (("reg", HAGS_PATH, "HwSchMode", 1),),
        "risk": "Medium",
        "risk_detail": "Requires a supported GPU/driver. Some driver versions stutter or crash with HAGS on.",
        "restart": True, "note": "Restart required.",
    },
    "memory_integrity": {
        "group": "Settings",
        "name": "Memory integrity (HVCI / core isolation)",
        "detail": "Disabling can reduce CPU overhead in some games, at a real security cost.",
        "read": lambda: _reg_value(HVCI_PATH, "Enabled", "Not set"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", HVCI_PATH, "Enabled", 0),),
        "off": (("reg", HVCI_PATH, "Enabled", 1),),
        "risk": "High",
        "risk_detail": "This is a kernel security protection. Leave it enabled unless you accept the reduced isolation; keep Defender and driver hygiene strong.",
        "restart": True, "note": "Restart required. Some settings apps can re-enable this.",
    },
    "game_bar_recording": {
        "group": "Settings",
        "name": "Xbox Game Bar background recording",
        "detail": "Stops Game Bar from continuously recording the last few minutes in the background.",
        "read": lambda: _reg_value(GAME_CONFIG, "GameDVR_Enabled", "Not set"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", GAME_CONFIG, "GameDVR_Enabled", 0),
               ("reg", GAME_DVR, "AllowGameDVR", 0)),
        "off": (("reg", GAME_CONFIG, "GameDVR_Enabled", 1),
                ("reg", GAME_DVR, "AllowGameDVR", 1)),
        "risk": "Low",
        "risk_detail": "You lose instant replay/clip capture; taking screenshots may still work.",
        "restart": False, "note": "",
    },
    "nagle": {
        "group": "Settings",
        "name": "Nagle's algorithm (TCP_NODELAY)",
        "detail": "Disables TCP delayed ACK/Nagle for potentially lower latency in multiplayer games.",
        "read": lambda: _reg_value(TCPIP_PATH, "TCPNoDelay"),
        "on_value": "1", "off_value": "Not set",
        "on": (("reg", TCPIP_PATH, "TcpAckFrequency", 1),
               ("reg", TCPIP_PATH, "TCPNoDelay", 1)),
        "off": (("delete", TCPIP_PATH, "TcpAckFrequency"),
                ("delete", TCPIP_PATH, "TCPNoDelay")),
        "risk": "Medium",
        "risk_detail": "Affects all TCP traffic, not only games. More packets can hurt on lossy or high-latency networks.",
        "restart": True, "note": "Restart required.",
    },
    "foreground_priority": {
        "group": "Settings",
        "name": "Foreground app priority boost",
        "detail": "Gives the foreground process shorter time slices and a larger share of CPU.",
        "read": lambda: _reg_value(PRIORITY_PATH, "Win32PrioritySeparation", "Not set"),
        "on_value": "38", "off_value": "2",
        "on": (("reg", PRIORITY_PATH, "Win32PrioritySeparation", 38),),
        "off": (("reg", PRIORITY_PATH, "Win32PrioritySeparation", 2),),
        "risk": "Medium",
        "risk_detail": "Background work (downloads, encoding, updates) becomes less responsive.",
        "restart": True, "note": "38 = 0x26. Default varies by Windows build.",
    },
    "hibernation": {
        "group": "Settings",
        "name": "Hibernation and fast startup",
        "detail": "Turns hibernation off: frees hiberfil.sys and removes fast startup's partial-hibernate behaviour.",
        "read": _read_hibernation,
        "on_value": "0", "off_value": "1",
        "on": (("cmd", "powercfg", "/hibernate", "off"),),
        "off": (("cmd", "powercfg", "/hibernate", "on"),),
        "risk": "Low",
        "risk_detail": "You lose hibernate and fast startup; cold boots take a little longer.",
        "restart": False, "note": "Needs an elevated panel.",
    },
    "mmcss_network": {
        "group": "Settings",
        "name": "MMCSS network throttle",
        "detail": "Removes the 10% network throughput cap Windows applies to multimedia-priority processes.",
        "read": lambda: _reg_value(MMCSS_PATH, "NetworkThrottlingIndex", "Not set"),
        "on_value": "4294967295", "off_value": "10",
        "on": (("reg", MMCSS_PATH, "NetworkThrottlingIndex", 4294967295),),
        "off": (("reg", MMCSS_PATH, "NetworkThrottlingIndex", 10),),
        "risk": "Medium",
        "risk_detail": "A multimedia process can now saturate the connection and starve other traffic.",
        "restart": True, "note": "Restart required.",
    },
    "windowed_optimizations": {
        "group": "Settings",
        "name": "Optimizations for windowed games",
        "detail": "Requests the flip-model presentation path for windowed/borderless games.",
        "read": _windowed_opt_value,
        "on_value": "1", "off_value": "0",
        "on": (("windowed", 1),),
        "off": (("windowed", 0),),
        "risk": "Low",
        "risk_detail": "Can change frame pacing in older games; usually harmless, rarely breaks a title.",
        "restart": False,
        "note": "Settings reads DirectXUserGlobalSettings → SwapEffectUpgradeEnable under HKCU\\Software\\Microsoft\\DirectX\\UserGpuPreferences. Reopen Settings to see it.",
    },
    "pcie_link_state": {
        "group": "Settings",
        "name": "PCIe link state power management",
        "detail": "Stops the GPU's PCIe link dropping to a lower power state when idle.",
        "read": _read_pcie,
        "on_value": "0", "off_value": "2",
        "on": (("power", SUB_PCIE, SET_PCIE, 0),),
        "off": (("power", SUB_PCIE, SET_PCIE, 2),),
        "risk": "Low",
        "risk_detail": "Slightly higher idle power use and GPU temperature. Can reduce transient latency spikes.",
        "restart": False, "note": "Applies to the active AC and DC power plans.",
    },
    "storage_sense": {
        "group": "Settings",
        "name": "Storage Sense",
        "detail": "Prevents automatic cleanup of Downloads and temporary files while you game.",
        "read": lambda: _reg_value(STORAGE_PATH, "01", "Not set"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", STORAGE_PATH, "01", 0),),
        "off": (("reg", STORAGE_PATH, "01", 1),),
        "risk": "Low",
        "risk_detail": "Disabling means you manage disk cleanup yourself; a full drive can hurt performance.",
        "restart": False, "note": "The registry value name is literally '01'.",
    },
    "transparency": {
        "group": "Settings",
        "name": "Transparency effects",
        "detail": "Turns off acrylic/blur effects that can cost a little GPU and composition time.",
        "read": lambda: _reg_value(PERSONALIZE_PATH, "EnableTransparency", "Not set"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", PERSONALIZE_PATH, "EnableTransparency", 0),),
        "off": (("reg", PERSONALIZE_PATH, "EnableTransparency", 1),),
        "risk": "Low",
        "risk_detail": "Purely cosmetic change; no security or stability impact.",
        "restart": False, "note": "",
    },
    "usb_selective_suspend": {
        "group": "Settings",
        "name": "USB selective suspend",
        "detail": "Stops Windows powering down USB ports, which can drop a sleeping mouse or controller.",
        "read": _read_usb,
        "on_value": "0", "off_value": "1",
        "on": (("power", SUB_USB, SET_USB, 0),),
        "off": (("power", SUB_USB, SET_USB, 1),),
        "risk": "Low",
        "risk_detail": "Laptops use a little more battery; connected devices stay powered.",
        "restart": False, "note": "Applies to the active AC and DC power plans.",
    },
    "power_plan": {
        "group": "Settings",
        "name": "High performance power plan",
        "detail": "Switches to the High performance scheme instead of Balanced.",
        "read": _power_plan_short,
        "on_value": "High performance", "off_value": "Balanced",
        "on": (("plan", "High performance"),),
        "off": (("plan", "Balanced"),),
        "risk": "Low",
        "risk_detail": "Higher power use and heat; fans may be louder. Ultimate Performance is even more aggressive.",
        "restart": False, "note": "Applied immediately via powercfg /setactive.",
    },
    "telemetry_level": {
        "group": "Telemetry",
        "name": "Diagnostic data level",
        "detail": "Limits optional diagnostic data sent to Microsoft to the basic level.",
        "read": lambda: _reg_value(TELEMETRY_POLICY, "AllowTelemetry", "Not set"),
        "on_value": "1", "off_value": "3",
        "on": (("reg", TELEMETRY_POLICY, "AllowTelemetry", 1),),
        "off": (("reg", TELEMETRY_POLICY, "AllowTelemetry", 3),),
        "risk": "Medium",
        "risk_detail": "Some Store, troubleshooting and insider features need enhanced data. Windows client builds generally require at least level 1.",
        "restart": False, "note": "Levels: 0 off (enterprise), 1 basic, 2 enhanced, 3 full.",
    },
    "activity_history": {
        "group": "Telemetry",
        "name": "Activity history (timeline)",
        "detail": "Stops collecting and uploading activity history to your Microsoft account.",
        "read": lambda: _reg_value(ACTIVITY_PATH, "EnableActivityFeed", "Not set"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", ACTIVITY_PATH, "EnableActivityFeed", 0),
               ("reg", ACTIVITY_PATH, "PublishUserActivities", 0),
               ("reg", ACTIVITY_PATH, "UploadUserActivities", 0)),
        "off": (("reg", ACTIVITY_PATH, "EnableActivityFeed", 1),),
        "risk": "Low",
        "risk_detail": "You lose timeline history and cross-device resume.",
        "restart": False, "note": "",
    },
    "advertising_id": {
        "group": "Telemetry",
        "name": "Advertising ID",
        "detail": "Disables the per-user advertising identifier used for personalized ads.",
        "read": lambda: _reg_value(AD_PATH, "Enabled", "Not set"),
        "on_value": "0", "off_value": "1",
        "on": (("reg", AD_PATH, "Enabled", 0),),
        "off": (("reg", AD_PATH, "Enabled", 1),),
        "risk": "Low",
        "risk_detail": "Ads become less relevant; apps cannot use the ID for personalization.",
        "restart": False, "note": "",
    },
}

# What each raw value actually means for that tweak. Kept separate from the
# command registry so the UI can explain "0" without changing any operation.
VALUE_LABELS: dict[str, dict[str, str]] = {
    "block_driver_replacement": {
        "0": "driver replacement blocked",
        "1": "driver replacement allowed (Windows default)",
    },
    "enhance_pointer_precision": {
        "0": "mouse acceleration off",
        "1": "mouse acceleration on (Windows default)",
    },
    "game_mode": {"1": "Game Mode on", "0": "Game Mode off"},
    "hags": {"2": "GPU scheduling on", "1": "GPU scheduling off"},
    "memory_integrity": {
        "0": "memory integrity off (less protection)",
        "1": "memory integrity on (default, more secure)",
    },
    "game_bar_recording": {
        "0": "background recording off",
        "1": "background recording on (default)",
    },
    "nagle": {
        "1": "Nagle disabled / TCP_NODELAY on",
        "Not set": "Nagle active (Windows default)",
    },
    "foreground_priority": {
        "38": "foreground boost on (0x26)",
        "2": "Windows default balancing",
    },
    "hibernation": {
        "0": "hibernation and fast startup off",
        "1": "hibernation and fast startup on (default)",
    },
    "mmcss_network": {
        "4294967295": "network throttle off (unlimited)",
        "10": "default 10% throttle",
    },
    "windowed_optimizations": {
        "1": "windowed optimizations on",
        "0": "windowed optimizations off",
    },
    "pcie_link_state": {
        "0": "PCIe link power saving off",
        "2": "moderate power savings (default)",
    },
    "storage_sense": {"0": "Storage Sense off", "1": "Storage Sense on (default)"},
    "transparency": {"0": "transparency off", "1": "transparency on (default)"},
    "usb_selective_suspend": {
        "0": "USB selective suspend off",
        "1": "USB selective suspend on (default)",
    },
    "power_plan": {
        "High performance": "maximum CPU performance",
        "Ultimate Performance": "most aggressive performance plan",
        "Power saver": "reduced power use",
        "Balanced": "default balanced plan",
    },
    "telemetry_level": {
        "1": "basic diagnostic data",
        "3": "full diagnostic data (default)",
    },
    "activity_history": {
        "0": "activity history collection off",
        "1": "activity history collection on (default)",
    },
    "advertising_id": {"0": "advertising ID off", "1": "advertising ID on (default)"},
}


def _explain(key: str, value: Any) -> str:
    text = str(value)
    label = VALUE_LABELS.get(key, {}).get(text, "")
    return f"{text} — {label}" if label else text


def _tweak_action(key: str, value: str) -> tuple[bool, str]:
    tweak = TWEAKS.get(key)
    if tweak is None or value not in ("on", "off"):
        return False, "Unknown tweak or action."
    label = "recommended" if value == "on" else "default"
    ok, detail = _apply_ops(tweak["on"] if value == "on" else tweak["off"])
    _clear_cache()
    message = f"{tweak['name']}: {label} setting {'applied' if ok else 'partially applied'} — {detail}"
    if tweak.get("restart") and ok:
        message += " Restart Windows to finish."
    return ok, message


# --- service registry ------------------------------------------------------------

START_TYPES = {"0": "Boot", "1": "System", "2": "Automatic", "3": "Manual", "4": "Disabled", "5": "Unknown"}

SERVICES: dict[str, dict[str, Any]] = {
    "sysmain": {"names": ("SysMain",), "label": "SysMain (Superfetch)", "rec": "Disabled", "state": "Stopped",
                "risk": "Low", "why": "Prefetching is far less useful on SSDs and can cause disk spikes."},
    "wsearch": {"names": ("WSearch",), "label": "Windows Search Indexing", "rec": "Manual", "state": "Stopped",
                "risk": "Medium", "why": "Indexing causes background disk/CPU use; Manual keeps search available on demand."},
    "xblauth": {"names": ("XblAuthManager",), "label": "Xbox Live Auth Manager", "rec": "Disabled", "state": "Stopped",
                "risk": "Medium", "why": "Needed only for Xbox Live sign-in; disable if you never use it."},
    "xblgamesave": {"names": ("XblGameSave",), "label": "Xbox Live Game Save", "rec": "Disabled", "state": "Stopped",
                    "risk": "Medium", "why": "Needed only for Xbox cloud saves."},
    "xblnetwork": {"names": ("XboxNetApiSvc",), "label": "Xbox Live Networking Service", "rec": "Disabled", "state": "Stopped",
                   "risk": "Medium", "why": "Needed only for Xbox Live multiplayer features."},
    "data_usage": {"names": ("DusmSvc",), "label": "Data Usage", "rec": "Manual", "state": "Stopped",
                   "risk": "Low", "why": "Tracks per-app network use; disable if you do not use the data caps UI."},
    "delivery_optimization": {"names": ("DoSvc",), "label": "Delivery Optimization", "rec": "Manual", "state": "Stopped",
                              "risk": "Medium", "why": "Peer-to-peer update delivery can saturate uploads; Manual still allows updates."},
    "maps_broker": {"names": ("MapsBroker",), "label": "Downloaded Maps Manager", "rec": "Disabled", "state": "Stopped",
                    "risk": "Low", "why": "Only needed for offline maps."},
    "fax": {"names": ("Fax",), "label": "Fax", "rec": "Disabled", "state": "Stopped",
            "risk": "Low", "why": "Unused on almost every gaming PC."},
    "geolocation": {"names": ("lfsvc",), "label": "Geolocation Service", "rec": "Disabled", "state": "Stopped",
                    "risk": "Low", "why": "Disable if no app needs your location."},
    "phone_link": {"names": ("CDPUserSvc", "PhoneSvc"), "label": "Phone Link / Connected Devices", "rec": "Disabled", "state": "Stopped",
                    "risk": "Low", "why": "Only needed if you pair a phone with the PC."},
    "print_spooler": {"names": ("Spooler",), "label": "Print Spooler", "rec": "Disabled", "state": "Stopped",
                      "risk": "Medium", "why": "Disable if you never print; it has a history of security issues."},
    "pca": {"names": ("PcaSvc",), "label": "Program Compatibility Assistant", "rec": "Manual", "state": "Stopped",
            "risk": "Low", "why": "Compatibility pop-ups and telemetry; Manual avoids background work."},
    "remote_registry": {"names": ("RemoteRegistry",), "label": "Remote Registry", "rec": "Disabled", "state": "Stopped",
                        "risk": "High", "why": "Allows remote registry edits; should be off on a gaming PC."},
    "retail_demo": {"names": ("RetailDemo",), "label": "Retail Demo", "rec": "Disabled", "state": "Stopped",
                    "risk": "Low", "why": "Store-demo mode service; not useful at home."},
    "touch_keyboard": {"names": ("TabletInputService",), "label": "Touch Keyboard and Handwriting", "rec": "Manual", "state": "Stopped",
                       "risk": "Low", "why": "Keep Manual if you use a touchscreen; Disable otherwise."},
    "wer": {"names": ("WerSvc",), "label": "Windows Error Reporting", "rec": "Manual", "state": "Stopped",
            "risk": "Medium", "why": "Reduces error-reporting uploads; crash dumps from apps still work."},
    "insider": {"names": ("wisvc",), "label": "Windows Insider Service", "rec": "Disabled", "state": "Stopped",
                "risk": "Low", "why": "Only needed for Insider preview builds."},
    "wmp_network": {"names": ("WMPNetworkSvc",), "label": "Windows Media Player Network Sharing", "rec": "Disabled", "state": "Stopped",
                    "risk": "Low", "why": "Shares your library on the network; disable if unused."},
    "xbox_accessory": {"names": ("XboxGipSvc",), "label": "Xbox Accessory Management", "rec": "Manual", "state": "Stopped",
                       "risk": "Medium", "why": "Keep Manual if you use an Xbox controller; Disable otherwise."},
    "diagtrack": {"names": ("DiagTrack",), "label": "Connected User Experiences and Telemetry", "rec": "Disabled", "state": "Stopped",
                  "risk": "High", "why": "Main Windows telemetry service. Disabling reduces diagnostics data; some cloud features stop working."},
    "wap_push": {"names": ("dmwappushservice",), "label": "WAP Push Message Routing (extra telemetry)", "rec": "Disabled", "state": "Stopped",
                 "risk": "Low", "why": "Carriers use this for WAP push messages; rarely needed on a PC."},
}


def _service_state(names: tuple[str, ...]) -> tuple[str, str, str]:
    for name in names:
        code, out = _run(["sc", "query", name])
        if code != 0:
            continue
        match = re.search(r"STATE\s*:\s*\d+\s+([A-Za-z]+)", out)
        state = match.group(1).capitalize() if match else "Unknown"
        start = _reg_value(
            rf"HKLM\SYSTEM\CurrentControlSet\Services\{name}", "Start", "Unknown"
        )
        return name, state, START_TYPES.get(start, start)
    return names[0], "Not found", "—"


def _service_action(key: str, value: str) -> tuple[bool, str]:
    service = SERVICES.get(key)
    if service is None or value not in ("start", "stop", "disable", "manual", "auto"):
        return False, "Unknown service or action."
    name, _, _ = _service_state(service["names"])
    commands = {
        "start": ["sc", "start", name],
        "stop": ["sc", "stop", name],
        "disable": ["sc", "config", name, "start=", "disabled"],
        "manual": ["sc", "config", name, "start=", "demand"],
        "auto": ["sc", "config", name, "start=", "auto"],
    }
    code, out = _run(commands[value], timeout=25)
    _clear_cache()
    detail = out.strip().splitlines()
    tail = detail[0] if detail else "no output"
    return code == 0, f"{name}: {value} {'succeeded' if code == 0 else 'failed'} — {tail[:160]}"


# --- library checks --------------------------------------------------------------

DOTNET_FRAMEWORK = r"HKLM\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full"
VC_KEYS = (
    ("vc_2015_2022_x64", "Visual C++ 2015-2022 (x64)", r"HKLM\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64", ("Visual C++ 2015-2022", "x64")),
    ("vc_2015_2022_x86", "Visual C++ 2015-2022 (x86)", r"HKLM\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X86", ("Visual C++ 2015-2022", "x86")),
    ("vc_2013_x64", "Visual C++ 2013 (x64)", r"HKLM\SOFTWARE\Microsoft\VisualStudio\12.0\VC\Runtimes\X64", ("Visual C++ 2013", "x64")),
    ("vc_2012_x64", "Visual C++ 2012 (x64)", r"HKLM\SOFTWARE\Microsoft\VisualStudio\11.0\VC\Runtimes\X64", ("Visual C++ 2012", "x64")),
    ("vc_2010_x64", "Visual C++ 2010 (x64)", r"HKLM\SOFTWARE\Microsoft\VisualStudio\10.0\VC\Runtimes\X64", ("Visual C++ 2010", "x64")),
)

# winget package IDs verified against the local winget source. Only these
# constants are ever passed to winget; a request supplies just a registry key.
LIBRARY_PACKAGES = {
    "dotnet_runtime": "Microsoft.DotNet.Runtime.8",
    "dotnet_framework": "Microsoft.DotNet.Framework.Runtime",
    "vc_2015_2022_x64": "Microsoft.VCRedist.2015+.x64",
    "vc_2015_2022_x86": "Microsoft.VCRedist.2015+.x86",
    "vc_2013_x64": "Microsoft.VCRedist.2013.x64",
    "vc_2012_x64": "Microsoft.VCRedist.2012.x64",
    "vc_2010_x64": "Microsoft.VCRedist.2010.x64",
}


def _winget_command(package: str) -> str:
    return (
        f"winget install --id {package} -e "
        "--accept-source-agreements --accept-package-agreements"
    )


def _install_library(key: str) -> tuple[bool, str]:
    package = LIBRARY_PACKAGES.get(key)
    if package is None:
        return False, "Unknown library."
    if shutil.which("winget") is None:
        return False, "winget is not on PATH; use the copied terminal command instead."
    try:
        subprocess.Popen(
            ["winget", "install", "--id", package, "-e",
             "--accept-source-agreements", "--accept-package-agreements"],
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            close_fds=True,
        )
    except OSError as exc:
        return False, f"Could not start winget: {exc}"
    return True, f"Started winget install of {package} in a new console."


def _vc_uninstall_installed(needle: str, arch: str) -> bool:
    """Older redistributables register only under Uninstall, not VC\\Runtimes."""
    roots = (
        r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"HKLM\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    for root in roots:
        code, out = _run(["reg", "query", root, "/s", "/f", needle, "/d"], timeout=15)
        if code != 0:
            continue
        for line in out.splitlines():
            lowered = line.lower()
            if (
                needle.lower() in lowered
                and arch.lower() in lowered
                and "redistributable" in lowered
            ):
                return True
    return False


def _libraries() -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    code, out = _run(["dotnet", "--list-runtimes"], timeout=10)
    if code == 0 and out.strip():
        versions = sorted({match.group(1) for match in re.finditer(r"[\w.]+\s+(\d+\.\d+)", out)})
        rows.append(("dotnet_runtime", ".NET runtime", "Installed", ", ".join(versions) or "runtimes reported"))
    else:
        rows.append(("dotnet_runtime", ".NET runtime", "Not detected", "Install a current .NET runtime if a game requires it."))
    release = _reg_value(DOTNET_FRAMEWORK, "Release", "")
    if release.isdigit():
        level = "4.8 or newer" if int(release) >= 528040 else "older than 4.8"
        rows.append(("dotnet_framework", ".NET Framework 4.x", "Installed", f"Release {release} ({level})"))
    else:
        rows.append(("dotnet_framework", ".NET Framework 4.x", "Not detected", "Many older games need 4.8."))
    for key, label, path, (needle, arch) in VC_KEYS:
        # 32-bit redistributables register under WOW6432Node on 64-bit Windows.
        mirrored = path.replace(
            "HKLM\\SOFTWARE\\", "HKLM\\SOFTWARE\\WOW6432Node\\", 1
        )
        installed = any(
            _reg_value(candidate, "Installed", "0") == "1"
            for candidate in (path, mirrored)
        )
        # VC++ 2010 (and some other older packages) only appear in Uninstall.
        if not installed:
            installed = _vc_uninstall_installed(needle, arch)
        rows.append((key, label, "Installed" if installed else "Not found", path))
    return rows


# Which parts of the host each tweak or service can influence. Kept next to the
# rendering code so the operation registries stay focused on commands.
AFFECT_KINDS = {
    "CPU": "info", "RAM": "info", "GPU": "info",
    "Storage": "warning", "Network": "warning", "Security": "warning",
}
AFFECTS: dict[str, tuple[str, ...]] = {
    "block_driver_replacement": ("GPU", "Security"),
    "enhance_pointer_precision": ("CPU",),
    "game_mode": ("CPU", "RAM"),
    "hags": ("GPU", "RAM"),
    "memory_integrity": ("CPU", "Security"),
    "game_bar_recording": ("GPU", "CPU", "Storage"),
    "nagle": ("Network",),
    "foreground_priority": ("CPU",),
    "hibernation": ("Storage", "RAM"),
    "mmcss_network": ("Network", "CPU"),
    "windowed_optimizations": ("GPU", "CPU"),
    "pcie_link_state": ("GPU",),
    "storage_sense": ("Storage",),
    "transparency": ("GPU", "CPU"),
    "usb_selective_suspend": ("Storage",),
    "power_plan": ("CPU", "GPU", "RAM"),
    "telemetry_level": ("Network", "Security"),
    "activity_history": ("Storage", "Security"),
    "advertising_id": ("Security",),
}
SERVICE_AFFECTS: dict[str, tuple[str, ...]] = {
    "sysmain": ("Storage", "RAM", "CPU"),
    "wsearch": ("Storage", "CPU", "RAM"),
    "xblauth": ("Network", "Security"),
    "xblgamesave": ("Network", "Storage"),
    "xblnetwork": ("Network",),
    "data_usage": ("Network",),
    "delivery_optimization": ("Network", "Storage"),
    "maps_broker": ("Storage", "Network"),
    "fax": ("Security",),
    "geolocation": ("Network", "Security"),
    "phone_link": ("Network", "Security"),
    "print_spooler": ("Security", "Storage"),
    "pca": ("CPU", "Security"),
    "remote_registry": ("Security",),
    "retail_demo": ("Security",),
    "touch_keyboard": ("CPU",),
    "wer": ("Network", "Security"),
    "insider": ("Network", "Security"),
    "wmp_network": ("Network", "Storage"),
    "xbox_accessory": ("CPU",),
    "diagtrack": ("Network", "Security", "CPU"),
    "wap_push": ("Network", "Security"),
}


def _affects_badges(key: str, mapping: dict[str, tuple[str, ...]]) -> str:
    return "".join(
        _badge(area, AFFECT_KINDS.get(area, "ghost"))
        for area in mapping.get(key, ())
    )


# --- rendering ------------------------------------------------------------------

def _badge(text: str, kind: str) -> str:
    return f'<span class="badge badge-soft badge-{kind} badge-sm">{_esc(text)}</span>'


_RISK_TIPS = {
    "Low": "Low risk: mostly cosmetic or easily reversed; little chance of disrupting the host.",
    "Medium": "Medium risk: may change performance or features and can need a restart.",
    "High": "High risk: reduces security or can break features; only apply if you accept the trade-off.",
}


def _risk_badge(level: str, detail: str = "") -> str:
    kind = {"Low": "success", "Medium": "warning", "High": "error"}.get(level, "ghost")
    tip = _RISK_TIPS.get(level, "Impact level of this change.")
    if detail:
        tip = f"{tip} {detail}"
    return (
        f'<span class="badge badge-soft badge-{kind} badge-sm" title="{_esc(tip)}">'
        f'{_esc(level + " risk")}</span>'
    )


def _risk_legend() -> str:
    return (
        '<div class="alert alert-ghost mb-4 text-xs">'
        '<span><strong>Risk</strong> means how disruptive a change can be: '
        '<strong>Low</strong> = cosmetic or easily reversed, '
        '<strong>Medium</strong> = may change features or need a restart, '
        '<strong>High</strong> = reduces security or can break features. '
        '<strong>Affects</strong> badges show which parts of the host the change touches.</span>'
        '</div>'
    )


def _link(path: str, label: str, *, action: str, key: str = "", value: str = "", style: str = "btn-sm") -> str:
    params = [f"action={action}"]
    if key:
        params.append("key=" + key)
    if value:
        params.append("value=" + value)
    return (
        f'<a class="btn {style}" href="{path}?{"&amp;".join(params)}">'
        f'{_esc(label)}</a>'
    )


def _copy_button(command: str) -> str:
    """Copy a terminal command to the clipboard without sending it over HTTP."""
    return (
        f'<button type="button" class="btn btn-xs" onclick="wgtCopy(this)" '
        f'data-cmd="{_esc(command)}">Copy</button>'
    )


# Injected once by the tweak page; data-cmd is HTML-escaped by _copy_button.
_COPY_SCRIPT = """
<script>
if (!window.wgtCopy) {
  window.wgtCopy = function (button) {
    var text = button.getAttribute('data-cmd') || '';
    function done() {
      button.textContent = 'Copied';
      setTimeout(function () { button.textContent = 'Copy'; }, 1200);
    }
    function fallback() {
      var area = document.createElement('textarea');
      area.value = text;
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      try { document.execCommand('copy'); done(); }
      catch (e) { button.textContent = 'Select text'; }
      document.body.removeChild(area);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  };
}
</script>
"""


def _tweak_state(current: str, tweak: dict[str, Any]) -> tuple[str, str]:
    if current == tweak["on_value"]:
        return "Recommended", "success"
    if current == tweak["off_value"]:
        return "Default", "neutral"
    return "Custom / unknown", "warning"


def _tweak_card(key: str, tweak: dict[str, Any]) -> str:
    current = str(tweak["read"]()) if host.IS_WINDOWS else "Unavailable"
    state_label, state_kind = _tweak_state(current, tweak)
    current_value = _explain(key, current)
    recommended_value = _explain(key, tweak["on_value"])
    default_value = _explain(key, tweak["off_value"])
    current_tip = (
        f"Current = the value set on this host right now ({state_label.lower()}). "
        f"Value: {current_value}."
    )
    recommended_tip = (
        "Recommended = the gaming-oriented value Apply recommended sets. "
        f"Value: {recommended_value}."
    )
    restart = _badge("Restart needed", "info") if tweak.get("restart") else ""
    restart_tip = " Restart Windows to finish." if restart else ""
    note = (
        f'<p class="text-xs text-base-content/60">{_esc(tweak["note"])}</p>'
        if tweak.get("note") else ""
    )
    return f"""      <section class="card card-border bg-base-100">
        <div class="card-body gap-2">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h3 class="card-title text-base">{_esc(tweak['name'])}</h3>
            <div class="flex flex-wrap items-center justify-end gap-2">
              <span data-role="state" data-tweak-key="{_esc(key)}"
                    class="badge badge-soft badge-{state_kind} badge-sm"
                    title="{_esc(current_tip)}">Current: <span data-role="current">{_esc(current_value)}</span></span>
              <span class="badge badge-soft badge-success badge-sm"
                    title="{_esc(recommended_tip)}">Recommended: {_esc(recommended_value)}</span>
              {restart}
            </div>
          </div>
          <div class="flex flex-wrap items-center justify-between gap-2">
            {_risk_badge(tweak['risk'], tweak['risk_detail'])}
            <div class="flex flex-wrap items-center justify-end gap-1">
              {_affects_badges(key, AFFECTS)}
            </div>
          </div>
          <div>
            <p class="text-sm text-base-content/70">{_esc(tweak['detail'])}</p>
            {note}
          </div>
          <div class="card-actions flex flex-wrap justify-end gap-2">
            <button type="button" class="btn btn-sm btn-primary" data-tweak-action
                    data-key="{_esc(key)}" data-value="on"
                    title="Apply the recommended value: {_esc(recommended_value)}{_esc(restart_tip)}">Apply recommended</button>
            <button type="button" class="btn btn-sm" data-tweak-action
                    data-key="{_esc(key)}" data-value="off"
                    title="Restore the default value: {_esc(default_value)}">Restore default</button>
          </div>
        </div>
      </section>"""


def _service_rows(keys: list[str], path: str) -> str:
    cards: list[str] = []
    for key in keys:
        service = SERVICES[key]
        if host.IS_WINDOWS:
            _, state, startup = _service_state(service["names"])
        else:
            state, startup = "Unavailable", "—"
        actions = " ".join([
            _link(path, "Stop", action="service", key=key, value="stop", style="btn-xs"),
            _link(path, "Start", action="service", key=key, value="start", style="btn-xs"),
            _link(path, "Disable", action="service", key=key, value="disable", style="btn-xs"),
            _link(path, "Manual", action="service", key=key, value="manual", style="btn-xs"),
            _link(path, "Auto", action="service", key=key, value="auto", style="btn-xs"),
        ])
        cards.append(f"""    <div class="rounded-box border border-base-300 bg-base-100 p-3">
      <div class="flex flex-wrap items-center gap-2 mb-3">
        <strong class="text-sm grow">{_esc(service['label'])}</strong>
        {_badge(state, 'success' if state == 'Running' else 'neutral')}
        {_badge('Startup ' + startup, 'ghost')}
        {_badge('Suggested ' + service['rec'] + ' / ' + service['state'], 'info')}
        {_risk_badge(service['risk'])}
        {_affects_badges(key, SERVICE_AFFECTS)}
      </div>
      <p class="text-xs text-base-content/60">{_esc(service['why'])}</p>
      <div class="mt-1 flex flex-wrap gap-1">{actions}</div>
    </div>""")
    return "\n".join(cards)


# --- page composition ------------------------------------------------------------

_TWEAK_SCRIPT = """
<script>
(function () {
  var api = '/api/gaming-tweaks/apply';
  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-tweak-action]');
    if (!button) return;
    var key = button.getAttribute('data-key');
    var value = button.getAttribute('data-value');
    var card = button.closest('section');
    var buttons = card ? card.querySelectorAll('[data-tweak-action]') : [];
    Array.prototype.forEach.call(buttons, function (item) { item.disabled = true; });
    fetch(api + '?action=tweak&key=' + encodeURIComponent(key)
          + '&value=' + encodeURIComponent(value), { cache: 'no-store' })
      .then(function (response) {
        if (!response.ok) throw new Error('HTTP ' + response.status);
        return response.json();
      })
      .then(function (data) {
        if (card && typeof data.current === 'string') {
          var current = card.querySelector('[data-role="current"]');
          if (current) current.textContent = data.current;
          var state = card.querySelector('[data-role="state"]');
          if (state) {
            state.className = 'badge badge-soft badge-' + data.state_kind + ' badge-sm';
            state.setAttribute('title', 'Current value on this host: ' + data.current
                               + ' (' + data.state + ').');
          }
        }
        var message = data.message || (data.ok ? 'Applied.' : 'The tweak was not applied.');
        if (window.zbcToast) window.zbcToast(message, !!data.ok);
        else if (!data.ok) alert(message);
      })
      .catch(function (error) {
        var text = 'Tweak request failed: ' + (error && error.message ? error.message : 'network error');
        if (window.zbcToast) window.zbcToast(text, false);
        else alert(text);
      })
      .finally(function () {
        Array.prototype.forEach.call(buttons, function (item) { item.disabled = false; });
      });
  });
})();
</script>
"""


def _handle_actions(query: dict[str, list[str]] | None) -> str:
    """Process any explicit action, returning a flash notice for the page."""
    action = _q(query, "action")
    if not action:
        return ""
    if not host.IS_WINDOWS:
        return _notice(False, "Windows-only plugin: no changes were made on this host.")
    if action == "tweak":
        return _notice(*_tweak_action(_q(query, "key"), _q(query, "value")))
    if action == "service":
        return _notice(*_service_action(_q(query, "key"), _q(query, "value")))
    if action == "install_lib":
        return _notice(*_install_library(_q(query, "key")))
    return _notice(False, "Unknown action.")


def _page_header(title: str, subtitle: str, path: str, notice: str) -> str:
    platform_note = (
        ""
        if host.IS_WINDOWS else
        _notice(False, f"This plugin is Windows-only. The current host is "
                       f"{host.display_name()}; values below are unavailable and actions are disabled.")
    )
    admin_note = (
        ""
        if _is_admin() or not host.IS_WINDOWS else
        '<div class="alert alert-info mb-4"><span>Run the control panel as Administrator '
        'to change HKLM keys, services and power settings. HKCU tweaks may work without it.</span></div>'
    )
    return f"""    {notice}
    {platform_note}
    {admin_note}
    <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h2 class="text-xl font-semibold">{_esc(title)}</h2>
        <p class="text-sm text-base-content/60">{_esc(subtitle)}</p>
      </div>
      <a class="btn btn-sm" href="{path}?refresh=1">Refresh</a>
    </div>"""


def _page_footer() -> str:
    return f"""{_TWEAK_SCRIPT}
{_COPY_SCRIPT}
    <div class="alert alert-warning mt-6">
      <span>These are real Windows settings. Create a restore point first, run as Administrator for
      system-wide changes, and use <strong>Restore default</strong> to undo a tweak.</span>
    </div>
    <p class="mt-2 text-xs text-base-content/60">Collected {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
      · registry locations may differ between Windows builds; verify surprising values in Windows Settings.</p>"""


def _library_cards() -> str:
    have_winget = shutil.which("winget") is not None
    cards: list[str] = []
    for key, name, state, detail in (_libraries() if host.IS_WINDOWS else []):
        package = LIBRARY_PACKAGES.get(key, "")
        actions = ""
        if state != "Installed" and package:
            command = _winget_command(package)
            install = (
                _link(LIBRARIES_PATH, "Install with winget", action="install_lib",
                      key=key, style="btn-xs btn-primary")
                if have_winget else
                '<span class="text-xs text-base-content/50">winget not on PATH</span>'
            )
            actions = (
                '<div class="mt-1 flex flex-wrap items-center gap-2">'
                f'<code class="rounded-box border border-base-300 bg-base-200/50 px-2 py-1 text-xs">{_esc(command)}</code>'
                f'{_copy_button(command)}{install}</div>'
            )
        cards.append(f"""    <div class="rounded-box border border-base-300 bg-base-100 p-3">
      <div class="flex flex-wrap items-center gap-2 mb-3">
        <strong class="text-sm grow">{_esc(name)}</strong>
        {_badge(state, 'success' if state == 'Installed' else 'warning')}
      </div>
      <p class="text-xs text-base-content/60">{_esc(detail)}</p>
      {actions}
    </div>""")
    return "\n".join(cards) or (
        '<div class="rounded-box border border-base-300 bg-base-100 p-3">'
        'Unavailable on this host.</div>'
    )


def _overview_card() -> str:
    info = _info()
    cpu = f"{info.get('cpu_name')} — {info.get('cpu_cores')} cores / {info.get('cpu_threads')} threads"
    used_ram = max(0, int(float(info.get("ram_total") or 0)) - int(float(info.get("ram_free") or 0)))
    ram = f"{_human_size(used_ram)} used of {_human_size(info.get('ram_total'))}"
    gpu = (
        f"{info.get('gpu_name')} · driver {info.get('gpu_driver')} · "
        f"VRAM {_vram_label(info.get('gpu_vram'))}"
    )
    disks = "<br>".join(
        f"{_esc(item.get('name'))}: "
        f"{_esc(_human_size(float(item.get('free') or 0)))} free of "
        f"{_esc(_human_size(item.get('size')))}"
        for item in info.get("disks", [])
    )
    rebar = str(info.get("rebar") or "Unknown")
    rebar_kind = (
        "success" if rebar.lower().startswith("enabled") else
        "warning" if "disabled" in rebar.lower() else "ghost"
    )
    links = [
        (SETTINGS_PATH, "Settings", "Current values, recommendations and risks."),
        (LIBRARIES_PATH, "Libraries", ".NET and Visual C++ runtime checks."),
        (SERVICES_PATH, "Services", "State, startup and suggested changes."),
        (TELEMETRY_PATH, "Telemetry", "Diagnostic data and related services."),
    ]
    quick = "\n".join(
        f'<a class="rounded-box border border-base-300 bg-base-100 p-3 hover:bg-base-200" '
        f'href="{path}"><strong class="text-sm">{_esc(label)}</strong><br>'
        f'<span class="text-xs text-base-content/60">{_esc(detail)}</span></a>'
        for path, label, detail in links
    )
    return f"""    <section class="card card-border bg-base-100">
      <div class="card-body gap-3">
        <h3 class="card-title text-base">Host information</h3>
        <dl class="grid gap-x-4 gap-y-1 text-sm sm:grid-cols-2">
          <dt class="text-base-content/60">OS</dt><dd>{_esc(info.get('os_name'))} (build {_esc(info.get('os_build'))})</dd>
          <dt class="text-base-content/60">CPU</dt><dd>{_esc(cpu)}</dd>
          <dt class="text-base-content/60">RAM</dt><dd>{_esc(ram)}</dd>
          <dt class="text-base-content/60">GPU</dt><dd>{_esc(gpu)}</dd>
          <dt class="text-base-content/60">Storage</dt><dd>{disks}</dd>
          <dt class="text-base-content/60">Power plan</dt><dd>{_esc(info.get('power_plan'))}</dd>
          <dt class="text-base-content/60">Resizable BAR</dt>
          <dd>{_badge(rebar.split(' (', 1)[0], rebar_kind)} {_esc(rebar)}</dd>
        </dl>
      </div>
    </section>

    <h3 class="mt-6 mb-2 text-lg font-semibold">Sections</h3>
    <div class="grid gap-2 sm:grid-cols-2">
{quick}
    </div>"""


# --- handlers called by the core web app ----------------------------------------

def render_overview(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    notice = _handle_actions(query)
    content = (
        _page_header(
            "Win11GamingToolkit · Overview",
            "Host information and links to each section. Nothing is applied until you press a button.",
            OVERVIEW_PATH, notice,
        )
        + "\n" + _overview_card() + "\n" + _page_footer()
    )
    return {"{{OVERVIEW}}": content}


def render_settings(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    notice = _handle_actions(query)
    cards = "\n".join(
        _tweak_card(key, tweak) for key, tweak in TWEAKS.items()
        if tweak["group"] == "Settings"
    )
    content = (
        _page_header(
            "Tweak settings",
            "Current, recommended and default values with the risk of each change.",
            SETTINGS_PATH, notice,
        )
        + "\n" + _risk_legend()
        + f'\n    <div class="grid gap-3">\n{cards}\n    </div>\n' + _page_footer()
    )
    return {"{{SETTINGS}}": content}


def render_libraries(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    notice = _handle_actions(query)
    content = (
        _page_header(
            "Libraries",
            "Runtimes detected on this host; install missing ones with winget or copy the command.",
            LIBRARIES_PATH, notice,
        )
        + f'\n    <div class="grid gap-2">\n{_library_cards()}\n    </div>\n'
        + '<p class="mt-1 text-xs text-base-content/60">Copy runs the same winget command yourself; '
          'winget installs open in their own console.</p>\n'
        + _page_footer()
    )
    return {"{{LIBRARIES}}": content}


def render_services(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    notice = _handle_actions(query)
    keys = [key for key in SERVICES if key not in ("diagtrack", "wap_push")]
    content = (
        _page_header(
            "Services",
            "State, startup type and suggested changes. Keep anything you actually use.",
            SERVICES_PATH, notice,
        )
        + "\n" + _risk_legend()
        + f'\n    <div class="grid gap-2">\n{_service_rows(keys, SERVICES_PATH)}\n    </div>\n'
        + '<p class="mt-1 text-xs text-base-content/60">Recommended state / startup is a starting point, '
          'not a universal rule — keep anything you actually use.</p>\n'
        + _page_footer()
    )
    return {"{{SERVICES}}": content}


def render_telemetry(query: dict[str, list[str]] | None = None) -> dict[str, str]:
    notice = _handle_actions(query)
    keys = [key for key in SERVICES if key in ("diagtrack", "wap_push")]
    cards = "\n".join(
        _tweak_card(key, tweak) for key, tweak in TWEAKS.items()
        if tweak["group"] == "Telemetry"
    )
    content = (
        _page_header(
            "Telemetry",
            "Telemetry services, diagnostic data level, activity history and advertising ID.",
            TELEMETRY_PATH, notice,
        )
        + "\n" + _risk_legend()
        + f'\n    <div class="grid gap-2">\n{_service_rows(keys, TELEMETRY_PATH)}\n    </div>\n'
        + f'\n    <div class="grid gap-3 mt-4">\n{cards}\n    </div>\n'
        + _page_footer()
    )
    return {"{{TELEMETRY}}": content}


def api_apply(query: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """JSON endpoint used by the tweak buttons; returns fresh values for the card."""
    key, value = _q(query, "key"), _q(query, "value")
    if not host.IS_WINDOWS:
        return {"ok": False, "message": "Windows-only plugin: no changes were made."}
    ok, message = _tweak_action(key, value)
    tweak = TWEAKS.get(key)
    if tweak is None:
        return {"ok": False, "message": message or "Unknown tweak."}
    current = str(tweak["read"]())
    label, kind = _tweak_state(current, tweak)
    return {
        "ok": ok,
        "message": message,
        "key": key,
        "current": _explain(key, current),
        "state": label,
        "state_kind": kind,
    }
