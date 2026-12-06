import json
import os
import zipfile

import pytest
import requests

os.environ.setdefault("KBF_SHARED_SECRET", "test-secret")

from kbf_agent import snapshots, terminals  # noqa: E402
from kbf_agent.config import load_config  # noqa: E402
from kbf_agent.node import Node  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(f"""
data_dir: {tmp_path / 'data'}
node: {{name: PC1, role: lead, listen_host: 127.0.0.1, listen_port: 0}}
ai: {{enabled: false}}
snapshots: {{dir: {tmp_path / 'snaps'}, keep: 3}}
""", encoding="utf-8")
    return load_config(p)


def make_terminal(tmp_path):
    data = tmp_path / "mt5"
    (data / "config").mkdir(parents=True)
    (data / "config" / "common.ini").write_text("Login=123")
    (data / "MQL5" / "Experts").mkdir(parents=True)
    (data / "MQL5" / "Experts" / "MyEA.ex5").write_bytes(b"EA-v1")
    (data / "logs").mkdir()
    return terminals.Terminal("abc12345", "MT5", str(data / "terminal64.exe"), [], str(data), str(data), name="MT5")


def test_analyse_lines_detects_connection_and_errors():
    lines = [
        "CS\t0\t10:00:00.1\tNetwork\t'123': authorized on Broker-Live",
        "CS\t0\t10:05:00.1\tNetwork\t'123': connection to Broker-Live lost",
        "EX\t2\t10:06:00.1\tMyEA (EURUSD,H1)\tarray out of range in 'MyEA.mq5' (120,15)",
        "EX\t0\t10:06:01.1\tMyEA (EURUSD,H1)\tOrderSend error 0",
        "CS\t0\t10:07:00.1\tTrades\tautomated trading is disabled",
    ]
    r = terminals.analyse_lines(lines)
    assert r["last_conn"] == "disconnected"
    assert r["autotrading_off"]
    assert any("array out of range" in e for e in r["errors"])
    assert not any("error 0" in e for e in r["errors"])


def test_read_new_lines_utf16_and_offsets(tmp_path):
    log = tmp_path / "20261206.log"
    log.write_bytes("old line\n".encode("utf-16"))
    offsets = {}
    assert terminals.read_new_lines(log, offsets) == []  # first sight: start at the end
    log.write_bytes("old line\nnew line\n".encode("utf-16"))
    assert terminals.read_new_lines(log, offsets) == ["new line"]
    assert terminals.read_new_lines(log, offsets) == []


def test_snapshot_restore_roundtrip(tmp_path):
    t = make_terminal(tmp_path)
    snap_dir = tmp_path / "snaps"
    snapshots.take(t, snap_dir, keep=3, label="good")
    ea = os.path.join(t.data_dir, "MQL5", "Experts", "MyEA.ex5")
    with open(ea, "wb") as f:
        f.write(b"broken")
    res = snapshots.restore(t, snap_dir)
    assert "restored" in res
    with open(ea, "rb") as f:
        assert f.read() == b"EA-v1"
    # the broken state was kept too, so the restore itself can be undone
    assert any(n.endswith("before-restore.zip") for n in snapshots.list_for(t, snap_dir))


def test_snapshot_never_writes_outside(tmp_path):
    t = make_terminal(tmp_path)
    d = tmp_path / "snaps" / t.id
    d.mkdir(parents=True)
    with zipfile.ZipFile(d / "20260101-000000-good.zip", "w") as z:
        z.writestr("../../evil.txt", "x")
    snapshots.restore(t, tmp_path / "snaps", "20260101-000000-good.zip")
    assert not (tmp_path / "evil.txt").exists()


def test_approval_needed_actions_do_not_run(cfg, monkeypatch):
    node = Node(cfg)
    sent = []
    monkeypatch.setattr(node.tg, "send", sent.append)
    ran = []
    monkeypatch.setattr(node.actions.all["reboot_pc"], "fn", lambda: ran.append(1) or "rebooting")
    out = node.actions.run("reboot_pc", {})
    assert "NOT run" in out and not ran
    req_id = next(iter(node.approvals.pending))
    assert "/approve " + req_id in sent[-1]
    assert "rebooting" in node.approvals.decide(req_id, True)
    assert ran == [1]


