#!/usr/bin/env python3
"""agentboard: a Linear-style ticket board for Claude Code agents, one board per project.

Every request the user sends becomes a ticket, including messages typed while an agent
is already working (those are the ones agents tend to lose). The agent closes each ticket
when it is finished, and a Stop hook stops a session from ending while one of its own
tickets is still open (one reminder per set of open tickets, so it can never loop).

Hooks (~/.claude/settings.json):
  UserPromptSubmit -> agentboard hook prompt   logs the message, tells the agent its ticket id
  PostToolUse      -> agentboard hook tool     picks up messages sent mid-run
  Stop             -> agentboard hook stop     blocks finishing while this session has open tickets

Data:  ~/.claude/agent-board/boards/<project-slug>/board.json
View:  ~/.claude/agent-board/board.html  (static file), or the board server (agentboard_server.py) on any machine
       (agentboard_server.py), which shows every machine's boards on one page.
Sync:  if ~/.claude/agent-board/sync.json names a server, each changed board is sent there
       in the background (never slows a hook; a failed send is retried on the next change).

Runs on macOS and Windows. Python 3.9+ (macOS system python), stdlib only.
"""
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone

if os.name == "nt":
    import msvcrt

    def _lock(f):
        f.seek(0)
        for _ in range(400):  # up to ~20s, then give up rather than hang a hook
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                time.sleep(0.05)
        raise TimeoutError("board lock")

    def _unlock(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(f):
        fcntl.flock(f, fcntl.LOCK_EX)

    def _unlock(f):
        fcntl.flock(f, fcntl.LOCK_UN)

HOME = os.path.expanduser("~")
ROOT = os.path.join(HOME, ".claude", "agent-board")
BOARDS = os.path.join(ROOT, "boards")
SESSIONS = os.path.join(ROOT, "sessions")
HTML_OUT = os.path.join(ROOT, "board.html")
TEMPLATE = os.path.join(ROOT, "template.html")
OFF_FLAG = os.path.join(ROOT, "OFF")
ERR_LOG = os.path.join(ROOT, "errors.log")
SYNC_CONF = os.path.join(ROOT, "sync.json")      # {"server": "http://host:8765", "machine": "mac"}
SYNC_TOKEN = os.path.join(ROOT, "sync.token")    # shared secret, same file on both machines
PUSH_PENDING = os.path.join(ROOT, ".push-pending")
PREFIX = "AG"

OPEN = ("todo", "doing")
STATUSES = ("todo", "doing", "waiting", "done", "dropped")
SESSION_TTL_DAYS = 30
ACTIVE_TTL = 600   # seconds: a session counts as working for this long after its last prompt or tool call
BEAT_EVERY = 90    # seconds: while a session works, tell the board server at most this often

ACK_WORDS = set("""
ok okay okk k kk yes yeah yea yep yup y no nope n sure go continue proceed thanks thank you
thx ty cool nice great good fine do it ahead bro pls please carry on right alright perfect done
awesome super correct exactly got that sounds
""".split())

BUILTIN_COMMANDS = set("""
/clear /compact /model /config /cost /help /status /exit /quit /resume /mcp /memory /login /logout
/permissions /hooks /agents /context /usage /rewind /export /doctor /fast /effort /theme /vim /ide
/add-dir /bug /feedback /release-notes /terminal-setup /upgrade /statusline /output-style /todos
/tasks /plugin /plugins /artifacts /workflows /voice /remote-control /copy /btw /focus /privacy-settings
""".split())


# ---------------------------------------------------------------- small helpers

def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write(path, text):
    import tempfile
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    for i in range(20):  # Windows refuses to replace a file another process has open for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.05)


def log_error(msg):
    try:
        os.makedirs(ROOT, exist_ok=True)
        with open(ERR_LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (now_iso(), msg))
    except Exception:
        pass


def slug(path):
    return re.sub(r"[^A-Za-z0-9]+", "-", path).strip("-") or "root"


def norm(text):
    return re.sub(r"\s+", " ", text).strip().lower()


def text_hash(session, text):
    import hashlib
    return hashlib.sha1((session + "\n" + norm(text)).encode("utf-8")).hexdigest()[:16]


def make_title(text, limit=90):
    line = next((l.strip() for l in text.splitlines() if l.strip()), text.strip())
    line = re.sub(r"\s+", " ", line)
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0]
    return (cut or line[:limit]) + "…"


def short(text, limit=70):
    t = re.sub(r"\s+", " ", text).strip()
    return t if len(t) <= limit else t[: limit - 1] + "…"


def is_trivial(text):
    words = re.findall(r"[a-z']+", text.lower())
    if not words:
        return len(text.strip()) < 3
    return len(words) <= 4 and all(w in ACK_WORDS for w in words)


