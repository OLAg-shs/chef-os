#!/usr/bin/env python3
"""Offline assert-based self-check for AgentEngine approvals, autopilot, continue, max_steps and policy."""

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agentd import policy  # noqa: E402
from agentd.agent import AgentEngine  # noqa: E402
from agentd import backends as backends_mod  # noqa: E402
from agentd.backends import (  # noqa: E402
    HeuristicBackend, LlamaServerBackend, OllamaBackend, _heuristic_file_request, build_backend,
)
from agentd.tools import AgentTools  # noqa: E402


class FakeTools:
    def __init__(self):
        self.calls = []

    def run_shell(self, args):
        self.calls.append(args)
        return {"ok": True, "stdout": "ok", "stderr": "", "code": 0}


class ScriptedBackend:
    def __init__(self, actions):
        self.actions = list(actions)

    def next_action(self, goal, history, tool_schemas=None, conversation=None):
        if len(self.actions) > 1:
            return self.actions.pop(0)
        return self.actions[0]

    def describe(self):
        return {"name": "scripted", "model": "selfcheck"}


class CountingBackend:
    def next_action(self, goal, history, tool_schemas=None, conversation=None):
        return shell(f"echo step {len(history)}")

    def describe(self):
        return {"name": "counting", "model": "selfcheck"}


def engine_with(actions):
    tools = FakeTools()
    db = os.path.join(tempfile.mkdtemp(prefix="chef-selfcheck-"), "agent.db")
    return AgentEngine(tools, ScriptedBackend(actions), db, tempfile.mkdtemp(prefix="chef-art-")), tools


def real_engine_with(actions):
    root = tempfile.mkdtemp(prefix="chef-selfcheck-real-")
    tools = AgentTools(artifacts_dir=os.path.join(root, "art"), workspace=os.path.join(root, "ws"))
    return AgentEngine(tools, ScriptedBackend(actions), os.path.join(root, "agent.db"), os.path.join(root, "art")), tools


def heuristic_engine():
    root = tempfile.mkdtemp(prefix="chef-selfcheck-heuristic-")
    tools = AgentTools(artifacts_dir=os.path.join(root, "art"), workspace=os.path.join(root, "ws"))
    return AgentEngine(tools, HeuristicBackend(), os.path.join(root, "agent.db"), os.path.join(root, "art")), tools


def shell(cmd):
    return {"thought": "t", "tool": "run_shell", "args": {"cmd": cmd}}


DONE = {"thought": "done", "final": "finished"}


def check_policy():
    cases = [
        ("run_shell", {"cmd": "df -h /"}, "safe"),
        ("run_shell", {"cmd": "rm -rf /"}, "blocked"),
        ("run_shell", {"cmd": "rm -rf /tmp/x"}, "confirm"),
        ("run_shell", {"cmd": "cat /etc/./shadow"}, "blocked"),
        ("run_shell", {"cmd": "cat < /etc/shadow"}, "blocked"),
        ("run_shell", {"cmd": "cat shadow", "cwd": "/etc"}, "confirm"),
        ("run_shell", {"cmd": "PATH=/tmp cat /etc/passwd"}, "confirm"),
        ("file_ops", {"action": "write", "path": "/root/chef-workspace/os-build/PLAN.md", "content": "x"}, "safe"),
        ("file_ops", {"action": "create", "path": "/tmp/chef-selfcheck.txt", "content": "x"}, "safe"),
        ("file_ops", {"action": "create", "path": "/etc/passwd", "content": "x"}, "confirm"),
        ("file_ops", {"action": "open", "path": "/root/chef-workspace/test.txt"}, "safe"),
        ("file_ops", {"action": "view", "path": "/etc/shadow"}, "blocked"),
        ("file_ops", {"action": "read", "path": "/run/chef/agent.token"}, "blocked"),
        ("file_ops", {"action": "write", "path": "/etc/passwd", "content": "x"}, "confirm"),
        ("dev_server", {"action": "list"}, "safe"),
        ("dev_server", {"action": "logs", "name": "web"}, "safe"),
        ("dev_server", {"action": "stop", "name": "web"}, "safe"),
        ("dev_server", {"action": "start", "dir": "/root/chef-workspace/site"}, "safe"),
        ("dev_server", {"action": "start", "dir": "/etc"}, "confirm"),
        ("dev_server", {"action": "start", "cwd": "/etc"}, "confirm"),
        ("dev_server", {"action": "start", "name": "bad name!"}, "blocked"),
        ("dev_server", {"action": "start", "port": 99999}, "blocked"),
        ("dev_server", {"action": "frobnicate"}, "blocked"),
        ("dev_server", {"action": "start", "cmd": "rm -rf /"}, "blocked"),
        ("dev_server", {"action": "start", "cmd": "python3 -m http.server $PORT"}, "confirm"),
    ]
    for tool, args, want in cases:
        got = policy.classify(tool, args)["level"]
        assert got == want, f"policy {tool} {args}: got {got}, want {want}"


