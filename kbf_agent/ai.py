"""The maintenance agent's brain: Claude reads what went wrong and picks repairs from the allowed list.

Uses the Messages API with a manual tool loop, so the loop runs on your own PC, every
action goes through the allow-list in actions.py, and risky ones wait for your approval.
"""
from __future__ import annotations

import json
import logging
from typing import Callable

import anthropic

log = logging.getLogger("kbf.ai")

FALLBACK_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5")

BASE_RULES = """You are the maintenance agent for trading PCs that run MetaTrader 4 and MetaTrader 5 terminals,
their expert advisors (EAs) and helper programs. Your job is to keep them running exactly as they were set up.

Rules:
- You can only act through the tools you are given. Never claim you did something a tool did not do.
- Never try to open, close or modify trades, and never change EA inputs or account settings.
- Look first (status, logs), then fix with the smallest action that solves the problem, then check
  again with get_status or the logs to confirm the fix worked.
- Order of repairs to prefer: start a stopped terminal/program -> restart it -> restore its newest
  known-good snapshot -> network repairs -> (with approval) reboot.
- Trading errors inside an EA (not enough money, invalid stops, requotes, market closed) are not PC
  faults: report them, do not restart anything for them.
- If something still fails after two attempts, stop and say clearly what the owner must do.
- Write your final answer to the owner in short, clear Gulf Arabic: what was wrong, what you did,
  and the result now. Put terminal and file names in their original spelling."""