def clean_text(s):
    """Turn a prompt (string or content blocks) into the plain request text, or '' to ignore it."""
    if isinstance(s, list):
        s = "\n".join(b.get("text", "") for b in s if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(s, str):
        return ""
    s = re.sub(r"<(system-reminder|ide_selection|ide_opened_file|ide_diagnostics)>.*?</\1>", "", s, flags=re.S)
    s = re.sub(r"</?pasted_content[^>]*>", "", s)  # keep what was pasted, drop the wrapper tags
    m = re.search(r"<command-name>(.*?)</command-name>", s, re.S)
    if m:
        name = m.group(1).strip()
        if not name.startswith("/"):
            name = "/" + name
        args = re.search(r"<command-args>(.*?)</command-args>", s, re.S)
        args = args.group(1).strip() if args else ""
        if name.split()[0] in BUILTIN_COMMANDS:
            return ""
        s = (name + " " + args).strip()
    s = s.strip()
    if s.startswith(("<local-command", "<bash-", "Caveat:", "<task-notification", "<agent-message",
                     "[Request interrupted", "<command-message")):
        return ""
    if s.split(" ")[0] in BUILTIN_COMMANDS:
        return ""
    return s


# ---------------------------------------------------------------- projects & boards

def git_root(path):
    import subprocess
    try:
        r = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def project_for_path(path):
    """The board a session belongs to: the git root of where it started, else that folder."""
    path = os.path.realpath(path or os.getcwd())
    if "/scratch-workspaces/" in path:  # Claude desktop scratch folders share one board
        return path.split("/scratch-workspaces/")[0] + "/scratch-workspaces"
    return git_root(path) or path


def board_dir(project):
    return os.path.join(BOARDS, slug(project))


def board_file(project):
    return os.path.join(board_dir(project), "board.json")


def empty_board(project):
    name = os.path.basename(project.rstrip("/")) or project
    if project == HOME:
        name = "~ (home)"
    return {"project": project, "name": name, "next": 1, "off": False,
            "created": now_iso(), "updated": now_iso(), "tickets": []}


def load_board(project):
    p = board_file(project)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return empty_board(project)
    except Exception as e:
        log_error("corrupt board %s: %s" % (p, e))
        try:
            os.replace(p, p + ".corrupt-%d" % int(time.time()))
        except Exception:
            pass
        return empty_board(project)


def all_boards():
    out = []
    if not os.path.isdir(BOARDS):
        return out
    for d in os.listdir(BOARDS):
        p = os.path.join(BOARDS, d, "board.json")
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    out.append(json.load(f))
            except Exception:
                pass
    return out


@contextmanager
def locked_board(project):
    d = board_dir(project)
    os.makedirs(d, exist_ok=True)
    lf = open(os.path.join(d, ".lock"), "a+")
    _lock(lf)
    changed = False
    try:
        b = load_board(project)
        before = json.dumps(b, sort_keys=True)
        yield b
        if json.dumps(b, sort_keys=True) != before:
            b["updated"] = now_iso()
            atomic_write(board_file(project), json.dumps(b, indent=1, ensure_ascii=False))
            changed = True
    finally:
        _unlock(lf)
        lf.close()
    if changed:
        try:
            render_html()
        except Exception as e:
            log_error("render: %s" % e)
        push_later(project)


# ---------------------------------------------------------------- tickets

def new_ticket(b, text, session, source, parent=None):
    n = b["next"]
    b["next"] = n + 1
    ts = now_iso()
    why = {"prompt": "from the user", "mid-run": "sent by the user while the agent was working",
           "agent": "added by the agent", "split": "split out by the agent"}.get(source, source)
    t = {"id": "%s-%d" % (PREFIX, n), "n": n, "title": make_title(text), "text": text,
         "status": "todo", "session": session or "", "source": source, "created": ts, "updated": ts,
         "note": "", "parent": parent, "children": [], "uuid": None,
         "h": text_hash(session or "", text), "history": [{"t": ts, "s": "todo", "m": why}]}
    b["tickets"].append(t)
    return t


def find(b, ref):
    m = re.search(r"(\d+)\s*$", str(ref))
    if not m:
        return None
    n = int(m.group(1))
    return next((t for t in b["tickets"] if t["n"] == n), None)


def by_id(b, tid):
    return next((t for t in b["tickets"] if t["id"] == tid), None)


def set_status(b, t, status, note="", by=""):
    if t["status"] == status and not note:
        return
    t["status"] = status
    t["updated"] = now_iso()
    if note:
        t["note"] = note
    entry = {"t": t["updated"], "s": status}
    if note:
        entry["m"] = note
    if by:
        entry["by"] = by
    t["history"].append(entry)
    if status in ("done", "dropped"):  # closing a parent closes what is still open under it
        for cid in t.get("children", []):
            c = by_id(b, cid)
            if c and c["status"] in OPEN + ("waiting",):
                set_status(b, c, status, "closed with %s" % t["id"])
    if t.get("parent"):
        recompute_parent(b, by_id(b, t["parent"]))


def recompute_parent(b, p):
    if not p or not p.get("children"):
        return
    kids = [by_id(b, c) for c in p["children"]]
    kids = [k for k in kids if k]
    if not kids:
        return
    sts = [k["status"] for k in kids]
    if all(s in ("done", "dropped") for s in sts):
        new = "done"
    elif any(s in OPEN for s in sts):
        new = "doing"
    else:
        new = "waiting"
    if p["status"] != new:
        p["status"] = new
        p["updated"] = now_iso()
        p["history"].append({"t": p["updated"], "s": new, "m": "follows its sub-tickets"})
        if p.get("parent"):
            recompute_parent(b, by_id(b, p["parent"]))


def open_blockers(b, t):
    """Tickets this one needs that aren't finished yet."""
    out = []
    for nid in t.get("needs") or []:
        n = by_id(b, nid)
        if n and n["status"] not in ("done", "dropped"):
            out.append(n)
    return out


def would_cycle(b, tid, need_id):
    """True if making tid need need_id creates a loop (need_id already depends on tid)."""
    seen, stack = set(), [need_id]
    while stack:
        cur = stack.pop()
        if cur == tid:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        c = by_id(b, cur)
        if c:
            stack.extend(c.get("needs") or [])
    return False


def start_next(b, parent_id, by=""):
    """Move the next Todo task of a plan to In progress, unless one is already in progress."""
    p = by_id(b, parent_id) if parent_id else None
    if not p:
        return None
    kids = [by_id(b, c) for c in p.get("children", [])]
    kids = [k for k in kids if k]
    if any(k["status"] == "doing" and not k.get("children") for k in kids):
        return None
    nxt = next((k for k in kids if k["status"] == "todo" and not k.get("children") and not open_blockers(b, k)), None)
    if nxt:
        set_status(b, nxt, "doing", "", by=by)
    return nxt


def leaf_open(b):
    return [t for t in b["tickets"] if t["status"] in OPEN and not t.get("children")]


# ---------------------------------------------------------------- sessions & transcript sweep

def sess_file(sid):
    return os.path.join(SESSIONS, re.sub(r"[^A-Za-z0-9_-]", "", sid) + ".json")


def load_sess(sid):
    try:
        with open(sess_file(sid), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_sess(sid, st):
    atomic_write(sess_file(sid), json.dumps(st))


def prune_sessions():
    try:
        cutoff = time.time() - SESSION_TTL_DAYS * 86400
        for name in os.listdir(SESSIONS):
            p = os.path.join(SESSIONS, name)
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
    except Exception:
        pass


def launch_dir(transcript, cwd):
    """The folder the session was started in: the first cwd its transcript recorded. The hook's own
    cwd is wherever the agent has cd'd to by now (a scratch folder like work/manan_1113)."""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= 40:
                    break
                if '"cwd"' in line:
                    c = json.loads(line).get("cwd")
                    if c and os.path.isdir(c):
                        return c
    except Exception:
        pass
    return cwd


def first_sight(sid, cwd, transcript):
    """First hook seen for a session: bind it to a project, skip transcript history before now."""
    off = 0
    if transcript and os.path.exists(transcript):
        off = os.path.getsize(transcript)
    st = {"project": project_for_path(launch_dir(transcript, cwd)), "offset": off, "transcript": transcript or "",
          "created": now_iso(), "last_block": []}
    prune_sessions()
    return st


def beat(st, working):
    """Mark the session working (a prompt or tool call) or idle (it finished its turn).
    Returns True when the board server should hear about it: a change, or a working heartbeat."""
    was = st.get("state")
    st["state"] = "working" if working else "idle"
    st["beat"] = time.time()
    due = was != st["state"] or time.time() - st.get("beat_sent", 0) >= BEAT_EVERY
    if due:
        st["beat_sent"] = time.time()
    return due


def activity():
    """This machine's sessions from the last day: project, working/idle, time of the last beat."""
    out = []
    try:
        names = os.listdir(SESSIONS)
    except Exception:
        return out
    cutoff = time.time() - 86400
    for name in names:
        p = os.path.join(SESSIONS, name)
        try:
            if not name.endswith(".json") or os.path.getmtime(p) < cutoff:
                continue
            with open(p, encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            continue
        if st.get("beat"):
            out.append({"sid": name[:-5], "project": st.get("project"), "state": st.get("state"), "t": st["beat"]})
    return out


def working_by_project(acts, now=None):
    """{project path: number of sessions working there now}. A session that went quiet for
    ACTIVE_TTL (closed or interrupted without a Stop) no longer counts."""
    now = time.time() if now is None else now
    out = {}
    for a in acts or []:
        try:
            if a.get("state") == "working" and now - float(a.get("t", 0)) < ACTIVE_TTL and a.get("project"):
                out[a["project"]] = out.get(a["project"], 0) + 1
        except Exception:
            pass
    return out


def read_new_entries(path, offset):
    """User prompts appended to the transcript since `offset`. Returns (entries, new_offset)."""
    if not path or not os.path.exists(path):
        return [], offset
    size = os.path.getsize(path)
    if size < offset:  # file was rewritten; skip what is there rather than re-ticket history
        return [], size
    if size == offset:
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    last_nl = chunk.rfind(b"\n")
    if last_nl < 0:
        return [], offset
    chunk = chunk[: last_nl + 1]
    new_offset = offset + last_nl + 1
    entries = []
    for line in chunk.split(b"\n"):
        if not line:
            continue
        queued = b'"queued_command"' in line
        if queued:
            if b'"commandMode":"prompt"' not in line:
                continue
        elif b'"type":"user"' not in line:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        e = prompt_from_entry(o)
        if e:
            entries.append(e)
    return entries, new_offset


def has_image(content):
    return isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "image" for c in content)


def with_image_note(text, content):
    if has_image(content):
        return (text + "\n" if text else "") + "[screenshot attached]"
    return text


def prompt_from_entry(o):
    """(uuid, text, kind) for a message the user actually typed, else None."""
    if o.get("isSidechain") or o.get("isMeta") or o.get("isCompactSummary"):
        return None
    if o.get("type") == "attachment":
        a = o.get("attachment") or {}
        if a.get("type") != "queued_command" or a.get("commandMode") != "prompt" or a.get("isMeta"):
            return None
        origin = a.get("origin")
        if isinstance(origin, dict) and origin.get("kind") != "human":
            return None  # subagent hand-backs and peer messages also arrive this way
        text = with_image_note(clean_text(a.get("prompt")), a.get("prompt"))
        return (o.get("uuid") or a.get("source_uuid"), text, "mid-run") if text else None
    if o.get("type") != "user" or o.get("toolUseResult") is not None:
        return None
    origin = o.get("origin")
    if isinstance(origin, dict) and origin.get("kind") != "human":
        return None
    content = (o.get("message") or {}).get("content")
    if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
        return None
    text = with_image_note(clean_text(content), content)
    return (o.get("uuid"), text, "prompt") if text else None


def apply_entries(b, sid, entries):
    """Fold transcript prompts into the board. Returns the tickets it created."""
    created = []
    bound = set(t.get("uuid") for t in b["tickets"] if t.get("uuid"))
    for uuid, text, kind in entries:
        if not uuid or uuid in bound or is_trivial(text):
            continue
        h = text_hash(sid, text)
        t = next((x for x in b["tickets"] if x["session"] == sid and x["h"] == h and not x.get("uuid")), None)
        if t:  # already logged by the UserPromptSubmit hook
            t["uuid"] = uuid
            if kind == "mid-run" and t["source"] == "prompt":
                t["source"] = "mid-run"
        else:
            t = new_ticket(b, text, sid, kind)
            t["uuid"] = uuid
            created.append(t)
        bound.add(uuid)
    return created


def reopen_waiting(b, sid, reply=""):
    """The user replied, so tickets this session was waiting on are back with the agent."""
    out = []
    msg = "the user replied" + (": " + short(reply, 120) if reply else "")
    for t in b["tickets"]:
        if t["session"] == sid and t["status"] == "waiting" and not t.get("children"):
            t["status"] = "todo"
            t["updated"] = now_iso()
            t["history"].append({"t": t["updated"], "s": "todo", "m": msg})
            if t.get("parent"):
                recompute_parent(b, by_id(b, t["parent"]))
            out.append(t)
    return out


# ---------------------------------------------------------------- hooks

def disabled():
    return (os.environ.get("AGENTBOARD_OFF") == "1" or os.path.exists(OFF_FLAG)
            or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-"))


def fmt_list(ts, limit=6, width=60):
    lines = ['  %s%s "%s"' % (t["id"], " (mid-run)" if t["source"] == "mid-run" else "", short(t["text"], width))
             for t in ts[:limit]]
    if len(ts) > limit:
        lines.append("  +%d more: agentboard now" % (len(ts) - limit))
    return "\n".join(lines)


def plan_lines(b, sid=None, width=60):
    """This session's open work as a compact tree: [>] doing, [ ] todo, [?] waiting, [x] done, [-] dropped."""
    mark = {"doing": "[>]", "todo": "[ ]", "waiting": "[?]", "done": "[x]", "dropped": "[-]"}
    roots = [t for t in b["tickets"] if not t.get("parent") and (sid is None or t["session"] == sid)
             and (t["status"] in OPEN + ("waiting",))]
    out = []

    def line(t, ind):
        extra = ""
        bl = open_blockers(b, t)
        if bl and t["status"] not in ("done", "dropped"):
            extra = "  (needs %s)" % ", ".join(x["id"] for x in bl)
        out.append("%s%s %s %s%s" % (ind, mark.get(t["status"], "[ ]"), t["id"], short(t["text"], width), extra))
        for cid in t.get("children", []):
            c = by_id(b, cid)
            if c:
                line(c, ind + "  ")
    for r in roots:
        line(r, "")
    return out


def on_prompt(inp):
    sid = inp["session_id"]
    tp = inp.get("transcript_path") or ""
    st = load_sess(sid)
    fresh = st is None
    if fresh:
        st = first_sight(sid, inp.get("cwd"), tp)
    text = clean_text(inp.get("prompt", ""))
    t = None
    with locked_board(st["project"]) as b:
        if b.get("off"):
            save_sess(sid, st)
            return None
        entries, st["offset"] = read_new_entries(tp, st.get("offset", 0))
        apply_entries(b, sid, entries)
        reopened = reopen_waiting(b, sid, text)
        had_tickets = any(x["session"] == sid for x in b["tickets"])
        # a short message right after the agent asked something is the answer, not a new ask
        # (kept to 3 words: when unsure, log a ticket; the agent can drop it, a lost ask is worse)
        is_answer = bool(reopened) and len(text.split()) <= 3
        if text and not is_trivial(text) and not is_answer:
            h = text_hash(sid, text)
            t = next((x for x in b["tickets"] if x["session"] == sid and x["h"] == h
                      and not x.get("uuid") and x["status"] in OPEN), None)
            if not t:
                t = new_ticket(b, text, sid, "prompt")
        mine = [x for x in leaf_open(b) if x["session"] == sid and x is not t and x not in reopened]
        older = [x for x in leaf_open(b) if x["session"] != sid]
    st["last_block"] = []
    st["tools"] = 0  # tool calls since this message; used to notice work starting before a plan
    up = {k: 0 for k in (st.get("unplanned") or {})}
    if t:
        up[t["id"]] = 0
    st["unplanned"] = up
    due = beat(st, True)
    save_sess(sid, st)
    if due:
        push_later()

    lines = cmd_news(sid)
    if t and not had_tickets:
        i = t["id"]
        lines += [
            "[agentboard] Your message is %s (board: %s). The board is your work plan:" % (i, b["name"]),
            "- Split it into the tasks you'll do, in order (read it all; voice messages hide asks): "
            "agentboard split %s \"task\" \"task\" … First task starts. One small ask: agentboard start %s" % (i, i),
            "- Task finished: agentboard done <id> -m \"what you did\" (next starts). More work: agentboard add \"task\" --parent %s"
            " [--needs <id>]. A task that needs another first: agentboard needs <task> <other>" % i,
            "- Need the user: one question per task, agentboard wait <id> -m \"question\". Not needed: agentboard drop <id> -m \"why\"",
            "- A newer message covering part of an older one: split the older one, drop only the covered tasks.",
            "- Lost track: agentboard now. You can't finish while a ticket of yours is open.",
        ]
    elif t:
        lines.append("[agentboard] Your message is %s: split it into tasks (or start it), done each as you finish." % t["id"])
    if reopened:
        lines.append("[agentboard] Your reply reopened these; it may answer only some:\n" + fmt_list(reopened) + "\n"
                     "Carry on with what it answered. For the rest, wait again and re-ask in your reply. "
                     "Don't drop one because a newer message seems to replace it.")
    if mine:
        lines.append("[agentboard] Also open in this session:\n" + fmt_list(mine, 5, 50))
    if fresh and older:
        lines.append("[agentboard] Left open by earlier sessions here (mention them to the user; don't start unless asked):\n"
                     + fmt_list(older, 3, 50))
    if not lines:
        return None
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(lines)}}


def on_tool(inp):
    sid = inp["session_id"]
    tp = inp.get("transcript_path") or ""
    st = load_sess(sid)
    if st is None:
        st = first_sight(sid, inp.get("cwd"), tp)
        beat(st, True)
        save_sess(sid, st)
        push_later()
        return None
    st["tools"] = st.get("tools", 0) + 1
    entries, st["offset"] = read_new_entries(tp, st.get("offset", 0))
    created = []
    if entries:
        with locked_board(st["project"]) as b:
            if not b.get("off"):
                created = apply_entries(b, sid, entries)
    up = st.get("unplanned") or {}
    for t in created:
        up[t["id"]] = st["tools"]
    # work has started (2+ tool calls) on a ticket that was never planned: remind once
    unplanned = []
    if up and any(st["tools"] - at >= 2 for at in up.values()):
        b = load_board(st["project"])
        for tid, at in list(up.items()):
            t = by_id(b, tid)
            if not t or t["status"] != "todo" or t.get("children"):
                up.pop(tid)  # planned, started or closed
            elif st["tools"] - at >= 2:
                unplanned.append(t)
                up.pop(tid)  # one reminder per ticket
    st["unplanned"] = up
    due = beat(st, True)
    save_sess(sid, st)
    if due:
        push_later()
    lines = cmd_news(sid)
    if created:
        mid = any(t["source"] == "mid-run" for t in created)
        lines += ["[agentboard] %s:" % ("New message from the user, sent while you work" if mid else "User message logged late"),
                  fmt_list(created),
                  "Plan it too: agentboard split <id> \"task\" … (or start <id>); done each task as you finish."]
    if unplanned:
        lines += ["[agentboard] Still unplanned while you work:", fmt_list(unplanned),
                  "Plan it now: agentboard split <id> \"task\" … (or agentboard start <id> if it is one small ask)."]
    if not lines:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n".join(lines)}}


def on_stop(inp):
    sid = inp["session_id"]
    tp = inp.get("transcript_path") or ""
    st = load_sess(sid)
    if st is None:
        return None
    out = _stop(inp, sid, tp, st)
    due = beat(st, bool(out))  # blocked = keeps working; else it has finished its turn
    save_sess(sid, st)
    if due:
        push_later()
    return out


def _stop(inp, sid, tp, st):
    with locked_board(st["project"]) as b:
        if b.get("off"):
            return None
        entries, st["offset"] = read_new_entries(tp, st.get("offset", 0))
        apply_entries(b, sid, entries)
        still = []
        for t in leaf_open(b):
            if t["session"] != sid:
                continue
            bl = open_blockers(b, t)
            if bl and all(x["session"] != sid for x in bl):
                continue  # waits on another agent's work; it stays on the board, not this session's to finish
            still.append(t)
    ids = [t["id"] for t in still]
    if not still:
        st["last_block"] = []
        return None
    if inp.get("stop_hook_active") and set(ids) <= set(st.get("last_block", [])):
        return None  # reminded once already; let it stop, the tickets stay open on the board
    st["last_block"] = ids
    reason = ("[agentboard] Still open, finish them before you stop:\n" + fmt_list(still, 10) + "\n"
              "Do each, then agentboard done <id> -m \"what you did\". Need the user: agentboard wait <id> -m \"question\" "
              "and ask it in your reply. Not needed: agentboard drop <id> -m \"why\".")
    return {"decision": "block", "reason": reason}


def on_session(inp):
    if inp.get("source") not in ("compact", "resume"):
        return None
    st = load_sess(inp["session_id"])
    if st is None:
        return None
    b = load_board(st["project"])
    if b.get("off"):
        return None
    lines = plan_lines(b, inp["session_id"])
    if not lines:
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
            "[agentboard] Your open plan on the board ([>] doing, [ ] todo, [?] waiting on the user):\n"
            + "\n".join(lines[:40]) + "\nCarry on from the [>] task; done each as you finish."}}


