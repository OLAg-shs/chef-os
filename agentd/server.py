"""HTTP (token-protected) and Unix-socket (filesystem-permission) servers for chef-agentd."""

import base64
import hmac
import json
import os
import signal
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, policy
from .agent import AgentEngine
from .backends import build_backend
from .tools import AgentTools


class ServiceError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class AgentService:
    def __init__(self, tools, engine, token):
        self.tools = tools
        self.engine = engine
        self.token = token

    def _json_body(self, body, limit=65536):
        if body is None:
            return {}
        if isinstance(body, (bytes, bytearray)):
            if len(body) > limit:
                raise ServiceError(413, "request body too large")
            try:
                body = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ServiceError(400, f"invalid JSON: {exc}")
        if not isinstance(body, dict):
            raise ServiceError(400, "JSON body must be an object")
        return body

    def dispatch(self, method, path, query=None, body=None):
        query = query or {}
        method = method.upper()
        route = urllib.parse.urlparse(path).path
        try:
            if method == "GET":
                if route in ("/health", "/healthz"):
                    return 200, self.engine.health()
                if route == "/state":
                    return 200, self.engine.state_snapshot()
                if route == "/events":
                    since = query.get("since", 0) if isinstance(query, dict) else 0
                    if isinstance(since, (list, tuple)):
                        since = since[0] if since else 0
                    try:
                        since = int(since)
                    except (TypeError, ValueError):
                        since = 0
                    return 200, self.engine.events_since(since)
                if route == "/screenshot":
                    res = self.tools.capture_screen({})
                    if not res.get("ok"):
                        raise ServiceError(500, res.get("error", "screenshot failed"))
                    with open(res["path"], "rb") as fh:
                        return 200, fh.read()
                if route == "/history":
                    limit = query.get("limit", 20) if isinstance(query, dict) else 20
                    if isinstance(limit, (list, tuple)):
                        limit = limit[0] if limit else 20
                    return 200, self.engine.history(limit)
                if route.startswith("/task/"):
                    task = self.engine.task_by_id(route.split("/", 2)[2])
                    if not task:
                        raise ServiceError(404, "task not found")
                    return 200, {"ok": True, "task": task}
                raise ServiceError(404, "not found")

            if method == "POST":
                data = self._json_body(body)
                if route == "/goal":
                    goal = str(data.get("goal", "")).strip()
                    if not goal:
                        raise ServiceError(400, "goal is required")
                    try:
                        task = self.engine.start_goal(goal)
                    except ValueError as exc:
                        raise ServiceError(400, str(exc))
                    return 200, {"ok": task["status"] not in ("failed", "blocked"), "task": task}
                if route == "/continue":
                    extra_goal = str(data.get("goal", "") or "").strip()
                    try:
                        task = self.engine.continue_goal(extra_goal)
                    except ValueError as exc:
                        code = 409 if "still active" in str(exc) else 400
                        raise ServiceError(code, str(exc))
                    return 200, {"ok": task["status"] not in ("failed", "blocked"), "task": task}
                if route == "/autopilot":
                    if "enabled" not in data or not isinstance(data["enabled"], bool):
                        raise ServiceError(400, "enabled must be a boolean")
                    status = self.engine.set_autopilot(data["enabled"])
                    return 200, status
                if route == "/approve":
                    approval_id = str(data.get("approval_id", ""))
                    approve = bool(data.get("approve", False))
                    if not approval_id:
                        raise ServiceError(400, "approval_id is required")
                    task = self.engine.resolve_approval(approval_id, approve)
                    if task is None:
                        raise ServiceError(404, "approval not found or already resolved")
                    return 200, {"ok": task["status"] not in ("failed", "blocked"), "task": task}
                if route == "/capture_screen":
                    res = self.tools.capture_screen({})
                    return 200, {"ok": bool(res.get("ok")), "result": res}
                if route == "/tool":
                    tool = str(data.get("tool", ""))
                    args = data.get("args") or {}
                    if tool not in self.engine.tool_names:
                        raise ServiceError(404, f"unknown tool: {tool}")
                    if not isinstance(args, dict):
                        raise ServiceError(400, "args must be an object")
                    pol = policy.classify(tool, args)
                    if pol["level"] == policy.BLOCKED:
                        raise ServiceError(403, f"blocked by policy: {pol['reason']}")
                    if pol["level"] == policy.CONFIRM:
                        raise ServiceError(409, "action requires user approval; submit a /goal that triggers it")
                    res = getattr(self.tools, tool)(args)
                    if not isinstance(res, dict):
                        res = {"ok": True, "value": res}
                    res.setdefault("ok", True)
                    self.engine._emit("tool_direct", {"tool": tool, "args": args, "ok": res.get("ok")})
                    return 200, {"ok": bool(res.get("ok")), "policy": pol, "result": res}
                if route == "/shutdown":
                    raise ServiceError(403, "shutdown is not exposed over HTTP")
                raise ServiceError(404, "not found")
            raise ServiceError(405, "method not allowed")
        except ServiceError as exc:
            return exc.code, {"ok": False, "error": exc.message}
        except Exception as exc:  # noqa: BLE001
            return 500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _authorized(headers, token):
    if not token:
        return False
    supplied = headers.get("Authorization", "")
    if supplied.startswith("Bearer "):
        supplied = supplied[7:]
    if not supplied:
        supplied = headers.get("X-Chef-Token", "")
    supplied = supplied.strip()
    try:
        supplied_bytes = supplied.encode("utf-8")
        token_bytes = token.encode("utf-8")
    except UnicodeError:
        return False
    return hmac.compare_digest(supplied_bytes, token_bytes)


