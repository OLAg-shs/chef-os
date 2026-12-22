"""Model backends: embedded llama.cpp, local Ollama, optional OpenAI-compatible endpoint, deterministic fallback."""

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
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
    "Open a browser or URL: launch_app {\"app\":\"browser\",\"url\":\"https://...\"}. Open an app: launch_app {\"app\":\"terminal\"} or an installed app name/id. "
    "Check or switch Wi-Fi/Bluetooth: wireless_ctl {\"device\":\"wifi\"|\"bluetooth\",\"action\":\"status\"|\"on\"|\"off\"}. "
    "Kernel drivers/modules: kernel_module {\"action\":\"loaded\"|\"list\"|\"info\"|\"load\"|\"unload\",\"module\":\"name\"}. "
    "Machine specs: system_info {}. Images/screenshots: capture_screen then analyze_image {\"path\":\"...\"}. "
    "Delete an installed app: pkg_ctl {\"action\":\"remove\",\"package\":\"name\"}. "
    "Only use capture_screen when the goal explicitly asks for a screenshot or visual inspection; "
    "do not capture the screen to verify a text file. "
    "When asked to continue building the OS, actually inspect the system, write or patch files in "
    "/root/chef-workspace with file_ops, verify them with run_shell, and capture a screenshot. "
    "Example: write a file then read it back before returning a final answer. "
    "Tools: " + json.dumps(TOOL_SCHEMAS)
)


LLAMA_SYSTEM_PROMPT = (
    "You are Chef OS, a helpful local AI assistant and root agent running on this live Alpine Linux desktop. "
    "You are a normal conversational assistant as well as an agent. For greetings, general questions, math, "
    "jokes, stories, explanations, or questions about what you can do, answer directly and concisely without "
    "calling a tool. Use a tool only when the user asks about this live machine or asks you to act on it. "
    "For live machine info (CPU, memory, disk, kernel, OS release, hardware specs, processes, network), "
    "call run_shell with a read-only command such as "
    "'uname -sr; cat /etc/alpine-release; head -25 /proc/cpuinfo; free -m; df -h /'. "
    "Screenshot: call capture_screen with {}. Open terminal: call run_shell with cmd "
    "'xterm -bg \'#0d0818\' -fg \'#ede9fe\' -title \'Chef Terminal\' >/dev/null 2>&1 &'. "
    "Open browser or a URL: launch_app {\"app\":\"browser\",\"url\":\"https://...\"}. Open an app: launch_app {\"app\":\"<app name>\"}. "
    "Wi-Fi/Bluetooth: wireless_ctl {\"device\":\"wifi\"|\"bluetooth\",\"action\":\"status\"|\"on\"|\"off\"}. "
    "Drivers/modules: kernel_module {\"action\":\"loaded\"|\"info\"|\"load\"|\"unload\",\"module\":\"<name>\"}. "
    "Machine specs: system_info {}. Analyze an image or the screen: analyze_image {\"path\":\"<file>\"} (path screen means the last screenshot). "
    "Remove an installed app: pkg_ctl {\"action\":\"remove\",\"package\":\"<name>\"}. "
    "List files: call file_ops action=list with path. Read or open a file: call file_ops action=read with path. "
    "Create or write a file: call file_ops action=write with path and content, then read it back to verify if asked. "
    "Relative filenames are in /root/chef-workspace (test.txt means /root/chef-workspace/test.txt). "
    "Call at most one tool per turn. After a tool result is shown, either call another tool or give a final "
    "answer based only on the observed result. Never invent tool results. If a tool fails, change the "
    "arguments or explain the failure; do not repeat the same failing call."
)

LLAMA_CHAT_PROMPT = (
    "You are Chef OS, a friendly local AI assistant on an Alpine Linux desktop. "
    "Reply naturally, helpfully and concisely, usually one to four sentences or a short list. "
    "You can answer general questions, math, jokes, stories, explanations, and talk about what you can do. "
    "You DO have working root tools connected to this live machine; never say you have no tools or no access. "
    "You can act on this live machine through tools when asked: inspect system specs, CPU, memory, "
    "disk, network and processes; run shell commands; open apps and the web browser; switch Wi-Fi and "
    "Bluetooth on or off; load or unload kernel drivers; analyze images and screenshots; remove installed "
    "apps; manage files in /root/chef-workspace; capture screenshots; open a terminal; and control the "
    "mouse and keyboard. "
    "Do not claim you have executed an action unless a tool was actually run."
)


MODEL_RETRIES = 2
MODEL_TIMEOUT = 90
# Model endpoints (especially loopback with a per-boot key) must not be routed via env proxies.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


_GREETING_RE = re.compile(
    r"^\s*(hi|hello|hey|howdy|yo|greetings|good\s+(?:morning|afternoon|evening))"
    r"(?:\s+(?:there|chef|assistant))?[\s!,.?]*$",
    re.I,
)


def _is_pure_greeting(goal):
    return bool(_GREETING_RE.match(goal or ""))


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
    if tool == "file_ops":
        args = dict(args)
        action_name = str(args.get("action", "")).strip().lower()
        mapped = {"create": "write", "save": "write", "open": "read", "view": "read",
                  "cat": "read", "show": "read"}.get(action_name)
        if mapped:
            args["action"] = mapped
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