def run_hook(event):
    if disabled():
        return 0
    try:
        inp = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))  # Windows pipes aren't UTF-8 by default
    except Exception:
        return 0
    if not isinstance(inp, dict) or not inp.get("session_id"):
        return 0
    try:
        fn = {"prompt": on_prompt, "tool": on_tool, "stop": on_stop, "session": on_session}.get(event)
        out = fn(inp) if fn else None
    except Exception as e:
        log_error("hook %s: %r" % (event, e))
        return 0  # never break the session
    if out:
        sys.stdout.write(json.dumps(out))
    return 0


# ---------------------------------------------------------------- sync to the board server

def sync_conf():
    try:
        with open(SYNC_CONF, encoding="utf-8") as f:
            c = json.load(f)
        return c if c.get("server") else None
    except Exception:
        return None


def machine_name():
    try:
        with open(SYNC_CONF, encoding="utf-8") as f:
            c = json.load(f)
    except Exception:
        c = {}
    if c.get("machine"):  # set even on the server machine, which has no "server" entry
        return c["machine"]
    if os.environ.get("AGENTBOARD_MACHINE"):
        return os.environ["AGENTBOARD_MACHINE"]
    return "mac" if sys.platform == "darwin" else re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("COMPUTERNAME", "pc")).lower()


