"""Model backends: local Ollama, optional OpenAI-compatible endpoint, deterministic fallback."""

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from .tools import TOOL_SCHEMAS

TOOL_NAMES = {t["name"] for t in TOOL_SCHEMAS}
SYSTEM_PROMPT = (
    "You are Chef OS's local root machine agent on a live Alpine Linux desktop. "
    "You perceive the screen and act through tools with full root access. "
    "Reply with exactly one JSON object and no markdown. Either "
    '{"thought":"...","tool":"<name>","args":{...}} or {"thought":"...","final":"..."}. '
    "Never invent tool results. Never claim an action succeeded unless a tool observation shows ok:true. "
    "If a tool returns ok:false, read the error, change the arguments, and try again; do not repeat the same failing call. "
    "Prefer the smallest safe action. "
    "For run_shell omit cwd (it defaults to /root/chef-workspace; never use / or /etc as cwd); "
    "use run_shell for system inspection such as uname -a, free -m, df -h, uptime, cat /proc/stat. "
    "file_ops action must be exactly one of list|read|write|patch|search. To create or save a file use "
    '{"action":"write","path":"/root/chef-workspace/<name>","content":"..."}; to verify it use '
    '{"action":"read","path":"..."} or run_shell "cat <path>". Never use action "create". '
    "Keep file_ops write/patch paths inside /root/chef-workspace or /tmp. "
    "Only use capture_screen when the goal explicitly asks for a screenshot or visual inspection; "
    "do not capture the screen to verify a text file. "
    "When asked to continue building the OS, actually inspect the system, write or patch files in "
    "/root/chef-workspace with file_ops, verify them with run_shell, and capture a screenshot. "
    "Example: write a file then read it back before returning a final answer. "
    "Tools: " + json.dumps(TOOL_SCHEMAS)
)


MODEL_RETRIES = 2
MODEL_TIMEOUT = 90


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


_FILE_CREATE_RE = re.compile(r"\b(create|write|save|make|touch)\b", re.I)
_FILE_PATH_RE = re.compile(r"(/root/chef-workspace/[^\s'\"`;,]+|/tmp/[^\s'\"`;,]+)")


