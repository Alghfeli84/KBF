"""Windows health checks and the fixed set of system-level repairs the agents may run."""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import psutil

IS_WIN = os.name == "nt"


def _ps(script: str, timeout: int = 900) -> str:
    if not IS_WIN:
        return "(Windows only)"
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                           capture_output=True, text=True, timeout=timeout)
        return (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip() or "(no output)"
    except subprocess.TimeoutExpired:
        return "timed out"
    except OSError as e:
        return f"failed: {e}"


def _run(cmd: list[str], timeout: int = 120) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip() or "ok"
    except (OSError, subprocess.SubprocessError) as e:
        return f"failed: {e}"


# ---------- checks ----------

def internet_ok(hosts: list[str]) -> bool:
    for h in hosts:
        cmd = ["ping", "-n" if IS_WIN else "-c", "1", "-w" if IS_WIN else "-W", "2000" if IS_WIN else "2", h]
        try:
            if subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def resources() -> dict:
    sys_drive = os.environ.get("SystemDrive", "C:") + "\\" if IS_WIN else "/"
    du = shutil.disk_usage(sys_drive)
    return {
        "cpu_percent": psutil.cpu_percent(interval=1),
        "ram_percent": psutil.virtual_memory().percent,
        "disk_free_gb": round(du.free / 1024**3, 1),
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
    }


def top_processes(n: int = 8) -> str:
    procs = []
    for p in psutil.process_iter(["name", "memory_info", "cpu_percent"]):
        try:
            procs.append((p.info["memory_info"].rss if p.info["memory_info"] else 0, p.info["name"]))
        except (psutil.Error, TypeError):
            continue
    procs.sort(reverse=True)
    return "\n".join(f"{name}: {rss // 1024**2} MB" for rss, name in procs[:n])


def system_profile() -> str:
    """Facts about this PC that the improvement research needs (no personal data)."""
    r = resources()
    parts = [
        f"OS: {platform.platform()}",
        f"CPU: {platform.processor()} ({psutil.cpu_count()} threads)",
        f"RAM: {round(psutil.virtual_memory().total / 1024**3, 1)} GB, in use {r['ram_percent']}%",
        f"System disk free: {r['disk_free_gb']} GB",
        f"Uptime: {r['uptime_hours']} h",
    ]
    if IS_WIN:
        parts.append("Power plan: " + _run(["powercfg", "/getactivescheme"]))
        parts.append("Startup items: " + _ps(
            "(Get-CimInstance Win32_StartupCommand | Select-Object -ExpandProperty Name) -join ', '", 60))
    parts.append("Biggest processes:\n" + top_processes())
    return "\n".join(parts)


def pending_windows_updates() -> list[str]:
    out = _ps("$s=New-Object -ComObject Microsoft.Update.Session;"
              "$r=$s.CreateUpdateSearcher().Search(\"IsInstalled=0 and IsHidden=0 and Type='Software'\");"
              "$r.Updates | ForEach-Object { $_.Title }", 600)
    if out in ("(Windows only)", "(no output)") or out.startswith(("failed", "timed out")):
        return [] if out != "timed out" else ["(update search timed out)"]
    return [line for line in out.splitlines() if line.strip()]


# ---------- repairs (each returns a short text result) ----------

def flush_dns() -> str:
    return _run(["ipconfig", "/flushdns"]) if IS_WIN else "(Windows only)"


def reset_network_adapters() -> str:
    """Disable and re-enable physical adapters that are up; brings a stuck connection back."""
    return _ps("Get-NetAdapter -Physical | Where-Object Status -eq 'Up' | "
               "ForEach-Object { Restart-NetAdapter -Name $_.Name -Confirm:$false; \"restarted $($_.Name)\" }", 120)


def clear_temp_files() -> str:
    freed = 0
    roots = {Path(tempfile.gettempdir())}
    if IS_WIN:
        roots.add(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Temp")
    cutoff = time.time() - 2 * 86400  # only files older than 2 days
    for root in roots:
        for f in root.rglob("*"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    size = f.stat().st_size
                    f.unlink()
                    freed += size
            except OSError:
                continue
    return f"freed {freed // 1024**2} MB of old temp files"


def set_power_high_performance() -> str:
    if not IS_WIN:
        return "(Windows only)"
    # SCHEME_MIN is the built-in High performance plan.
    return _run(["powercfg", "/setactive", "SCHEME_MIN"])


def disable_sleep_and_hibernate() -> str:
    if not IS_WIN:
        return "(Windows only)"
    out = [_run(["powercfg", "/change", f"{k}", "0"]) for k in
           ("standby-timeout-ac", "hibernate-timeout-ac", "monitor-timeout-ac")]
    out.append(_run(["powercfg", "/hibernate", "off"]))
    return "; ".join(out)


def create_restore_point(description: str = "KBF agent") -> str:
    return _ps(f"Checkpoint-Computer -Description '{description}' -RestorePointType MODIFY_SETTINGS; 'restore point requested'", 300)


def install_windows_updates() -> str:
    return _ps(
        "$s=New-Object -ComObject Microsoft.Update.Session;"
        "$r=$s.CreateUpdateSearcher().Search(\"IsInstalled=0 and IsHidden=0 and Type='Software'\");"
        "if($r.Updates.Count -eq 0){'no updates';exit};"
        "$c=New-Object -ComObject Microsoft.Update.UpdateColl;"
        "foreach($u in $r.Updates){ if(-not $u.EulaAccepted){$u.AcceptEula()}; [void]$c.Add($u) };"
        "$d=$s.CreateUpdateDownloader();$d.Updates=$c;[void]$d.Download();"
        "$i=$s.CreateUpdateInstaller();$i.Updates=$c;$res=$i.Install();"
        "\"installed $($c.Count) updates, result=$($res.ResultCode), reboot_required=$($res.RebootRequired)\"",
        3600)


def reboot(delay_s: int = 60) -> str:
    if not IS_WIN:
        return "(Windows only)"
    return _run(["shutdown", "/r", "/t", str(delay_s), "/c", "KBF agent restart"])


def run_sfc_scan() -> str:
    """Windows' own system-file checker; repairs damaged Windows files. Takes a while."""
    return _ps("sfc /scannow | Select-Object -Last 5", 3600)


# ---------- other programs (e.g. the bridge) ----------

def program_running(exe: str) -> bool:
    target = os.path.normcase(exe)
    for p in psutil.process_iter(["exe"]):
        if os.path.normcase(p.info.get("exe") or "") == target:
            return True
    return False


def start_program(exe: str, args: str = "") -> str:
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if IS_WIN else 0
    try:
        subprocess.Popen([exe, *args.split()] if args else [exe], cwd=str(Path(exe).parent),
                         creationflags=flags, close_fds=True)
    except OSError as e:
        return f"failed to start {exe}: {e}"
    time.sleep(5)
    return f"started {Path(exe).name}" if program_running(exe) else f"{Path(exe).name} did not stay running"


def stop_program(exe: str) -> str:
    target = os.path.normcase(exe)
    n = 0
    for p in psutil.process_iter(["exe"]):
        if os.path.normcase(p.info.get("exe") or "") == target:
            p.terminate()
            n += 1
    return f"stopped {n} process(es)"