def push_later(project=None):
    """Send a changed board (no project: just who is working) to the server from a detached process,
    so hooks never wait on the network."""
    if not sync_conf():
        return
    import subprocess
    try:
        kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        what = ["--board", project] if project else ["--activity"]
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "push"] + what, **kw)
    except Exception as e:
        log_error("push spawn: %s" % e)


def _post(conf, payload):
    import urllib.request
    with open(SYNC_TOKEN, encoding="utf-8") as f:
        token = f.read().strip()
    req = urllib.request.Request(conf["server"].rstrip("/") + "/api/push",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "X-Agentboard-Token": token},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.status == 200


def push(project=None, activity_only=False):
    """Send one board (or all, when project is None or an earlier send failed), plus which sessions
    are working. activity_only sends just that. Returns True on success."""
    conf = sync_conf()
    if not conf:
        return False
    full = os.path.exists(PUSH_PENDING) or (project is None and not activity_only)
    boards = all_boards() if full else ([] if activity_only else [load_board(project)])
    try:
        ok = _post(conf, {"machine": machine_name(), "full": full, "boards": boards, "activity": activity(),
                          "commands": cmds_for_push()})
    except Exception as e:
        ok = False
        log_error("push to %s failed: %s" % (conf["server"], e))
    if ok and full and os.path.exists(PUSH_PENDING):
        os.remove(PUSH_PENDING)
    if not ok and boards:  # a missed activity-only send needs no full resend; the next beat corrects it
        open(PUSH_PENDING, "w").close()
    return ok