def _heuristic_file_request(goal):
    """Extract (path, content) for simple create/write-file goals in the offline planner."""
    if not _FILE_CREATE_RE.search(goal):
        return None
    if "file" not in goal.lower() and not _FILE_PATH_RE.search(goal):
        return None
    match = _FILE_PATH_RE.search(goal)
    if match:
        path = match.group(1).rstrip(".)]")
    else:
        named = re.search(r"\b(?:named|called)\s+[\"']?([\w.-]+)", goal, re.I)
        path = os.path.join("/root/chef-workspace", named.group(1)) if named else "/root/chef-workspace/agent-created.txt"
    if not (path.startswith("/root/chef-workspace/") or path.startswith("/tmp/")):
        return None
    content = "Chef OS agent created this file.\n"
    km = re.search(
        r"\b(?:containing|with content|with the text|with text|that says|saying)\s+(?:exactly\s+)?(?:the\s+text\s+)?(.{1,300})",
        goal, re.I,
    )
    if km:
        raw = re.split(r"[.,;]?\s+(?:and\s+)?(?:then\s+)?(?:read|verify|check|tell|show|print|confirm)\b", km.group(1), maxsplit=1, flags=re.I)[0]
        content = raw.strip().strip("\"'`").rstrip(".").strip()
    elif "empty" in goal.lower():
        content = ""
    return path, content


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
            elif res.get("ok") and res.get("content") is not None:
                detail = f"{res.get('path', '')}: {res['content']}".strip()
            elif res.get("ok") and res.get("path") and res.get("width") and res.get("height"):
                detail = f"screenshot {res.get('path')} ({res.get('width')}x{res.get('height')}, non_blank={res.get('non_blank')})"
            elif res.get("ok"):
                detail = json.dumps({k: v for k, v in res.items() if k not in ("ok", "dmesg_tail", "processes")})[:1000]
            else:
                detail = "error: " + str(res.get("error") or res.get("stderr") or "unknown")[:500]
            return {"thought": "returning final summary", "final": f"{prefix} {detail}"[:4000]}

        wants_build = any(w in g for w in (
            "build the os", "building the os", "building chef os", "create the os",
            "creating the os", "creating chef os", "continue building", "continue improving",
            "improve the os", "continue the os", "keep building", "os-build",
        )) or g.strip() == "continue" or g.startswith("continue ")
        if wants_build:
            if not has("run_shell", lambda a: "uname -sr" in str(a.get("cmd", "")) and "df -h" in str(a.get("cmd", ""))):
                return {"thought": "Inspecting the live kernel, memory and disk baseline before building.",
                        "tool": "run_shell",
                        "args": {"cmd": "uname -sr; free -m | head -2; df -h / | tail -1"}}
            if not has("file_ops", lambda a: a.get("action") == "write"):
                plan = (
                    "# Chef OS Build Plan\n\n"
                    f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}\n"
                    f"Goal: {goal[:400]}\n\n"
                    "## Baseline\n"
                    "- Reproducible Alpine + Linux kernel live ISO\n"
                    "- Xorg/Openbox/tint2/xterm desktop and Tk Chef Command Center\n"
                    "- chef-agentd with root tools, approval gates and SQLite history\n\n"
                    "## Next iteration\n"
                    "1. Review kernel, memory and disk output from the first step.\n"
                    "2. Extend workspace tools or desktop panels for the goal.\n"
                    "3. Re-run make verify and keep the image reproducible.\n"
                )
                return {"thought": "Writing the next OS build plan into the persistent-in-session workspace.",
                        "tool": "file_ops",
                        "args": {"action": "write", "path": "/root/chef-workspace/os-build/PLAN.md", "content": plan}}
            if not has("run_shell", lambda a: "os-build/PLAN.md" in str(a.get("cmd", "")) and "wc -l" in str(a.get("cmd", ""))):
                return {"thought": "Verifying the generated build plan on disk.",
                        "tool": "run_shell",
                        "args": {"cmd": "wc -l /root/chef-workspace/os-build/PLAN.md; head -5 /root/chef-workspace/os-build/PLAN.md"}}
            if not has("capture_screen"):
                return {"thought": "Capturing the current desktop to confirm the build state visually.",
                        "tool": "capture_screen", "args": {}}
            return {"thought": "Returning the completed build iteration summary.",
                    "final": "Built the next Chef OS iteration: collected kernel/memory/disk baseline, wrote "
                             "/root/chef-workspace/os-build/PLAN.md, verified it, and captured a screenshot."}

        file_req = _heuristic_file_request(goal)
        if file_req:
            path, content = file_req

            def file_step(action, ok=True):
                return any(
                    s.get("tool") == "file_ops"
                    and str((s.get("args") or {}).get("action", "")).lower() == action
                    and (s.get("args") or {}).get("path") == path
                    and bool((s.get("result") or {}).get("ok")) is ok
                    for s in history
                )

            if not file_step("write"):
                if file_step("write", ok=False):
                    return {"thought": "file write failed", "final": f"Could not create {path}; the write tool reported an error.", "failed": True}
                return {"thought": f"Creating {path} with the requested content.",
                        "tool": "file_ops",
                        "args": {"action": "write", "path": path, "content": content}}
            if not file_step("read"):
                if file_step("read", ok=False):
                    return {"thought": "verification read failed", "final": f"Created {path} but could not read it back to verify.", "failed": True}
                return {"thought": f"Reading {path} back to verify its contents.",
                        "tool": "file_ops",
                        "args": {"action": "read", "path": path}}
            return final_from_last(f"Created and verified {path}.")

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
        wants_list = any(w in g for w in (
            "file path", "file paths", "list files", "list the files", "show files",
            "show me the files", "show the files", "what files", "list workspace",
            "workspace files", "ls ",
        ))
        if wants_list and not has("file_ops", lambda a: str(a.get("action", "")).lower() == "list"):
            return {"thought": "Listing files in the agent workspace.",
                    "tool": "file_ops",
                    "args": {"action": "list"}}
        read_path = _FILE_PATH_RE.search(goal)
        wants_read = bool(read_path) and not _FILE_CREATE_RE.search(goal) and any(
            w in g for w in ("read", "show me", "show the", "cat ", "content", "display")
        )
        if wants_read and not has("file_ops", lambda a: str(a.get("action", "")).lower() == "read" and a.get("path") == read_path.group(1).rstrip(".)]")):
            path = read_path.group(1).rstrip(".)]")
            return {"thought": f"Reading {path} from the workspace.",
                    "tool": "file_ops",
                    "args": {"action": "read", "path": path}}
        if history:
            return final_from_last()
        return {
            "thought": "Goal is not supported by the offline heuristic planner.",
            "final": (
                "Offline planner could not perform this goal: no model backend is reachable and the "
                "built-in planner only handles system status/disk, screenshots, terminal, mouse/keyboard, "
                "workspace file create/read/list, and OS build/continue. Nothing was executed. Start "
                "Ollama on the host, expose it to the guest (QEMU relay 10.0.2.100:11434 or CHEF_OLLAMA_URL), "
                "and retry."
            ),
            "failed": True,
        }

    def describe(self):
        return {"name": self.name, "model": None, "endpoint": None, "fallback": None}