def test_unknown_action_rejected(cfg):
    assert "unknown action" in Node(cfg).actions.run("format_disk", {})


def test_same_issue_reported_once(cfg, monkeypatch):
    node = Node(cfg)
    sent = []
    monkeypatch.setattr(node.tg, "send", sent.append)
    node._handle_issues([("disk", "low disk")])
    node._handle_issues([("disk", "low disk")])
    assert len(sent) == 1


def test_peer_api_requires_secret(cfg):
    node = Node(cfg)
    node.start_http()
    port = node._srv_port
    url = f"http://127.0.0.1:{port}/heartbeat"
    assert requests.get(url, timeout=5).status_code == 403
    r = requests.get(url, headers={"X-KBF-Secret": "test-secret"}, timeout=5)
    assert r.status_code == 200 and json.loads(r.text)["name"] == "PC1"


def test_ai_loop_runs_only_allowed_tools(cfg, monkeypatch):
    from types import SimpleNamespace as NS

    from kbf_agent import ai

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    node = Node(cfg)
    brain = ai.Brain(node)
    replies = iter([
        NS(stop_reason="tool_use", container=None, content=[
            NS(type="tool_use", id="t1", name="format_disk", input={}),
            NS(type="tool_use", id="t2", name="list_terminals", input={})]),
        NS(stop_reason="end_turn", container=None, content=[NS(type="text", text="تم")]),
    ])
    calls = []

    def fake_create(**kw):
        calls.append(kw)
        return next(replies)

    monkeypatch.setattr(brain, "_create", fake_create)
    assert brain.fix_incident("terminal down") == "تم"
    results = calls[1]["messages"][2]["content"]  # [user, assistant, tool results, ...]
    assert "unknown action" in results[0]["content"]
    assert "لا توجد منصات" in results[1]["content"]


def test_spend_and_low_credit_warning(cfg, monkeypatch):
    from types import SimpleNamespace as NS

    from kbf_agent.usage import cost_of

    usage = NS(input_tokens=20_000, output_tokens=2_000, cache_creation_input_tokens=0,
               cache_read_input_tokens=0, server_tool_use=NS(web_search_requests=2))
    assert round(cost_of("claude-opus-5-5", usage), 4) == round(0.08 + 0.04 + 0.02, 4)

    node = Node(cfg)
    sent = []
    monkeypatch.setattr(node.tg, "send", sent.append)
    node.handle_command("/credit 1.5")
    node.spend.add("claude-opus-5-5", usage)  # 0.14 spent, 1.36 left: below the $1 line? no
    node.check_credit()
    assert not sent
    for _ in range(4):
        node.spend.add("claude-opus-5-5", usage)  # 0.70 spent, 0.80 left
    node.check_credit()
    node.check_credit()
    assert len(sent) == 1 and "قرب يخلص" in sent[0]
    assert "الباقي من الرصيد: 0.80$" in node.cost_text()


def test_mcp_server_exposes_allowed_actions(cfg):
    import io

    from kbf_agent import mcp_server

    node = Node(cfg)
    node.start_http()
    cfg_file = cfg.config_path
    text = cfg_file.read_text().replace("listen_port: 0", f"listen_port: {node._srv_port}")
    cfg_file.write_text(text)
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_terminals", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "format_disk", "arguments": {}}},
    ]
    out = io.StringIO()
    mcp_server.serve(str(cfg_file), io.StringIO("\n".join(json.dumps(m) for m in msgs)), out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4]  # the notification got no reply
    names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"restart_terminal", "restore_snapshot", "reboot_pc"} <= names
    assert "لا توجد منصات" in replies[2]["result"]["content"][0]["text"]
    assert "unknown action" in replies[3]["result"]["content"][0]["text"]


def _fake_claude(tmp_path, body: str):
    exe = tmp_path / "claude"
    exe.write_text("#!/usr/bin/env python3\nimport json, os, sys\nprompt = sys.stdin.read()\n" + body)
    exe.chmod(0o755)
    return str(exe)