# ---------------------------------------------------------------- commands the user runs themselves
# An agent that needs the user to run something (a blocked command, a sign-in, a pasted secret, admin on
# the remote host) queues it with `agentboard cmd add`; the user types `run 7` in a terminal instead of the whole line.
# `run` shows the command and asks first; it refuses without a real terminal, so agents can't use it.

CMDS_FILE = os.path.join(ROOT, "commands.json")
CMDS_KEEP = 60
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[()][A-Za-z0-9]|[\x00-\x08\x0b\x0c\x0e-\x1f]")
WHERE = {"here": "this Mac" if sys.platform == "darwin" else "this PC", "remote": "the remote host (over ssh)"}


def load_cmds():
    try:
        with open(CMDS_FILE, encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c.get("cmds"), list):
            return c
    except Exception:
        pass
    return {"next": 1, "cmds": []}


@contextmanager
def locked_cmds():
    os.makedirs(ROOT, exist_ok=True)
    lf = open(os.path.join(ROOT, ".cmds.lock"), "a+")
    _lock(lf)
    changed = False
    try:
        c = load_cmds()
        before = json.dumps(c, sort_keys=True)
        yield c
        if json.dumps(c, sort_keys=True) != before:
            c["v"] = time.time()
            c["cmds"] = c["cmds"][-CMDS_KEEP:]
            atomic_write(CMDS_FILE, json.dumps(c, indent=1, ensure_ascii=False))
            changed = True
    finally:
        _unlock(lf)
        lf.close()
    if changed:
        push_later()


def cmds_for_push():
    c = load_cmds()
    return {"v": c.get("v", 0), "cmds": [{k: v for k, v in x.items() if k != "out"} for x in c["cmds"]]}


def cmd_news(sid):
    """Commands this session queued that the user has run since it last heard; marks them told."""
    if not os.path.exists(CMDS_FILE) or not any(
            x.get("session") == sid and x["status"] in ("done", "failed") and not x.get("told") for x in load_cmds()["cmds"]):
        return []
    out = []
    with locked_cmds() as c:
        for x in c["cmds"]:
            if x.get("session") == sid and x["status"] in ("done", "failed") and not x.get("told"):
                x["told"] = True
                out.append("[agentboard] The user ran command %d (%s, exit %s). Output: agentboard cmd show %d"
                           % (x["n"], "worked" if x["status"] == "done" else "FAILED", x.get("exit"), x["n"]))
    return out


def cmd_line(x):
    return "%3d  %-7s %-9s %s" % (x["n"], x["status"], "remote" if x["on"] == "remote" else "here", short(x["cmd"], 70))


def cli_cmd(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="agentboard cmd", description="Commands for the user to run with `run <n>`.")
    sub = ap.add_subparsers(dest="c")
    p = sub.add_parser("add", help="queue a command for the user; they run it by typing run <n>")
    p.add_argument("command")
    p.add_argument("-m", "--why", default="", help="what it does and why, in plain words (the user sees this)")
    p.add_argument("--on", default="here", choices=["here", "remote"],
                   help="remote: run it over ssh on $AGENTBOARD_REMOTE_HOST")
    p.add_argument("--dir", help="folder to run it in (default: the current folder)")
    p = sub.add_parser("list", help="waiting commands (--all: recent ones too)")
    p.add_argument("--all", action="store_true")
    p = sub.add_parser("show", help="one command with its result and output")
    p.add_argument("n", type=int)
    p = sub.add_parser("drop", help="no longer needed")
    p.add_argument("n", type=int)
    p.add_argument("-m", "--why", default="")
    a = ap.parse_args(argv)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if a.c == "add":
        on = "remote" if a.on == "remote" else "here"
        if on == "remote" and not os.environ.get("AGENTBOARD_REMOTE_HOST"):
            on = "here"  # no remote host configured
        d = os.path.abspath(a.dir or os.getcwd())
        with locked_cmds() as c:
            n = c.get("next", 1)
            c["next"] = n + 1
            c["cmds"].append({"n": n, "cmd": a.command, "why": a.why, "on": on, "dir": d, "session": sid,
                              "project": (load_sess(sid) or {}).get("project") or project_for_path(d),
                              "status": "waiting", "created": now_iso()})
        print("queued as command %d; it runs on %s." % (n, WHERE[on]))
        print("Tell the user: in a %s terminal, type  run %d  and press Enter. It shows them the command and asks first."
              % ("VS Code" if os.name != "nt" else "PowerShell", n))
        print("When they have run it, your next step is told the exit code; output: agentboard cmd show %d" % n)
        return 0
    c = load_cmds()
    if a.c in (None, "list"):
        xs = c["cmds"] if getattr(a, "all", False) else [x for x in c["cmds"] if x["status"] == "waiting"]
        print("\n".join(cmd_line(x) for x in xs[-30:]) if xs else "no commands waiting")
        return 0
    x = next((x for x in c["cmds"] if x["n"] == a.n), None)
    if not x:
        print("no command %d" % a.n)
        return 1
    if a.c == "show":
        print("command %d  [%s]  on %s  in %s" % (x["n"], x["status"], WHERE[x["on"]], x.get("dir", "")))
        print("why: %s" % (x.get("why") or "-"))
        print("\n    " + x["cmd"].replace("\n", "\n    ") + "\n")
        if x.get("ran"):
            print("ran %s, exit %s, %ss" % (x["ran"], x.get("exit"), x.get("secs")))
            print("--- last lines of output ---\n" + (x.get("out") or "(none captured)"))
        return 0
    if a.c == "drop":
        with locked_cmds() as c:
            for y in c["cmds"]:
                if y["n"] == a.n and y["status"] == "waiting":
                    y["status"] = "dropped"
                    y["why_dropped"] = a.why
        print("dropped command %d" % a.n)
        return 0
    return 0