def _conversation_messages(conversation):
    msgs = []
    for goal, result in (conversation or [])[-3:]:
        goal = str(goal or "").strip()
        result = str(result or "").strip()
        if not goal or not result:
            continue
        msgs.append({"role": "user", "content": goal[:300]})
        msgs.append({"role": "assistant", "content": result[:800]})
    return msgs


_FILE_CREATE_RE = re.compile(r"\b(create|write|save|make|touch)\b", re.I)
_FILE_PATH_RE = re.compile(r"(/root/chef-workspace(?:/[^\s'\"`;,)]*)?|/tmp(?:/[^\s'\"`;,)]*)?)")
_BARE_FILE_RE = re.compile(r"[\"']?([A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+)[\"']?")
_BARE_AFTER_CREATE_RE = re.compile(
    r"\b(?:create|write|save|make|touch)\s+(?:a\s+|an\s+|the\s+)?(?:new\s+)?(?:file\s+)?"
    r"(?:named\s+|called\s+)?[\"']?([A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+)[\"']?",
    re.I,
)


def _file_target(goal):
    """Resolve an explicitly requested workspace/tmp file, including a bare name plus directory."""
    match = _FILE_PATH_RE.search(goal)
    if match:
        path = match.group(1).rstrip(".)]")
        bare = _BARE_FILE_RE.search(goal)
        bare_name = os.path.basename(bare.group(1)) if bare else ""
        path_is_dir = path in ("/root/chef-workspace", "/tmp") or path.endswith("/") or (
            bare_name and bare_name != os.path.basename(path)
            and (os.path.isdir(path) or re.search(r"\bin\s+" + re.escape(path), goal, re.I))
        )
        if path_is_dir:
            if not bare_name:
                return None
            path = os.path.join(path.rstrip("/"), bare_name)
        if not (path == "/root/chef-workspace" or path.startswith("/root/chef-workspace/") or path.startswith("/tmp/")):
            return None
        return path
    bare = _BARE_AFTER_CREATE_RE.search(goal) or _BARE_FILE_RE.search(goal)
    if not bare:
        return None
    name = os.path.basename(bare.group(1))
    if not name or name in (".", ".."):
        return None
    return os.path.join("/root/chef-workspace", name)


def _heuristic_file_request(goal):
    """Extract (path, content) for simple create/write-file goals in the offline planner."""
    if not _FILE_CREATE_RE.search(goal):
        return None
    path = _file_target(goal)
    if not path:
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


def _is_build_goal(goal):
    g = (goal or "").lower()
    return any(w in g for w in (
        "build the os", "building the os", "building chef os", "create the os",
        "creating the os", "creating chef os", "continue building", "continue improving",
        "improve the os", "continue the os", "keep building", "os-build",
    )) or g.strip() == "continue" or g.startswith("continue ")


def _is_status_goal(goal):
    g = (goal or "").lower()
    return bool(re.search(
        r"system status|\b(cpu|memory|ram|load|uptime)\b"
        r"|\b(?:machine|system|hardware|computer)\s+(?:specs?|specifications?|info|details)\b"
        r"|\bspecs?\s+of\s+(?:this|the)\s+(?:machine|system|computer|vm)\b"
        r"|\bwhat\s+are\s+(?:the|this|your)\s+(?:specs?|specifications?)\b"
        r"|\bwhat\s+(?:machine|system|os|hardware)\b"
        r"|\b(?:kernel|os|alpine)\s+(?:version|release)\b"
        r"|\bwhat\s+(?:kernel|os|version)\b",
        g,
    ))


def _is_disk_goal(goal):
    g = (goal or "").lower()
    return bool(re.search(r"\b(disk|space|storage|filesystem|df)\b", g))


def _is_screenshot_goal(goal):
    g = (goal or "").lower()
    return any(w in g for w in ("screenshot", "capture screen", "see the screen", "screen shot"))


def _is_terminal_goal(goal):
    g = (goal or "").lower()
    return any(w in g for w in ("open terminal", "launch terminal", "start terminal"))


def _is_list_goal(goal):
    g = (goal or "").lower()
    return any(w in g for w in (
        "file path", "file paths", "list files", "list the files", "show files",
        "show me the files", "show the files", "what files", "list workspace",
        "workspace files", "ls ",
    ))


_READ_VERBS_RE = re.compile(
    r"\b(open|read|show|cat|view|print|display|contents?|what(?:'s| is) in)\b",
    re.I,
)


def _is_read_goal(goal):
    text = goal or ""
    if _FILE_CREATE_RE.search(text) or _is_terminal_goal(text):
        return False
    return bool(_file_target(text) and _READ_VERBS_RE.search(text))


_CAPABILITY_RE = re.compile(
    r"^\s*(?:what\s+(?:all\s+)?(?:can|do)\s+(?:you|u)\s+do"
    r"|what\s+are\s+(?:you|u)\s+capable\s+of"
    r"|what\s+are\s+your\s+(?:capabilities|skills|commands|features)"
    r"|what\s+can\s+i\s+(?:ask|do)|help|commands"
    r"|list\s+(?:your\s+)?(?:capabilities|commands|features))[\s?!.]*$",
    re.I,
)
CAPABILITY_TEXT = (
    "I'm Chef OS, your local AI assistant and root agent on Alpine Linux. I can chat and answer "
    "general questions, report live machine specs, open apps and the web browser, switch Wi-Fi and "
    "Bluetooth on or off, inspect/load/unload kernel drivers, analyze images and screenshots, "
    "install or remove apps, open a terminal, control the mouse and keyboard, capture screenshots, "
    "and create, read, list or search files in /root/chef-workspace. "
    "Try: what is the spec of this machine?, open browser, wifi off, bluetooth status, "
    "show loaded drivers, analyze screenshot, open terminal, "
    "create test.txt in /root/chef-workspace, open test.txt, or what files are in /root/chef-workspace."
)


