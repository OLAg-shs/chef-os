"""ReAct-style agent loop with SQLite memory, artifacts and approval gates."""

import json
import os
import re
import sqlite3
import threading
import time
import uuid

from . import policy
from .backends import _heuristic_file_request
from .tools import TOOL_SCHEMAS

DEFAULT_MAX_STEPS = 24

ACTION_WORDS = re.compile(
    r"\b(create|write|save|make|delete|remove|move|copy|rename|edit|patch|install|"
    r"run|execute|open|launch|type|click|capture|verify|check|fix|build|continue)\b",
    re.I,
)
CREATE_FILE_RE = re.compile(
    r"\b(create|write|save|make|touch)\b[^.;\n]{0,100}?(/root/chef-workspace/[^\s'\"`,;]+|/tmp/[^\s'\"`,;]+)",
    re.I,
)
VERIFY_WORDS = re.compile(r"\b(verify|read it back|read back|check it|confirm)\b", re.I)
READ_COMMAND_RE = re.compile(r"\b(cat|head|tail|wc|grep|stat)\b")
CREATIVE_GOAL_RE = re.compile(
    r"^\s*(?:please\s+)?(?:write|make|create|compose|give|tell)\s+(?:me\s+)?(?:a|an|some|the)?\s*"
    r"(?:short\s+|funny\s+|silly\s+|nice\s+|quick\s+)?"
    r"(?:poem|haiku|joke|story|essay|song|limerick|riddle|paragraph|sentence|summary|example|"
    r"list|recipe|caption|email|letter|function|script|code|program|sql|regex|prompt|plan)\b",
    re.I,
)


def _config_int(name, default, low=1, high=100):
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


MAX_STEPS = _config_int("CHEF_MAX_STEPS", DEFAULT_MAX_STEPS)


def _create_file_paths(goal):
    paths = []
    request = _heuristic_file_request(goal or "")
    if request and request[0] not in paths:
        paths.append(request[0])
    for match in CREATE_FILE_RE.finditer(goal or ""):
        path = match.group(2).rstrip(".)]")
        if path not in paths:
            paths.append(path)
    return paths


def _file_verified(task, path):
    for step in task.get("steps") or []:
        result = step.get("result") or {}
        if not result.get("ok"):
            continue
        args = step.get("args") or {}
        if step.get("tool") == "file_ops" and str(args.get("action", "")).lower() == "read" and args.get("path") == path:
            return True
        if step.get("tool") == "run_shell" and path in str(args.get("cmd", "")) and READ_COMMAND_RE.search(str(args.get("cmd", ""))):
            return True
    return False


