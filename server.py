#!/usr/bin/env python3
"""
PC Bridge v2 — relay (servidor público da ponte).
Zero dependências: só biblioteca padrão do Python 3.

O relay é o ponto de encontro: o Muse publica tarefas e arquivos aqui,
e o agente que roda no PC busca tudo por polling (de dentro pra fora).
O PC nunca abre porta de entrada.

Variáveis de ambiente:
  BRIDGE_TOKEN  (obrigatória)  token secreto compartilhado (Bearer)
  HOST          (opcional)     interface de escuta (padrão 127.0.0.1,
                               use 0.0.0.0 no Render)
  PORT          (opcional)     porta (padrão 8000; o Render injeta PORT)
  BRIDGE_DATA   (opcional)     pasta de dados (padrão ./data)

API (todas exigem: Authorization: Bearer <BRIDGE_TOKEN>, exceto / e /health):
  GET  /health
  POST /api/tasks                 {"type": "shell|read_file|write_file|list_dir",
                                   "payload": {...}} -> {"id": ...}
  GET  /api/tasks                 lista tarefas (100 mais recentes)
  GET  /api/tasks/next            agente busca a próxima tarefa "queued"
  GET  /api/tasks/next?tag=X      só tarefas com payload.para == "X"
  GET  /api/tasks/<id>
  POST /api/tasks/<id>/result     {"status": "done|failed", "output": ...}
  POST /api/files                 {"name": "arq.txt", "content_b64": "..."}
  GET  /api/files                 lista arquivos
  GET  /api/files/<name>
"""
import base64
import binascii
import hmac
import json
import os
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote, parse_qs

TOKEN = os.environ.get("BRIDGE_TOKEN", "")
TOKEN_ALT = os.environ.get("BRIDGE_TOKEN_ALT", "")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("BRIDGE_DATA", os.path.join(BASE_DIR, "data"))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
MAX_BODY = 10 * 1024 * 1024  # 10 MB
STALE_RUNNING_SECS = 120  # tarefa "running" há mais que isso volta pra fila

if not TOKEN:
    raise SystemExit("ERRO: defina a variável de ambiente BRIDGE_TOKEN")

os.makedirs(DATA_DIR, exist_ok=True)
TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")
FILES_DIR = os.path.join(DATA_DIR, "files")
os.makedirs(FILES_DIR, exist_ok=True)

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TASK_TYPES = {"shell", "read_file", "write_file", "list_dir"}

def load_tasks():
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def save_tasks(tasks):
    tmp = TASKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tasks, f)
    os.replace(tmp, TASKS_FILE)

def requeue_stale(tasks):
    """Tarefa travada em 'running' volta para 'queued' após o timeout."""
    now = time.time()
    changed = False
    for t in tasks.values():
        if t.get("status") == "running" and now - t.get("updated_at", 0) > STALE_RUNNING_SECS:
            t["status"] = "queued"
            t["updated_at"] = now
            changed = True
    return changed


