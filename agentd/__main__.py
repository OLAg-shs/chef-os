"""CLI entry point for chef-agentd."""

import argparse
import os

from .server import run_daemon


def main(argv=None):
    p = argparse.ArgumentParser(prog="chef-agentd", description="Chef OS agentic runtime daemon")
    p.add_argument("--socket", default=os.environ.get("CHEF_AGENT_SOCKET", "/run/chef/agent.sock"))
    p.add_argument("--artifacts", default=os.environ.get("CHEF_AGENT_ARTIFACTS", "/run/chef/artifacts"))
    p.add_argument("--workspace", default=os.environ.get("CHEF_AGENT_WORKSPACE", "/root/chef-workspace"))
    p.add_argument("--db", default=os.environ.get("CHEF_AGENT_DB", "/run/chef/agent.db"))
    p.add_argument("--http-bind", default=os.environ.get("CHEF_AGENT_HTTP_BIND", "127.0.0.1:8787"),
                   help="HOST:PORT, 0.0.0.0:8787 for QEMU hostfwd, or none to disable")
    p.add_argument("--token-file", default=os.environ.get("CHEF_AGENT_TOKEN_FILE", "/run/chef/agent.token"))
    p.add_argument("--announce", default=os.environ.get("CHEF_AGENT_ANNOUNCE", ""),
                   help="append CHEF_AGENT_HTTP_TOKEN=... line here (e.g. /dev/console for serial verify)")
    p.add_argument("--backend", default=os.environ.get("CHEF_AGENT_BACKEND", "auto"),
                   help="auto|heuristic|llama|ollama|openai (env CHEF_LLAMA_URL, CHEF_OLLAMA_URL, CHEF_OPENAI_BASE also apply)")
    args = p.parse_args(argv)
    os.environ["CHEF_AGENT_BACKEND"] = args.backend
    return run_daemon(args)


if __name__ == "__main__":
    raise SystemExit(main())
