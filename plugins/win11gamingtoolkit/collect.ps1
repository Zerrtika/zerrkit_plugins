param([Parameter(Mandatory = $true)][int]$ProcessId)

# One JSON object on stdout with per-process CPU/RAM/GPU and CPU temperature.
# Only the numeric PID is passed in (validated by pages.py); nothing here is
# built from HTTP input. Missing counters return null rather than failing the
# whole sample.

function Get-Sample {
    $proc = Get-Process -Id $ProcessId -ErrorAction Stop
    $cores = [Math]::Max(1, [int]$env:NUMBER_OF_PROCESSORS)

    # CPU% and CPU time over a short window (TotalProcessorTime covers all threads).
    $cpu1 = [double]$proc.TotalProcessorTime.TotalMilliseconds
    $watch = [Diagnostics.Stopwatch]::StartNew()
    Start-Sleep -Milliseconds 400
    $proc.Refresh()
    $cpu2 = [double]$proc.TotalProcessorTime.TotalMilliseconds
    $elapsed = [Math]::Max(1.0, $watch.Elapsed.TotalMilliseconds)
    $cpuMs = [Math]::Max(0.0, $cpu2 - $cpu1)
    $cpuPercent = [Math]::Min(100.0, [Math]::Max(0.0, ($cpuMs / ($elapsed * $cores)) * 100.0))

    # RAM share of total physical memory.
    $workingSet = [double]$proc.WorkingSet64
    $totalBytes = 0.0
    try {
        $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
        $totalBytes = [double]$os.TotalVisibleMemorySize * 1024
    } catch {
        $totalBytes = 0.0
    }
    $memPercent = 0.0
    if ($totalBytes -gt 0) {
        $memPercent = [Math]::Min(100.0, $workingSet / $totalBytes * 100.0)
    }

    # GPU engines belonging to this PID (instance names include pid_<PID>).
    # The WMI perf class returns the same data as Get-Counter's wildcard query
    # but in about a second; Get-Counter took 4-12 s on some hosts and stalled
    # the whole collector, leaving CPU/RAM readings empty as well.
    $gpuPercent = $null
    try {
        $engines = @(Get-CimInstance -ClassName Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -ErrorAction Stop |
            Where-Object { $_.Name -match "pid_${ProcessId}(?!\d)" })
        if ($engines.Count -gt 0) {
            $sum = ($engines | Measure-Object -Property UtilizationPercentage -Sum).Sum
            $gpuPercent = [Math]::Min(100.0, [Math]::Max(0.0, [double]$sum))
        }
    } catch {
        $gpuPercent = $null
    }

    # ACPI thermal zones report tenths of a Kelvin; no sensor -> null.
    $cpuTemp = $null
    try {
        $zones = @(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction Stop |
            ForEach-Object { [double]$_.CurrentTemperature } |
            Where-Object { $_ -gt 2000 -and $_ -lt 5000 })
        if ($zones.Count -gt 0) {
            $average = ($zones | Measure-Object -Average).Average
            $cpuTemp = [Math]::Round(($average / 10.0) - 273.15, 1)
        }
    } catch {
        $cpuTemp = $null
    }

    $gpuValue = $null
    if ($null -ne $gpuPercent) { $gpuValue = [Math]::Round($gpuPercent, 1) }

    [pscustomobject]@{
        cpu_percent    = [Math]::Round($cpuPercent, 1)
        cpu_ms         = [Math]::Round($cpuMs, 1)
        memory_percent = [Math]::Round($memPercent, 1)
        memory_mb      = [Math]::Round($workingSet / 1MB, 1)
        gpu_percent    = $gpuValue
        cpu_temp_c     = $cpuTemp
        error          = $null
    } | ConvertTo-Json -Compress
}

try {
    Get-Sample
} catch {
    $message = $_.Exception.Message
    if ($message.Length -gt 200) { $message = $message.Substring(0, 200) }
    [pscustomobject]@{
        cpu_percent    = $null
        cpu_ms         = $null
        memory_percent = $null
        memory_mb      = $null
        gpu_percent    = $null
        cpu_temp_c     = $null
        error          = $message
    } | ConvertTo-Json -Compress
}
