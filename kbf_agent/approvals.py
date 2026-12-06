"""Actions that wait for the owner's yes on Telegram (/approve ID or /deny ID)."""
from __future__ import annotations

import itertools
import threading
import time


class Approvals:
    def __init__(self, node):
        self.node = node
        self._lock = threading.Lock()
        self._counter = itertools.count(1)
        self.pending: dict[str, dict] = {}

    def request(self, action: str, args: dict, reason: str = "") -> str:
        with self._lock:
            req_id = f"{self.node.cfg.node_name}-{next(self._counter)}"
            self.pending[req_id] = {"action": action, "args": args, "reason": reason, "ts": time.time()}
        desc = self.node.actions.all[action].description if action in self.node.actions.all else action
        self.node.tg.send(
            f"🟡 طلب موافقة {req_id}\n"
            f"الإجراء: {action}\n{desc}\n"
            + (f"السبب: {reason}\n" if reason else "")
            + (f"التفاصيل: {args}\n" if args else "")
            + f"\nللموافقة: /approve {req_id}\nللرفض: /deny {req_id}"
        )
        return req_id

    def decide(self, req_id: str, approve: bool) -> str:
        with self._lock:
            item = self.pending.pop(req_id, None)
        if not item:
            return f"لا يوجد طلب بالرقم {req_id}"
        if not approve:
            return f"❌ تم رفض {req_id} ({item['action']})"
        result = self.node.actions.run(item["action"], item["args"], approved=True)
        return f"✅ {req_id} ({item['action']}): {result}"

    def list_text(self) -> str:
        with self._lock:
            if not self.pending:
                return "لا توجد طلبات معلّقة"
            return "\n".join(f"{k}: {v['action']} {v['args'] or ''}" for k, v in self.pending.items())

    def expire(self, max_age_h: float = 24):
        cutoff = time.time() - max_age_h * 3600
        with self._lock:
            for k in [k for k, v in self.pending.items() if v["ts"] < cutoff]:
                self.pending.pop(k)
