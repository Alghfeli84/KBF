"""Load the agent's settings from config.yaml; secrets come from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class ProgramSpec:
    name: str
    exe: str
    args: str = ""
    restart_if_dead: bool = True


@dataclass
class Config:
    raw: dict
    base_dir: Path
    node_name: str
    role: str  # "lead" or "follower"
    listen_host: str
    listen_port: int
    peer_url: str | None
    peer_host: str | None
    shared_secret: str
    telegram_token: str
    telegram_chat_id: int | None
    ai_enabled: bool
    ai_model: str
    ai_effort: str
    ai_max_steps: int
    ai_max_incidents_per_hour: int
    extra_terminals: list[dict]
    programs: list[ProgramSpec]
    check_interval: int
    disconnect_grace_min: int
    hung_checks_before_action: int
    disk_min_free_gb: float
    ram_max_percent: float
    cpu_max_percent: float
    internet_hosts: list[str]
    snapshot_dir: Path
    snapshot_keep: int
    snapshot_every_hours: float
    allow_reboot_without_approval: bool
    updates_check_hours: float
    updates_install_only_weekend: bool
    improve_research_days: float
    state_file: Path = field(default=Path("kbf_state.json"))
    config_path: Path = field(default=Path("config.yaml"))
    ai_backend: str = "local"


def _env(name: str | None) -> str:
    return os.environ.get(name, "") if name else ""


def load_config(path: str | Path) -> Config:
    path = Path(path).resolve()
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    node = raw.get("node", {})
    tg = raw.get("telegram", {})
    ai = raw.get("ai", {})
    term = raw.get("terminals", {})
    checks = raw.get("checks", {})
    snaps = raw.get("snapshots", {})
    maint = raw.get("maintenance", {})

    data_dir = Path(raw.get("data_dir", path.parent / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)

    secret = _env(node.get("shared_secret_env", "KBF_SHARED_SECRET"))
    if not secret:
        raise SystemExit(
            "KBF_SHARED_SECRET is not set. Set the same long random value on both PCs "
            "(see README), then start the agent again."
        )

    chat_id = tg.get("chat_id")
    return Config(
        raw=raw,
        base_dir=path.parent,
        node_name=str(node.get("name", os.environ.get("COMPUTERNAME", "PC"))),
        role=str(node.get("role", "lead")).lower(),
        listen_host=str(node.get("listen_host", "0.0.0.0")),
        listen_port=int(node.get("listen_port", 8765)),
        peer_url=(node.get("peer_url") or None),
        peer_host=(node.get("peer_host") or None),
        shared_secret=secret,
        telegram_token=_env(tg.get("bot_token_env", "KBF_TELEGRAM_TOKEN")),
        telegram_chat_id=int(chat_id) if chat_id else None,
        ai_enabled=bool(ai.get("enabled", True)),
        ai_model=str((raw.get("api") or {}).get("model") or ai.get("model", "claude-opus-5-5")),
        ai_effort=str(ai.get("effort", "high")),
        ai_max_steps=int(ai.get("max_steps", 12)),
        ai_max_incidents_per_hour=int(ai.get("max_incidents_per_hour", 6)),
        extra_terminals=list(term.get("extra", []) or []),
        programs=[ProgramSpec(**p) for p in (raw.get("programs") or [])],
        check_interval=int(checks.get("interval_seconds", 60)),
        disconnect_grace_min=int(checks.get("disconnect_grace_minutes", 3)),
        hung_checks_before_action=int(checks.get("hung_checks_before_action", 3)),
        disk_min_free_gb=float(checks.get("disk_min_free_gb", 10)),
        ram_max_percent=float(checks.get("ram_max_percent", 90)),
        cpu_max_percent=float(checks.get("cpu_max_percent", 95)),
        internet_hosts=list(checks.get("internet_hosts", ["1.1.1.1", "8.8.8.8"])),
        snapshot_dir=Path(snaps.get("dir", data_dir / "snapshots")),
        snapshot_keep=int(snaps.get("keep", 10)),
        snapshot_every_hours=float(snaps.get("every_hours", 24)),
        allow_reboot_without_approval=bool(maint.get("allow_reboot_without_approval", False)),
        updates_check_hours=float(maint.get("windows_updates_check_hours", 12)),
        updates_install_only_weekend=bool(maint.get("updates_install_only_weekend", True)),
        improve_research_days=float(maint.get("improve_research_days", 7)),
        state_file=data_dir / "kbf_state.json",
        config_path=path,
        ai_backend=str(ai.get("backend", "local")).lower(),
    )
