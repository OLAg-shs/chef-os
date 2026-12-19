#!/usr/bin/env python3
"""Offline assert-based self-check for AgentEngine approvals, autopilot, continue, max_steps and policy."""

import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agentd import policy  # noqa: E402
from agentd.agent import AgentEngine  # noqa: E402


class FakeTools:
    def __init__(self):
        self.calls = []

    def run_shell(self, args):
        self.calls.append(args)
        return {"ok": True, "stdout": "ok", "stderr": "", "code": 0}


class ScriptedBackend:
    def __init__(self, actions):
        self.actions = list(actions)

    def next_action(self, goal, history, tool_schemas=None):
        if len(self.actions) > 1:
            return self.actions.pop(0)
        return self.actions[0]

    def describe(self):
        return {"name": "scripted", "model": "selfcheck"}


def engine_with(actions):
    tools = FakeTools()
    db = os.path.join(tempfile.mkdtemp(prefix="chef-selfcheck-"), "agent.db")
    return AgentEngine(tools, ScriptedBackend(actions), db, tempfile.mkdtemp(prefix="chef-art-")), tools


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
        ("file_ops", {"action": "read", "path": "/run/chef/agent.token"}, "blocked"),
        ("file_ops", {"action": "write", "path": "/etc/passwd", "content": "x"}, "confirm"),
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
    eng, tools = engine_with([DONE])
    first = eng.start_goal("first goal")
    assert first["status"] == "completed", first
    second = eng.continue_goal("next step")
    assert second["status"] == "completed", second
    assert "Previous goal: first goal" in second["goal"], second["goal"]
    assert "Next instruction: next step." in second["goal"], second["goal"]

    eng, tools = engine_with([shell("df -h /")])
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


if __name__ == "__main__":
    check_policy()
    check_approval_flow()
    check_autopilot()
    check_continue_and_max_steps()
    print("[selfcheck] agent policy/approval/autopilot/continue/max_steps checks passed")
