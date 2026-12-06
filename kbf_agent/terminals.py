"""Find every MetaTrader 4 / 5 terminal on this PC, read its logs, start and stop it."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psutil

TERMINAL_EXES = {"terminal64.exe": "MT5", "terminal.exe": "MT4"}

# Log lines that mean the terminal lost / regained its broker connection.
DISCONNECT_PATTERNS = [
    r"connection to .* lost", r"no connection", r"disconnected", r"connection lost",
    r"authorization .* failed", r"invalid account", r"common error",
]
CONNECT_PATTERNS = [r"authorized on", r"login .*successful", r"connected to", r"login\b.*\bsuccess"]
AUTOTRADING_OFF = [r"automated trading is disabled", r"autotrading disabled", r"automated trading disabled",
                   r"algo trading is disabled", r"trade is disabled"]
EXPERT_ERROR_PATTERNS = [
    r"\berror\b", r"critical", r"array out of range", r"zero divide", r"invalid pointer",
    r"cannot load", r"removed", r"failed", r"not enough money", r"trade context busy",
    r"stack overflow", r"memory",
]
# Noise that contains "error" but is harmless.
IGNORE_PATTERNS = [r"error 0\b", r"no error", r"errors? 0\b"]


@dataclass
class Terminal:
    id: str
    platform: str  # MT4 / MT5
    exe: str
    args: list[str]
    install_dir: str
    data_dir: str
    name: str = ""
    pid: int | None = None
    extra: dict = field(default_factory=dict)

    @property
    def mql_dir(self) -> Path:
        return Path(self.data_dir) / ("MQL5" if self.platform == "MT5" else "MQL4")

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "pid"}


def _terminal_id(exe: str) -> str:
    return hashlib.sha1(exe.lower().encode()).hexdigest()[:8]


def _read_text_any(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if len(raw) > 3 and raw[1:2] == b"\x00":  # UTF-16LE without BOM
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def find_data_dir(install_dir: str, args: list[str]) -> str:
    """Portable mode keeps data next to the exe; otherwise it is under %APPDATA%\\MetaQuotes\\Terminal\\<hash>."""
    if any(a.lower().startswith("/portable") for a in args):
        return install_dir
    root = Path(os.environ.get("APPDATA", "")) / "MetaQuotes" / "Terminal"
    target = os.path.normcase(os.path.normpath(install_dir))
    if root.is_dir():
        for d in root.iterdir():
            origin = d / "origin.txt"
            if origin.is_file():
                try:
                    if os.path.normcase(os.path.normpath(_read_text_any(origin).strip())) == target:
                        return str(d)
                except OSError:
                    continue
    return install_dir


def discover(state_terminals: dict, extra: list[dict]) -> dict[str, Terminal]:
    """Running terminals + terminals seen before (so a dead one is still known) + configured ones."""
    found: dict[str, Terminal] = {}
    for tid, d in state_terminals.items():
        found[tid] = Terminal(**d)
    for item in extra:
        exe = item["path"]
        tid = _terminal_id(exe)
        args = item.get("args", []) or []
        install = str(Path(exe).parent)
        found[tid] = Terminal(tid, TERMINAL_EXES.get(Path(exe).name.lower(), "MT5"), exe, args,
                              install, item.get("data_dir") or find_data_dir(install, args),
                              name=item.get("name", ""))
    for p in psutil.process_iter(["name", "exe", "cmdline", "pid"]):
        name = (p.info.get("name") or "").lower()
        if name not in TERMINAL_EXES or not p.info.get("exe"):
            continue
        exe = p.info["exe"]
        tid = _terminal_id(exe)
        args = (p.info.get("cmdline") or [])[1:]
        if tid in found:
            found[tid].pid = p.info["pid"]
            if args:
                found[tid].args = args
            continue
        install = str(Path(exe).parent)
        found[tid] = Terminal(tid, TERMINAL_EXES[name], exe, args, install,
                              find_data_dir(install, args), name=Path(install).name, pid=p.info["pid"])
    for t in found.values():
        if not t.name:
            t.name = Path(t.install_dir).name
    return found


def is_running(t: Terminal) -> bool:
    for p in psutil.process_iter(["exe"]):
        if (p.info.get("exe") or "").lower() == t.exe.lower():
            t.pid = p.pid
            return True
    t.pid = None
    return False


def not_responding_pids() -> set[int]:
    """Windows marks hung GUI apps as NOT RESPONDING; tasklist reports that."""
    if os.name != "nt":
        return set()
    try:
        out = subprocess.run(["tasklist", "/FI", "STATUS eq NOT RESPONDING", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    pids = set()
    for line in out.splitlines():
        parts = [x.strip('"') for x in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def start(t: Terminal) -> str:
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([t.exe, *t.args], cwd=t.install_dir, creationflags=flags, close_fds=True)
    for _ in range(30):
        time.sleep(2)
        if is_running(t):
            return f"started {t.platform} '{t.name}' (pid {t.pid})"
    return f"tried to start {t.platform} '{t.name}' but it is not running after 60s"


def stop(t: Terminal, timeout: int = 40) -> str:
    """Ask the terminal to close normally first (it saves its state), force only if it will not."""
    if not is_running(t):
        return "was not running"
    pid = t.pid
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)
    else:
        psutil.Process(pid).terminate()
    try:
        psutil.Process(pid).wait(timeout)
        return "closed normally"
    except psutil.NoSuchProcess:
        return "closed normally"
    except psutil.TimeoutExpired:
        psutil.Process(pid).kill()
        return "did not close in time, forced"


def restart(t: Terminal) -> str:
    return f"stop: {stop(t)}; {start(t)}"


def _latest_log(folder: Path) -> Path | None:
    if not folder.is_dir():
        return None
    logs = sorted(folder.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    return logs[0] if logs else None


def terminal_log(t: Terminal) -> Path | None:
    return _latest_log(Path(t.data_dir) / "logs")


def experts_log(t: Terminal) -> Path | None:
    return _latest_log(t.mql_dir / "Logs")


def tail(path: Path | None, lines: int = 80) -> str:
    if not path or not path.is_file():
        return "(no log file)"
    text = _read_text_any(path)
    return "\n".join(text.splitlines()[-lines:])


def read_new_lines(path: Path | None, offsets: dict) -> list[str]:
    """Return only lines added since the last call (offset per file kept in state)."""
    if not path or not path.is_file():
        return []
    key = str(path)
    text = _read_text_any(path)
    all_lines = text.splitlines()
    # A file seen for the first time is read from its end: old lines were before the agent started.
    start_at = offsets.get(key, len(all_lines))
    if start_at > len(all_lines):  # file rotated / truncated
        start_at = 0
    offsets[key] = len(all_lines)
    return all_lines[start_at:]


def _match(line: str, patterns: list[str]) -> bool:
    low = line.lower()
    return any(re.search(p, low) for p in patterns)


def analyse_lines(lines: list[str]) -> dict:
    """Classify new log lines: last connection event, autotrading off, expert errors."""
    result = {"last_conn": None, "autotrading_off": False, "errors": []}
    for line in lines:
        if _match(line, CONNECT_PATTERNS):
            result["last_conn"] = "connected"
        elif _match(line, DISCONNECT_PATTERNS):
            result["last_conn"] = "disconnected"
        if _match(line, AUTOTRADING_OFF):
            result["autotrading_off"] = True
        if _match(line, EXPERT_ERROR_PATTERNS) and not _match(line, IGNORE_PATTERNS):
            result["errors"].append(line.strip()[:300])
    return result


def now_ts() -> float:
    return time.time()


def fmt_ts(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"
