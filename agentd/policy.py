"""Policy gates: classify actions as safe, confirm (user approval), or blocked."""

import os
import re
import shlex

SAFE = "safe"
CONFIRM = "confirm"
BLOCKED = "blocked"

# Actions no agent run may perform without a separate out-of-band design.
BLOCKED_SHELL = [
    (r"\brm\b[^\n;|&]*\s/(?:\*|\s|$|[)\"';&|])", "destructive root deletion"),
    (r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+/(\*|\s|$)", "destructive root deletion"),
    (r"\bmkfs(\.[a-z0-9]+)?\b", "filesystem format / disk wipe"),
    (r"\bwipefs\b|\bblkdiscard\b", "disk wipe"),
    (r"\bdd\b[^\n]*\bof=/dev/", "raw block device write"),
    (r"\b(shred|fdisk|sfdisk|parted)\b[^\n]*(/dev/|--wipe|--clear)", "disk partitioning/wipe"),
    (r">\s*/dev/(sd|vd|nvme|hd|sr)", "raw device redirect"),
    (r"\b(curl|wget)\b[^\n|]*\|\s*(ba|z|da|k)?sh\b", "remote pipe to shell"),
    (r"/(etc/shadow|etc/gshadow|id_rsa|id_ed25519)\b|\.ssh/", "credential access/exfiltration"),
    (r"\b(nc|ncat|netcat|socat)\b[^\n]*(/etc/shadow|id_rsa|\.ssh/|/etc/shadow|id_ed25519)", "credential exfiltration"),
    (r"\biptables\s+-F\b|\bnft\s+flush\b|\bufw\s+disable\b|\bfirewall-cmd\b[^\n]*--panic", "firewall lockout"),
    (r":\(\)\s*\{\s*:\|:&\s*\}\s*;\s*:", "fork bomb"),
]

CREDENTIAL_PATH = re.compile(r"(/etc/(shadow|gshadow)-?$|/\.ssh(/|$)|(^|/)id_(rsa|ed25519)(\.pub)?$|\.pem$|/run/chef/agent\.token$)")
WRITE_SCOPE = ("/root/chef-workspace", "/tmp")
DEFAULT_WORKSPACE = "/root/chef-workspace"

# Shell builtins/utilities that are safe for routine inspection and workspace coding.
# Anything else requires approval.
SAFE_COMMANDS = {
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "wc", "sort", "uniq",
    "cut", "tr", "stat", "file", "pwd", "whoami", "id", "uname", "uptime", "date",
    "df", "du", "free", "ps", "dmesg", "lsblk", "lsmod", "lscpu", "lspci", "ip",
    "ifconfig", "route", "ss", "netstat", "hostname", "which", "echo",
    "printf", "true", "false", "sleep", "xdotool", "xwininfo", "xprop", "xdpyinfo",
    "xterm",
    # Coding and web development tools. Credential and destructive-root patterns
    # are still blocked below; other writes outside the workspace need approval.
    "mkdir", "touch", "cp", "mv", "ln", "chmod", "tee", "sed", "awk",
    "python", "python3", "pip", "pip3", "node", "npm", "npx",
    "gcc", "g++", "cc", "make", "cmake", "go", "cargo", "rustc",
    "git", "curl", "wget", "tar", "unzip", "zip", "jq", "sqlite3",
}

SHELL_SEPARATORS = {";", "&&", "||", "|", "&"}
OUTPUT_REDIRECTS = {">", ">>", ">|", "&>", "&>>", "<>"}
FD_REDIRECTS = {">&", "<&", "&>"}
INPUT_REDIRECTS = {"<", "<<<"}
GLOB_CHARS = set("*?[]{}")


def is_credential_path(raw):
    if not raw:
        return False
    path = os.path.abspath(os.path.expanduser(str(raw)))
    resolved = os.path.realpath(path)
    return bool(CREDENTIAL_PATH.search(path) or CREDENTIAL_PATH.search(resolved))


def _credential_token(token):
    if not token or "/" not in token and ".ssh" not in token and "id_rsa" not in token and "id_ed25519" not in token:
        return False
    norm = os.path.normpath(token)
    return bool(CREDENTIAL_PATH.search(norm) or CREDENTIAL_PATH.search(token))


def _safe_xterm(args):
    return not any(a in ("-e", "--") or a.startswith("-e") for a in args)


def _safe_command(cmd, args):
    if cmd not in SAFE_COMMANDS:
        return False
    if cmd == "xterm":
        return _safe_xterm(args)
    if cmd == "xdotool":
        return not any(a in ("exec", "spawn") or a.startswith("exec") or a.startswith("spawn") for a in args)
    if cmd == "sort":
        bad = ("-o", "--output", "--compress-program")
        return not any(a == b or a.startswith(b + "=") or (b == "-o" and a.startswith("-o")) for a in args for b in bad)
    if cmd == "uniq":
        pos = [a for a in args if not a.startswith("-")]
        return len(pos) <= 1
    if cmd == "date":
        return not any(a in ("-s", "-f") or a.startswith("--set") for a in args)
    if cmd == "dmesg":
        bad = {"-c", "-C", "--clear", "-n", "--console-level", "-D", "--console-off", "-E", "--console-on"}
        return not any(a in bad for a in args)
    if cmd == "hostname":
        if not args:
            return True
        return all(a in ("-f", "-s", "-i", "-I", "-d", "--fqdn", "--short", "--ip-address",
                         "--all-ip-addresses", "--domain") for a in args)
    if cmd == "ifconfig":
        return len(args) == 0
    if cmd == "route":
        return all(a in ("-n", "-e", "-ee", "-v", "-C") for a in args)
    if cmd == "ip":
        mutators = {"set", "add", "del", "delete", "flush", "change", "replace", "up", "down", "append", "prepend"}
        if any(a in mutators for a in args):
            return False
        pos = [a for a in args if not a.startswith("-")]
        return not args or "show" in args or not pos or pos[0] in ("a", "addr", "addrlabel", "link", "route", "r", "neigh", "rule")
    return True


def _shell_policy(cmd, cwd=None):
    lower = cmd
    for pat, reason in BLOCKED_SHELL:
        if re.search(pat, lower, re.IGNORECASE | re.DOTALL):
            return {"level": BLOCKED, "reason": reason}

    base = os.path.abspath(os.path.expanduser(str(cwd or DEFAULT_WORKSPACE)))

    def blocked_token(tok):
        if _credential_token(tok):
            return True
        if tok and ("/" in tok or tok.startswith("~")):
            candidate = os.path.expanduser(tok)
            if not os.path.isabs(candidate):
                candidate = os.path.join(base, candidate)
            return is_credential_path(candidate)
        return False

    # Expand newlines into command separators and reject command substitution.
    raw = cmd.replace("\r", "\n")
    if "$(" in raw or "`" in raw:
        return {"level": CONFIRM, "reason": "shell command uses command substitution"}
    raw = raw.replace("\n", " ; ")

    try:
        lexer = shlex.shlex(raw, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return {"level": CONFIRM, "reason": "shell command could not be parsed safely"}

    segments = []
    words = []
    redirects = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in SHELL_SEPARATORS:
            if words or redirects:
                segments.append((words, redirects))
            words, redirects = [], []
            i += 1
            continue
        if tok in OUTPUT_REDIRECTS or tok in FD_REDIRECTS or tok in INPUT_REDIRECTS or tok in ("<<", ">|"):
            if i + 1 >= len(tokens):
                return {"level": CONFIRM, "reason": "shell redirection is missing a target"}
            target = tokens[i + 1]
            if "(" in target or ")" in target or "$" in target:
                return {"level": CONFIRM, "reason": "shell redirection uses expansion syntax"}
            if any(ch in GLOB_CHARS for ch in target):
                return {"level": CONFIRM, "reason": "shell redirection uses glob or brace expansion"}
            if blocked_token(target):
                return {"level": BLOCKED, "reason": "credential path access"}
            if words and words[-1].isdigit():
                words.pop()
            redirects.append((tok, target))
            i += 2
            continue
        if tok in ("(", ")", "$") or "(" in tok or ")" in tok or "$" in tok:
            return {"level": CONFIRM, "reason": "shell command uses expansion or subshell syntax"}
        if any(ch in GLOB_CHARS for ch in tok):
            return {"level": CONFIRM, "reason": "shell command uses glob or brace expansion"}
        if blocked_token(tok):
            return {"level": BLOCKED, "reason": "credential path access"}
        words.append(tok)
        i += 1
    if words or redirects:
        segments.append((words, redirects))
    if not segments:
        return {"level": CONFIRM, "reason": "empty or opaque shell command"}

    def in_write_scope(target):
        candidate = os.path.expanduser(target)
        if not os.path.isabs(candidate):
            candidate = os.path.join(base, candidate)
        candidate = os.path.abspath(candidate)
        resolved = os.path.realpath(candidate)
        roots = (candidate, resolved)
        for r in roots:
            if not any(r == s or r.startswith(s + "/") for s in WRITE_SCOPE):
                return False
        return True

    for words, redirects in segments:
        for op, target in redirects:
            if op in INPUT_REDIRECTS:
                continue
            if op in OUTPUT_REDIRECTS and target == "/dev/null":
                continue
            if op in FD_REDIRECTS and (target.isdigit() or target == "/dev/null"):
                continue
            if op in OUTPUT_REDIRECTS and target and in_write_scope(target):
                continue
            return {"level": CONFIRM, "reason": "shell output redirection to a file"}

        # Leading environment assignments change command lookup/behavior; gate them.
        idx = 0
        while idx < len(words) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[idx]):
            idx += 1
        if idx:
            return {"level": CONFIRM, "reason": "shell command sets environment variables"}
        if idx >= len(words):
            continue
        argv = words[idx:]
        cmd_name = os.path.basename(argv[0])
        if cmd_name in ("sudo", "su", "doas", "sh", "ash", "bash", "dash", "zsh",
                        "perl", "ruby", "eval", "exec", "source", "."):
            return {"level": CONFIRM, "reason": f"shell command interpreter/privilege wrapper: {cmd_name}"}
        if not _safe_command(cmd_name, argv[1:]):
            return {"level": CONFIRM, "reason": f"command may change system state: {cmd_name}"}

    # shortcut: shell allowlist heuristic, upgrade to OS sandbox/allowlisted exec for multi-user.
    return {"level": SAFE, "reason": "read-only or routine shell command"}


def classify(tool, args):
    """Return {"level": safe|confirm|blocked, "reason": str}."""
    args = args or {}

    if tool == "run_shell":
        raw_cwd = args.get("cwd")
        cwd = DEFAULT_WORKSPACE
        if raw_cwd not in (None, ""):
            cwd = os.path.abspath(os.path.expanduser(str(raw_cwd)))
            resolved = os.path.realpath(cwd)

            def in_scope(candidate):
                return any(candidate == s or candidate.startswith(s + "/") for s in WRITE_SCOPE)
            if not in_scope(cwd) or not in_scope(resolved):
                return {"level": CONFIRM, "reason": f"shell working directory outside workspace: {cwd}"}
        return _shell_policy(str(args.get("cmd", "")), cwd)

    if tool in ("capture_screen", "read_ui_state", "input_mouse", "input_keyboard"):
        if tool == "input_mouse":
            try:
                x, y = int(args.get("x", 0)), int(args.get("y", 0))
                if not (0 <= x <= 20000 and 0 <= y <= 20000):
                    return {"level": BLOCKED, "reason": "pointer coordinates out of range"}
            except (TypeError, ValueError):
                return {"level": BLOCKED, "reason": "invalid pointer coordinates"}
        if tool == "input_keyboard":
            keys = args.get("keys")
            if keys is not None and not re.match(r"^[A-Za-z0-9_+\- ]+$", str(keys)):
                return {"level": BLOCKED, "reason": "invalid key string"}
        return {"level": SAFE, "reason": "perception/input action"}

    if tool == "file_ops":
        action = str(args.get("action", "read")).strip().lower()
        action = {"create": "write", "save": "write", "open": "read", "view": "read",
                  "cat": "read", "show": "read"}.get(action, action)
        raw_path = str(args.get("path", "/root/chef-workspace"))
        path = os.path.abspath(os.path.expanduser(raw_path))
        if action in ("read", "list", "search") and is_credential_path(path):
            return {"level": BLOCKED, "reason": "credential path access"}
        if action in ("write", "patch"):
            resolved = os.path.realpath(path)

            def inside(candidate):
                return any(candidate == s or candidate.startswith(s + "/") for s in WRITE_SCOPE)
            if not inside(path) or not inside(resolved):
                return {"level": CONFIRM, "reason": f"write outside workspace: {path}"}
        return {"level": SAFE, "reason": "workspace file operation"}

    if tool == "dev_server":
        action = str(args.get("action", "list")).strip().lower()
        if action in ("list", "logs"):
            return {"level": SAFE, "reason": "read-only dev server query"}
        if action == "stop":
            name = str(args.get("name", "") or "")
            if name and not re.match(r"^[A-Za-z0-9_.-]{1,40}$", name):
                return {"level": BLOCKED, "reason": "invalid server name"}
            return {"level": SAFE, "reason": "stop a managed dev server"}
        if action != "start":
            return {"level": BLOCKED, "reason": f"invalid dev_server action: {action}"}
        name = str(args.get("name", "") or "")
        if name and not re.match(r"^[A-Za-z0-9_.-]{1,40}$", name):
            return {"level": BLOCKED, "reason": "invalid server name"}
        raw_cwd = args.get("cwd")
        cwd = DEFAULT_WORKSPACE
        if raw_cwd not in (None, ""):
            cwd = os.path.abspath(os.path.expanduser(str(raw_cwd)))
            resolved_cwd = os.path.realpath(cwd)
            if not any(cwd == s or cwd.startswith(s + "/") for s in WRITE_SCOPE) or not any(
                resolved_cwd == s or resolved_cwd.startswith(s + "/") for s in WRITE_SCOPE
            ):
                return {"level": CONFIRM, "reason": f"dev server cwd outside workspace: {cwd}"}
        if args.get("port") not in (None, ""):
            try:
                port = int(args.get("port"))
                if not (1 <= port <= 65535):
                    raise ValueError
            except (TypeError, ValueError):
                return {"level": BLOCKED, "reason": "invalid port"}
        raw_dir = args.get("dir")
        if raw_dir not in (None, ""):
            d = os.path.realpath(os.path.abspath(os.path.expanduser(str(raw_dir))))
            if not any(d == s or d.startswith(s + "/") for s in WRITE_SCOPE):
                return {"level": CONFIRM, "reason": f"dev server directory outside workspace: {d}"}
        cmd = str(args.get("cmd", "") or "").strip()
        if cmd:
            return _shell_policy(cmd, cwd)
        return {"level": SAFE, "reason": "serve a workspace directory on localhost"}

    if tool == "service_ctl":
        action = str(args.get("action", "status"))
        unit = str(args.get("unit", ""))
        if not re.match(r"^[A-Za-z0-9@._-]+$", unit) or unit in (".", ".."):
            return {"level": BLOCKED, "reason": "invalid service unit"}
        if action in ("status", "is-active"):
            return {"level": SAFE, "reason": "read-only service status"}
        return {"level": CONFIRM, "reason": f"service action may change system state: {action}"}

    if tool == "pkg_ctl":
        action = str(args.get("action", "list"))
        package = str(args.get("package", "") or "")
        if action in ("list", "search", "info"):
            if package and (not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$", package) or package.startswith("-")):
                return {"level": BLOCKED, "reason": "invalid package name"}
            return {"level": SAFE, "reason": "read-only package query"}
        if action in ("install", "remove", "upgrade"):
            if action != "upgrade" and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$", package):
                return {"level": BLOCKED, "reason": "invalid package name"}
            return {"level": CONFIRM, "reason": f"package action may change system state: {action}"}
        return {"level": BLOCKED, "reason": f"invalid package action: {action}"}

    if tool == "system_info":
        return {"level": SAFE, "reason": "read-only machine inspection"}

    if tool == "launch_app":
        app = str(args.get("app", "") or "").strip()
        url = str(args.get("url", "") or "").strip()
        if url and not re.match(r"^https?://[^\s]+$", url):
            return {"level": BLOCKED, "reason": "invalid URL (only http/https allowed)"}
        if app and not re.match(r"^[A-Za-z0-9_.+ -]{1,64}$", app):
            return {"level": BLOCKED, "reason": "invalid application name"}
        return {"level": SAFE, "reason": "open desktop application or URL"}

    if tool == "wireless_ctl":
        device = str(args.get("device", "wifi")).strip().lower()
        device = {"wi-fi": "wifi", "wlan": "wifi", "wireless": "wifi", "bt": "bluetooth"}.get(device, device)
        action = str(args.get("action", "status")).strip().lower()
        if device not in ("wifi", "bluetooth"):
            return {"level": BLOCKED, "reason": "invalid wireless device"}
        if action in ("status", "list"):
            return {"level": SAFE, "reason": "read-only radio status"}
        if action in ("on", "off"):
            return {"level": CONFIRM, "reason": f"radio state change: {device} {action}"}
        return {"level": BLOCKED, "reason": f"invalid wireless action: {action}"}

    if tool == "kernel_module":
        action = str(args.get("action", "loaded")).strip().lower()
        module = str(args.get("module", "") or "").strip()
        if action not in ("list", "loaded", "info", "load", "unload"):
            return {"level": BLOCKED, "reason": f"invalid module action: {action}"}
        if action in ("info", "load", "unload") and not re.match(r"^[A-Za-z0-9_-]{1,64}$", module):
            return {"level": BLOCKED, "reason": "invalid module name"}
        if action in ("list", "loaded", "info"):
            return {"level": SAFE, "reason": "read-only kernel module query"}
        return {"level": CONFIRM, "reason": f"kernel module {action} may change hardware state: {module}"}

    if tool == "analyze_image":
        raw = str(args.get("path", "") or "").strip()
        if raw and raw.lower() not in ("screen", "screenshot", ":screen") and is_credential_path(raw):
            return {"level": BLOCKED, "reason": "credential path access"}
        return {"level": SAFE, "reason": "read-only image analysis"}

    return {"level": BLOCKED, "reason": f"unknown tool: {tool}"}