def cli_run(argv):
    """The user's side: `run` (the newest waiting command), `run 7`, `run list`."""
    if os.environ.get("CLAUDECODE") or not sys.stdin.isatty():
        print("run is only for the user at a real terminal. Agents queue commands with `agentboard cmd add` and never run them.")
        return 2
    B, D, R, G, Y, X = ("\033[1m", "\033[2m", "\033[31m", "\033[32m", "\033[33m", "\033[0m") if sys.stdout.isatty() else ("",) * 6
    c = load_cmds()
    waiting = [x for x in c["cmds"] if x["status"] == "waiting"]
    if argv[:1] in (["list"], ["-l"], ["ls"]):
        print("\n".join(cmd_line(x) for x in c["cmds"][-20:]) or "no commands yet")
        return 0
    try:
        if argv:
            n = int(argv[0].lstrip("#Cc"))
            x = next((x for x in c["cmds"] if x["n"] == n), None)
            if not x:
                print("There is no command %d. Waiting: %s" % (n, ", ".join(str(w["n"]) for w in waiting) or "none"))
                return 1
            if x["status"] != "waiting":
                if input("Command %d already %s. Run it again? [y/N] " % (n, x["status"])).strip().lower() not in ("y", "yes"):
                    return 0
        elif not waiting:
            print("Nothing waiting for you to run.")
            return 0
        elif len(waiting) == 1:
            x = waiting[0]
        else:
            print("Waiting for you:")
            for w in waiting:
                print("  %s%d%s  %s" % (B, w["n"], X, w.get("why") or short(w["cmd"], 70)))
            pick = input("Which one? (number, Enter = %d) " % waiting[-1]["n"]).strip()
            x = waiting[-1] if not pick else next((w for w in waiting if str(w["n"]) == pick.lstrip("#Cc")), None)
            if not x:
                print("No waiting command %s." % pick)
                return 1
        where = WHERE[x["on"]]
        print("\n%sCommand %d%s · runs on %s · asked %s" % (B, x["n"], X, where, ago(x["created"])))
        if x.get("why"):
            print("%sWhy:%s %s" % (D, X, x["why"]))
        print("\n    %s%s%s\n" % (Y, x["cmd"].replace("\n", "\n    "), X))
        input("Press Enter to run it (Ctrl+C to cancel) ")
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled, nothing ran.")
        return 130
    import subprocess
    import tempfile
    cwd = x.get("dir") if x.get("dir") and os.path.isdir(x["dir"]) else HOME
    if x["on"] == "remote":
        cmd = ["ssh", "-t", os.environ.get("AGENTBOARD_REMOTE_HOST", ""), x["cmd"]]
    elif os.name == "nt":
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", x["cmd"]]
    else:
        cmd = [os.environ.get("SHELL") or "/bin/zsh", "-c", x["cmd"]]
    log = None
    if sys.platform == "darwin":  # `script` keeps it a real terminal (hidden pastes, colours) and records the output
        fd, log = tempfile.mkstemp(prefix="agentboard-run-", suffix=".log")
        os.close(fd)
        cmd = ["script", "-q", log] + cmd
    t0 = time.time()
    try:
        rc = subprocess.call(cmd, cwd=cwd)
    except KeyboardInterrupt:
        rc = 130
    except Exception as e:
        print("could not start it: %s" % e)
        rc = 127
    out = ""
    if log:
        try:
            with open(log, encoding="utf-8", errors="replace") as f:
                raw = f.read()
            lines = [ANSI_RE.sub("", l.replace("\r", "")).rstrip() for l in raw.split("\n")]
            out = "\n".join([l for l in lines if l][-40:])[-4000:]
        except Exception:
            pass
        try:
            os.remove(log)
        except Exception:
            pass
    with locked_cmds() as c:
        for y in c["cmds"]:
            if y["n"] == x["n"]:
                y.update({"status": "done" if rc == 0 else "failed", "exit": rc, "ran": now_iso(),
                          "secs": int(time.time() - t0), "out": out, "told": False})
    if rc == 0:
        print("\n%s✓ Command %d worked.%s Claude sees the result on its next step; you can just say done." % (G, x["n"], X))
    else:
        print("\n%s✗ Command %d failed (exit %d).%s Claude can see the output; tell it in the chat." % (R, x["n"], rc, X))
    return 0 if rc == 0 else 1


# ---------------------------------------------------------------- HTML view

def render_html():
    try:
        with open(TEMPLATE, encoding="utf-8") as f:
            tpl = f.read()
    except FileNotFoundError:
        return
    projects = []
    working = working_by_project(activity())
    for b in all_boards():
        tickets = [{k: v for k, v in t.items() if k not in ("h", "uuid")} for t in b.get("tickets", [])]
        projects.append({"slug": slug(b["project"]), "name": b.get("name"), "path": b["project"],
                         "updated": b.get("updated"), "off": b.get("off", False), "tickets": tickets,
                         "agents": working.get(b["project"], 0)})
    projects.sort(key=lambda p: p.get("updated") or "", reverse=True)
    data = json.dumps({"generated": now_iso(), "home": HOME, "machine": machine_name(), "projects": projects,
                       "commands": [dict(x, machine=machine_name()) for x in cmds_for_push()["cmds"]]},
                      ensure_ascii=False)
    data = data.replace("</", "<\\/")
    atomic_write(HTML_OUT, tpl.replace("/*__DATA__*/null", data))


# ---------------------------------------------------------------- CLI

