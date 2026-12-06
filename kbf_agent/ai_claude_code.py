"""Maintenance agent that runs Claude Code on this PC with the owner's Claude subscription.

No API key and no API credit: Claude Code is signed in with the owner's claude.ai account
(once, by hand), and its use counts toward that plan's usage limits. It reaches the PC only
through the agent's allowed actions (MCP tools) plus reading files, unless full_control is on.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys

from .prompts import BASE_RULES

log = logging.getLogger("kbf.claude_code")

LIMIT_HINTS = ("usage limit", "rate limit", "limit reached", "out of extra usage", "credit balance")


class ClaudeCodeBrain:
    def __init__(self, node):
        self.node = node
        self.cfg = node.cfg
        cc = node.cfg.raw.get("claude_code", {}) or {}
        self.exe = cc.get("path") or shutil.which("claude") or shutil.which("claude.exe")
        if not self.exe:
            raise RuntimeError("Claude Code is not installed or not on PATH (see README)")
        self.model = cc.get("model") or None
        self.full_control = bool(cc.get("full_control", False))
        self.timeout = int(cc.get("timeout_minutes", 20)) * 60
        self.mcp_file = self.cfg.state_file.parent / "kbf_mcp.json"
        package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.mcp_file.write_text(json.dumps({"mcpServers": {"kbf": {
            "type": "stdio", "command": sys.executable,
            "args": ["-m", "kbf_agent", "mcp", "--config", str(self.cfg.config_path)],
            # Claude Code may start it from another folder; PYTHONPATH lets Python find kbf_agent anyway.
            "cwd": package_root, "env": {"PYTHONPATH": package_root}}}}), encoding="utf-8")

    def _tools(self, web: bool) -> list[str]:
        tools = ["mcp__kbf", "Read", "Glob", "Grep"]
        if web:
            tools += ["WebSearch", "WebFetch"]
        if self.full_control:
            tools += ["Bash", "PowerShell", "Edit", "Write"]
        return tools

    def _run(self, prompt: str, extra_rules: str = "", web: bool = False) -> str:
        rules = BASE_RULES + "\nUse the mcp__kbf tools to look at and repair this PC." + extra_rules
        if self.full_control:
            rules += ("\nYou may also use the shell. Never run anything that sends, closes or changes "
                      "trades, never edit EA inputs or account files, never delete MetaTrader folders.")
        cmd = [self.exe, "-p", "--output-format", "json", "--permission-mode", "dontAsk",
               "--no-session-persistence", "--strict-mcp-config", "--mcp-config", str(self.mcp_file),
               "--append-system-prompt", rules, "--allowedTools", *self._tools(web)]
        if self.model:
            cmd += ["--model", self.model]
        env = dict(os.environ)
        # Without these, Claude Code would bill an API key instead of the owner's subscription.
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            env.pop(k, None)
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8",
                               timeout=self.timeout, cwd=str(self.cfg.base_dir), env=env)
        except subprocess.TimeoutExpired:
            return "⚠️ وكيل الصيانة طوّل أكثر من اللازم وتم إيقافه."
        except OSError as e:
            return f"⚠️ ما قدرت أشغّل Claude Code: {e}"
        out = (r.stdout or "").strip()
        try:
            data = json.loads(out.splitlines()[-1]) if out else {}
        except ValueError:
            data = {}
        text = str(data.get("result") or "").strip()
        problem = (text + " " + (r.stderr or "")).lower()
        if r.returncode != 0 or data.get("is_error"):
            log.warning("claude code failed (%s): %s %s", r.returncode, out[-500:], (r.stderr or "")[-500:])
            if any(h in problem for h in LIMIT_HINTS):
                self.node.subscription_limit_reached()
                return "⚠️ وصلت حد الاستخدام في اشتراك Claude. الإصلاحات المجانية شغّالة لين يتجدد الحد."
            if "login" in problem or "not logged in" in problem or "authenticate" in problem:
                return "⚠️ Claude Code مو مسجّل دخول على هذا الجهاز. شغّل claude مرة وسجّل دخول بحسابك."
            return f"⚠️ Claude Code ما كمّل: {(text or r.stderr or out)[-500:]}"
        return text or "(بدون رد)"

    # same interface as the API brain
    def fix_incident(self, report: str) -> str:
        return self._run(f"PC '{self.cfg.node_name}' reported these problems:\n\n{report}\n\n"
                         "Diagnose and fix them. Approval-only actions just send a request to the owner.")

    def chat(self, text: str) -> str:
        return self._run(text, f"\nYou are on PC '{self.cfg.node_name}'. The owner is chatting with you on "
                               "Telegram; answer, and act only when they ask you to.", web=True)

    def research_improvements(self, profile: str) -> list[dict]:
        allowed = [n for n, a in self.node.actions.all.items() if a.changes_pc]
        prompt = (
            "Research free ways to make this Windows PC, which runs MetaTrader 4/5 terminals 24/5, faster and "
            "more reliable. Use only trustworthy sources (Microsoft docs, MetaQuotes official docs, major "
            "vendors); ignore paid tools, 'optimizer' software, registry tweak packs and anything that "
            "disables security updates or antivirus. At most 6 ideas that fit this PC and are not already in "
            "place. Do not change anything now.\n\nEnd your answer with one ```json block holding a list of "
            'objects with keys title_ar, why_ar, source_url, action, manual_steps_ar, risk (low|medium|high). '
            f"action is one of: {', '.join(allowed)}, or 'manual'.\n\nThis PC:\n{profile}")
        text = self._run(prompt, web=True)
        m = re.search(r"```json\s*(\[.*?\])\s*```", text, re.S)
        if not m:
            log.info("research gave no list: %s", text[:300])
            return []
        try:
            items = json.loads(m.group(1))
        except ValueError:
            return []
        return [i for i in items if isinstance(i, dict) and i.get("action") in allowed + ["manual"]
                and {"title_ar", "why_ar", "source_url", "risk"} <= i.keys()]