def test_claude_code_brain_uses_subscription_not_api_key(cfg, tmp_path, monkeypatch):
    from kbf_agent.ai_claude_code import ClaudeCodeBrain

    exe = _fake_claude(tmp_path, "print(json.dumps({'type': 'result', 'is_error': False, "
                                 "'result': 'key=' + str('ANTHROPIC_API_KEY' in os.environ) + ' ' + sys.argv[1]}))")
    cfg.raw["claude_code"] = {"path": exe}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-be-used")
    node = Node(cfg)
    brain = ClaudeCodeBrain(node)
    assert brain.fix_incident("MT5 down") == "key=False -p"
    mcp = json.loads(brain.mcp_file.read_text())["mcpServers"]["kbf"]
    assert mcp["args"][-1] == str(cfg.config_path)


def test_claude_code_limit_falls_back(cfg, tmp_path, monkeypatch):
    from kbf_agent.ai_claude_code import ClaudeCodeBrain

    exe = _fake_claude(tmp_path, "print(json.dumps({'type': 'result', 'is_error': True, "
                                 "'result': 'Claude usage limit reached'})); sys.exit(1)")
    cfg.raw["claude_code"] = {"path": exe}
    node = Node(cfg)
    sent = []
    monkeypatch.setattr(node.tg, "send", sent.append)
    out = ClaudeCodeBrain(node).fix_incident("x")
    assert "حد الاستخدام" in out and len(sent) == 1


class FakeOllama:
    """Answers /api/chat from a script of replies and records what it was sent."""

    def __init__(self, replies):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        fake = self
        self.replies = list(replies)
        self.requests = []

        class H(BaseHTTPRequestHandler):
            def _send(self, data):
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self._send({"models": []})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(body)
                self._send({"message": fake.replies.pop(0)})

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


def test_local_brain_repairs_with_allowed_tools_only(cfg):
    from kbf_agent.ai_local import LocalBrain

    fake = FakeOllama([
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "format_disk", "arguments": {}}},
            {"function": {"name": "list_terminals", "arguments": "{}"}}]},
        # small models sometimes write the call as text
        {"role": "assistant", "content": '{"name": "top_processes", "arguments": {}}'},
        {"role": "assistant", "content": "تم الفحص، ما فيه منصات."},
    ])
    cfg.raw["local_ai"] = {"url": fake.url, "model": "qwen2.5:7b"}
    node = Node(cfg)
    brain = LocalBrain(node)
    assert brain.fix_incident("MT5 down") == "تم الفحص، ما فيه منصات."
    last = fake.requests[-1]
    assert last["model"] == "qwen2.5:7b" and last["keep_alive"] == "2m"
    assert last["options"]["num_thread"] >= 2
    tool_msgs = [m for m in last["messages"] if m["role"] == "tool"]
    assert "unknown tool" in tool_msgs[0]["content"]
    assert "لا توجد منصات" in tool_msgs[1]["content"]
    assert tool_msgs[2]["tool_name"] == "top_processes"
    assert {t["function"]["name"] for t in last["tools"]} >= {"restart_terminal", "reboot_pc"}


def test_local_research_keeps_only_trusted_allowed_ideas(cfg):
    from kbf_agent.ai_local import LocalBrain, read_web_page

    good = {"title_ar": "خطة طاقة", "why_ar": "أداء ثابت", "risk": "low",
            "source_url": "https://learn.microsoft.com/windows-hardware/power", "action": "set_power_high_performance"}
    fake = FakeOllama([
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "propose_improvement", "arguments": good}},
            {"function": {"name": "propose_improvement", "arguments": {**good, "source_url": "https://random-blog.example"}}},
            {"function": {"name": "propose_improvement", "arguments": {**good, "action": "format_disk"}}}]},
        {"role": "assistant", "content": "done"},
    ])
    cfg.raw["local_ai"] = {"url": fake.url}
    ideas = LocalBrain(Node(cfg)).research_improvements("Windows 11, 16 GB")
    assert ideas == [good]
    assert read_web_page("https://evil.example/x").startswith("refused")


def test_brain_waits_for_ollama(cfg):
    cfg.ai_enabled, cfg.ai_backend = True, "local"
    cfg.raw["local_ai"] = {"url": "http://127.0.0.1:9"}
    node = Node(cfg)
    assert node.brain is None and "Ollama is not running" in node.brain_error