def make_http_server(host, port, service):
    token = service.token

    class Handler(BaseHTTPRequestHandler):
        server_version = "ChefAgentd/" + __version__
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt, *args):  # quiet request log; daemon logs events itself
            return

        def _auth(self):
            if not _authorized(self.headers, token):
                self._send_json(401, {"ok": False, "error": "unauthorized: bearer token required"})
                return False
            return True

        def _send_bytes(self, code, data, content_type="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, code, payload):
            self._send_bytes(code, json.dumps(payload).encode("utf-8"))

        def do_GET(self):
            if not self._auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            code, payload = service.dispatch("GET", parsed.path, query=query)
            if isinstance(payload, (bytes, bytearray)):
                self._send_bytes(code, bytes(payload), "image/png")
            else:
                self._send_json(code, payload)

        def do_POST(self):
            if not self._auth():
                return
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "bad Content-Length"})
                return
            if length < 0:
                self._send_json(400, {"ok": False, "error": "bad Content-Length"})
                return
            if length > 65536:
                self._send_json(413, {"ok": False, "error": "request body too large"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            parsed = urllib.parse.urlparse(self.path)
            code, payload = service.dispatch("POST", parsed.path, body=raw)
            self._send_json(code, payload)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


class UnixSocketServer:
    def __init__(self, path, service):
        self.path = path
        self.service = service
        self.sock = None
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, name="chef-agent-uds", daemon=True)

    def start(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        os.chmod(self.path, 0o600)
        self.sock.listen(16)
        self.sock.settimeout(1.0)
        self.thread.start()

    def stop(self):
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(30.0)
            buf = b""
            while b"\n" not in buf and len(buf) < 131072:
                chunk = conn.recv(8192)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                return
            line = buf.split(b"\n", 1)[0]
            try:
                req = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                resp = {"ok": False, "error": f"invalid JSON request: {exc}"}
            else:
                code, payload = self.service.dispatch(
                    str(req.get("method", "GET")), str(req.get("path", "/health")),
                    query=req.get("query") or {}, body=req.get("body") or {},
                )
                if isinstance(payload, (bytes, bytearray)):
                    resp = {"ok": code == 200, "png_base64": base64.b64encode(bytes(payload)).decode("ascii"), "code": code}
                else:
                    resp = payload
                    if code >= 400 and isinstance(resp, dict):
                        resp.setdefault("code", code)
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def run_daemon(args):
    token_path = args.token_file
    os.makedirs(os.path.dirname(token_path) or ".", exist_ok=True)
    token = os.urandom(24).hex()
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    os.chmod(token_path, 0o600)
    if args.announce:
        try:
            with open(args.announce, "a", encoding="utf-8") as ann:
                ann.write(f"CHEF_AGENT_HTTP_TOKEN={token}\n")
                ann.flush()
        except OSError:
            pass
    print(f"[chef-agentd] starting version={__version__} socket={args.socket} http={args.http_bind} backend={args.backend}", flush=True)

    tools = AgentTools(artifacts_dir=args.artifacts, workspace=args.workspace)
    backend = build_backend()
    engine = AgentEngine(tools, backend, db_path=args.db, artifacts_dir=args.artifacts)
    service = AgentService(tools, engine, token)

    http_server = None
    if args.http_bind and args.http_bind.lower() != "none":
        host, sep, port = args.http_bind.rpartition(":")
        if not sep:
            host, port = "127.0.0.1", args.http_bind
        http_server = make_http_server(host or "127.0.0.1", int(port), service)
        threading.Thread(target=http_server.serve_forever, name="chef-agent-http", daemon=True).start()
        print(f"[chef-agentd] HTTP listening on {host or '127.0.0.1'}:{port} (bearer token required)", flush=True)

    uds = UnixSocketServer(args.socket, service)
    uds.start()

    stop = threading.Event()

    def _sig(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    try:
        while not stop.is_set():
            time.sleep(0.5)
    finally:
        uds.stop()
        if http_server:
            http_server.shutdown()
        try:
            os.unlink(args.socket)
        except OSError:
            pass
    return 0