class Brain:
    def __init__(self, node):
        self.node = node
        self.cfg = node.cfg
        self.client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment

    # ---------- core loop ----------
    def _create(self, **kw):
        kw.setdefault("model", self.cfg.ai_model)
        kw.setdefault("max_tokens", 16000)
        kw.setdefault("output_config", {"effort": self.cfg.ai_effort})
        if self.cfg.ai_model in FALLBACK_MODELS:
            # If a safety check declines the request, the API retries it on another model itself.
            resp = self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
        else:
            resp = self.client.messages.create(**kw)
        self.node.spend.add(getattr(resp, "model", kw["model"]), resp.usage)
        return resp

    def _loop(self, system: str, user_text: str, tools: list[dict],
              run_tool: Callable[[str, dict], str], max_steps: int | None = None) -> str:
        messages = [{"role": "user", "content": user_text}]
        container = None
        max_steps = max_steps or self.cfg.ai_max_steps
        response = None
        for _ in range(max_steps):
            kw = {"system": system, "tools": tools, "messages": messages}
            if container:
                kw["container"] = container
            try:
                response = self._create(**kw)
            except anthropic.BadRequestError as e:
                if "credit balance" in str(e).lower():
                    self.node.credit_ran_out()
                    return "⚠️ رصيد API خلص. الإصلاحات المجانية شغّالة، بس الذكاء الاصطناعي واقف لين تشحن."
                return f"⚠️ خطأ من خدمة الذكاء الاصطناعي: {e.message}"
            except anthropic.AuthenticationError:
                return "⚠️ مفتاح Anthropic API غير صحيح أو غير موجود (ANTHROPIC_API_KEY)."
            except anthropic.RateLimitError:
                return "⚠️ تجاوزنا حد الطلبات عند Anthropic، حاول بعد قليل."
            except anthropic.APIConnectionError:
                return "⚠️ ما قدرت أوصل لخدمة الذكاء الاصطناعي (الإنترنت؟)."
            except anthropic.APIStatusError as e:
                return f"⚠️ خطأ من خدمة الذكاء الاصطناعي: {e.status_code} {e.message}"
            if getattr(response, "container", None):
                container = response.container.id
            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "refusal":
                return "⚠️ رفضت خدمة الذكاء الاصطناعي هذا الطلب."
            if response.stop_reason == "pause_turn":
                continue  # server-side tool (web search) still working; send it back to resume
            if response.stop_reason != "tool_use":
                break

            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                args = block.input if isinstance(block.input, dict) else {}
                log.info("AI tool call %s %s", block.name, args)
                try:
                    out = run_tool(block.name, args)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": out[:20000]})
                except Exception as e:  # report the failure to the model, keep going
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": f"error: {e}", "is_error": True})
            messages.append({"role": "user", "content": results})
        if response is None:
            return "(no answer)"
        text = "\n".join(b.text for b in response.content if b.type == "text").strip()
        return text or "(انتهت الخطوات المسموحة بدون رد نهائي)"

    # ---------- uses ----------
    def fix_incident(self, report: str) -> str:
        actions = self.node.actions
        prompt = (f"PC '{self.cfg.node_name}' reported these problems:\n\n{report}\n\n"
                  "Diagnose and fix them. Approval-only actions just send a request to the owner.")
        return self._loop(BASE_RULES, prompt, actions.tool_defs(),
                          lambda n, a: actions.run(n, a, reason="auto repair"))

    def chat(self, text: str) -> str:
        """The owner talks to the agents in plain words on Telegram."""
        actions = self.node.actions
        tools = actions.tool_defs() + [{
            "name": "run_on_other_pc",
            "description": "Run one of the same actions on the other PC and get its result. "
                           "Use action 'get_status' to see the other PC.",
            "input_schema": {"type": "object", "additionalProperties": False, "required": ["action", "args"],
                             "properties": {"action": {"type": "string"},
                                            "args": {"type": "object", "description": "Arguments, {} if none"}}},
        }]

        def run_tool(name, args):
            if name == "run_on_other_pc":
                return self.node.peer_action(args.get("action", ""), args.get("args") or {})
            return actions.run(name, args, reason=f"owner asked: {text[:100]}")

        system = BASE_RULES + (f"\nYou are running on PC '{self.cfg.node_name}'. The owner is chatting with you "
                               "on Telegram; answer the question, and act only when they ask you to.")
        return self._loop(system, text, tools, run_tool)

    def research_improvements(self, profile: str) -> list[dict]:
        """Search the web for free, trustworthy ways to make this PC run MT4/MT5 better."""
        proposals: list[dict] = []
        allowed = [n for n, a in self.node.actions.all.items() if a.changes_pc]
        tools = [
            {"type": "web_search_20260318", "name": "web_search", "max_uses": 8},
            {"name": "propose_improvement",
             "description": "Record one improvement for the owner to approve.",
             "input_schema": {"type": "object", "additionalProperties": False,
                              "required": ["title_ar", "why_ar", "source_url", "action", "risk"],
                              "properties": {
                                  "title_ar": {"type": "string", "description": "Short title in Arabic"},
                                  "why_ar": {"type": "string", "description": "Benefit and any downside, in Arabic"},
                                  "source_url": {"type": "string", "description": "Trustworthy source you read"},
                                  "action": {"type": "string",
                                             "description": "One of: " + ", ".join(allowed) +
                                                            ", or 'manual' if the owner must do it by hand"},
                                  "manual_steps_ar": {"type": "string",
                                                      "description": "Steps in Arabic when action is 'manual'"},
                                  "risk": {"type": "string", "enum": ["low", "medium", "high"]}}}},
        ]

        def run_tool(name, args):
            if name == "propose_improvement":
                if args.get("action") not in allowed + ["manual"]:
                    return "rejected: action must be one of the allowed names or 'manual'"
                proposals.append(args)
                return "recorded"
            return "unknown tool"

        system = (
            "You research free ways to make a Windows PC that runs MetaTrader 4/5 trading terminals 24/5 "
            "faster and more reliable. Use only trustworthy sources: Microsoft documentation, MetaQuotes "
            "(metatrader5.com, mql5.com official docs/articles), well-known hardware/OS vendors. Ignore paid "
            "tools, registry 'tweak' packs, 'optimizer' software, anything that disables security updates or "
            "antivirus, and anything you cannot verify. Propose at most 6 improvements that fit this PC's "
            "actual state below, each with propose_improvement. Prefer an allowed action; otherwise 'manual' "
            "with clear steps. Do not propose what is already in place.")
        summary = self._loop(system, "This PC:\n" + profile, tools, run_tool, max_steps=15)
        log.info("research summary: %s", summary[:500])
        return proposals


def proposals_text(proposals: list[dict]) -> str:
    return json.dumps(proposals, ensure_ascii=False, indent=1)