class OllamaBackend:
    fallback = HeuristicBackend()

    def __init__(self, url=None, model=None):
        self.url = (url or os.environ.get("CHEF_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
        self.configured_model = model or os.environ.get("CHEF_MODEL") or ""
        self.model = self.configured_model or "auto"
        self.name = "ollama"
        self.last_error = None
        self._model_resolved = False
        self._model_lock = threading.Lock()
        self.timeout = MODEL_TIMEOUT
        try:
            self.timeout = max(10, min(300, int(os.environ.get("CHEF_MODEL_TIMEOUT", MODEL_TIMEOUT) or MODEL_TIMEOUT)))
        except (TypeError, ValueError):
            pass

    def _resolve_model(self):
        with self._model_lock:
            if self._model_resolved:
                return self.model
        chosen = self.configured_model
        resolved = False
        try:
            with urllib.request.urlopen(self.url + "/api/tags", timeout=3) as resp:
                tags = json.loads(resp.read().decode("utf-8"))
            resolved = True
            names = [str(m.get("name") or m.get("model") or "") for m in tags.get("models", []) if isinstance(m, dict)]
            names = [n for n in names if n]
            if chosen and names and chosen not in names:
                base = chosen.split(":")[0]
                match = next((n for n in names if n == chosen or n.split(":")[0] == base), None)
                if match:
                    chosen = match
            if not chosen:
                for cand in ("llama3.2:latest", "qwen3.5:4b", "chef-lab-agent:latest"):
                    if cand in names:
                        chosen = cand
                        break
                if not chosen and names:
                    chosen = names[0]
            if not chosen:
                chosen = "qwen2.5:3b"
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, json.JSONDecodeError):
            if not chosen:
                chosen = "qwen2.5:3b"
        with self._model_lock:
            self.model = chosen
            self._model_resolved = resolved
        return chosen

    def _call(self, goal, history):
        prompt = (
            f"Goal: {goal}\n\nPrevious tool steps:\n{_history_text(history)}\n\n"
            "Choose the next single action now as JSON."
        )
        model = self._resolve_model()
        payload = {
            "model": model,
            "stream": False,
            "format": "json",
            "keep_alive": "10m",
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        }
        if any(k in model.lower() for k in ("qwen3", "chef-lab-agent")):
            payload["think"] = False
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.url + "/api/chat", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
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
            self.last_error = None
            return action
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:300]
            action = self.fallback.next_action(goal, history, tool_schemas)
            action["_backend"] = "heuristic-fallback"
            action["_fallback_error"] = self.last_error
            return action

    def describe(self):
        out = {"name": "auto", "model": self.model, "endpoint": self.url, "fallback": "heuristic"}
        if self.last_error:
            out["last_error"] = self.last_error
        return out


class OpenAIBackend:
    """Optional OpenAI-compatible endpoint (llama.cpp server, vLLM, remote). Disabled unless base is configured."""

    fallback = HeuristicBackend()

    def __init__(self, base=None, api_key=None, model=None):
        self.base = (base or os.environ.get("CHEF_OPENAI_BASE") or "").rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("CHEF_OPENAI_API_KEY", "")
        self.model = model or os.environ.get("CHEF_OPENAI_MODEL") or os.environ.get("CHEF_MODEL") or "local-model"
        self.name = "openai-compatible"
        self.last_error = None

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
            self.last_error = None
            return action
        except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"[:300]
            action = self.fallback.next_action(goal, history, tool_schemas)
            action["_backend"] = "heuristic-fallback"
            action["_fallback_error"] = self.last_error
            return action

    def describe(self):
        out = {"name": self.name, "model": self.model, "endpoint": self.base, "fallback": "heuristic"}
        if self.last_error:
            out["last_error"] = self.last_error
        return out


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