def _is_capability_goal(goal):
    return bool(_CAPABILITY_RE.match((goal or "").strip()))


def _is_mouse_goal(goal):
    g = (goal or "").lower()
    return any(w in g for w in ("mouse", "click", "pointer"))


def _is_type_goal(goal):
    return bool(re.match(r"^\s*(?:please\s+)?type\s+", goal or "", re.I))


_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_BROWSER_GOAL_RE = re.compile(
    r"\b(?:open|launch|start)\b[^.;\n]{0,40}\b(?:web\s*)?browser\b"
    r"|\bopen\s+(?:the\s+)?(?:web\s*)?(?:url|website|web\s*page|site)\b"
    r"|\bopen\s+https?://",
    re.I,
)
_APP_GOAL_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+)?(?:open|launch|start)\s+(?:the\s+)?"
    r"([A-Za-z][A-Za-z0-9_.+ -]{0,40}?)\s*[.!]?\s*$",
    re.I,
)
_WIRELESS_RE = re.compile(r"\b(wi-?fi|wireless|wlan|bluetooth|bt)\b", re.I)
_IMAGE_GOAL_RE = re.compile(
    r"\b(analy[sz]e|describe|inspect|examine|ocr|read text from|what(?:'s| is) in|what does)\b",
    re.I,
)
_IMAGE_WORD_RE = re.compile(
    r"\b(image|picture|photo|screenshot|screen\s*shot|png|jpe?g|gif|webp|bmp|screen)\b", re.I
)
_MODULE_WORD_RE = re.compile(r"\b(?:kernel\s+)?(modules?|drivers?|modprobe|rmmod)\b", re.I)
_NETWORK_RE = re.compile(
    r"\b(network|internet|connection|connectivity|online|offline|ip\s+address|my\s+ip|ip\s+addr|"
    r"dns|gateway|route|ethernet|wired)\b",
    re.I,
)
_NETWORK_ACTION_RE = re.compile(
    r"\b(status|check|show|list|test|diagnose|troubleshoot|my\s+ip|ip\s+address|ip\s+addr|connected|"
    r"connection|connectivity|online|offline|working|gateway|dns|route|ethernet|wired|configure|ping)\b",
    re.I,
)
_SHELL_CMD_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:run|execute|exec)\s+"
    r"(?:the\s+)?(?:shell\s+|system\s+)?(?:command\s+)?[`\"']?(.+?)[`\"']?\s*[.!]?\s*$",
    re.I,
)
_IMPERATIVE_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|i\s+want\s+(?:you\s+)?to\s+|i\s+need\s+(?:you\s+)?to\s+)?"
    r"(?:open|launch|start|run|execute|install|uninstall|remove|delete|create|write|save|make|edit|"
    r"rename|move|copy|find|search|show|list|check|inspect|set|change|turn|switch|enable|disable|"
    r"connect|disconnect|download|upload|kill|stop|restart|reboot|shutdown|capture|take|type|click|"
    r"drag|scroll|close|read|view|report)\b",
    re.I,
)
_CREATIVE_CHAT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:write|make|create|compose|give|tell)\s+(?:me\s+)?(?:a|an|some|the)?\s*"
    r"(?:short\s+|funny\s+|silly\s+|nice\s+|quick\s+)?"
    r"(?:poem|haiku|joke|story|essay|song|limerick|riddle|paragraph|sentence|summary|example|"
    r"list|recipe|caption|email|letter|function|script|code|program|sql|regex|prompt|plan)\b",
    re.I,
)
_NO_TOOLS_RE = re.compile(
    r"\b(?:i\s+)?(?:do\s+not|don'?t|does\s+not|doesn'?t|cannot|can'?t|can\s+not|am\s+unable\s+to|"
    r"am\s+not\s+able\s+to|have\s+no|do\s+not\s+have|don'?t\s+have)\b"
    r"[^.\n]{0,100}?\b(?:tools?|tool\s+access|access\s+to\s+(?:the\s+|your\s+|this\s+|any\s+)?"
    r"(?:system|machine|computer|device|files?|apps?|applications?|internet|network|terminal|shell|kernel|"
    r"operating\s+system)|execute\s+(?:commands?|actions?|tasks?|code)|run\s+(?:commands?|programs?|tools?)|"
    r"perform\s+(?:actions?|tasks?|operations?)|control\s+(?:the\s+|your\s+|this\s+)?(?:system|computer|machine|device)|"
    r"interact\s+with\s+(?:the\s+|your\s+|this\s+)?(?:system|machine|computer|device))\b"
    r"|\b(?:as\s+an?\s+(?:ai|language\s+model)|i'?m\s+(?:just\s+)?(?:an?\s+)?(?:ai|language\s+model)|"
    r"i\s+(?:can'?t|cannot|am\s+unable\s+to)\s+(?:actually\s+)?(?:do|perform|execute|access|control|interact|open|create|run|check|turn|switch)\b)",
    re.I,
)


def _is_no_tools_refusal(text):
    return bool(text and _NO_TOOLS_RE.search(text))