def cli_project(args):
    if getattr(args, "project", None):
        return project_for_path(args.project)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        st = load_sess(sid)
        if st:
            return st["project"]
    here = os.path.realpath(os.getcwd())
    p = project_for_path(here)
    if os.path.isfile(board_file(p)):
        return p
    known = set(b["project"] for b in all_boards())
    q = here
    while True:  # a subfolder joins the nearest board above it (never the home board by accident)
        if q in known and q != HOME:
            return q
        parent = os.path.dirname(q)
        if parent == q:
            break
        q = parent
    return p


def ago(iso):
    try:
        d = time.time() - datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return ""
    for unit, sec in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= sec:
            return "%d%s ago" % (d // sec, unit)
    return "just now"


def print_tickets(b, ts, sid):
    for t in ts:
        mark = "*" if sid and t["session"] == sid else " "
        tag = "mid-run" if t["source"] == "mid-run" else ("split" if t.get("children") else "")
        print("%s %-7s %-8s %-8s %s  %s" % (mark, t["id"], t["status"], tag, short(t["text"], 72), ago(t["updated"])))


def slim(t):
    return {k: t.get(k) for k in ("id", "status", "title", "text", "parent", "children", "needs", "note", "session",
                                  "source", "created", "updated")}


def need_tickets(b, refs):
    out = []
    for r in refs:
        t = find(b, r)
        if not t:
            sys.exit("agentboard: no ticket %s on the %s board" % (r, b["name"]))
        out.append(t)
    return out


def main(argv=None):
    import argparse
    import subprocess
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if argv[:1] == ["hook"]:
        return run_hook(argv[1] if len(argv) > 1 else "")
    if argv[:1] == ["run"]:  # the user runs a queued command (the `run` command is a shim for this)
        return cli_run(argv[1:])
    if argv[:1] == ["cmd"]:
        return cli_cmd(argv[1:])
    if argv[:1] == ["push"]:  # internal: background send of one board, or of who is working
        if argv[1:2] == ["--activity"]:
            push(activity_only=True)
        else:
            push(argv[2] if len(argv) > 2 and argv[1] == "--board" else None)
        return 0

    ap = argparse.ArgumentParser(prog="agentboard", description="Linear-style ticket board for Claude Code agents.")
    ap.add_argument("--project", help="project folder (default: this session's project, else the current folder)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("now", help="this session's open plan in a few lines (the whole board outside a session)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("list", help="open tickets on this project's board")
    p.add_argument("--all", action="store_true", help="include done and dropped")
    p.add_argument("--everywhere", action="store_true", help="open tickets on every board")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("show", help="one ticket in full")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("add", help="add a ticket yourself")
    p.add_argument("text")
    p.add_argument("--parent")
    p.add_argument("--needs", nargs="+", default=[], help="tickets that must be done first")
    p = sub.add_parser("needs", help="NEEDS: make a task wait for other tasks: agentboard needs AG-5 AG-3 [AG-4]")
    p.add_argument("id")
    p.add_argument("others", nargs="*")
    p.add_argument("--clear", action="store_true", help="remove all of its dependencies")
    p = sub.add_parser("split", help="split a ticket into one sub-ticket per ask")
    p.add_argument("id")
    p.add_argument("asks", nargs="+")
    for name, hlp in (("start", "mark in progress (refused while it needs unfinished tasks; --force)"), ("done", "mark finished"),
                      ("wait", "waiting on the user (give the question with -m)"),
                      ("drop", "not needed / duplicate (say why with -m)"), ("reopen", "back to todo")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("ids", nargs="+")
        p.add_argument("-m", "--message", default="")
        p.add_argument("--all", action="store_true",
                       help="also close open tasks under it / drop a whole multi-ask message")
        p.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("block", help="same as wait")
    p.add_argument("ids", nargs="+")
    p.add_argument("-m", "--message", default="")
    p.add_argument("--all", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("open", help="open the board in a browser (Chrome first; --app to pick)")
    p.add_argument("--app", help='browser app name, e.g. "Safari" or "Opera"')
    sub.add_parser("render", help="rebuild board.html")
    sub.add_parser("sync", help="send every board on this machine to the board server now")
    p = sub.add_parser("off", help="stop logging on this project (--global: everywhere)")
    p.add_argument("--global", dest="glob", action="store_true")
    p = sub.add_parser("on", help="resume logging on this project (--global: everywhere)")
    p.add_argument("--global", dest="glob", action="store_true")
    args = ap.parse_args(argv)

    cmd = args.cmd or "list"
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")

    if cmd == "render":
        render_html()
        print(HTML_OUT)
        return 0
    if cmd == "sync":
        conf = sync_conf()
        if not conf:
            print("no board server set up (%s)" % SYNC_CONF)
            return 1
        ok = push(None)
        print("sent %d boards to %s" % (len(all_boards()), conf["server"]) if ok
              else "could not reach %s; will retry on the next change" % conf["server"])
        return 0 if ok else 1
    if cmd == "open":
        render_html()
        proj = cli_project(args)
        url = "file://" + HTML_OUT + "#p=" + slug(proj)
        conf = sync_conf()
        if conf:
            try:  # the server page shows every machine; use it when it answers, else the local file
                import urllib.request
                with urllib.request.urlopen(conf["server"].rstrip("/") + "/healthz", timeout=3) as r:
                    if r.read().strip() == b"ok":
                        url = conf["server"].rstrip("/") + "/#p=" + machine_name() + "-" + slug(proj)
            except Exception:
                print("board server not reachable, opening this Mac's own copy")
        if sys.platform != "darwin":
            import webbrowser
            webbrowser.open(conf["server"] if conf else url)
            print("opened %s" % (conf["server"] if conf else url))
            return 0
        apps = [args.app] if args.app else []
        apps += ["Google Chrome", "Safari", "Arc", "Brave Browser", "Opera"]
        used = None
        for app in apps:
            if subprocess.run(["open", "-a", app, url], capture_output=True).returncode == 0:
                used = app
                break
        if not used:
            subprocess.run(["open", url])
        print("opened in %s: %s" % (used or "default app", url))
        return 0
    if cmd in ("off", "on") and args.glob:
        if cmd == "off":
            os.makedirs(ROOT, exist_ok=True)
            open(OFF_FLAG, "w").close()
        elif os.path.exists(OFF_FLAG):
            os.remove(OFF_FLAG)
        print("agentboard is %s everywhere" % cmd)
        return 0
    if cmd == "list" and getattr(args, "everywhere", False):
        for b in sorted(all_boards(), key=lambda x: x.get("updated") or "", reverse=True):
            ts = [t for t in b["tickets"] if t["status"] in OPEN + ("waiting",)]
            if ts:
                print("\n%s  (%s)  %d open" % (b["name"], b["project"], len(ts)))
                print_tickets(b, ts, sid)
        return 0

    project = cli_project(args)
    if cmd == "now":
        b = load_board(project)
        if args.json:
            roots = [t for t in b["tickets"] if not t.get("parent") and (not sid or t["session"] == sid)
                     and t["status"] in OPEN + ("waiting",)]
            print(json.dumps([dict(slim(t), tasks=[slim(by_id(b, c)) for c in t.get("children", []) if by_id(b, c)])
                              for t in roots], ensure_ascii=False))
        else:
            lines = plan_lines(b, sid or None)
            print("\n".join(lines) if lines else "nothing open%s" % (" in this session" if sid else ""))
        return 0
    with locked_board(project) as b:
        if cmd == "list" and args.json:
            ts = list(b["tickets"]) if args.all else [t for t in b["tickets"] if t["status"] in OPEN + ("waiting",)]
            print(json.dumps([slim(t) for t in ts], ensure_ascii=False))
        elif cmd == "show" and args.json:
            print(json.dumps({k: v for k, v in need_tickets(b, [args.id])[0].items() if k not in ("h", "uuid")},
                             ensure_ascii=False))
        elif cmd == "needs":
            t = need_tickets(b, [args.id])[0]
            if args.clear:
                t["needs"] = []
            for o in need_tickets(b, args.others):
                if o["id"] == t["id"] or would_cycle(b, t["id"], o["id"]):
                    sys.exit("agentboard: %s can't need %s (that would be a loop)" % (t["id"], o["id"]))
                t.setdefault("needs", [])
                if o["id"] not in t["needs"]:
                    t["needs"].append(o["id"])
            t["updated"] = now_iso()
            bl = open_blockers(b, t)
            if bl and t["status"] == "doing":  # it can't be worked on yet: hand In progress to the next free task
                t["status"] = "todo"
                t["history"].append({"t": t["updated"], "s": "todo", "m": "waits for " + ", ".join(x["id"] for x in bl)})
                start_next(b, t.get("parent"), by=sid[:8])
            print("%s needs %s" % (t["id"], ", ".join(t.get("needs") or []) or "nothing")
                  + ("; waiting for %s" % ", ".join(x["id"] for x in bl) if bl else "; ready"))
        elif cmd == "list":
            if args.all:
                ts = list(b["tickets"])[-60:]
            else:
                ts = [t for t in b["tickets"] if t["status"] in OPEN + ("waiting",)]
            ts.sort(key=lambda t: (STATUSES.index(t["status"]), t["n"]))
            n_open = len([t for t in b["tickets"] if t["status"] in OPEN + ("waiting",)])
            print("%s  (%s)  %d open%s" % (b["name"], project, n_open, "  [logging off]" if b.get("off") else ""))
            if not ts:
                print("  nothing open")
            print_tickets(b, ts, sid)
            if sid:
                print("  (* = this session)")
        elif cmd == "show":
            t = need_tickets(b, [args.id])[0]
            print("%s  [%s]  %s  session %s" % (t["id"], t["status"], t["source"], (t["session"] or "-")[:8]))
            if t.get("parent"):
                print("parent: %s" % t["parent"])
            print("\n" + t["text"] + "\n")
            if t.get("note"):
                print("note: " + t["note"])
            for cid in t.get("children", []):
                c = by_id(b, cid)
                if c:
                    print("  %s [%s] %s" % (c["id"], c["status"], short(c["text"])))
            for h in t["history"]:
                print("  %s  %-8s %s" % (h["t"], h["s"], h.get("m", "")))
        elif cmd == "add":
            parent = need_tickets(b, [args.parent])[0] if args.parent else None
            t = new_ticket(b, args.text, parent["session"] if parent else sid, "agent",
                           parent["id"] if parent else None)
            if args.needs:
                t["needs"] = [o["id"] for o in need_tickets(b, args.needs)]
            if parent:
                parent["children"].append(t["id"])
                recompute_parent(b, parent)
            print("added %s" % t["id"])
        elif cmd == "split":
            parent = need_tickets(b, [args.id])[0]
            made = []
            for ask in args.asks:
                c = new_ticket(b, ask, parent["session"], "split", parent["id"])
                parent["children"].append(c["id"])
                made.append(c["id"])
            parent["history"].append({"t": now_iso(), "s": parent["status"], "m": "split into " + ", ".join(made)})
            recompute_parent(b, parent)
            first = start_next(b, parent["id"], by=sid[:8])
            print("%s split into %s.%s Close each with agentboard done <id> -m \"…\" when finished."
                  % (parent["id"], ", ".join(made),
                     " %s is now in progress." % first["id"] if first else ""))
        elif cmd in ("start", "done", "wait", "drop", "reopen", "block"):
            status = {"start": "doing", "done": "done", "wait": "waiting", "block": "waiting",
                      "drop": "dropped", "reopen": "todo"}[cmd]
            note = getattr(args, "message", "") or ""
            targets = need_tickets(b, args.ids)
            for t in targets:
                open_kids = [by_id(b, c) for c in t.get("children", [])]
                open_kids = [k for k in open_kids if k and k["status"] in OPEN + ("waiting",)]
                if status in ("done", "dropped") and open_kids and not args.all:
                    sys.exit("agentboard: %s still has open tasks: %s.\nClose each task on its own, or add --all if "
                             "every one of them really is %s." % (t["id"], ", ".join(k["id"] for k in open_kids), status))
                if (status == "dropped" and t["source"] in ("prompt", "mid-run") and not t.get("children")
                        and len(t["text"].split()) >= 12 and not args.all):
                    sys.exit("agentboard: %s is the user's own message and may hold several asks:\n  \"%s\"\n"
                             "Dropping it drops all of them. Split it into its asks first "
                             "(agentboard split %s \"ask 1\" \"ask 2\") and drop only the ones that are really "
                             "covered or not wanted. If none of it is needed, add --all."
                             % (t["id"], short(t["text"], 160), t["id"]))
            if status == "doing" and not args.force:
                for t in targets:
                    bl = open_blockers(b, t)
                    if bl:
                        sys.exit("agentboard: %s needs %s first (%s). Do that, or add --force."
                                 % (t["id"], ", ".join(x["id"] for x in bl), ", ".join(x["status"] for x in bl)))
            for t in targets:
                set_status(b, t, status, note, by=sid[:8])
                print("%s -> %s" % (t["id"], status))
                if status in ("done", "dropped", "waiting") and t.get("parent"):
                    nxt = start_next(b, t["parent"], by=sid[:8])
                    if nxt:
                        print("next: %s is now in progress: %s" % (nxt["id"], short(nxt["text"])))
                if status in ("done", "dropped"):  # tasks elsewhere that were waiting for this one
                    for w in b["tickets"]:
                        if t["id"] in (w.get("needs") or []) and w["status"] == "todo" and not open_blockers(b, w):
                            started = start_next(b, w.get("parent"), by=sid[:8]) if w.get("parent") else None
                            print("unblocked: %s%s" % (w["id"], " (now in progress)" if started is w else ""))
        elif cmd in ("off", "on"):
            b["off"] = cmd == "off"
            print("agentboard logging is %s for %s" % (cmd, b["name"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