def check_approval_flow():
    eng, tools = engine_with([shell("rm -rf /tmp/chef-selfcheck-none"), DONE])
    task = eng.start_goal("confirm action")
    assert task["status"] == "awaiting_approval", task
    aid = task["pending"]["approval_id"]
    res = eng.resolve_approval(aid, False)
    assert res["status"] == "completed", res
    assert tools.calls == [], tools.calls

    eng, tools = engine_with([shell("rm -rf /tmp/chef-selfcheck-none"), DONE])
    task = eng.start_goal("confirm action")
    res = eng.resolve_approval(task["pending"]["approval_id"], True)
    assert res["status"] == "completed", res
    assert len(tools.calls) == 1, tools.calls

    eng, tools = engine_with([shell("rm -rf /"), DONE])
    eng.set_autopilot(True)
    task = eng.start_goal("blocked action")
    assert task["status"] == "blocked", task
    assert tools.calls == [], tools.calls


def check_autopilot():
    eng, tools = engine_with([shell("rm -rf /tmp/chef-selfcheck-none"), DONE])
    assert eng.health()["autopilot"] is False
    assert eng.set_autopilot(True)["autopilot"] is True
    assert eng.health()["autopilot"] is True
    task = eng.start_goal("confirm under autopilot")
    assert task["status"] == "completed", task
    assert len(tools.calls) == 1, tools.calls
    assert any((s.get("policy") or {}).get("auto_approved") for s in task["steps"]), task["steps"]
    assert eng.set_autopilot(False)["autopilot"] is False


def check_continue_and_max_steps():
    eng, tools = engine_with([shell("df -h /"), DONE, shell("df -h /"), DONE])
    first = eng.start_goal("first goal")
    assert first["status"] == "completed", first
    second = eng.continue_goal("next step")
    assert second["status"] == "completed", second
    assert "Previous goal: first goal" in second["goal"], second["goal"]
    assert "Next instruction: next step." in second["goal"], second["goal"]

    tools = FakeTools()
    db = os.path.join(tempfile.mkdtemp(prefix="chef-selfcheck-loop-"), "agent.db")
    eng = AgentEngine(tools, CountingBackend(), db, tempfile.mkdtemp(prefix="chef-art-"))
    stopped = eng.start_goal("loop", max_steps=3)
    assert stopped["status"] == "stopped", stopped
    assert stopped["steps_count"] == 3, stopped["steps_count"]

    eng, tools = engine_with([shell("rm -rf /tmp/chef-selfcheck-none"), DONE])
    pending = eng.start_goal("waiting task")
    assert pending["status"] == "awaiting_approval", pending
    try:
        eng.continue_goal("too early")
    except ValueError as exc:
        assert "still active" in str(exc), exc
    else:
        raise AssertionError("continue_goal allowed while previous task is awaiting approval")