class AgentEngine:
    def __init__(self, tools, backend, db_path, artifacts_dir):
        self.tools = tools
        self.backend = backend
        self.db_path = db_path
        self.artifacts_dir = artifacts_dir
        self.tool_names = {t["name"] for t in TOOL_SCHEMAS}
        self._tasks = {}
        self._last_task_id = None
        self._events = []
        self._event_seq = 0
        self._lock = threading.RLock()
        self._db_lock = threading.Lock()
        self._conversation = []
        self.autopilot = False
        self.started_at = time.time()
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, goal TEXT, status TEXT, result TEXT,
                created_at REAL, updated_at REAL
            );
            CREATE TABLE IF NOT EXISTS steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, idx INTEGER,
                thought TEXT, tool TEXT, args TEXT, policy TEXT, result TEXT, created_at REAL
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY, task_id TEXT, tool TEXT, args TEXT,
                reason TEXT, status TEXT, created_at REAL, resolved_at REAL
            );
            CREATE TABLE IF NOT EXISTS artifacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, kind TEXT,
                path TEXT, meta TEXT, created_at REAL
            );
            """
        )
        self._db.commit()
        self._emit("agent_online", {"backend": backend.describe(), "db": db_path})

    # ---------- persistence / events ----------
    def _emit(self, kind, data, task_id=None):
        with self._lock:
            self._event_seq += 1
            ev = {"seq": self._event_seq, "ts": time.time(), "kind": kind, "task_id": task_id, "data": data}
            self._events.append(ev)
            if len(self._events) > 500:
                del self._events[: len(self._events) - 500]
            return ev

    def events_since(self, since=0):
        with self._lock:
            evs = [e for e in self._events if e["seq"] > int(since or 0)]
        return {"ok": True, "events": evs, "latest_seq": self._event_seq}

    def _db_exec(self, sql, params):
        with self._db_lock:
            self._db.execute(sql, params)
            self._db.commit()

    def _db_task_status(self, task):
        self._db_exec(
            "UPDATE tasks SET status=?, result=?, updated_at=? WHERE id=?",
            (task["status"], task["result"], task["updated_at"], task["id"]),
        )

    def _db_step(self, task_id, idx, step):
        self._db_exec(
            "INSERT INTO steps(task_id, idx, thought, tool, args, policy, result, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                task_id, idx, step.get("thought", ""), step.get("tool", ""),
                json.dumps(step.get("args", {})), json.dumps(step.get("policy", {})),
                json.dumps(step.get("result", {})), step.get("created_at", time.time()),
            ),
        )

    # ---------- snapshots ----------
    def _public_step(self, step):
        return {k: step[k] for k in ("thought", "tool", "args", "policy", "result", "backend", "created_at") if k in step}

    def _public_pending(self, p):
        return {k: p.get(k) for k in ("approval_id", "task_id", "tool", "args", "reason", "thought", "created_at")}

    def _public_task(self, task, include_steps=True):
        out = {
            "id": task["id"],
            "goal": task["goal"],
            "status": task["status"],
            "result": task["result"],
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "steps_count": len(task["steps"]),
            "pending": self._public_pending(task["pending"]) if task.get("pending") else None,
        }
        if task.get("backend_error"):
            out["backend_error"] = task["backend_error"]
        if include_steps:
            out["steps"] = [self._public_step(s) for s in task["steps"][-MAX_STEPS:]]
        else:
            out["steps"] = []
        return out

    def task_by_id(self, task_id):
        with self._lock:
            t = self._tasks.get(task_id)
            return self._public_task(t) if t else None

    def state_snapshot(self):
        system = self.tools.system_stats()
        with self._lock:
            tasks = list(self._tasks.values())
            active = [self._public_task(t, include_steps=False) for t in tasks if t["status"] in ("running", "awaiting_approval")]
            pending = [self._public_pending(t["pending"]) for t in tasks if t.get("pending")]
            last_task = self._public_task(self._tasks[self._last_task_id]) if self._last_task_id in self._tasks else None
            events = self._events[-25:]
            latest_seq = self._event_seq
        return {
            "ok": True,
            "time": time.time(),
            "uptime_seconds": int(time.time() - self.started_at),
            "display": os.environ.get("DISPLAY", ":0"),
            "backend": self.backend.describe(),
            "autopilot": self.autopilot,
            "system": system,
            "active_tasks": active,
            "last_task": last_task,
            "pending_approvals": pending,
            "last_screenshot": self.tools.last_screenshot,
            "ui": self.tools.last_ui,
            "events": events,
            "latest_event_seq": latest_seq,
            "tools": [t["name"] for t in TOOL_SCHEMAS],
            "artifacts_dir": self.artifacts_dir,
        }

    def history(self, limit=20):
        try:
            limit = max(1, min(100, int(limit)))
        except (TypeError, ValueError):
            limit = 20

        def loads(raw, default):
            try:
                return json.loads(raw) if raw else default
            except (TypeError, ValueError):
                return default

        with self._db_lock:
            rows = self._db.execute(
                "SELECT id, goal, status, result, created_at, updated_at FROM tasks ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            tasks = []
            for row in rows:
                steps = self._db.execute(
                    "SELECT idx, thought, tool, args, policy, result, created_at FROM steps WHERE task_id=? ORDER BY idx",
                    (row[0],),
                ).fetchall()
                artifacts = self._db.execute(
                    "SELECT kind, path, meta, created_at FROM artifacts WHERE task_id=?", (row[0],)
                ).fetchall()
                tasks.append({
                    "id": row[0], "goal": row[1], "status": row[2], "result": row[3],
                    "created_at": row[4], "updated_at": row[5],
                    "steps": [
                        {"idx": s[0], "thought": s[1], "tool": s[2], "args": loads(s[3], {}),
                         "policy": loads(s[4], {}), "result": loads(s[5], {}), "created_at": s[6]}
                        for s in steps
                    ],
                    "artifacts": [
                        {"kind": a[0], "path": a[1], "meta": loads(a[2], {}), "created_at": a[3]}
                        for a in artifacts
                    ],
                })
        return {"ok": True, "tasks": tasks}

    def health(self):
        uname = os.uname()
        return {
            "ok": True,
            "service": "chef-agentd",
            "version": "1.0.0-alpha",
            "uptime_seconds": int(time.time() - self.started_at),
            "display": os.environ.get("DISPLAY", ":0"),
            "backend": self.backend.describe(),
            "kernel": uname.release,
            "arch": uname.machine,
            "hostname": uname.nodename,
            "uid": os.geteuid(),
            "user": os.environ.get("USER", "root"),
            "autopilot": self.autopilot,
            "max_steps": MAX_STEPS,
            "tools": [t["name"] for t in TOOL_SCHEMAS],
            "policy": {"modes": [policy.SAFE, policy.CONFIRM, policy.BLOCKED], "delivery": "per-action gate"},
            "artifacts_dir": self.artifacts_dir,
            "db": self.db_path,
        }

    def set_autopilot(self, enabled):
        with self._lock:
            self.autopilot = bool(enabled)
        self._emit("autopilot_changed", {"enabled": self.autopilot})
        return {"ok": True, "autopilot": self.autopilot}

    # ---------- goal execution ----------
    def start_goal(self, goal, max_steps=None):
        goal = str(goal or "").strip()
        if not goal:
            raise ValueError("goal is required")
        if len(goal) > 2000:
            raise ValueError("goal too long (max 2000 chars)")
        now = time.time()
        task = {
            "id": "task-" + uuid.uuid4().hex[:10],
            "goal": goal,
            "status": "running",
            "result": None,
            "steps": [],
            "history": [],
            "pending": None,
            "max_steps": max_steps or MAX_STEPS,
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._tasks[task["id"]] = task
            self._last_task_id = task["id"]
            if len(self._tasks) > 50:
                for old_id in list(self._tasks)[:-50]:
                    if self._tasks[old_id]["status"] not in ("running", "awaiting_approval"):
                        del self._tasks[old_id]
        self._db_exec(
            "INSERT INTO tasks(id, goal, status, result, created_at, updated_at) VALUES(?,?,?,?,?,?)",
            (task["id"], goal, "running", None, now, now),
        )
        self._emit("goal_started", {"goal": goal}, task["id"])
        self._drive(task)
        return self._public_task(task)

    def continue_goal(self, extra_goal=""):
        extra_goal = str(extra_goal or "").strip()
        if len(extra_goal) > 1000:
            raise ValueError("continuation prompt too long (max 1000 chars)")
        with self._lock:
            last = self._tasks.get(self._last_task_id) if self._last_task_id else None
            if not last:
                raise ValueError("no previous task to continue")
            if last["status"] in ("running", "awaiting_approval"):
                raise ValueError(f"previous task is still active ({last['status']})")
            previous_goal = last["goal"]
            previous_result = str(last.get("result") or "").strip()
        goal = (
            "Continue building and improving Chef OS from the previous task. "
            f"Previous goal: {previous_goal}. "
            f"Previous result: {previous_result[:500] or '(no result)'}."
        )
        if extra_goal:
            goal += f" Next instruction: {extra_goal}."
        return self.start_goal(goal[:2000])

    def _finalize(self, task, status, result):
        with self._lock:
            task["status"] = status
            task["result"] = result
            task["updated_at"] = time.time()
            self._conversation.append((str(task.get("goal", ""))[:300], str(result or "")[:800]))
            del self._conversation[:-6]
        self._db_task_status(task)
        self._emit("task_finished", {"status": status, "result": result}, task["id"])

    def _append_step(self, task, step):
        with self._lock:
            task["steps"].append(step)
            task["history"].append({k: step[k] for k in ("thought", "tool", "args", "result") if k in step})
            task["updated_at"] = step["created_at"]
            idx = len(task["steps"]) - 1
        self._db_step(task["id"], idx, step)
        if step["tool"] == "capture_screen" and step["result"].get("ok"):
            res = step["result"]
            self._db_exec(
                "INSERT INTO artifacts(task_id, kind, path, meta, created_at) VALUES(?,?,?,?,?)",
                (task["id"], "screenshot", res.get("path", ""), json.dumps({k: res.get(k) for k in ("width", "height", "size", "stddev", "non_blank")}), time.time()),
            )
            self._emit("artifact_created", {"kind": "screenshot", "path": res.get("path"), "non_blank": res.get("non_blank")}, task["id"])

    def _execute(self, tool, args):
        try:
            method = getattr(self.tools, tool)
        except AttributeError:
            return {"ok": False, "error": f"unknown tool {tool}"}
        try:
            res = method(args or {})
            if not isinstance(res, dict):
                res = {"ok": True, "value": res}
            res.setdefault("ok", True)
            return res
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _completion_issue(self, task, final):
        """Reject model finals that are not backed by real successful tool work."""
        steps = task.get("steps") or []
        results = [s.get("result") or {} for s in steps]
        rejected = any(r.get("error") == "rejected by user" for r in results)
        failed = [r for r in results if not r.get("ok")]
        if steps and not rejected and len(failed) == len(steps):
            detail = next((r.get("error") or r.get("stderr") or r.get("stdout") or "unknown error" for r in failed), "")
            return f"No action succeeded; nothing was completed. Last error: {str(detail)[:300]}"
        if not steps and ACTION_WORDS.search(task.get("goal", "")) and not CREATIVE_GOAL_RE.match(task.get("goal", "")):
            return "The model returned a final answer without running any tools; nothing was executed."
        paths = _create_file_paths(task.get("goal", ""))
        for path in paths:
            if not os.path.exists(path):
                return f"Claimed completion but the requested file does not exist: {path}"
        if VERIFY_WORDS.search(task.get("goal", "")):
            for path in paths:
                if not _file_verified(task, path):
                    return f"Claimed completion but {path} was not read back to verify it"
        return None

    def _repeated_action(self, task):
        recent = (task.get("steps") or [])[-3:]
        if len(recent) < 3:
            return None
        signatures = {(s.get("tool"), json.dumps(s.get("args") or {}, sort_keys=True)) for s in recent}
        if len(signatures) != 1:
            return None
        last = recent[-1]
        result = last.get("result") or {}
        detail = (
            result.get("stdout") or result.get("content") or result.get("error") or result.get("stderr")
            or json.dumps({k: v for k, v in result.items() if k != "ok"})[:300]
        )
        if result.get("ok"):
            existing = [p for p in _create_file_paths(task.get("goal", "")) if os.path.exists(p)]
            if existing:
                return "completed", f"Created and verified {', '.join(existing)}. Last result: {str(detail)[:300]}"
            return "completed", f"Stopped after 3 identical successful {last.get('tool')} calls; last result: {str(detail)[:300]}"
        return "failed", f"Stopped after 3 identical failed attempts of {last.get('tool')}: {str(detail)[:300]}"

    def _drive(self, task, preapproved=None):
        first = preapproved
        limit = task.get("max_steps") or MAX_STEPS
        while True:
            if len(task["steps"]) >= limit:
                self._finalize(task, "stopped", f"Step limit ({limit}) reached; last observation kept.")
                return
            if first:
                tool = first["tool"]
                args = first.get("args") or {}
                thought = first.get("thought", "")
                backend_name = first.get("backend", "approval")
                pol = {"level": policy.CONFIRM, "reason": "approved by user"}
                first = None
            else:
                repeat = self._repeated_action(task)
                if repeat:
                    status, message = repeat
                    if status == "completed" and task.get("backend_error"):
                        message = f"Offline fallback used because the model backend failed ({task['backend_error']}). {message}"[:4000]
                    self._finalize(task, status, message)
                    return
                with self._lock:
                    conversation = list(self._conversation)
                decision = self.backend.next_action(
                    task["goal"], list(task["history"]), TOOL_SCHEMAS, conversation=conversation
                )
                thought = str(decision.get("thought", ""))[:500]
                backend_name = decision.get("_backend", self.backend.describe().get("name", "unknown"))
                fallback_error = decision.get("_fallback_error")
                if fallback_error:
                    with self._lock:
                        changed = task.get("backend_error") != fallback_error
                        task["backend_error"] = fallback_error
                    if changed:
                        self._emit("backend_fallback", {"error": fallback_error, "backend": backend_name}, task["id"])
                if decision.get("failed"):
                    self._finalize(task, "failed", str(decision.get("final") or "Agent could not complete the goal.")[:4000])
                    return
                if decision.get("final") is not None:
                    final = str(decision["final"])[:4000]
                    issue = self._completion_issue(task, final)
                    if issue:
                        self._finalize(task, "failed", issue)
                    else:
                        if task.get("backend_error"):
                            final = f"Offline fallback used because the model backend failed ({task['backend_error']}). {final}"[:4000]
                        self._finalize(task, "completed", final)
                    return
                tool = decision.get("tool")
                args = decision.get("args") or {}
                if tool not in self.tool_names:
                    self._finalize(task, "failed", f"Model selected unknown tool: {tool!r}")
                    return
                pol = policy.classify(tool, args)
                with self._lock:
                    autopilot = self.autopilot
                if pol["level"] == policy.BLOCKED:
                    step = {
                        "thought": thought, "tool": tool, "args": args, "policy": pol,
                        "result": {"ok": False, "error": f"blocked by policy: {pol['reason']}"},
                        "backend": backend_name, "created_at": time.time(),
                    }
                    self._append_step(task, step)
                    self._emit("policy_blocked", {"tool": tool, "reason": pol["reason"]}, task["id"])
                    self._finalize(task, "blocked", f"Blocked by policy ({pol['reason']}): {tool}")
                    return
                if pol["level"] == policy.CONFIRM and not autopilot:
                    approval_id = "apr-" + uuid.uuid4().hex[:10]
                    pending = {
                        "approval_id": approval_id, "task_id": task["id"], "tool": tool,
                        "args": args, "reason": pol["reason"], "thought": thought,
                        "created_at": time.time(), "backend": backend_name,
                    }
                    with self._lock:
                        task["pending"] = pending
                        task["status"] = "awaiting_approval"
                        task["updated_at"] = time.time()
                    self._db_task_status(task)
                    self._db_exec(
                        "INSERT INTO approvals(id, task_id, tool, args, reason, status, created_at) VALUES(?,?,?,?,?,?,?)",
                        (approval_id, task["id"], tool, json.dumps(args), pol["reason"], "pending", time.time()),
                    )
                    self._emit("approval_required", self._public_pending(pending), task["id"])
                    return
                if pol["level"] == policy.CONFIRM and autopilot:
                    pol = dict(pol)
                    pol["auto_approved"] = True
                    self._emit("autopilot_approved", {"tool": tool, "reason": pol["reason"]}, task["id"])

            self._emit("tool_started", {"tool": tool, "args": args}, task["id"])
            result = self._execute(tool, args)
            step = {
                "thought": thought, "tool": tool, "args": args, "policy": pol,
                "result": result, "backend": backend_name, "created_at": time.time(),
            }
            self._append_step(task, step)
            with self._lock:
                if task["status"] == "awaiting_approval":
                    task["status"] = "running"
            self._db_task_status(task)
            self._emit("tool_completed", {"tool": tool, "ok": result.get("ok"), "args": args}, task["id"])

    def resolve_approval(self, approval_id, approve):
        approval_id = str(approval_id or "")
        with self._lock:
            task = None
            pending = None
            for t in self._tasks.values():
                if t.get("pending") and t["pending"].get("approval_id") == approval_id:
                    task = t
                    pending = t["pending"]
                    break
            if not task or not pending:
                return None
            task["pending"] = None
            task["status"] = "running"
            task["updated_at"] = time.time()
        self._db_exec(
            "UPDATE approvals SET status=?, resolved_at=? WHERE id=?",
            ("approved" if approve else "rejected", time.time(), approval_id),
        )
        self._emit("approval_granted" if approve else "approval_rejected", {"approval_id": approval_id, "tool": pending["tool"]}, task["id"])
        if approve:
            self._drive(task, preapproved=pending)
        else:
            step = {
                "thought": pending.get("thought", ""), "tool": pending["tool"], "args": pending.get("args", {}),
                "policy": {"level": policy.CONFIRM, "reason": pending.get("reason", "")},
                "result": {"ok": False, "error": "rejected by user"},
                "backend": "approval", "created_at": time.time(),
            }
            self._append_step(task, step)
            self._db_task_status(task)
            self._drive(task)
        return self._public_task(task)