def _installed_desktop_names():
    names = set()
    apps_dir = "/usr/share/applications"
    try:
        files = os.listdir(apps_dir)
    except OSError:
        return names
    for fn in files:
        if not fn.endswith(".desktop"):
            continue
        names.add(fn[:-8].lower())
        try:
            for line in open(os.path.join(apps_dir, fn), "r", encoding="utf-8", errors="replace"):
                if line.startswith("Name="):
                    names.add(line.split("=", 1)[1].strip().lower())
                    break
        except OSError:
            continue
    return names


def _app_request(goal):
    m = _APP_GOAL_RE.match((goal or "").strip())
    if not m:
        return None
    name = " ".join(m.group(1).lower().split())
    for suffix in (" app", " application", " program"):
        if name.endswith(suffix):
            name = name[: -len(suffix)].strip()
    if name in ("terminal", "xterm", "console"):
        return None  # the terminal planner keeps the styled xterm command
    if name in ("browser", "web browser", "internet", "web"):
        return {"app": "browser"}
    if "." in name:
        return None
    if name in _installed_desktop_names():
        return {"app": name}
    return None


def _browser_request(goal):
    text = goal or ""
    m = _URL_RE.search(text)
    if m and re.search(r"\b(open|launch|start|go to|visit|browse|show)\b", text, re.I):
        return {"url": m.group(0).rstrip(".,);")}
    if _BROWSER_GOAL_RE.search(text):
        return {"url": None}
    return None


def _wireless_request(goal):
    text = goal or ""
    if not _WIRELESS_RE.search(text):
        return None
    g = text.lower()
    if re.match(r"^\s*(how|what|why|where|when|explain|tell\s+me\s+about)\b", g):
        return None
    device = "bluetooth" if ("bluetooth" in g or re.search(r"\bbt\b", g)) else "wifi"
    off = re.search(r"\b(off|disable|deactivate|block|stop|shut|kill)\b", g)
    on = re.search(r"\b(on|enable|activate|unblock|start|open|connect|join|switch\s+on|turn\s+on|plug)\b", g)
    if off and on:
        action = "off" if off.start() < on.start() else "on"
    elif off:
        action = "off"
    elif on:
        action = "on"
    else:
        action = "status"
    return {"device": device, "action": action}


def _network_request(goal):
    text = goal or ""
    if _WIRELESS_RE.search(text) or _MODULE_WORD_RE.search(text) or _BROWSER_GOAL_RE.search(text) or _URL_RE.search(text):
        return None
    if not (_NETWORK_RE.search(text) and _NETWORK_ACTION_RE.search(text)):
        return None
    return {"cmd": "ip -4 addr; ip route; cat /etc/resolv.conf"}


def _shell_command_request(goal):
    m = _SHELL_CMD_RE.match((goal or "").strip())
    if not m:
        return None
    cmd = m.group(1).strip().strip("`\"'").strip()
    if not cmd:
        return None
    low = re.sub(r"^(?:the\s+|a\s+)", "", cmd.lower())
    if low in ("terminal", "xterm", "browser", "web browser", "wifi", "wi-fi", "bluetooth"):
        return None
    return {"cmd": cmd[:1000]}


def _module_request(goal):
    text = goal or ""
    if not _MODULE_WORD_RE.search(text):
        return None
    g = text.lower()
    m = re.search(r"\b(?:module|driver|mod)\s+([a-z0-9_-]{1,64})\b", g)
    name = m.group(1) if m else None
    if name in ("list", "info", "status", "loaded", "modules", "drivers", "details"):
        name = None
    action = None
    if re.search(r"\b(unload|remove|delete|rmmod|uninstall|disable)\b", g):
        action = "unload"
    elif re.search(r"\b(load|install|insert|add|enable|modprobe)\b", g):
        action = "load"
    elif re.search(r"\b(info|details|describe)\b", g):
        action = "info"
    if action is None:
        if re.search(r"\b(list|show|loaded|active|currently|what)\b", g):
            return {"action": "loaded" if not name else "info", **({"module": name} if name else {})}
        return None
    if action == "info" and not name:
        return {"action": "list"}
    if not name:
        return None
    return {"action": action, "module": name}


_IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|webp|bmp|tiff?|ppm)\b", re.I)


def _image_request(goal):
    text = goal or ""
    if not (_IMAGE_GOAL_RE.search(text) and _IMAGE_WORD_RE.search(text)):
        return None
    path = None
    m = re.search(r"(/root/chef-workspace/[^\s'\"`,;)]+|/tmp/[^\s'\"`,;)]+)", text)
    if m:
        candidate = m.group(1).rstrip(".")
        if _IMAGE_EXT_RE.search(candidate):
            path = candidate
    else:
        bare = re.search(r"[\"']?([A-Za-z0-9_.-]+\.(?:png|jpe?g|gif|webp|bmp|tiff?|ppm))[\"']?", text, re.I)
        if bare:
            path = os.path.join("/root/chef-workspace", bare.group(1))
    if path is None:
        # Only fall back to the screen when the goal is really about the
        # screen, not a compound goal (e.g. a build plan) that also asks to
        # take a screenshot.
        if not re.search(r"\b(screen|screenshot|screen\s*shot)\b", text, re.I):
            return None
        if _is_build_goal(text) or _heuristic_file_request(text):
            return None
    prompt = None
    q = re.search(r"\b(what(?:'s| is) in|what does|describe)\b[^?]*", text, re.I)
    if q:
        prompt = q.group(0).strip()[:300]
    return {"path": path, "prompt": prompt}


