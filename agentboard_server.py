#!/usr/bin/env python3
"""agentboard_server: one web page for every machine's agent boards.

Run it on whichever machine has spare memory. Serves:
  GET  /            the board page (same template as the static file), refreshing itself
  GET  /api/data    all boards as JSON: this machine's own plus every board other machines sent
  GET  /healthz     "ok"
  POST /api/push    another machine sends its boards here (needs the shared token in
                    X-Agentboard-Token; the token lives in ~/.claude/agent-board/sync.token)

Read-only for viewers: tickets are still changed only by agents through `agentboard`.
Stdlib only. Usage: python agentboard_server.py [--host 0.0.0.0] [--port 8765]
"""
import argparse
import hmac
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agentboard as ab  # noqa: E402

REMOTE = os.path.join(ab.ROOT, "remote")          # remote/<machine>/<board-slug>.json, remote/<machine>.activity.json
SERVER_LOG = os.path.join(ab.ROOT, "server.log")
MAX_BODY = 20 * 1024 * 1024
MACHINE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
ACT_LOCK = threading.Lock()


def log(msg):
    try:
        with open(SERVER_LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (ab.now_iso(), msg))
    except Exception:
        pass


def token():
    try:
        with open(ab.SYNC_TOKEN, encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def pack(b, machine, working):
    tickets = [{k: v for k, v in t.items() if k not in ("h", "uuid")} for t in b.get("tickets", [])]
    return {"slug": machine + "-" + ab.slug(b.get("project", "")), "name": b.get("name"),
            "path": b.get("project"), "machine": machine, "updated": b.get("updated"),
            "off": b.get("off", False), "tickets": tickets, "agents": working.get(b.get("project"), 0)}


def activity_file(machine):
    return os.path.join(REMOTE, machine + ".activity.json")  # a file, so collect() skips it as a board folder


def load_activity(machine):
    try:
        with open(activity_file(machine), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def load_commands(machine):
    try:
        with open(os.path.join(REMOTE, machine + ".commands.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"v": 0, "cmds": []}


def all_commands(here):
    out = [dict(x, machine=here) for x in ab.cmds_for_push()["cmds"]]
    if os.path.isdir(REMOTE):
        for name in os.listdir(REMOTE):
            if name.endswith(".commands.json") and name[:-14] != here:
                out += [dict(x, machine=name[:-14]) for x in load_commands(name[:-14]).get("cmds", []) if isinstance(x, dict)]
    out.sort(key=lambda x: x.get("created") or "")
    return out[-80:]


def collect():
    here = ab.machine_name()
    projects = [pack(b, here, ab.working_by_project(ab.activity())) for b in ab.all_boards()]
    if os.path.isdir(REMOTE):
        for m in sorted(os.listdir(REMOTE)):
            d = os.path.join(REMOTE, m)
            if m == here or not os.path.isdir(d):
                continue
            working = ab.working_by_project(load_activity(m))
            for name in os.listdir(d):
                if not name.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(d, name), encoding="utf-8") as f:
                        projects.append(pack(json.load(f), m, working))
                except Exception:
                    pass
    projects.sort(key=lambda p: p.get("updated") or "", reverse=True)
    return {"generated": ab.now_iso(), "machine": here, "served": True, "projects": projects,
            "commands": all_commands(here)}


def save_push(payload):
    machine = payload.get("machine", "")
    if not MACHINE_RE.match(machine) or machine == ab.machine_name():
        raise ValueError("bad machine name")
    boards = payload.get("boards")
    if not isinstance(boards, list):
        raise ValueError("boards must be a list")
    d = os.path.join(REMOTE, machine)
    os.makedirs(d, exist_ok=True)
    keep = set()
    for b in boards:
        if not isinstance(b, dict) or not isinstance(b.get("project"), str) or not isinstance(b.get("tickets"), list):
            raise ValueError("bad board")
        name = ab.slug(b["project"]) + ".json"
        keep.add(name)
        ab.atomic_write(os.path.join(d, name), json.dumps(b, ensure_ascii=False))
    if payload.get("full"):  # a full send is the whole truth for that machine: drop boards it no longer has
        for name in os.listdir(d):
            if name.endswith(".json") and name not in keep:
                os.remove(os.path.join(d, name))
    if isinstance(payload.get("activity"), list):
        save_activity(machine, payload["activity"])
    c = payload.get("commands")
    if isinstance(c, dict) and isinstance(c.get("cmds"), list) and isinstance(c.get("v", 0), (int, float)):
        with ACT_LOCK:  # keep the newest list: sends can arrive out of order
            if c.get("v", 0) >= load_commands(machine).get("v", 0):
                ab.atomic_write(os.path.join(REMOTE, machine + ".commands.json"), json.dumps(c, ensure_ascii=False))
    return len(boards)


def save_activity(machine, acts):
    """Merge per session, keeping the newest beat: sends leave the Mac from separate processes,
    so an older snapshot can arrive after a newer one."""
    with ACT_LOCK:
        merged = {a["sid"]: a for a in load_activity(machine) if isinstance(a, dict) and a.get("sid")}
        for a in acts:
            if not (isinstance(a, dict) and isinstance(a.get("sid"), str) and isinstance(a.get("t"), (int, float))):
                continue
            a = {"sid": a["sid"][:80], "project": str(a.get("project") or ""), "state": str(a.get("state") or ""), "t": a["t"]}
            old = merged.get(a["sid"])
            if not old or float(old.get("t", 0)) <= a["t"]:
                merged[a["sid"]] = a
        cutoff = time.time() - 86400
        keep = [a for a in merged.values() if float(a.get("t", 0)) >= cutoff]
        ab.atomic_write(activity_file(machine), json.dumps(keep, ensure_ascii=False))


class Handler(BaseHTTPRequestHandler):
    server_version = "agentboard"

    def log_message(self, *a):  # keep quiet; errors go to server.log
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        try:
            if path in ("/", "/index.html"):
                with open(ab.TEMPLATE, encoding="utf-8") as f:
                    tpl = f.read()
                data = json.dumps(collect(), ensure_ascii=False).replace("</", "<\\/")
                self._send(200, tpl.replace("/*__DATA__*/null", data), "text/html; charset=utf-8")
            elif path == "/api/data":
                self._send(200, json.dumps(collect(), ensure_ascii=False))
            elif path == "/healthz":
                self._send(200, "ok", "text/plain")
            else:
                self._send(404, '{"error":"not found"}')
        except Exception as e:
            log("GET %s: %r" % (path, e))
            self._send(500, '{"error":"server error"}')

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/api/push":
            return self._send(404, '{"error":"not found"}')
        want = token()
        got = self.headers.get("X-Agentboard-Token", "")
        if not want or not hmac.compare_digest(want, got):
            log("rejected push from %s (bad token)" % self.client_address[0])
            return self._send(403, '{"error":"forbidden"}')
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > MAX_BODY:
                return self._send(413, '{"error":"bad size"}')
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            count = save_push(payload)
            self._send(200, json.dumps({"ok": True, "boards": count}))
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Exception as e:
            log("POST: %r" % e)
            self._send(500, '{"error":"server error"}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    os.makedirs(REMOTE, exist_ok=True)
    while True:  # at boot the network may not be ready yet: keep trying instead of dying
        try:
            srv = ThreadingHTTPServer((a.host, a.port), Handler)
            break
        except OSError as e:
            log("bind %s:%d failed: %s; retrying" % (a.host, a.port, e))
            time.sleep(10)
    log("serving on %s:%d as %s" % (a.host, a.port, ab.machine_name()))
    srv.serve_forever()


if __name__ == "__main__":
    main()
