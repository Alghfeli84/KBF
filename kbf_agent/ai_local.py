"""Maintenance agent with a local AI model (Ollama) running on the PC itself.

Fully independent: no account, no subscription, no API key, works without any AI company.
The model is weaker than the big hosted ones and uses the PC's RAM/CPU while it thinks, so
the model is unloaded a short while after each use to leave the memory to MetaTrader.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import requests

from .prompts import BASE_RULES

log = logging.getLogger("kbf.local_ai")

TRUSTED_SITES = ("learn.microsoft.com", "support.microsoft.com", "techcommunity.microsoft.com",
                 "metatrader5.com", "metatrader4.com", "mql5.com")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

WEB_TOOLS = [
    {"name": "web_search",
     "description": "Search the web; only results from trusted sites (Microsoft, MetaQuotes) come back.",
     "input_schema": {"type": "object", "required": ["query"],
                      "properties": {"query": {"type": "string", "description": "Search words, in English"}}}},
    {"name": "read_web_page",
     "description": "Read the text of a page from a trusted site (Microsoft, MetaQuotes).",
     "input_schema": {"type": "object", "required": ["url"], "properties": {"url": {"type": "string"}}}},
]


def _trusted(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in TRUSTED_SITES)


def web_search(query: str, limit: int = 6) -> str:
    """Free search through DuckDuckGo's plain HTML page, kept to trusted sites."""
    sites = " OR ".join(f"site:{s}" for s in TRUSTED_SITES)
    try:
        r = requests.get(f"https://html.duckduckgo.com/html/?q={quote_plus(query + ' (' + sites + ')')}",
                         headers=UA, timeout=20)
        r.raise_for_status()
    except requests.RequestException as e:
        return f"search failed: {e}"
    results = []
    for href, title in re.findall(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        if _trusted(href):
            results.append(f"- {html.unescape(re.sub('<[^>]+>', '', title)).strip()}\n  {href}")
        if len(results) >= limit:
            break
    return "\n".join(results) or "no results from trusted sites"


def read_web_page(url: str, max_chars: int = 6000) -> str:
    if not _trusted(url):
        return "refused: only Microsoft and MetaQuotes pages may be read"
    try:
        r = requests.get(url, headers=UA, timeout=25)
        r.raise_for_status()
    except requests.RequestException as e:
        return f"could not read page: {e}"
    text = re.sub(r"(?is)<(script|style|nav|header|footer)[^>]*>.*?</\1>", " ", r.text)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()[:max_chars]


def _as_ollama_tools(defs: list[dict]) -> list[dict]:
    return [{"type": "function", "function": {"name": d["name"], "description": d["description"],
                                              "parameters": d["input_schema"]}} for d in defs]


def _tool_calls(msg: dict) -> list[tuple[str, dict]]:
    calls = []
    for c in msg.get("tool_calls") or []:
        fn = c.get("function") or {}
        args = fn.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        calls.append((fn.get("name", ""), args if isinstance(args, dict) else {}))
    if calls:
        return calls
    # Small models sometimes write the call as JSON text instead of using the tool format.
    content = (msg.get("content") or "").strip()
    m = re.search(r"\{.*\}", content, re.S)
    if m and '"name"' in m.group(0):
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and isinstance(obj.get("name"), str):
                args = obj.get("arguments") or obj.get("parameters") or {}
                return [(obj["name"], args if isinstance(args, dict) else {})]
        except ValueError:
            pass
    return []


class LocalBrain:
    def __init__(self, node):
        self.node = node
        self.cfg = node.cfg
        lc = node.cfg.raw.get("local_ai", {}) or {}
        self.url = str(lc.get("url", "http://127.0.0.1:11434")).rstrip("/")
        self.model = str(lc.get("model", "qwen2.5:7b"))
        self.keep_alive = str(lc.get("keep_alive", "2m"))
        self.timeout = int(lc.get("timeout_minutes", 10)) * 60
        self.max_steps = int(lc.get("max_steps", 10))
        # Leave half the CPU to MetaTrader while the model thinks.
        self.num_thread = int(lc.get("num_thread") or max(2, (os.cpu_count() or 4) // 2))
        try:
            requests.get(self.url + "/api/tags", timeout=5).raise_for_status()
        except requests.RequestException as e:
            raise RuntimeError(f"Ollama is not running at {self.url} ({e})") from e

    def _chat(self, messages: list[dict], tools: list[dict]) -> dict:
        r = requests.post(self.url + "/api/chat", timeout=self.timeout, json={
            "model": self.model, "messages": messages, "tools": tools, "stream": False,
            "keep_alive": self.keep_alive, "options": {"temperature": 0.2, "num_thread": self.num_thread}})
        r.raise_for_status()
        return r.json().get("message") or {}

    def _loop(self, system: str, user_text: str, defs: list[dict], run_tool) -> str:
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user_text}]
        tools = _as_ollama_tools(defs)
        names = {d["name"] for d in defs}
        msg = {}
        for _ in range(self.max_steps):
            try:
                msg = self._chat(messages, tools)
            except requests.RequestException as e:
                return f"⚠️ الذكاء الاصطناعي المحلي ما رد: {e}"
            calls = _tool_calls(msg)
            messages.append({"role": "assistant", "content": msg.get("content") or "",
                             **({"tool_calls": msg["tool_calls"]} if msg.get("tool_calls") else {})})
            if not calls:
                break
            for name, args in calls:
                log.info("local AI tool call %s %s", name, args)
                if name not in names:
                    out = f"unknown tool '{name}'. Available: {', '.join(sorted(names))}"
                else:
                    try:
                        out = str(run_tool(name, args))
                    except Exception as e:
                        out = f"error: {e}"
                messages.append({"role": "tool", "tool_name": name, "content": out[:8000]})
        text = (msg.get("content") or "").strip()
        if _tool_calls(msg) or not text:
            return "(الذكاء الاصطناعي المحلي ما كمّل الرد خلال الخطوات المسموحة)"
        return text

    def _run_tool(self, name: str, args: dict, reason: str) -> str:
        if name == "web_search":
            return web_search(str(args.get("query", "")))
        if name == "read_web_page":
            return read_web_page(str(args.get("url", "")))
        if name == "run_on_other_pc":
            return self.node.peer_action(str(args.get("action", "")), args.get("args") or {})
        return self.node.actions.run(name, args, reason=reason)

    # same interface as the other backends
    def fix_incident(self, report: str) -> str:
        prompt = (f"PC '{self.cfg.node_name}' reported these problems:\n\n{report}\n\n"
                  "Diagnose and fix them using the tools. Approval-only actions just send a request to the owner.")
        return self._loop(BASE_RULES, prompt, self.node.actions.tool_defs(),
                          lambda n, a: self._run_tool(n, a, "auto repair"))

    def chat(self, text: str) -> str:
        defs = self.node.actions.tool_defs() + WEB_TOOLS
        if self.cfg.peer_url:
            defs.append({"name": "run_on_other_pc",
                         "description": "Run one of the same actions on the other PC ('get_status' shows it).",
                         "input_schema": {"type": "object", "required": ["action"],
                                          "properties": {"action": {"type": "string"}, "args": {"type": "object"}}}})
        system = BASE_RULES + (f"\nYou are on PC '{self.cfg.node_name}'. The owner is chatting with you on "
                               "Telegram; answer, and act only when they ask you to.")
        return self._loop(system, text, defs, lambda n, a: self._run_tool(n, a, f"owner asked: {text[:100]}"))

    def research_improvements(self, profile: str) -> list[dict]:
        proposals: list[dict] = []
        allowed = [n for n, a in self.node.actions.all.items() if a.changes_pc]
        propose = {"name": "propose_improvement",
                   "description": "Record one improvement for the owner to approve.",
                   "input_schema": {"type": "object",
                                    "required": ["title_ar", "why_ar", "source_url", "action", "risk"],
                                    "properties": {
                                        "title_ar": {"type": "string"}, "why_ar": {"type": "string"},
                                        "source_url": {"type": "string"},
                                        "action": {"type": "string", "enum": allowed + ["manual"]},
                                        "manual_steps_ar": {"type": "string"},
                                        "risk": {"type": "string", "enum": ["low", "medium", "high"]}}}}

        def run_tool(name, args):
            if name == "propose_improvement":
                if args.get("action") not in allowed + ["manual"]:
                    return "rejected: action must be one of the allowed names or 'manual'"
                if not _trusted(str(args.get("source_url", ""))):
                    return "rejected: source_url must be a Microsoft or MetaQuotes page you read"
                if not {"title_ar", "why_ar", "risk"} <= args.keys():
                    return "rejected: title_ar, why_ar and risk are required"
                proposals.append(args)
                return "recorded"
            return self._run_tool(name, args, "research")

        system = ("You find free ways to make a Windows PC that runs MetaTrader 4/5 terminals 24/5 faster and "
                  "more reliable. Use web_search and read_web_page, then call propose_improvement for at most 5 "
                  "ideas that fit this PC and that a page you read supports. No paid tools, no 'optimizer' "
                  "software, no registry tweak packs, never disable security updates or antivirus.")
        self._loop(system, "This PC:\n" + profile, WEB_TOOLS + [propose], run_tool)
        return proposals
