"""Model backends: local Ollama, optional OpenAI-compatible endpoint, deterministic fallback."""

import json
import os
import re
import time
import urllib.error
import urllib.request

from .tools import TOOL_SCHEMAS

TOOL_NAMES = {t["name"] for t in TOOL_SCHEMAS}
SYSTEM_PROMPT = (
    "You are Chef OS's local machine agent. You can perceive the screen and act through tools. "
    "Reply with exactly one JSON object and no markdown. Either "
    '{"thought":"...","tool":"<name>","args":{...}} or {"thought":"...","final":"..."}. '
    "Never invent tool results. Prefer the smallest safe action. Tools: "
    + json.dumps(TOOL_SCHEMAS)
)


MODEL_RETRIES = 2


def _call_with_retry(fn, attempts=MODEL_RETRIES):
    """Retry transient model errors once before falling back to the deterministic planner."""
    last = None
    for attempt in range(max(1, attempts)):
        try:
            return fn()
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(0.4)
            else:
                raise last


def _strip_json(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


def _normalize(obj):
    if not isinstance(obj, dict):
        raise ValueError("model response is not a JSON object")
    action = {"thought": str(obj.get("thought", ""))[:500]}
    if obj.get("final") is not None:
        action["final"] = str(obj["final"])[:4000]
        return action
    tool = str(obj.get("tool", ""))
    args = obj.get("args") or {}
    if tool not in TOOL_NAMES:
        raise ValueError(f"model chose unknown tool: {tool!r}")
    if not isinstance(args, dict):
        raise ValueError("tool args must be an object")
    action["tool"] = tool
    action["args"] = args
    return action


def _history_text(history):
    lines = []
    for i, step in enumerate(history[-12:], 1):
        res = step.get("result") or {}
        obs = res.get("stdout") or res.get("stderr") or res.get("error") or json.dumps({k: v for k, v in res.items() if k != "dmesg_tail"})[:600]
        lines.append(f"{i}. thought={step.get('thought','')!r} tool={step.get('tool')} args={json.dumps(step.get('args', {}))} observation={str(obs)[:1000]}")
    return "\n".join(lines) or "(none)"


class HeuristicBackend:
    """Deterministic planner used when no model server is reachable or configured."""

    name = "heuristic"

    def next_action(self, goal, history, tool_schemas=None):
        g = goal.lower()
        done = [(s.get("tool"), s.get("args") or {}) for s in history]
        has = lambda tool, pred=lambda a: True: any(t == tool and pred(a) for t, a in done)  # noqa: E731
        last = history[-1] if history else None

        def final_from_last(prefix="Done."):
            if not last:
                return {"thought": "no steps", "final": prefix}
            res = last.get("result") or {}
            if res.get("ok") and res.get("stdout"):
                detail = res["stdout"].strip()
            elif res.get("ok") and res.get("path"):
                detail = f"screenshot {res.get('path')} ({res.get('width')}x{res.get('height')}, non_blank={res.get('non_blank')})"
            elif res.get("ok"):
                detail = json.dumps({k: v for k, v in res.items() if k not in ("ok", "dmesg_tail", "processes")})[:1000]
            else:
                detail = "error: " + str(res.get("error") or res.get("stderr") or "unknown")[:500]
            return {"thought": "returning final summary", "final": f"{prefix} {detail}"[:4000]}

        wants_terminal = any(w in g for w in ("open terminal", "launch terminal", "start terminal"))
        wants_disk = any(w in g for w in ("disk", "space", "storage", "filesystem", "df "))
        wants_status = any(w in g for w in ("system status", "cpu", "memory", "ram", "load", "uptime"))
        wants_shot = any(w in g for w in ("screenshot", "capture screen", "see the screen", "screen shot"))
        wants_mouse = any(w in g for w in ("mouse", "click", "pointer"))
        wants_type = bool(re.search(r"\btype\s+", g))

        if wants_terminal and not has("run_shell", lambda a: "xterm" in str(a.get("cmd", ""))):
            return {"thought": "Opening a terminal window on the live display.",
                    "tool": "run_shell",
                    "args": {"cmd": "xterm -bg '#0d1117' -fg '#e6edf3' -fa 'DejaVu Sans Mono' -fs 10 -title 'Chef Terminal' >/dev/null 2>&1 &"}}
        if wants_disk and not has("run_shell", lambda a: "df" in str(a.get("cmd", ""))):
            return {"thought": "Checking mounted filesystem usage.",
                    "tool": "run_shell",
                    "args": {"cmd": "df -h /"}}
        if wants_status and not has("run_shell", lambda a: "uptime" in str(a.get("cmd", "")) or "meminfo" in str(a.get("cmd", ""))):
            return {"thought": "Collecting kernel, load and memory status.",
                    "tool": "run_shell",
                    "args": {"cmd": "uname -a; uptime; head -3 /proc/meminfo"}}
        if wants_mouse and not has("input_mouse"):
            m = re.search(r"(\d{2,5})\s*[,\s]\s*(\d{2,5})", g)
            x, y = (int(m.group(1)), int(m.group(2))) if m else (420, 300)
            action = "click" if "click" in g else "move"
            return {"thought": f"Moving pointer to ({x}, {y}).",
                    "tool": "input_mouse",
                    "args": {"x": x, "y": y, "action": action}}
        if wants_type and not has("input_keyboard"):
            m = re.search(r"\btype\s+[\"']([^\"']+)[\"']", goal, re.IGNORECASE)
            text = m.group(1) if m else re.split(r"\btype\s+", goal, flags=re.IGNORECASE, maxsplit=1)[-1].strip()
            return {"thought": "Typing requested text into the focused window.",
                    "tool": "input_keyboard",
                    "args": {"text": text[:200]}}
        if wants_shot and not has("capture_screen"):
            return {"thought": "Capturing the live screen for inspection.",
                    "tool": "capture_screen",
                    "args": {}}
        if not history:
            return {"thought": "Collecting basic system identity and uptime.",
                    "tool": "run_shell",
                    "args": {"cmd": "uname -a; uptime"}}
        return final_from_last()

    def describe(self):
        return {"name": self.name, "model": None, "endpoint": None, "fallback": None}


class OllamaBackend:
    fallback = HeuristicBackend()

    def __init__(self, url=None, model=None):
        self.url = (url or os.environ.get("CHEF_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
        self.model = model or os.environ.get("CHEF_MODEL") or "qwen2.5:3b"
        self.name = "ollama"

    def _call(self, goal, history):
        prompt = (
            f"Goal: {goal}\n\nPrevious tool steps:\n{_history_text(history)}\n\n"
            "Choose the next single action now as JSON."
        )
        body = json.dumps({
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            self.url + "/api/chat", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg = data.get("message") or {}
        if msg.get("tool_calls"):
            call = msg["tool_calls"][0].get("function") or {}
            args = call.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args)
            return _normalize({"thought": msg.get("content", ""), "tool": call.get("name"), "args": args})
        return _normalize(_strip_json(msg.get("content", "")))

    def next_action(self, goal, history, tool_schemas=None):
        try:
            action = _call_with_retry(lambda: self._call(goal, history))
            action["_backend"] = self.name
            return action
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError):
            action = self.fallback.next_action(goal, history, tool_schemas)
            action["_backend"] = "heuristic-fallback"
            return action

    def describe(self):
        return {"name": "auto", "model": self.model, "endpoint": self.url, "fallback": "heuristic"}


class OpenAIBackend:
    """Optional OpenAI-compatible endpoint (llama.cpp server, vLLM, remote). Disabled unless base is configured."""

    fallback = HeuristicBackend()

    def __init__(self, base=None, api_key=None, model=None):
        self.base = (base or os.environ.get("CHEF_OPENAI_BASE") or "").rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("CHEF_OPENAI_API_KEY", "")
        self.model = model or os.environ.get("CHEF_OPENAI_MODEL") or os.environ.get("CHEF_MODEL") or "local-model"
        self.name = "openai-compatible"

    def _call(self, goal, history):
        prompt = (
            f"Goal: {goal}\n\nPrevious tool steps:\n{_history_text(history)}\n\n"
            "Choose the next single action now as JSON."
        )
        body = json.dumps({
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self.base + "/chat/completions", data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        if msg.get("tool_calls"):
            call = msg["tool_calls"][0].get("function") or {}
            args = call.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args)
            return _normalize({"thought": msg.get("content", ""), "tool": call.get("name"), "args": args})
        return _normalize(_strip_json(msg.get("content", "")))

    def next_action(self, goal, history, tool_schemas=None):
        try:
            action = _call_with_retry(lambda: self._call(goal, history))
            action["_backend"] = self.name
            return action
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError):
            action = self.fallback.next_action(goal, history, tool_schemas)
            action["_backend"] = "heuristic-fallback"
            return action

    def describe(self):
        return {"name": self.name, "model": self.model, "endpoint": self.base, "fallback": "heuristic"}


def build_backend():
    choice = (os.environ.get("CHEF_AGENT_BACKEND") or "auto").lower()
    if choice == "heuristic":
        return HeuristicBackend()
    if os.environ.get("CHEF_OPENAI_BASE"):
        return OpenAIBackend()
    if choice == "openai":
        return OpenAIBackend()
    if choice == "ollama":
        return OllamaBackend()
    # auto: local Ollama first, deterministic fallback when no server is reachable.
    return OllamaBackend()
