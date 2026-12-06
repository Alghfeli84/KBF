"""The only things an agent may do to a PC. The AI picks from this list; it cannot run anything else.

No action here opens, closes or changes a trade.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from . import snapshots, system, terminals

TERMINAL_ARG = {"terminal_id": {"type": "string", "description": "Terminal id from list_terminals"}}


@dataclass
class Action:
    name: str
    description: str
    params: dict
    needs_approval: bool
    changes_pc: bool  # False for read-only look-ups
    fn: Callable[..., str]

    def schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description + (" Needs the owner's approval on Telegram; "
                                               "calling it only sends the request." if self.needs_approval else ""),
            "input_schema": {"type": "object", "properties": self.params,
                             "required": list(self.params), "additionalProperties": False},
        }


class Actions:
    def __init__(self, node):
        self.node = node
        cfg = node.cfg
        a = self._add = {}
        T = TERMINAL_ARG

        def add(name, desc, params, fn, approval=False, changes=True):
            a[name] = Action(name, desc, params, approval, changes, fn)

        # read-only look-ups
        add("get_status", "Full status of this PC: resources, internet, every MT4/MT5 terminal, programs.",
            {}, lambda: node.status_text(), changes=False)
        add("list_terminals", "List MT4/MT5 terminals on this PC with id, name, running state.",
            {}, lambda: node.terminals_text(), changes=False)
        add("read_terminal_log", "Last lines of a terminal's own journal log.",
            {**T, "lines": {"type": "integer", "description": "How many lines, max 300"}},
            lambda terminal_id, lines=80: terminals.tail(terminals.terminal_log(node.term(terminal_id)), min(int(lines), 300)),
            changes=False)
        add("read_experts_log", "Last lines of a terminal's Experts (EA) log.",
            {**T, "lines": {"type": "integer", "description": "How many lines, max 300"}},
            lambda terminal_id, lines=80: terminals.tail(terminals.experts_log(node.term(terminal_id)), min(int(lines), 300)),
            changes=False)
        add("list_snapshots", "Saved known-good snapshots of a terminal, newest first.",
            T, lambda terminal_id: "\n".join(snapshots.list_for(node.term(terminal_id), cfg.snapshot_dir)) or "none",
            changes=False)
        add("top_processes", "Processes using the most memory.", {}, lambda: system.top_processes(12), changes=False)
        add("check_windows_updates", "List Windows updates waiting to install.", {},
            lambda: "\n".join(system.pending_windows_updates()) or "no pending updates", changes=False)

        # repairs that run straight away
        add("start_terminal", "Start a terminal that is not running.", T,
            lambda terminal_id: terminals.start(node.term(terminal_id)))
        add("restart_terminal", "Close a terminal normally (force only if it hangs) and start it again "
            "with the same account and charts. Open trades stay open on the broker's server.", T,
            lambda terminal_id: terminals.restart(node.term(terminal_id)))
        add("take_snapshot", "Save the terminal's current settings/EAs/charts as a snapshot.", T,
            lambda terminal_id: snapshots.take(node.term(terminal_id), cfg.snapshot_dir, cfg.snapshot_keep, "manual"))
        add("restore_snapshot", "Put a terminal's settings, EAs and charts back to a saved snapshot "
            "(the newest known-good one if snapshot is empty). Stops and restarts the terminal.",
            {**T, "snapshot": {"type": "string", "description": "Snapshot file name, or empty for newest"}},
            self._restore)
        add("restart_program", "Restart one of the configured programs (for example the bridge).",
            {"program": {"type": "string", "description": "Program name from the config"}}, self._restart_program)
        add("flush_dns", "Clear the DNS cache (helps when a broker server name stops resolving).", {}, system.flush_dns)
        add("reset_network_adapters", "Restart the network adapters to recover a stuck connection.", {},
            system.reset_network_adapters)
        add("clear_temp_files", "Delete temp files older than 2 days to free disk space.", {}, system.clear_temp_files)

        # need the owner's yes
        add("set_power_high_performance", "Switch Windows to the High performance power plan.", {},
            system.set_power_high_performance, approval=True)
        add("disable_sleep_and_hibernate", "Stop the PC from sleeping or hibernating.", {},
            system.disable_sleep_and_hibernate, approval=True)
        add("install_windows_updates", "Create a restore point, then install pending Windows updates.", {},
            self._install_updates, approval=True)
        add("run_system_file_check", "Run Windows' system file checker (sfc /scannow) to repair Windows files.", {},
            system.run_sfc_scan, approval=True)
        add("reboot_pc", "Restart the whole PC in 60 seconds. Everything starts again by itself after login.", {},
            system.reboot, approval=not cfg.allow_reboot_without_approval)

    @property
    def all(self) -> dict[str, Action]:
        return self._add

    def tool_defs(self, include_approval: bool = True) -> list[dict]:
        return [a.schema() for a in self._add.values() if include_approval or not a.needs_approval]

    def run(self, name: str, args: dict | None, approved: bool = False, reason: str = "") -> str:
        act = self._add.get(name)
        if not act:
            return f"unknown action '{name}'. Allowed: {', '.join(self._add)}"
        if act.needs_approval and not approved:
            req_id = self.node.approvals.request(name, args or {}, reason)
            return (f"approval requested on Telegram as {req_id}; the action has NOT run yet. "
                    "Do not wait for it; report what you did so far.")
        try:
            result = act.fn(**(args or {}))
        except KeyError as e:
            result = f"error: {e}"
        except Exception as e:  # an action must never crash the agent
            result = f"error: {type(e).__name__}: {e}"
        if act.changes_pc:
            self.node.log_action(name, args or {}, result)
        return str(result)

    # helpers -------------------------------------------------
    def _restore(self, terminal_id: str, snapshot: str = "") -> str:
        t = self.node.term(terminal_id)
        stopped = terminals.stop(t)
        res = snapshots.restore(t, self.node.cfg.snapshot_dir, snapshot or None)
        return f"stop: {stopped}; {res}; {terminals.start(t)}"

    def _restart_program(self, program: str) -> str:
        spec = next((p for p in self.node.cfg.programs if p.name.lower() == program.lower()), None)
        if not spec:
            return f"no program named '{program}' in the config"
        return f"{system.stop_program(spec.exe)}; {system.start_program(spec.exe, spec.args)}"

    def _install_updates(self) -> str:
        if self.node.cfg.updates_install_only_weekend and datetime.now().weekday() < 5:
            # Markets are open Mon-Fri; an approved install waits for Saturday.
            self.node.state.set("updates_install_queued", True)
            return "queued: will install on Saturday while markets are closed"
        return f"{system.create_restore_point('KBF before updates')}; {system.install_windows_updates()}"