def check_completion_gate():
    path = f"/tmp/chef-selfcheck-premature-{os.getpid()}.txt"
    eng, _ = engine_with([DONE])
    task = eng.start_goal(f"Create a file at {path} containing hello")
    assert task["status"] == "failed", task
    assert "without running any tools" in task["result"], task["result"]
    assert not os.path.exists(path), path

    eng, _ = engine_with([shell("true"), DONE])
    task = eng.start_goal(f"Create a file at {path} containing hello")
    assert task["status"] == "failed", task
    assert "does not exist" in task["result"], task["result"]
    assert not os.path.exists(path), path

    eng, _ = engine_with([{"thought": "", "final": "Linux shines bright,\nA kernel in quiet code,\nChef OS runs."}])
    task = eng.start_goal("write a haiku about linux")
    assert task["status"] == "completed", task
    assert "kernel" in (task["result"] or ""), task["result"]

    write = {"thought": "write", "tool": "file_ops",
             "args": {"action": "write", "path": path, "content": "hello"}}
    eng, _ = real_engine_with([write, DONE])
    task = eng.start_goal(f"Create a file at {path} containing hello and verify it")
    assert task["status"] == "failed", task
    assert "read back" in task["result"], task["result"]
    os.unlink(path)


def check_repeated_failure():
    bad = {"thought": "bad", "tool": "file_ops", "args": {"action": "frobnicate", "path": "/tmp/x"}}
    eng, _ = engine_with([bad])
    task = eng.start_goal("do something")
    assert task["status"] == "failed", task
    assert "3 identical" in task["result"], task["result"]
    assert task["steps_count"] == 3, task["steps_count"]

    path = f"/tmp/chef-selfcheck-repeat-{os.getpid()}.txt"
    read = {"thought": "read", "tool": "file_ops", "args": {"action": "read", "path": path}}
    write = {"thought": "write", "tool": "file_ops", "args": {"action": "write", "path": path, "content": "hi"}}
    eng, _ = real_engine_with([write, read, read, read])
    task = eng.start_goal(f"Create a file at {path} containing hi and verify it")
    assert task["status"] == "completed", task
    assert "Created and verified" in task["result"] and "hi" in task["result"], task["result"]
    os.unlink(path)


def check_file_write_and_verify():
    path = f"/tmp/chef-selfcheck-write-{os.getpid()}.txt"
    actions = [
        {"thought": "create", "tool": "file_ops", "args": {"action": "create", "path": path, "content": "hello-chef"}},
        {"thought": "read", "tool": "file_ops", "args": {"action": "read", "path": path}},
        DONE,
    ]
    eng, _ = real_engine_with(actions)
    task = eng.start_goal(f"Create a file at {path} containing hello-chef and verify it")
    assert task["status"] == "completed", task
    assert task["steps_count"] == 2, task["steps_count"]
    assert open(path, encoding="utf-8").read() == "hello-chef"
    os.unlink(path)

    eng, _ = heuristic_engine()
    task = eng.start_goal(f"Create a file at {path} containing exactly the text hello-chef, then read it back to verify.")
    assert task["status"] == "completed", task
    assert task["steps_count"] == 2, task["steps_count"]
    assert "hello-chef" in (task["result"] or ""), task["result"]
    assert open(path, encoding="utf-8").read() == "hello-chef"
    os.unlink(path)

    req = _heuristic_file_request("create test.txt in /root/chef-workspace and verify it")
    assert req and req[0] == "/root/chef-workspace/test.txt", req
    baredir = tempfile.mkdtemp(prefix="chef-selfcheck-bare-")
    eng, _ = heuristic_engine()
    task = eng.start_goal(f"create bare.txt in {baredir} and verify it")
    assert task["status"] == "completed", task
    assert task["steps_count"] == 2, task["steps_count"]
    barefile = os.path.join(baredir, "bare.txt")
    assert os.path.exists(barefile), task
    os.unlink(barefile)
    os.rmdir(baredir)

    from agentd import backends as backends_mod
    assert backends_mod._file_target("open test.txt") == "/root/chef-workspace/test.txt"
    assert backends_mod._is_read_goal("open test.txt")
    read_path = f"/tmp/chef-selfcheck-open-{os.getpid()}.txt"
    with open(read_path, "w", encoding="utf-8") as fh:
        fh.write("open-me\n")
    eng, _ = heuristic_engine()
    task = eng.start_goal(f"open {read_path}")
    assert task["status"] == "completed" and "open-me" in task["result"], task
    assert task["steps_count"] == 1, task
    os.unlink(read_path)
    eng, _ = heuristic_engine()
    task = eng.start_goal(f"open {read_path}")
    assert task["status"] == "failed" and "Could not read" in task["result"], task
    assert task["steps_count"] == 1, task

    eng, _ = heuristic_engine()
    task = eng.start_goal("what can you do?")
    assert task["status"] == "completed" and "create, read, list" in task["result"], task
    assert task["steps_count"] == 0, task

    eng, _ = heuristic_engine()
    task = eng.start_goal("what is the spec of this machine?")
    assert task["status"] == "completed" and task["steps_count"] == 1, task
    assert "Linux" in (task["result"] or ""), task["result"]