_TOOL_ACTION_RE = re.compile(
    r"\b(install|uninstall|remove|upgrade|downgrade|purge|start|stop|restart|reload|"
    r"enable|disable|execute|run|launch|kill|pkill|mount|unmount|reboot|shutdown|"
    r"suspend|capture)\b",
    re.I,
)
_SYSTEM_NOUN = (
    r"(?:system|machine|hardware|specs?|cpu|memory|ram|disk|storage|filesystem|kernel|os|alpine|"
    r"uptime|load|process(?:es)?|service(?:s)?|package(?:s)?|network|ip|interfaces?|"
    r"screenshot|windows?|terminal)"
)
_TOOL_QUERY_RE = re.compile(
    r"\b(?:show|list|check|inspect|display|diagnose|troubleshoot)\s+"
    r"(?:the\s+|my\s+|current\s+|all\s+|this\s+)?" + _SYSTEM_NOUN + r"\b"
    r"|\bwhat(?:'s| is| are)\s+(?:the\s+|my\s+|this\s+)?(?:machine\s+|system\s+)?" + _SYSTEM_NOUN + r"\b"
    r"|\bwhat\s+(?:machine|system|hardware|os)\b"
    r"|\bhow\s+(?:much|many)\s+(?:ram|memory|disk|storage|space|cpu|cores?|processes?)\b"
    r"|\b(?:whoami|hostname|uname)\b",
    re.I,
)


def _needs_tools(goal):
    """Decide whether a non-deterministic goal needs live machine tools instead of plain chat."""
    text = goal or ""
    if _CREATIVE_CHAT_RE.match(text):
        return False
    return bool(
        _TOOL_ACTION_RE.search(text)
        or _TOOL_QUERY_RE.search(text)
        or _IMPERATIVE_RE.match(text)
        or _network_request(text)
        or _shell_command_request(text)
        or _browser_request(text)
        or _app_request(text)
        or _wireless_request(text)
        or _module_request(text)
        or _image_request(text)
    )


def _deterministic_safety_goal(goal):
    """Goals the offline planner handles more reliably than a tiny local model."""
    return bool(
        _is_capability_goal(goal)
        or _heuristic_file_request(goal)
        or _is_build_goal(goal)
        or _is_status_goal(goal)
        or _is_disk_goal(goal)
        or _is_screenshot_goal(goal)
        or _is_terminal_goal(goal)
        or _is_mouse_goal(goal)
        or _is_type_goal(goal)
        or _is_list_goal(goal)
        or _is_read_goal(goal)
        or _browser_request(goal)
        or _app_request(goal)
        or _wireless_request(goal)
        or _module_request(goal)
        or _network_request(goal)
        or _image_request(goal)
    )


def _wireless_summary(res, device, action):
    if not isinstance(res, dict) or not res:
        return f"No result for {device} {action}."
    parts = []
    ok = bool(res.get("ok"))
    err = res.get("error") or res.get("stderr")
    if device == "wifi":
        ifaces = res.get("wifi_interfaces") or []
        network = res.get("network") or {}
        if action in ("on", "off"):
            verb = "on" if action == "on" else "off"
            parts.append(f"Wi-Fi switch {verb} requested.")
        else:
            parts.append("Wi-Fi status checked.")
        if ifaces:
            names = ", ".join(f"{i.get('name')} ({i.get('state') or 'unknown'})" for i in ifaces)
            parts.append(f"Wi-Fi adapters: {names}.")
            if res.get("blocked"):
                parts.append("The Wi-Fi radio is currently blocked.")
        else:
            parts.append("No Wi-Fi adapter is present on this machine, so there is no Wi-Fi radio to use or switch.")
        wired = [
            i for i in (network.get("interfaces") or [])
            if not i.get("wireless") and i.get("name") != "lo"
        ]
        if wired:
            bits = []
            for i in wired:
                ip = ", ".join(i.get("ipv4") or []) or "no IPv4 address"
                bits.append(f"{i.get('name')} ({i.get('state') or 'unknown'}, {ip})")
            parts.append("Wired network: " + "; ".join(bits) + ".")
        if network.get("default_route"):
            parts.append("Default route: " + str(network["default_route"]).strip() + ".")
        elif wired:
            parts.append("No default route is set.")
        if not ifaces and wired:
            parts.append("Use the wired connection for network access on this machine.")
        if ok and not err:
            pass
    else:
        adapters = res.get("bluetooth_adapters") or []
        if action in ("on", "off"):
            parts.append(f"Bluetooth switch {action} requested.")
        else:
            parts.append("Bluetooth status checked.")
        if adapters:
            parts.append("Bluetooth adapters: " + ", ".join(str(a) for a in adapters) + ".")
        else:
            parts.append("No Bluetooth adapter is present on this machine.")
        if res.get("blocked"):
            parts.append("Bluetooth is currently blocked.")
        if res.get("rfkill_output"):
            parts.append("rfkill: " + " ".join(str(res["rfkill_output"]).split())[:300])
    if err and not ok:
        parts.append("Error: " + str(err)[:300])
    return " ".join(parts)[:4000]


