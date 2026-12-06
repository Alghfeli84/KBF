"""Keep count of what the AI has cost, so the owner knows when the API credit will run out.

Figures are estimates at list price (the Console's Billing page has the exact balance).
"""
from __future__ import annotations

import time
from datetime import datetime

# US$ per million tokens: (input, output). List prices.
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
    "claude-opus-4-8": (5.0, 25.0),
}
WEB_SEARCH_PRICE = 10.0 / 1000  # per search
LOW_CREDIT_USD = 1.0
LOW_CREDIT_SHARE = 0.2


def cost_of(model: str, usage) -> float:
    pin, pout = PRICES.get(model, max(PRICES.values()))  # unknown model: assume the dearest, never under-count
    tokens_in = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0) \
        + (getattr(usage, "cache_read_input_tokens", 0) or 0)
    tokens_out = getattr(usage, "output_tokens", 0) or 0
    searches = getattr(getattr(usage, "server_tool_use", None), "web_search_requests", 0) or 0
    return tokens_in / 1e6 * pin + tokens_out / 1e6 * pout + searches * WEB_SEARCH_PRICE


class Spend:
    def __init__(self, state):
        self.state = state

    def add(self, model: str, usage) -> float:
        c = cost_of(model, usage)
        s = self.state.section("spend")
        month = datetime.now().strftime("%Y-%m")
        s[month] = round(s.get(month, 0.0) + c, 6)
        s["since_credit"] = round(s.get("since_credit", 0.0) + c, 6)
        s["calls"] = s.get("calls", 0) + 1
        self.state.save()
        return c

    def month(self) -> float:
        return self.state.section("spend").get(datetime.now().strftime("%Y-%m"), 0.0)

    def since_credit(self) -> float:
        return self.state.section("spend").get("since_credit", 0.0)

    def set_credit(self, amount: float):
        s = self.state.section("spend")
        s["credit"] = amount
        s["credit_set_at"] = time.time()
        s["since_credit"] = 0.0
        s["low_alerted"] = False
        self.state.save()

    def credit(self) -> float | None:
        return self.state.section("spend").get("credit")

    def days_left(self, remaining: float) -> float | None:
        """At the pace since the credit was set."""
        s = self.state.section("spend")
        start = s.get("credit_set_at")
        spent = s.get("credit", 0) - remaining
        if not start or spent <= 0:
            return None
        days = max((time.time() - start) / 86400, 1)
        return remaining / (spent / days)