def check_backend_selection():
    keys = ("CHEF_AGENT_BACKEND", "CHEF_LLAMA_URL", "CHEF_LLAMA_KEY_FILE", "CHEF_LLAMA_API_KEY",
            "CHEF_OLLAMA_URL", "CHEF_OPENAI_BASE", "CHEF_MODEL_STATUS_FILE")
    saved = {k: os.environ.get(k) for k in keys}
    status_dir = tempfile.mkdtemp(prefix="chef-selfcheck-backend-")
    status_path = os.path.join(status_dir, "model.status.json")
    key_path = os.path.join(status_dir, "llama.key")
    try:
        for k in keys:
            os.environ.pop(k, None)
        os.environ["CHEF_MODEL_STATUS_FILE"] = status_path
        assert type(build_backend()) is HeuristicBackend
        os.environ["CHEF_OLLAMA_URL"] = "http://10.0.2.100:11434"
        assert type(build_backend()) is OllamaBackend
        os.environ["CHEF_LLAMA_URL"] = "http://127.0.0.1:11435"
        assert type(build_backend()) is LlamaServerBackend
        os.environ["CHEF_AGENT_BACKEND"] = "heuristic"
        assert type(build_backend()) is HeuristicBackend
        os.environ["CHEF_AGENT_BACKEND"] = "openai"
        os.environ["CHEF_OPENAI_BASE"] = "http://127.0.0.1:9"
        assert type(build_backend()).__name__ == "OpenAIBackend"

        remote = LlamaServerBackend(url="http://192.0.2.1:11435")
        assert remote.key_file == "" and remote._key() == "", remote.key_file
        with open(key_path, "w", encoding="utf-8") as fh:
            fh.write("local-key\n")
        local = LlamaServerBackend(url="http://127.0.0.1:11435", key_file=key_path)
        assert local._key() == "local-key", local._key()
        backend = LlamaServerBackend(url="http://127.0.0.1:11435", model="qwen-test")
        with open(status_path, "w", encoding="utf-8") as fh:
            json.dump({"endpoint": "http://127.0.0.1:11435", "state": "ready"}, fh)
        d = backend.describe()
        assert d["mode"] == "local" and d["ready"] is True and d["supervisor_state"] == "ready", d
        with open(status_path, "w", encoding="utf-8") as fh:
            json.dump({"endpoint": "http://127.0.0.1:11435", "state": "error", "error": "exited"}, fh)
        d = backend.describe()
        assert d["mode"] == "offline" and d["ready"] is False and d["supervisor_error"] == "exited", d
    finally:
        for k, value in saved.items():
            if value is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = value
        for p in (key_path, status_path, status_dir):
            try:
                os.unlink(p) if os.path.isfile(p) else os.rmdir(p)
            except OSError:
                pass


