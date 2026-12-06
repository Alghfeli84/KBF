"""Entry point: python -m kbf_agent run|check --config config.yaml"""
from __future__ import annotations

import argparse
import logging
from logging.handlers import RotatingFileHandler

from .config import load_config


def main():
    ap = argparse.ArgumentParser(prog="kbf_agent")
    ap.add_argument("command", choices=["run", "check", "mcp"],
                    help="run = keep watching; check = print status once; mcp = tools for Claude Code")
    ap.add_argument("--config", default="config.yaml")
    a = ap.parse_args()

    if a.command == "mcp":  # started by Claude Code; stdout is the protocol, so no console logging
        from .mcp_server import serve
        serve(a.config)
        return

    cfg = load_config(a.config)
    handlers = [logging.StreamHandler(),
                RotatingFileHandler(cfg.state_file.parent / "agent.log", maxBytes=5_000_000,
                                    backupCount=3, encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from .node import Node
    node = Node(cfg)
    if a.command == "check":
        # Look only: find terminals and print, change nothing and send nothing.
        from . import terminals
        node.terminals = terminals.discover(node.state.section("terminals"), cfg.extra_terminals)
        print(node.status_text())
        print("AI:", f"{cfg.ai_backend} ready" if node.brain else f"off ({node.brain_error or 'disabled'})", "| Telegram token:", "set" if cfg.telegram_token else "missing",
              "| peer:", ("answers" if node.peer_alive() else "no answer") if cfg.peer_url else "not configured")
        return
    node.run()


if __name__ == "__main__":
    main()