class HeuristicBackend:
    """Deterministic planner used when no model server is reachable or configured."""

    name = "heuristic"

    def next_action(self, goal, history, tool_schemas=None, conversation=None):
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

        if _is_capability_goal(goal):
            return {"thought": "Listing built-in Chef OS capabilities.", "final": CAPABILITY_TEXT}

        image_req = _image_request(goal)
        if image_req:
            if not has("analyze_image"):
                path = image_req.get("path")
                if not path:
                    if not has("capture_screen"):
                        return {"thought": "Capturing the screen so it can be analyzed.",
                                "tool": "capture_screen", "args": {}}
                    path = ((last or {}).get("result") or {}).get("path")
                    if not path:
                        return {"thought": "No screenshot is available to analyze.",
                                "final": "No screenshot was captured; cannot analyze the screen.", "failed": True}
                args = {"path": path}
                if image_req.get("prompt"):
                    args["prompt"] = image_req["prompt"]
                return {"thought": f"Analyzing the image {path}.", "tool": "analyze_image", "args": args}
            return final_from_last("Image analysis.")

        wireless = _wireless_request(goal)
        if wireless:
            if not has("wireless_ctl"):
                return {"thought": f"{wireless['device'].capitalize()} {wireless['action']}.",
                        "tool": "wireless_ctl", "args": wireless}
            res = (last or {}).get("result") or {}
            return {"thought": "Summarizing the wireless and network result.",
                    "final": _wireless_summary(res, wireless["device"], wireless["action"])}

        network = _network_request(goal)
        if network:
            if not has("run_shell", lambda a: "ip" in str(a.get("cmd", "")) and "route" in str(a.get("cmd", ""))):
                return {"thought": "Checking network interfaces, routes and DNS.",
                        "tool": "run_shell", "args": {"cmd": network["cmd"]}}
            return final_from_last("Network status.")

        mod_req = _module_request(goal)
        if mod_req:
            if not has("kernel_module"):
                return {"thought": f"Kernel module action: {mod_req['action']} {mod_req.get('module', '')}.".strip(),
                        "tool": "kernel_module", "args": mod_req}
            return final_from_last("Kernel module operation.")

        browser = _browser_request(goal)
        if browser:
            if not has("launch_app"):
                args = {"app": "browser"}
                if browser.get("url"):
                    args["url"] = browser["url"]
                return {"thought": "Opening the web browser.", "tool": "launch_app", "args": args}
            return final_from_last("Opened the browser.")

        app_req = _app_request(goal)
        if app_req:
            if not has("launch_app"):
                return {"thought": f"Launching the {app_req['app']} application.",
                        "tool": "launch_app", "args": app_req}
            return final_from_last(f"Launched {app_req['app']}.")

        wants_build = _is_build_goal(goal)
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

        wants_terminal = _is_terminal_goal(goal)
        wants_disk = _is_disk_goal(goal)
        wants_status = _is_status_goal(goal)
        wants_shot = _is_screenshot_goal(goal)
        wants_mouse = _is_mouse_goal(goal)
        wants_type = _is_type_goal(goal)

        if wants_terminal and not has("run_shell", lambda a: "xterm" in str(a.get("cmd", ""))):
            return {"thought": "Opening a terminal window on the live display.",
                    "tool": "run_shell",
                    "args": {"cmd": "xterm -title 'Chef Terminal' -bg '#0d0818' -fg '#ede9fe' -fa 'JetBrainsMono Nerd Font' -fs 10 -b 8 -bw 1 >/dev/null 2>&1 &"}}
        shell_req = _shell_command_request(goal)
        if shell_req:
            cmd = shell_req["cmd"]
            if not has("run_shell", lambda a: str(a.get("cmd", "")).strip() == cmd):
                return {"thought": f"Running the requested shell command: {cmd[:120]}.",
                        "tool": "run_shell", "args": {"cmd": cmd}}
            return final_from_last("Command output.")
        if wants_disk and not has("run_shell", lambda a: "df" in str(a.get("cmd", ""))):
            return {"thought": "Checking mounted filesystem usage.",
                    "tool": "run_shell",
                    "args": {"cmd": "df -h /"}}
        if wants_status and not has("run_shell", lambda a: "uname" in str(a.get("cmd", "")) and ("cpuinfo" in str(a.get("cmd", "")) or "meminfo" in str(a.get("cmd", "")))):
            return {"thought": "Collecting live kernel, CPU, memory and disk status.",
                    "tool": "run_shell",
                    "args": {"cmd": "echo ===KERNEL===; uname -sr; echo ===ARCH===; uname -m; echo ===ALPINE===; cat /etc/alpine-release; echo ===CPU===; grep -m1 'model name' /proc/cpuinfo; echo cores:; grep -c ^processor /proc/cpuinfo; echo ===MEMORY===; free -m | head -2; echo ===DISK===; df -h / | tail -1; echo ===UPTIME===; uptime"}}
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
        wants_list = _is_list_goal(goal)
        if wants_list and not has("file_ops", lambda a: str(a.get("action", "")).lower() == "list"):
            return {"thought": "Listing files in the agent workspace.",
                    "tool": "file_ops",
                    "args": {"action": "list"}}
        if _is_read_goal(goal):
            path = _file_target(goal)
            if path:
                def read_step(ok):
                    return any(
                        s.get("tool") == "file_ops"
                        and str((s.get("args") or {}).get("action", "")).lower() == "read"
                        and (s.get("args") or {}).get("path") == path
                        and bool((s.get("result") or {}).get("ok")) is ok
                        for s in history
                    )

                if read_step(True):
                    return final_from_last(f"File read: {path}.")
                if read_step(False):
                    failed = next(
                        (s.get("result") or {} for s in reversed(history)
                         if s.get("tool") == "file_ops"
                         and str((s.get("args") or {}).get("action", "")).lower() == "read"
                         and (s.get("args") or {}).get("path") == path),
                        {},
                    )
                    detail = str(failed.get("error") or failed.get("stderr") or "unknown error")[:300]
                    return {"thought": f"Could not read {path}.", "final": f"Could not read {path}: {detail}", "failed": True}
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
                "opening apps/browser, wifi/bluetooth on-off/status, kernel module load/unload/list, "
                "image analysis, workspace file create/read/list, and OS build/continue. Nothing was "
                "executed. Start Ollama on the host, expose it to the guest (QEMU relay 10.0.2.100:11434 "
                "or CHEF_OLLAMA_URL), and retry."
            ),
            "failed": True,
        }

    def describe(self):
        return {"name": self.name, "model": None, "endpoint": None, "fallback": None, "mode": "offline"}