def check_llama_backend():
    seen = []
    old_status = os.environ.get("CHEF_MODEL_STATUS_FILE")
    status_dir = tempfile.mkdtemp(prefix="chef-selfcheck-llama-")
    os.environ["CHEF_MODEL_STATUS_FILE"] = os.path.join(status_dir, "absent.json")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append((self.path, self.headers.get("Authorization"), payload))
            if not payload.get("tools"):
                message = {"role": "assistant", "content": "Hi from the local greeting model."}
                finish = "stop"
            elif len(seen) == 2:
                message = {
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": "call_1", "type": "function",
                                    "function": {"name": "run_shell", "arguments": json.dumps({"cmd": "echo hi"})}}],
                }
                finish = "tool_calls"
            else:
                message = {"role": "assistant", "content": "Hello from the local model."}
                finish = "stop"
            body = json.dumps({"choices": [{"message": message, "finish_reason": finish}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    proxy_keys = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "no_proxy", "NO_PROXY")
    saved_proxy = {k: os.environ.get(k) for k in proxy_keys}
    try:
        for k in proxy_keys:
            os.environ.pop(k, None)
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        url = f"http://127.0.0.1:{server.server_address[1]}"
        backend = LlamaServerBackend(url=url, api_key="selfcheck-key")
        greeting = backend.next_action("hi", [])
        assert greeting.get("final") == "Hi from the local greeting model.", greeting
        assert "tools" not in seen[0][2] and seen[0][2]["max_tokens"] == 24, seen[0][2]
        assert not backends_mod._needs_tools("what is 2+2?"), "math should be plain chat"
        assert not backends_mod._needs_tools("tell me a joke"), "chat should not force tools"
        assert backends_mod._needs_tools("run uname -a"), "machine action should use tools"
        first = backend.next_action("run echo hi", [])
        assert first.get("tool") == "run_shell" and first["args"]["cmd"] == "echo hi", first
        second = backend.next_action("run echo hi", [{"thought": "", "tool": "run_shell", "args": {"cmd": "echo hi"},
                                                     "result": {"ok": True, "stdout": "hi"}}])
        assert second.get("final") == "Hello from the local model.", second
        assert backend.describe().get("mode") == "local", backend.describe()
        assert len(seen) >= 3 and all(s[0] == "/v1/chat/completions" for s in seen), seen
        assert all(s[1] == "Bearer selfcheck-key" for s in seen), seen
        assert any(t.get("function", {}).get("name") == "file_ops" for t in seen[1][2].get("tools", [])), seen[1][2]
        count = len(seen)
        cap = backend.next_action("what can you do?", [])
        assert cap.get("_backend") == "heuristic" and "local AI assistant" in cap.get("final", ""), cap
        assert len(seen) == count, "deterministic capability reply must not call the local model"
        backend.next_action("another one", [], conversation=[("tell me a joke", "Why did the chicken cross the road?")])
        msgs = seen[-1][2]["messages"]
        assert any(m.get("role") == "assistant" and "chicken" in m.get("content", "") for m in msgs), msgs
        count = len(seen)
        read = backend.next_action("open test.txt", [])
        assert read.get("_backend") == "heuristic" and read.get("tool") == "file_ops", read
        assert read["args"] == {"action": "read", "path": "/root/chef-workspace/test.txt"}, read
        assert len(seen) == count, "deterministic goals must not call the local model"
    finally:
        for k, value in saved_proxy.items():
            if value is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = value
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if old_status is None:
            os.environ.pop("CHEF_MODEL_STATUS_FILE", None)
        else:
            os.environ["CHEF_MODEL_STATUS_FILE"] = old_status
        os.rmdir(status_dir)
    assert backend.describe().get("mode") == "local"


def check_dev_server():
    import socket
    import urllib.request

    root = tempfile.mkdtemp(prefix="chef-selfcheck-dev-")
    ws = os.path.join(root, "ws")
    os.makedirs(ws, exist_ok=True)
    with open(os.path.join(ws, "index.html"), "w", encoding="utf-8") as fh:
        fh.write("chef-dev-ok")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    fwd_port = sock.getsockname()[1]
    sock.close()
    old_env = os.environ.get("CHEF_DEV_FORWARD_PORTS")
    os.environ["CHEF_DEV_FORWARD_PORTS"] = str(fwd_port)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    tools = AgentTools(artifacts_dir=os.path.join(root, "art"), workspace=ws)
    try:
        res = tools.dev_server({"action": "start", "name": "site", "dir": ws})
        assert res.get("ok"), res
        assert res["port"] == fwd_port, res
        assert res["url"] == f"http://localhost:{fwd_port}", res
        assert res["host_url"] == res["url"], res
        assert res["listening"] is True, res
        body = opener.open(res["url"] + "/index.html", timeout=5).read().decode("utf-8")
        assert body == "chef-dev-ok", body

        listed = tools.dev_server({"action": "list"})
        assert listed.get("ok") and any(s["name"] == "site" and s["running"] for s in listed["servers"]), listed
        dup = tools.dev_server({"action": "start", "name": "site", "dir": ws})
        assert not dup.get("ok") and "already running" in dup.get("error", ""), dup
        logs = tools.dev_server({"action": "logs", "name": "site"})
        assert logs.get("ok") and logs["running"] is True, logs

        stopped = tools.dev_server({"action": "stop", "name": "site"})
        assert stopped.get("ok") and stopped.get("stopped") is True, stopped
        listed = tools.dev_server({"action": "list"})
        assert listed.get("servers") == [], listed

        bad = tools.dev_server({"action": "start", "name": "outside", "dir": "/etc"})
        assert not bad.get("ok") and "outside workspace" in bad.get("error", ""), bad

        os.environ["CHEF_DEV_FORWARD_PORTS"] = "1"
        custom = tools.dev_server({"action": "start", "name": "custom", "cmd": "python3 -m http.server $PORT --bind 127.0.0.1", "cwd": ws})
        assert custom.get("ok"), custom
        assert "host_url" not in custom, custom
        body = opener.open(custom["url"] + "/index.html", timeout=5).read().decode("utf-8")
        assert body == "chef-dev-ok", body
        assert tools.dev_server({"action": "stop", "name": "custom"}).get("ok")
    finally:
        for name in list(tools._servers):
            tools.dev_server({"action": "stop", "name": name})
        if old_env is None:
            os.environ.pop("CHEF_DEV_FORWARD_PORTS", None)
        else:
            os.environ["CHEF_DEV_FORWARD_PORTS"] = old_env
        shutil.rmtree(root, ignore_errors=True)


def check_honest_offline_planner():
    eng, _ = heuristic_engine()
    task = eng.start_goal("Delete the moon")
    assert task["status"] == "failed", task
    assert task["steps_count"] == 0, task["steps_count"]
    assert "Offline planner could not perform this goal" in (task["result"] or ""), task["result"]
    assert "Nothing was executed" in (task["result"] or ""), task["result"]

    tools = FakeTools()
    db = os.path.join(tempfile.mkdtemp(prefix="chef-selfcheck-fallback-"), "agent.db")
    backend = OllamaBackend(url="http://127.0.0.1:9")
    eng = AgentEngine(tools, backend, db, tempfile.mkdtemp(prefix="chef-art-"))
    task = eng.start_goal("Report system status with CPU, memory and uptime.")
    assert task["status"] == "completed", task
    assert "Offline fallback used because the model backend failed" in (task["result"] or ""), task["result"]
    assert "last_error" in eng.health()["backend"], eng.health()["backend"]
    events = eng.events_since(0)["events"]
    assert any(e.get("kind") == "backend_fallback" for e in events), events


if __name__ == "__main__":
    check_policy()
    check_approval_flow()
    check_autopilot()
    check_continue_and_max_steps()
    check_completion_gate()
    check_repeated_failure()
    check_file_write_and_verify()
    check_backend_selection()
    check_llama_backend()
    check_dev_server()
    check_honest_offline_planner()
    print("[selfcheck] agent policy/approval/autopilot/continue/max_steps/completion/file/backend/fallback checks passed")
