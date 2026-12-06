"""One agent per PC: watches everything, repairs what it can, asks the AI for the rest,
watches the other PC's agent, and talks to the owner on Telegram."""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hmac import compare_digest

import requests

from . import snapshots, system, terminals
from .actions import Actions
from .approvals import Approvals
from .config import Config
from .state import State
from .telegram import Telegram
from .usage import LOW_CREDIT_SHARE, LOW_CREDIT_USD, Spend

log = logging.getLogger("kbf.node")

HELP = """أوامر الوكيل:
/status — حالة الجهازين
/terminals — منصات MT4/MT5 على هذا الجهاز
/snapshot — حفظ نسخة سليمة من كل المنصات (الجهازين)
/updates — فحص تحديثات ويندوز (الجهازين)
/improve — ابحث في النت عن تحسينات مجانية موثوقة
/pending — الطلبات اللي تنتظر موافقتك
/approve ID — موافقة   |   /deny ID — رفض
/ignore ID — لا تراقب منصة (أغلقتها عمداً)   |   /watch ID — رجّع مراقبتها
أي كلام ثاني: أرد عليك بالذكاء الاصطناعي وأنفذ اللي تطلبه."""


class Node:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = State(cfg.state_file)
        self.tg = Telegram(cfg.telegram_token, cfg.telegram_chat_id, prefix=f"[{cfg.node_name}] ")
        self.spend = Spend(self.state)
        self.approvals = Approvals(self)
        self.actions = Actions(self)
        self.brain = None
        self.brain_error = ""
        self._brain_tried = 0.0
        self._init_brain()
        self.terminals: dict[str, terminals.Terminal] = {}
        self.issue_seen: dict[str, float] = {}
        self.ai_runs: list[float] = []
        self.ai_queue: queue.Queue[str] = queue.Queue()
        self.peer_fail = 0
        self.peer_alerted = False
        self.internet_fail = 0
        self.hung_count: dict[str, int] = {}
        self.last_status: dict = {}
        self.stop_event = threading.Event()

    def _init_brain(self):
        """Start the AI backend; if it is not ready (e.g. Ollama not running yet), try again later."""
        cfg = self.cfg
        self._brain_tried = time.time()
        if not cfg.ai_enabled or cfg.ai_backend == "none":
            return
        try:
            if cfg.ai_backend == "api":
                from .ai import Brain
                self.brain = Brain(self)
            elif cfg.ai_backend == "claude_code":
                from .ai_claude_code import ClaudeCodeBrain
                self.brain = ClaudeCodeBrain(self)
            else:  # local: Ollama on this PC, fully independent
                from .ai_local import LocalBrain
                self.brain = LocalBrain(self)
            self.brain_error = ""
        except Exception as e:  # keep running with the free repairs
            self.brain_error = str(e)
            log.warning("AI not ready: %s", e)

    # ================= helpers used by actions =================
    def term(self, terminal_id: str) -> terminals.Terminal:
        t = self.terminals.get(terminal_id)
        if not t:
            raise KeyError(f"no terminal with id '{terminal_id}' (use list_terminals)")
        return t

    def log_action(self, name: str, args: dict, result: str):
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {name} {json.dumps(args, ensure_ascii=False)} -> {result}"
        log.info("ACTION %s", line)
        with open(self.cfg.state_file.parent / "actions.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def terminals_text(self) -> str:
        if not self.terminals:
            return "لا توجد منصات MT4/MT5 مكتشفة"
        tstate = self.state.section("tstate")
        ignored = set(self.state.get("ignored", []))
        lines = []
        for t in self.terminals.values():
            s = tstate.get(t.id, {})
            run = "يعمل" if terminals.is_running(t) else "متوقف"
            conn = {"connected": "متصل", "disconnected": "مقطوع"}.get(s.get("conn"), "غير معروف")
            mark = " (غير مراقب)" if t.id in ignored else ""
            lines.append(f"• {t.platform} {t.name} [{t.id}] — {run}، {conn}{mark}")
        return "\n".join(lines)

    def status_text(self) -> str:
        r = system.resources()
        lines = [f"🖥 {self.cfg.node_name} — {datetime.now():%H:%M}",
                 f"المعالج {r['cpu_percent']}% | الذاكرة {r['ram_percent']}% | "
                 f"المساحة الحرة {r['disk_free_gb']}GB | يعمل منذ {r['uptime_hours']} ساعة",
                 "الإنترنت: " + ("✅" if self.internet_fail == 0 else "❌"),
                 self.terminals_text()]
        for p in self.cfg.programs:
            lines.append(f"• {p.name} — " + ("يعمل" if system.program_running(p.exe) else "متوقف"))
        pend = self.approvals.pending
        if pend:
            lines.append(f"طلبات تنتظر موافقتك: {', '.join(pend)}")
        return "\n".join(lines)

    # ================= peer (the other PC) =================
    def _peer(self, method: str, path: str, body: dict | None = None, timeout: int = 15):
        if not self.cfg.peer_url:
            raise RuntimeError("no peer_url in config")
        r = requests.request(method, self.cfg.peer_url.rstrip("/") + path, json=body, timeout=timeout,
                             headers={"X-KBF-Secret": self.cfg.shared_secret})
        r.raise_for_status()
        return r.json()

    def peer_action(self, action: str, args: dict) -> str:
        try:
            return self._peer("POST", "/action", {"action": action, "args": args}, timeout=900)["result"]
        except Exception as e:
            return f"the other PC did not answer: {e}"

    def peer_alive(self) -> bool:
        try:
            self._peer("GET", "/heartbeat", timeout=8)
            return True
        except Exception:
            return False

    def telegram_active(self) -> bool:
        """Only one PC reads Telegram at a time: the lead, or the follower while the lead is down."""
        if self.cfg.role == "lead" or not self.cfg.peer_url:
            return True
        return self.peer_fail >= 3

    def watch_peer(self):
        if not self.cfg.peer_url:
            return
        if self.peer_alive():
            if self.peer_alerted:
                self.tg.send("✅ وكيل الجهاز الثاني رجع يشتغل.")
            self.peer_fail, self.peer_alerted = 0, False
            return
        self.peer_fail += 1
        if self.peer_fail == 3 and not self.peer_alerted:
            self.peer_alerted = True
            msg = "🔴 وكيل الجهاز الثاني ما يرد من 3 دقائق."
            if self.cfg.peer_host:
                out = system._run(["schtasks", "/Run", "/S", self.cfg.peer_host, "/TN", "KBF-Agent"], 60)
                msg += f"\nحاولت أشغّله عن بعد: {out}"
            msg += "\nإذا ما رجع: الجهاز ممكن طافي أو بدون إنترنت."
            if self.cfg.role == "follower":
                msg += "\nاستلمت أنا الرد على تيليجرام لين يرجع."
            self.tg.send(msg)

    # ================= monitoring =================
    def check_once(self):
        cfg = self.cfg
        issues: list[tuple[str, str]] = []  # (key, description) that need the AI
        notes: list[str] = []  # things already fixed by simple rules

        # internet
        if system.internet_ok(cfg.internet_hosts):
            if self.internet_fail >= 3:
                notes.append("✅ الإنترنت رجع.")
            self.internet_fail = 0
        else:
            self.internet_fail += 1
            if self.internet_fail == 3:
                notes.append("🌐 الإنترنت مقطوع، أعدت تعيين DNS: " + self.actions.run("flush_dns", {}))
            elif self.internet_fail == 6:
                notes.append("🌐 الإنترنت ما زال مقطوع، أعدت تشغيل كرت الشبكة: "
                             + self.actions.run("reset_network_adapters", {}))

        # resources
        r = system.resources()
        if r["disk_free_gb"] < cfg.disk_min_free_gb:
            issues.append(("disk", f"System disk has only {r['disk_free_gb']} GB free."))
        if r["ram_percent"] > cfg.ram_max_percent:
            issues.append(("ram", f"RAM use is {r['ram_percent']}%.\nTop processes:\n{system.top_processes()}"))
        if r["cpu_percent"] > cfg.cpu_max_percent:
            issues.append(("cpu", f"CPU use is {r['cpu_percent']}%."))

        # terminals
        known = self.state.section("terminals")
        self.terminals = terminals.discover(known, cfg.extra_terminals)
        for t in self.terminals.values():
            known[t.id] = t.to_dict()
        ignored = set(self.state.get("ignored", []))
        tstate = self.state.section("tstate")
        offsets = self.state.section("offsets")
        hung = terminals.not_responding_pids()
        for t in self.terminals.values():
            if t.id in ignored:
                continue
            s = tstate.setdefault(t.id, {})
            label = f"{t.platform} '{t.name}' [{t.id}]"
            if not terminals.is_running(t):
                res = terminals.start(t)
                notes.append(f"⚙️ {label} كان متوقف — {res}")
                if not terminals.is_running(t):
                    issues.append((f"down:{t.id}", f"{label} is not running and did not start: {res}"))
                continue
            if t.pid in hung:
                self.hung_count[t.id] = self.hung_count.get(t.id, 0) + 1
                if self.hung_count[t.id] >= cfg.hung_checks_before_action:
                    self.hung_count[t.id] = 0
                    notes.append(f"⚙️ {label} كان معلّق — {terminals.restart(t)}")
                    self.log_action("restart_terminal", {"terminal_id": t.id}, "hung")
            else:
                self.hung_count[t.id] = 0

            a = terminals.analyse_lines(terminals.read_new_lines(terminals.terminal_log(t), offsets))
            e = terminals.analyse_lines(terminals.read_new_lines(terminals.experts_log(t), offsets))
            if a["last_conn"]:
                if a["last_conn"] == "disconnected" and s.get("conn") != "disconnected":
                    s["disc_since"] = time.time()
                if a["last_conn"] == "connected" and s.get("conn") == "disconnected" and s.get("disc_alerted"):
                    notes.append(f"✅ {label} رجع متصل بالوسيط.")
                    s["disc_alerted"] = False
                s["conn"] = a["last_conn"]
            if (s.get("conn") == "disconnected" and not s.get("disc_alerted")
                    and time.time() - s.get("disc_since", time.time()) > cfg.disconnect_grace_min * 60):
                s["disc_alerted"] = True
                issues.append((f"disc:{t.id}", f"{label} lost its broker connection {cfg.disconnect_grace_min}+ "
                                               f"minutes ago.\nRecent journal:\n{terminals.tail(terminals.terminal_log(t), 30)}"))
            if a["autotrading_off"] or e["autotrading_off"]:
                notes.append(f"⚠️ {label}: التداول الآلي (Algo Trading) انطفى. شغّله من زر Algo Trading "
                             "في المنصة إذا ما كان مقصود.")
            errors = a["errors"] + e["errors"]
            if errors:
                s["last_error"] = time.time()
                issues.append((f"err:{t.id}:{errors[-1][-60:]}", f"{label} new error lines:\n" + "\n".join(errors[-15:])))
            elif s.get("conn") != "disconnected":
                self._maybe_snapshot(t, s)
        self.state.save()

        # other programs (the bridge etc.)
        for p in cfg.programs:
            if p.restart_if_dead and not system.program_running(p.exe):
                res = system.start_program(p.exe, p.args)
                notes.append(f"⚙️ {p.name} كان متوقف — {res}")
                if not system.program_running(p.exe):
                    issues.append((f"prog:{p.name}", f"Program {p.name} ({p.exe}) is not running: {res}"))

        for n in notes:
            self.tg.send(n)
        self._handle_issues(issues)

    def _maybe_snapshot(self, t, s):
        """Keep a fresh known-good copy while the terminal is healthy (running, connected, no errors)."""
        last = s.get("last_snap", 0)
        healthy_for = time.time() - s.get("last_error", 0)
        if time.time() - last > self.cfg.snapshot_every_hours * 3600 and healthy_for > 3600:
            try:
                snapshots.take(t, self.cfg.snapshot_dir, self.cfg.snapshot_keep, "good")
                s["last_snap"] = time.time()
            except OSError as e:
                log.warning("snapshot failed for %s: %s", t.name, e)

    def _handle_issues(self, issues):
        now = time.time()
        fresh = []
        for key, desc in issues:
            if now - self.issue_seen.get(key, 0) < 1800:  # same problem: at most every 30 min
                continue
            self.issue_seen[key] = now
            fresh.append(desc)
        if not fresh:
            return
        report = "\n\n".join(fresh)
        self.ai_runs = [t for t in self.ai_runs if now - t < 3600]
        if self.brain and len(self.ai_runs) < self.cfg.ai_max_incidents_per_hour:
            self.ai_runs.append(now)
            self.ai_queue.put(report)
        else:
            why = "الذكاء الاصطناعي غير مفعّل" if not self.brain else "وصلنا الحد الأعلى للإصلاحات بالساعة"
            self.tg.send(f"🔴 مشاكل تحتاج انتباهك ({why}):\n{report[:3500]}")

    def ai_worker(self):
        while not self.stop_event.is_set():
            try:
                report = self.ai_queue.get(timeout=5)
            except queue.Empty:
                continue
            self.tg.send("🛠 وكيل المراقبة لقى مشكلة وأرسلها لوكيل الصيانة:\n" + report[:1500])
            try:
                self.tg.send("🧠 وكيل الصيانة:\n" + self.brain.fix_incident(report))
            except Exception as e:
                log.exception("AI repair failed")
                self.tg.send(f"⚠️ وكيل الصيانة تعطّل أثناء الإصلاح: {e}")

    # ================= scheduled jobs =================
    def scheduled(self):
        now = time.time()
        if self.brain is None and now - self._brain_tried > 600:
            self._init_brain()
        if now - self.state.get("last_updates_check", 0) > self.cfg.updates_check_hours * 3600:
            self.state.set("last_updates_check", now)
            ups = system.pending_windows_updates()
            # Ask again only when the list of waiting updates changes, not every check.
            if ups and sorted(ups) != self.state.get("last_updates_list"):
                self.state.set("last_updates_list", sorted(ups))
                self.tg.send(f"🔄 فيه {len(ups)} تحديث ويندوز:\n" + "\n".join(ups[:10]))
                self.approvals.request("install_windows_updates", {},
                                       "تثبيت التحديثات يصير يوم السبت والأسواق مسكّرة، مع نقطة استعادة قبلها")
        if self.state.get("updates_install_queued") and datetime.now().weekday() == 5:
            self.state.set("updates_install_queued", False)
            res = f"{system.create_restore_point('KBF before updates')}; {system.install_windows_updates()}"
            self.tg.send("🔄 تثبيت تحديثات السبت: " + res)
            if "reboot_required=True" in res:
                self.tg.send("🔁 التحديثات تحتاج إعادة تشغيل، بعيد التشغيل بعد دقيقة.")
                self.log_action("reboot_pc", {}, system.reboot())
        if self.brain and now - self.state.get("last_improve", 0) > self.cfg.improve_research_days * 86400:
            self.state.set("last_improve", now)
            threading.Thread(target=self.run_improvements, daemon=True).start()
        self.check_credit()
        self.approvals.expire()

    # ================= API credit =================
    def _peer_spend(self) -> dict:
        if not self.cfg.peer_url:
            return {}
        try:
            return self._peer("POST", "/action", {"action": "spend", "args": {}})["result"]
        except Exception:
            return {}

    def remaining_credit(self) -> float | None:
        credit = self.spend.credit()
        if credit is None:
            return None
        return credit - self.spend.since_credit() - self._peer_spend().get("since_credit", 0.0)

    def cost_text(self) -> str:
        peer = self._peer_spend()
        month = self.spend.month() + peer.get("month", 0.0)
        lines = [f"💵 صرف الذكاء الاصطناعي هذا الشهر (الجهازين): {month:.2f}$ تقريباً"]
        rem = self.remaining_credit()
        if rem is None:
            lines.append("ما أعرف كم شحنت. اكتب مثلاً /credit 10 بعد ما تشحن، وأحسب لك الباقي.")
        else:
            lines.append(f"الباقي من الرصيد: {rem:.2f}$ تقريباً")
            days = self.spend.days_left(rem)
            if days is not None:
                lines.append(f"بهالسرعة يكفي تقريباً {days:.0f} يوم")
        lines.append("الرقم تقديري بالسعر الرسمي؛ الرصيد الدقيق في console.anthropic.com ← Billing.")
        return "\n".join(lines)

    def check_credit(self):
        if not self.telegram_active():  # one PC sends the warning, not both
            return
        rem, credit = self.remaining_credit(), self.spend.credit()
        s = self.state.section("spend")
        if rem is None or s.get("low_alerted"):
            return
        if rem < LOW_CREDIT_USD or rem < credit * LOW_CREDIT_SHARE:
            s["low_alerted"] = True
            self.state.save()
            self.tg.send(f"🟠 رصيد API قرب يخلص: باقي تقريباً {rem:.2f}$.\n"
                         "اشحن من console.anthropic.com ← Billing، وبعدها اكتب /credit والمبلغ.")

    def subscription_limit_reached(self):
        now = time.time()
        if now - self.state.get("limit_alert", 0) > 6 * 3600:
            self.state.set("limit_alert", now)
            self.tg.send("🟠 وصلت حد الاستخدام في اشتراك Claude. المراقبة والإصلاحات المجانية مستمرة، "
                         "ووكيل الصيانة الذكي يرجع لحاله لما يتجدد الحد.")

    def credit_ran_out(self):
        now = time.time()
        if now - self.state.get("credit_out_alert", 0) > 12 * 3600:
            self.state.set("credit_out_alert", now)
            self.tg.send("🔴 رصيد API خلص. المراقبة والإصلاحات المجانية مستمرة، بس وكيل الصيانة الذكي واقف.\n"
                         "اشحن من console.anthropic.com ← Billing، وبعدها اكتب /credit والمبلغ.")

    def run_improvements(self):
        if not self.brain:
            self.tg.send("الذكاء الاصطناعي غير مفعّل.")
            return
        self.tg.send("🔎 أبحث في النت عن تحسينات مجانية وموثوقة لهذا الجهاز...")
        try:
            props = self.brain.research_improvements(system.system_profile())
        except Exception as e:
            self.tg.send(f"⚠️ البحث عن التحسينات فشل: {e}")
            return
        if not props:
            self.tg.send("ما لقيت تحسينات جديدة تناسب هذا الجهاز.")
            return
        for p in props:
            act = self.actions.all.get(p["action"])
            head = f"💡 {p['title_ar']} (خطورة: {p['risk']})\n{p['why_ar']}\nالمصدر: {p['source_url']}"
            if act and not act.params:
                if act.needs_approval:
                    self.approvals.request(p["action"], {}, head)
                else:  # harmless action without approval in normal use; still ask, it came from the web
                    act.needs_approval = True
                    self.approvals.request(p["action"], {}, head)
                    act.needs_approval = False
            else:
                self.tg.send(head + "\nخطوات يدوية:\n" + p.get("manual_steps_ar", "-"))

    # ================= Telegram commands =================
    def handle_command(self, text: str) -> str | None:
        parts = text.split()
        cmd = parts[0].lower().split("@")[0] if parts else ""
        arg = parts[1] if len(parts) > 1 else ""
        if cmd in ("/start", "/help"):
            return HELP
        if cmd == "/status":
            out = self.status_text()
            if self.cfg.peer_url:
                out += "\n\n" + self.peer_action("get_status", {})
            return out
        if cmd == "/terminals":
            return self.terminals_text()
        if cmd == "/snapshot":
            res = [self.actions.run("take_snapshot", {"terminal_id": t}) for t in self.terminals]
            out = "\n".join(res) or "لا توجد منصات"
            if self.cfg.peer_url:
                out += "\n" + self.peer_action("snapshot_all", {})
            return out
        if cmd == "/updates":
            out = self.actions.run("check_windows_updates", {})
            if self.cfg.peer_url:
                out += "\n\nالجهاز الثاني:\n" + self.peer_action("check_windows_updates", {})
            return out
        if cmd == "/improve":
            threading.Thread(target=self.run_improvements, daemon=True).start()
            if self.cfg.peer_url:
                self.peer_action("run_improvements", {})
            return "بديت البحث، بيوصلك الرد بعد دقائق."
        if cmd == "/cost":
            if self.cfg.ai_backend == "local":
                return "وكيل الصيانة يشتغل بذكاء اصطناعي محلي على جهازك: مجاني بالكامل، بدون أي حساب أو رصيد."
            if self.cfg.ai_backend != "api":
                return ("وكيل الصيانة يشتغل باشتراكك في Claude (Claude Code)، فما فيه رصيد API يخلص. "
                        "إذا وصلت حد الاستخدام، أبلغك والإصلاحات المجانية تكمّل.")
            return self.cost_text()
        if cmd == "/credit":
            try:
                amount = float(arg)
            except ValueError:
                return "اكتب المبلغ اللي شحنته بالدولار، مثال: /credit 10"
            self.spend.set_credit(amount)
            if self.cfg.peer_url:
                self.peer_action("set_credit", {"amount": amount})
            return f"تم. سجّلت رصيد {amount}$ وبنبّهك إذا قرب يخلص.\n" + self.cost_text()
        if cmd == "/pending":
            out = self.approvals.list_text()
            if self.cfg.peer_url:
                out += "\n" + self.peer_action("pending", {})
            return out
        if cmd in ("/approve", "/deny"):
            if not arg:
                return "اكتب رقم الطلب، مثال: /approve PC1-3"
            if arg.startswith(self.cfg.node_name + "-") or not self.cfg.peer_url:
                return self.approvals.decide(arg, cmd == "/approve")
            return self.peer_action("decide", {"id": arg, "approve": cmd == "/approve"})
        if cmd in ("/ignore", "/watch"):
            ignored = set(self.state.get("ignored", []))
            (ignored.add if cmd == "/ignore" else ignored.discard)(arg)
            self.state.set("ignored", sorted(ignored))
            return f"تم. المنصات غير المراقبة: {', '.join(ignored) or 'لا شيء'}"
        if cmd.startswith("/"):
            return "أمر غير معروف.\n" + HELP
        return None

    def telegram_loop(self):
        while not self.stop_event.is_set():
            if not self.telegram_active():
                time.sleep(10)
                continue
            for text in self.tg.poll():
                try:
                    reply = self.handle_command(text)
                    if reply is None:
                        if not self.brain:
                            reply = "الذكاء الاصطناعي غير مفعّل. اكتب /help للأوامر."
                        else:
                            self.tg.send("⏳ لحظة...")
                            threading.Thread(target=self._chat, args=(text,), daemon=True).start()
                            continue
                except Exception as e:
                    log.exception("command failed")
                    reply = f"⚠️ صار خطأ: {e}"
                self.tg.send(reply)

    def _chat(self, text: str):
        try:
            self.tg.send(self.brain.chat(text))
        except Exception as e:
            log.exception("chat failed")
            self.tg.send(f"⚠️ صار خطأ: {e}")

    # ================= HTTP server for the other PC =================
    def peer_api(self, path: str, body: dict) -> dict:
        if path == "/heartbeat":
            return {"name": self.cfg.node_name, "role": self.cfg.role, "time": time.time()}
        if path == "/action":
            action, args = body.get("action", ""), body.get("args") or {}
            if action == "snapshot_all":
                return {"result": "\n".join(self.actions.run("take_snapshot", {"terminal_id": t}) for t in self.terminals)}
            if action == "run_improvements":
                threading.Thread(target=self.run_improvements, daemon=True).start()
                return {"result": "started"}
            if action == "tool_defs":
                return {"result": self.actions.tool_defs()}
            if action == "other_pc":
                return {"result": self.peer_action(str(args.get("action", "")), args.get("args") or {})}
            if action == "spend":
                return {"result": {"since_credit": self.spend.since_credit(), "month": self.spend.month()}}
            if action == "set_credit":
                self.spend.set_credit(float(args.get("amount", 0)))
                return {"result": "ok"}
            if action == "pending":
                return {"result": self.approvals.list_text()}
            if action == "decide":
                return {"result": self.approvals.decide(str(args.get("id")), bool(args.get("approve")))}
            return {"result": self.actions.run(action, args, reason="requested by the other PC")}
        raise KeyError(path)

    def start_http(self):
        node = self

        class Handler(BaseHTTPRequestHandler):
            def _do(self):
                if not compare_digest(self.headers.get("X-KBF-Secret", ""), node.cfg.shared_secret):
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                    data = node.peer_api(self.path, body)
                    code = 200
                except KeyError:
                    data, code = {"error": "not found"}, 404
                except Exception as e:
                    data, code = {"error": str(e)}, 500
                raw = json.dumps(data, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _do

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer((self.cfg.listen_host, self.cfg.listen_port), Handler)
        self._srv_port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log.info("peer API on %s:%s", self.cfg.listen_host, self.cfg.listen_port)

    # ================= main =================
    def run(self):
        self.start_http()
        threading.Thread(target=self.telegram_loop, daemon=True).start()
        threading.Thread(target=self.ai_worker, daemon=True).start()
        self.tg.send("🟢 الوكيل اشتغل. اكتب /help للأوامر.")
        while not self.stop_event.is_set():
            started = time.time()
            for job in (self.check_once, self.watch_peer, self.scheduled):
                try:
                    job()
                except Exception:
                    log.exception("%s failed", job.__name__)
            self.stop_event.wait(max(5, self.cfg.check_interval - (time.time() - started)))