class Handler(BaseHTTPRequestHandler):
    server_version = "PCBridge/2.0"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.command, self.path.split("?")[0]), flush=True)

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth[7:].strip()
        return hmac.compare_digest(token, TOKEN) or (TOKEN_ALT and hmac.compare_digest(token, TOKEN_ALT))

    def _status_page(self):
        tasks = load_tasks()
        counts = {}
        for t in tasks.values():
            counts[t.get("status", "?")] = counts.get(t.get("status", "?"), 0) + 1
        html = ("<html><head><meta charset='utf-8'><title>PC Bridge v2</title></head>"
                "<body style='font-family:sans-serif;max-width:640px;margin:40px auto'>"
                "<h1>PC Bridge v2</h1>"
                "<p>Relay no ar. Tarefas: %s. Arquivos: %d.</p>"
                "<p>Use a API com <code>Authorization: Bearer &lt;token&gt;</code></p>"
                "</body></html>") % (json.dumps(counts), len(os.listdir(FILES_DIR)))
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            return self._status_page()
        if path == "/health":
            return self._send(200, {"ok": True, "time": time.time()})
        if not path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        parts = [unquote(p) for p in path[len("/api/"):].split("/") if p]

        if parts == ["tasks", "next"]:
            tag = (parse_qs(parsed.query).get("tag") or [None])[0]
            tasks = load_tasks()
            if requeue_stale(tasks):
                save_tasks(tasks)
            queued = [t for t in tasks.values() if t["status"] == "queued"]
            if tag:
                queued = [t for t in queued
                          if isinstance(t.get("payload"), dict)
                          and t["payload"].get("para") == tag]
            if not queued:
                return self._send(204, {})
            task = sorted(queued, key=lambda t: t["created_at"])[0]
            task["status"] = "running"
            task["updated_at"] = time.time()
            tasks[task["id"]] = task
            save_tasks(tasks)
            return self._send(200, task)

        if parts == ["tasks"]:
            tasks = load_tasks()
            ordered = sorted(tasks.values(), key=lambda t: t["created_at"], reverse=True)[:100]
            return self._send(200, {"tasks": ordered})

        if len(parts) == 2 and parts[0] == "tasks":
            task = load_tasks().get(parts[1])
            return self._send(200, task) if task else self._send(404, {"error": "not found"})

        if parts == ["files"]:
            return self._send(200, {"files": sorted(os.listdir(FILES_DIR))})

        if len(parts) == 2 and parts[0] == "files":
            name = parts[1]
            if not SAFE_NAME.match(name):
                return self._send(400, {"error": "invalid name"})
            fp = os.path.join(FILES_DIR, name)
            if not os.path.isfile(fp):
                return self._send(404, {"error": "not found"})
            with open(fp, "rb") as f:
                content = base64.b64encode(f.read()).decode("ascii")
            return self._send(200, {"name": name, "content_b64": content})

        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authorized():
            return self._send(401, {"error": "unauthorized"})
        body = self._read_json()
        if body is None:
            return self._send(400, {"error": "invalid or missing JSON body"})
        parts = [unquote(p) for p in path[len("/api/"):].split("/") if p]

        if parts == ["tasks"]:
            ttype = body.get("type")
            payload = body.get("payload") or {}
            if ttype not in TASK_TYPES or not isinstance(payload, dict):
                return self._send(400, {"error": "type must be one of %s" % sorted(TASK_TYPES)})
            tid = uuid.uuid4().hex[:12]
            now = time.time()
            tasks = load_tasks()
            tasks[tid] = {"id": tid, "type": ttype, "payload": payload,
                          "status": "queued", "created_at": now, "updated_at": now,
                          "result": None}
            save_tasks(tasks)
            return self._send(201, {"id": tid, "status": "queued"})

        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "result":
            tasks = load_tasks()
            task = tasks.get(parts[1])
            if not task:
                return self._send(404, {"error": "not found"})
            status = body.get("status")
            if status not in ("done", "failed"):
                return self._send(400, {"error": "status must be done|failed"})
            task["status"] = status
            task["result"] = body.get("output")
            task["updated_at"] = time.time()
            tasks[task["id"]] = task
            save_tasks(tasks)
            return self._send(200, {"ok": True})

        if parts == ["files"]:
            name = body.get("name", "")
            content_b64 = body.get("content_b64", "")
            if not SAFE_NAME.match(name):
                return self._send(400, {"error": "invalid name"})
            try:
                raw = base64.b64decode(content_b64, validate=True)
            except (binascii.Error, ValueError):
                return self._send(400, {"error": "invalid base64"})
            if len(raw) > MAX_BODY:
                return self._send(400, {"error": "file too large"})
            with open(os.path.join(FILES_DIR, name), "wb") as f:
                f.write(raw)
            return self._send(201, {"ok": True, "name": name, "bytes": len(raw)})

        return self._send(404, {"error": "not found"})


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("pc-bridge v2: relay no ar em http://%s:%d  (dados em %s)" % (HOST, PORT, DATA_DIR), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\npc-bridge v2: relay encerrado", flush=True)