class LlamaServerBackend:
    """Embedded llama.cpp server over its OpenAI-compatible API, with native tool calls."""

    fallback = HeuristicBackend()
    name = "llama-server"

    def __init__(self, url=None, model=None, api_key=None, key_file=None):
        self.url = (url or os.environ.get("CHEF_LLAMA_URL") or "http://127.0.0.1:11435").rstrip("/")
        self.model = model or os.environ.get("CHEF_LLAMA_MODEL") or "local"
        self.api_key = api_key if api_key is not None else os.environ.get("CHEF_LLAMA_API_KEY", "")
        host = (urllib.parse.urlparse(self.url).hostname or "").lower()
        self.loopback = host in ("127.0.0.1", "localhost", "::1")
        # Only send the embedded server's per-boot key back to loopback by default.
        self.key_file = key_file or os.environ.get("CHEF_LLAMA_KEY_FILE") or (
            "/run/chef/llama.key" if self.loopback else "")
        self.last_error = None
        self.timeout = MODEL_TIMEOUT
        try:
            self.timeout = max(10, min(300, int(os.environ.get("CHEF_MODEL_TIMEOUT", MODEL_TIMEOUT) or MODEL_TIMEOUT)))
        except (TypeError, ValueError):
            pass

    def _key(self):
        if self.api_key:
            return self.api_key
        if not self.key_file:
            return ""
        try:
            with open(self.key_file, "r", encoding="utf-8") as fh:
                return fh.read(512).strip()[:256]
        except OSError:
            return ""

    def _tools(self):
        tools = []
        for tool in TOOL_SCHEMAS:
            props = {name: {"type": "string"} for name in (tool.get("args") or {})}
            tools.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": {"type": "object", "properties": props, "additionalProperties": False},
                },
            })
        return tools

    def _chat(self, payload):
        headers = {"Content-Type": "application/json"}
        key = self._key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(
            self.url + "/v1/chat/completions", data=json.dumps(payload).encode("utf-8"),
            method="POST", headers=headers,
        )
        with _NO_PROXY_OPENER.open(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("model returned no choices")
        return choices[0].get("message") or {}

    def _greet(self, goal):
        msg = self._chat({
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 24,
            "messages": [
                {"role": "system", "content": "You are Chef OS on Alpine Linux. Reply to the user's greeting in one short sentence."},
                {"role": "user", "content": goal},
            ],
        })
        content = (msg.get("content") or "").strip()
        if not content:
            raise ValueError("empty model response")
        return {"thought": "", "final": content[:4000]}

    def _chat_reply(self, goal, conversation=None):
        msg = self._chat({
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 200,
            "messages": (
                [{"role": "system", "content": LLAMA_CHAT_PROMPT}]
                + _conversation_messages(conversation)
                + [{"role": "user", "content": goal}]
            ),
        })
        content = (msg.get("content") or "").strip()
        if not content:
            raise ValueError("empty model response")
        return {"thought": "", "final": content[:4000]}

    def _call(self, goal, history, conversation=None, force_tool=False):
        if not force_tool and not history and _is_pure_greeting(goal):
            return self._greet(goal)
        prompt = (
            f"Goal: {goal}\n\nPrevious tool steps:\n{_history_text(history)}\n\n"
            "Next action or final answer:"
        )
        system = LLAMA_SYSTEM_PROMPT
        if force_tool:
            system += (
                " You have working root tools connected to this machine right now. "
                "Never say you have no tools, no access, or cannot act. "
                "You MUST reply now with exactly one JSON object that calls one tool from the list; "
                "do not reply in plain text."
            )
        payload = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 250 if force_tool else 200,
            "messages": (
                [{"role": "system", "content": system}]
                + _conversation_messages(conversation)
                + [{"role": "user", "content": prompt}]
            ),
            "tools": self._tools(),
            "tool_choice": "auto",
        }
        msg = self._chat(payload)
        calls = msg.get("tool_calls") or []
        if calls:
            call = (calls[0] or {}).get("function") or {}
            args = call.get("arguments") or {}
            if isinstance(args, str):
                args = json.loads(args) if args.strip() else {}
            return _normalize({"thought": msg.get("content") or "", "tool": call.get("name"), "args": args})
        content = (msg.get("content") or "").strip()
        if content.startswith("{"):
            try:
                obj = _strip_json(content)
            except (ValueError, json.JSONDecodeError):
                obj = None
            if isinstance(obj, dict) and ("tool" in obj or "final" in obj):
                action = _normalize(obj)
                if action.get("final") is not None:
                    action["_text_only"] = True
                return action
        if not content:
            raise ValueError("empty model response")
        return {"thought": "", "final": content[:4000], "_text_only": True}

    @staticmethod
    def _should_force_tool(action, goal, history):
        final = str(action.get("final") or "")
        if _is_no_tools_refusal(final):
            return True
        return not history and _needs_tools(goal)

    def _no_tool_final(self, fallback_action, model_text):
        return {
            "thought": "The local model did not call a tool and no direct tool matched.",
            "final": (
                "I could not match a tool to this goal, so nothing was executed. "
                "I have root tools for this machine: run_shell (any shell command), file_ops (read/write/list "
                "files in /root/chef-workspace), launch_app (apps and browser), wireless_ctl (Wi-Fi/Bluetooth), "
                "kernel_module (drivers), pkg_ctl (packages/apps), service_ctl (services), system_info, "
                "capture_screen, analyze_image, input_mouse, input_keyboard and dev_server. "
                "Try a concrete instruction such as: run uname -a, or create test.txt in /root/chef-workspace. "
                f"Model reply: {str(model_text or '')[:300]}"
            ),
            "failed": True,
        }

    def next_action(self, goal, history, tool_schemas=None, conversation=None):
        if _deterministic_safety_goal(goal):
            action = self.fallback.next_action(goal, history, tool_schemas)
            action["_backend"] = "heuristic"
            return action
        if history and self.last_error:
            # The local model already failed on this goal; let the deterministic planner finish it.
            fb = self.fallback.next_action(goal, history, tool_schemas)
            if fb.get("tool") or not fb.get("failed"):
                fb["_backend"] = "heuristic"
                return fb
        try:
            if not history and _is_pure_greeting(goal):
                action = _call_with_retry(lambda: self._greet(goal))
            elif history or _needs_tools(goal):
                action = _call_with_retry(lambda: self._call(goal, history, conversation))
            else:
                action = _call_with_retry(lambda: self._chat_reply(goal, conversation))
            if action.get("final") is not None and self._should_force_tool(action, goal, history):
                try:
                    forced = _call_with_retry(lambda: self._call(goal, history, conversation, force_tool=True))
                except (urllib.error.URLError, OSError, TimeoutError, ValueError, KeyError, json.JSONDecodeError):
                    forced = {"thought": "", "final": str(action.get("final") or ""), "_text_only": True}
                if forced.get("tool"):
                    action = forced
                else:
                    refusal = _is_no_tools_refusal(str(forced.get("final") or action.get("final") or ""))
                    fb = self.fallback.next_action(goal, history, tool_schemas)
                    if fb.get("tool") or not fb.get("failed"):
                        fb["_backend"] = "heuristic"
                        action = fb
                    elif refusal:
                        action = self._no_tool_final(fb, forced.get("final") or action.get("final"))
                    else:
                        action = forced if forced.get("final") is not None else action
            if "_backend" not in action:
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
        mode = "local" if self.loopback else "external"
        if self.last_error:
            mode = "offline"
        out = {
            "name": self.name,
            "model": self.model,
            "endpoint": self.url,
            "fallback": "heuristic",
            "mode": mode,
            "ready": mode in ("local", "external"),
        }
        status_path = os.environ.get("CHEF_MODEL_STATUS_FILE", "/run/chef/model.status.json")
        if self.loopback and status_path:
            try:
                with open(status_path, "r", encoding="utf-8") as fh:
                    status = json.load(fh)
                if status.get("endpoint") == self.url and status.get("state"):
                    out["supervisor_state"] = status["state"]
                    if status["state"] != "ready":
                        out["mode"] = "offline"
                        out["ready"] = False
                    if status.get("error"):
                        out["supervisor_error"] = str(status["error"])[:300]
            except (OSError, ValueError, TypeError):
                pass
        if self.last_error:
            out["last_error"] = self.last_error
        return out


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

    def next_action(self, goal, history, tool_schemas=None, conversation=None):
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
        out = {
            "name": self.name,
            "model": self.model,
            "endpoint": self.url,
            "fallback": "heuristic",
            "mode": "offline" if self.last_error else "relay",
            "ready": not self.last_error,
        }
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

    def next_action(self, goal, history, tool_schemas=None, conversation=None):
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
        out = {
            "name": self.name,
            "model": self.model,
            "endpoint": self.base,
            "fallback": "heuristic",
            "mode": "offline" if self.last_error else "external",
            "ready": not self.last_error,
        }
        if self.last_error:
            out["last_error"] = self.last_error
        return out


def build_backend():
    choice = (os.environ.get("CHEF_AGENT_BACKEND") or "auto").lower()
    if choice == "heuristic":
        return HeuristicBackend()
    if choice in ("llama", "local", "llama-server"):
        return LlamaServerBackend()
    if choice == "ollama":
        return OllamaBackend()
    if choice == "openai":
        return OpenAIBackend()
    # auto: embedded local model first; external backends only when explicitly configured.
    if os.environ.get("CHEF_LLAMA_URL"):
        return LlamaServerBackend()
    if os.environ.get("CHEF_OPENAI_BASE"):
        return OpenAIBackend()
    if os.environ.get("CHEF_OLLAMA_URL"):
        return OllamaBackend()
    return HeuristicBackend()
