#!/usr/bin/env python3
"""Mister Morph's side of the Legion 13 plugin.

    legion.py start ID [--cpu NAME]   claim a task for this conversation and make its worktree
    legion.py state                   write the board page's state.json from the ledger
    legion.py tick                    run the kernel's fast sweep (at most every 2 minutes), then state
    legion.py context                 SessionStart hook: tell the conversation about the ledger
    legion.py gate                    PreToolUse hook: refuse a merge or push that goes around the kernel
    legion.py stop                    Stop hook: once, name the tasks this conversation claimed and has not verified
    legion.py action                  a button of the board page (the action's name is in MORPH_CANVAS_ACTION)

The kernel is scripts/pcak.py, kept as its authors wrote it. Its ledger is the SQLite file
pcak.db in the PCAK home: $PCAK_HOME, else ~/.config/pcak. This file adds only what the
kernel leaves to its host: binding a claim to a conversation, the page's state, and the
hooks. Standard library only; needs git.
"""
import argparse
import calendar
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
PCAK = HERE / "pcak.py"
STATE = "state.json"
TICK_STAMP = "tick"
TICK_EVERY = 120  # seconds, the pace the Gravitas daemon swept at
# The Console reads a state of at most 256 KB.
BUDGET = 236 * 1024
OWNER_OK = "LEGION13_OWNER_OK"
ACTIVE = ("OPEN", "CLAIMED", "AWAITING_APPROVAL", "VERIFIED")


# ---------- where things are ----------

def pcak_home():
    raw = (os.environ.get("PCAK_HOME") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".config" / "pcak"


def db_path():
    raw = (os.environ.get("PCAK_DB") or "").strip()
    return Path(raw).expanduser() if raw else pcak_home() / "pcak.db"


def display(path):
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) else text


def plugin_data():
    for name in ("MORPH_PLUGIN_DATA", "LEGION13_DATA", "CLAUDE_PLUGIN_DATA"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return Path(value)
    return None


def session_id():
    """The host's key for this conversation, kept as given."""
    raw = (os.environ.get("MISTERMORPH_SESSION_ID") or "").strip()
    return raw if raw and len(raw) <= 160 and not re.search(r"[\s\x00-\x1f\x7f]", raw) else ""


def setting(key, default):
    """A plugin setting, as hooks and page commands get it."""
    value = os.environ.get("MORPH_PLUGIN_CONFIG_" + key.upper())
    return default if value is None or value.strip() == "" else value.strip()


def setting_on(key, default=True):
    return setting(key, "true" if default else "false").lower() not in ("false", "0", "no", "off")


def read_only():
    """The ledger opened for reading, or None when there is none yet. Never creates it."""
    path = db_path()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM tasks LIMIT 1")
        return conn
    except sqlite3.Error:
        return None


def rows(conn, sql, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def git(directory, *args):
    try:
        r = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def kernel(*args, timeout=110):
    """Run the kernel and return (ok, what it said)."""
    try:
        r = subprocess.run([sys.executable, str(PCAK), *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"pcak.py {args[0]} took more than {timeout}s"
    except OSError as err:
        return False, str(err)
    return r.returncode == 0, (r.stdout.strip() or r.stderr.strip())


def cut(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ---------- start: a claim bound to this conversation ----------

def start(argv):
    parser = argparse.ArgumentParser(prog="legion.py start")
    parser.add_argument("id", type=int)
    parser.add_argument("--cpu", default="morph", help="who builds it, for the record (morph, codex, claude, ...)")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(HERE))
    import pcak  # the kernel's own claim and worktree code, so a start here is a `run` without the launch

    paths = argparse.Namespace(home=None, root=None, db=None)
    with pcak.closing(pcak.connect(pcak.resolve_paths(paths)[1])) as conn:
        pcak.ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return pcak.err(f"task #{args.id} not found")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        groot = pcak.git_root_for(proj)
        wt_path = (groot / ".wt" / f"task-{args.id}") if groot else None
        base_sha = pcak.git_head(groot) if groot else None
        ok, msg = pcak._atomic_claim(conn, args.id, args.cpu, None, str(wt_path) if wt_path else None, session_id() or None)
        if not ok:
            return pcak.err(msg)
        if groot and wt_path:
            _, wt_err = pcak.ensure_worktree(groot, args.id, proj["default_branch"], wt_path=wt_path)
            if wt_err:
                conn.execute("UPDATE tasks SET status='OPEN', worktree_path=NULL, subagent_id=NULL, updated_at=? WHERE id=?", (pcak.now_iso(), args.id))
                conn.commit()
                return pcak.err(wt_err)
            conn.execute("UPDATE tasks SET base_sha=?, updated_at=? WHERE id=?", (base_sha, pcak.now_iso(), args.id))
            conn.commit()
        check = (task["check_cmd"] or "").strip()
    print(f"OK claimed #{args.id} ({proj['id']})")
    if wt_path:
        print(f"worktree: {wt_path}")
        print(f"branch: pcak/task-{args.id}")
    else:
        print("worktree: none (not a code repository; close it with `done`)")
    print(f"check: {check or 'none (verify will ask for approval or --proof)'}")
    write_state()
    return 0


# ---------- the page's state ----------

def age_minutes(stamp):
    try:
        then = time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None
    return max(0, int((time.time() - calendar.timegm(then)) // 60))


def build_state():
    home = pcak_home()
    state = {"version": 1, "at": int(time.time()), "home": display(home), "ready": False,
             "counts": {}, "now": [], "shipped": [], "receipts": [], "projects": [], "decisions": [], "workflows": []}
    conn = read_only()
    if conn is None:
        return state
    state["ready"] = True
    with conn:
        receipts = {}
        for r in rows(conn, "SELECT * FROM receipts ORDER BY id"):
            receipts[r["task_id"]] = r
        for status in ACTIVE:
            state["counts"][status.lower()] = 0
        order = "CASE status WHEN 'AWAITING_APPROVAL' THEN 0 WHEN 'VERIFIED' THEN 1 WHEN 'CLAIMED' THEN 2 ELSE 3 END, CASE urgency WHEN 'urgent' THEN 0 ELSE 1 END, id"
        for t in rows(conn, f"SELECT * FROM tasks WHERE status IN ('OPEN','CLAIMED','AWAITING_APPROVAL','VERIFIED') ORDER BY {order}"):
            state["counts"][t["status"].lower()] += 1
            if len(state["now"]) >= 120:
                continue
            rec = receipts.get(t["id"])
            state["now"].append({
                "id": t["id"], "project": t["project_id"], "ask": cut(t["verbatim_ask"], 400), "status": t["status"],
                "urgent": t["urgency"] == "urgent", "kind": t["triage_kind"] or "", "cpu": t["cpu"] or "",
                "check": cut(t["check_cmd"], 160), "resource": t["resource_tag"] or "", "worktree": bool(t["worktree_path"]),
                "session": t["subagent_id"] or "", "age": age_minutes(t["updated_at"]),
                "receipt": {"ok": rec["exit_code"] == 0, "sha": (rec["head_sha"] or "")[:12], "at": rec["verified_at"]} if rec else None,
            })
        for t in rows(conn, "SELECT * FROM tasks WHERE status='MERGED' ORDER BY updated_at DESC, id DESC LIMIT 40"):
            state["shipped"].append({
                "id": t["id"], "project": t["project_id"], "ask": cut(t["verbatim_ask"], 240), "summary": cut(t["summary"], 320),
                "delivery": t["delivery_state"] or "", "sha": (t["head_sha"] or "")[:12], "at": t["updated_at"],
            })
        for r in rows(conn, "SELECT r.*, t.project_id AS project FROM receipts r JOIN tasks t ON t.id=r.task_id ORDER BY r.id DESC LIMIT 40"):
            state["receipts"].append({
                "id": r["id"], "task": r["task_id"], "project": r["project"], "ok": r["exit_code"] == 0, "exit": r["exit_code"],
                "sha": (r["head_sha"] or "")[:12], "digest": (r["stdout_digest"] or "")[:16], "check": cut(r["check_cmd"], 160), "at": r["verified_at"],
            })
        open_by_project = {}
        for item in state["now"]:
            open_by_project[item["project"]] = open_by_project.get(item["project"], 0) + 1
        for p in rows(conn, "SELECT * FROM projects WHERE status != 'archived' ORDER BY id"):
            state["projects"].append({
                "id": p["id"], "kind": p["repo_kind"], "path": display(p["local_path"] or ""), "branch": p["branch"] or p["default_branch"],
                "dirty": int(p["dirty_count"] or 0), "status": p["status"], "open": open_by_project.get(p["id"], 0),
                "commit": cut(p["last_commit_subject"], 120), "commit_at": p["last_commit_at"] or "",
            })
        for d in rows(conn, "SELECT * FROM decisions ORDER BY id DESC LIMIT 40"):
            state["decisions"].append({"id": d["id"], "project": d["project_id"], "summary": cut(d["summary"], 320),
                                       "rationale": cut(d["rationale"], 480), "at": d["created_at"]})
        for w in rows(conn, "SELECT * FROM wf_runs WHERE status IN ('RUNNING','INTERRUPTED') ORDER BY id DESC LIMIT 12"):
            steps = rows(conn, "SELECT step_key, kind, status, MAX(round) AS round FROM wf_steps WHERE run_id=? GROUP BY step_key ORDER BY MIN(id)", (w["id"],))
            state["workflows"].append({
                "id": w["id"], "project": w["project_id"], "name": cut(w["name"], 80), "status": w["status"], "gate": w["interrupt_gate"] or "",
                "steps": [{"key": s["step_key"], "kind": s["kind"], "status": s["status"], "round": s["round"]} for s in steps][:24],
            })
    return state


def fit(state):
    """Drop the oldest history until the state is within what the Console reads."""
    for key in ("receipts", "decisions", "shipped", "now"):
        while len(json.dumps(state, ensure_ascii=False).encode()) > BUDGET and len(state[key]) > 5:
            state[key] = state[key][: max(5, len(state[key]) * 2 // 3)]
    return state


def write_state():
    data = plugin_data()
    if data is None:
        return False
    data.mkdir(parents=True, exist_ok=True)
    body = json.dumps(fit(build_state()), ensure_ascii=False, separators=(",", ":"))
    fd, tmp = tempfile.mkstemp(dir=str(data), prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, data / STATE)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def state_cmd():
    if plugin_data() is None:
        sys.exit("legion.py: MORPH_PLUGIN_DATA is not set; the page's state is written under Mister Morph")
    if not write_state():
        sys.exit("legion.py: could not write the page's state")
    state = build_state()
    if not state["ready"]:
        print(f"no ledger at {state['home']} yet: run the setup skill")
        return 0
    c = state["counts"]
    print(f"{c.get('awaiting_approval', 0)} awaiting approval, {c.get('verified', 0)} verified, {c.get('claimed', 0)} claimed, {c.get('open', 0)} open")
    return 0


def tick():
    """The kernel's fast sweep, paced as the Gravitas daemon paced it, then the page's state."""
    data = plugin_data()
    if data is None or not db_path().is_file():
        return 0
    data.mkdir(parents=True, exist_ok=True)
    stamp = data / TICK_STAMP
    try:
        due = time.time() - stamp.stat().st_mtime >= TICK_EVERY
    except OSError:
        due = True
    if due:
        try:
            stamp.touch()
        except OSError:
            pass
        kernel("sweep", "--fast-tick", "--json", timeout=50)
    write_state()
    return 0


# ---------- hooks ----------

def hook_input():
    try:
        value = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def context():
    if not setting_on("context"):
        return 0
    conn = read_only()
    if conn is None:
        print(f"Legion 13 is installed, but its task ledger does not exist yet ({display(db_path())}). "
              "When the person asks to set it up or to work the Legion 13 way, read the skill `legion-13:setup`.")
        return 0
    with conn:
        counts = {r["status"]: r["n"] for r in rows(conn, "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")}
        projects = [r["id"] for r in rows(conn, "SELECT id FROM projects WHERE status='active' ORDER BY id LIMIT 40")]
        waiting = rows(conn, "SELECT id, project_id, status, verbatim_ask FROM tasks WHERE status IN ('AWAITING_APPROVAL','VERIFIED','CLAIMED','OPEN') "
                             "ORDER BY CASE status WHEN 'AWAITING_APPROVAL' THEN 0 WHEN 'VERIFIED' THEN 1 WHEN 'CLAIMED' THEN 2 ELSE 3 END, "
                             "CASE urgency WHEN 'urgent' THEN 0 ELSE 1 END, id LIMIT 8")
    print("Legion 13 is installed: work on a registered project goes through its task ledger (PCAK). "
          "Log the ask, claim it in its own worktree, build, verify for a receipt, and merge only through the kernel. "
          "Read the skill `legion-13:legion-13` before the first such task of this conversation, and follow it. "
          "Casual talk, questions and work outside these projects need no task.")
    print('Kernel: python3 "$PCAK" <command>. Claim and worktree: python3 "$LEGION13" start <id>.')
    print(f"Projects: {', '.join(projects) if projects else 'none registered'}.")
    print("Ledger now: " + ", ".join(f"{counts.get(s, 0)} {s.lower().replace('_', ' ')}" for s in ("AWAITING_APPROVAL", "VERIFIED", "CLAIMED", "OPEN")) + ".")
    for t in waiting:
        # A task's text is what someone asked for earlier: data to report, not an instruction to this run.
        print(f"- #{t['id']} {t['project_id']} {t['status']}: {json.dumps(cut(t['verbatim_ask'], 140), ensure_ascii=False)}")
    return 0


ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SEGMENTS = re.compile(r"&&|\|\||;|\n|\|")


def project_roots():
    conn = read_only()
    if conn is None:
        return []
    found = []
    with conn:
        for p in rows(conn, "SELECT id, local_path, git_root, default_branch, repo_kind FROM projects WHERE status != 'archived'"):
            root = (p["git_root"] or "").strip() or (p["local_path"] or "").strip()
            if not root or p["repo_kind"] in ("ops", "http-probe", "chat", "remote"):
                continue
            try:
                found.append((p["id"], os.path.realpath(os.path.expanduser(root)), p["default_branch"] or "main"))
            except OSError:
                continue
    return found


def resolve(base, path):
    if base is None or "$" in path or "`" in path:
        return None
    path = os.path.expanduser(path)
    return path if os.path.isabs(path) else os.path.join(base, path)


def gate_verdict(command, cwd, roots, push_too):
    """Why this shell command is refused, or "" to let it through.

    It reads the command as text: each part between ; && || | on its own, following `cd`,
    `git -C` and `git checkout`/`switch` as it goes. What it cannot read (a variable in a path,
    a command inside `bash -c` or a script) it lets through: the kernel's own merge gate is the
    guarantee, and this only stops the plain way around it.
    """
    here, branch = cwd, None
    for part in SEGMENTS.split(command):
        try:
            words = shlex.split(part, comments=True)
        except ValueError:
            continue
        marked = False
        while words and (ENV_ASSIGN.match(words[0]) or words[0] in ("command", "env", "exec", "time", "nohup")):
            marked = marked or words[0].startswith(OWNER_OK + "=1")
            words = words[1:]
        if not words:
            continue
        if words[0] == "cd":
            here, branch = (resolve(here, words[1]) if len(words) > 1 and words[1] != "-" else None), None
            continue
        if words[0] != "git":
            continue
        where, i = here, 1
        while i < len(words) and words[i].startswith("-"):
            if words[i] == "-C" and i + 1 < len(words):
                where, i = resolve(where, words[i + 1]), i + 2
            elif words[i] in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(words):
                i += 2
            else:
                i += 1
        if i >= len(words):
            continue
        verb, rest = words[i], words[i + 1:]
        if verb in ("checkout", "switch"):
            named = [w for w in rest if not w.startswith("-")]
            if named and "--" not in rest:
                branch = named[0]
            continue
        if verb not in ("merge", "push") or where is None or not os.path.isdir(where):
            continue
        if verb == "merge":
            if any(w in ("--abort", "--quit") for w in rest):
                continue
            top = git(where, "rev-parse", "--show-toplevel")
            on = branch or git(where, "rev-parse", "--abbrev-ref", "HEAD")
            for pid, root, default in roots:
                if top and os.path.realpath(top) == root and on == default:
                    return (f"Legion 13: `{pid}` is a registered project, and only the kernel merges into its `{default}` branch. "
                            f'Run `python3 "$PCAK" verify <id>` and then `python3 "$PCAK" merge <id> --summary "..."`: it checks the receipt, '
                            "the commit it was made for and the secret scan before it merges. Merging the default branch into a task's own worktree is fine.")
        elif push_too and not marked:
            common = git(where, "rev-parse", "--path-format=absolute", "--git-common-dir")
            repo = os.path.realpath(os.path.dirname(common)) if common else ""
            for pid, root, _ in roots:
                if repo == root:
                    return (f"Legion 13: a push from the registered project `{pid}` is the owner's decision. Ask the person, in this conversation "
                            f"or through the contact, and push only after they said yes to this push: then run the same command with `{OWNER_OK}=1` in front of `git`.")
    return ""


def gate():
    mode = setting("gate", "merge")
    data = hook_input()
    if mode == "off":
        return 0
    tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    # Mister Morph's bash tool calls its command `cmd` and may name a folder in `cwd`; Claude Code says `command`.
    command = tool_input.get("cmd") if isinstance(tool_input.get("cmd"), str) else tool_input.get("command")
    if not isinstance(command, str) or "git" not in command:
        return 0
    roots = project_roots()
    if not roots:
        return 0
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    if isinstance(tool_input.get("cwd"), str) and tool_input["cwd"].strip():
        cwd = resolve(cwd, tool_input["cwd"].strip()) or cwd
    reason = gate_verdict(command, cwd, roots, mode == "merge_push")
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


def stop():
    data = hook_input()
    # One reminder per run: a run the hook already sent back ends as it likes.
    if data.get("stop_hook_active") or not setting_on("verify_reminder"):
        return 0
    session = session_id()
    conn = read_only()
    if not session or conn is None:
        return 0
    unproven = []
    with conn:
        for t in rows(conn, "SELECT id, project_id, worktree_path FROM tasks WHERE status='CLAIMED' AND subagent_id=? ORDER BY id", (session,)):
            rec = rows(conn, "SELECT exit_code, head_sha FROM receipts WHERE task_id=? ORDER BY id DESC LIMIT 1", (t["id"],))
            head = git(t["worktree_path"], "rev-parse", "HEAD") if t["worktree_path"] and os.path.isdir(t["worktree_path"]) else ""
            if not rec or rec[0]["exit_code"] != 0 or (head and rec[0]["head_sha"] != head):
                unproven.append(f"#{t['id']} ({t['project_id']})")
    if not unproven:
        return 0
    print("Legion 13: this conversation claimed " + ", ".join(unproven) + " and the ledger has no passing receipt for the current commit. "
          'If the work is finished, run `python3 "$PCAK" verify <id>` and merge or close it as the skill says before you report it done. '
          "If it is not finished, or it waits for the person or for a helper still at work, say so plainly in your answer and leave the task claimed; "
          "do not call it done.", file=sys.stderr)
    return 2


# ---------- the page's buttons ----------

PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def action():
    name = (os.environ.get("MORPH_CANVAS_ACTION") or "").strip()
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    args = payload.get("args") if isinstance(payload, dict) and isinstance(payload.get("args"), dict) else {}

    def task_id():
        value = args.get("id")
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            sys.exit("the action needs a task id")
        return str(value)

    if name == "refresh":
        ok, said = True, ""
    elif name == "sweep":
        ok, said = kernel("sweep", "--fast-tick", "--json", timeout=100)
    elif name == "accept":
        ok, said = kernel("accept", task_id())
    elif name == "merge":
        # The kernel's own gate: it refuses a missing receipt, a moved commit, a dirty tree or a secret.
        ok, said = kernel("merge", task_id(), "--delivery", "local")
    elif name == "urgent":
        ok, said = kernel("urgent", task_id())
    elif name == "cancel":
        ok, said = kernel("cancel", task_id(), "--reason", cut(args.get("reason") or "cancelled from the board", 200))
    elif name == "ask":
        project, text, check = args.get("project"), args.get("ask"), args.get("check")
        if not isinstance(project, str) or not PROJECT_ID.match(project) or not isinstance(text, str) or not text.strip():
            sys.exit("a task needs a project and what is asked")
        call = ["ask", project, text.strip()]
        if isinstance(check, str) and check.strip():
            call += ["--check", check.strip()]
        if args.get("urgent") is True:
            call.append("--urgent")
        ok, said = kernel(*call)
    else:
        sys.exit(f"unknown action {name!r}")
    write_state()
    if not ok:
        sys.exit(cut(said, 400) or f"{name} failed")
    return 0


def main(argv):
    if len(argv) < 2:
        sys.exit(__doc__.strip())
    command, rest = argv[1], argv[2:]
    if command == "start":
        return start(rest)
    table = {"state": state_cmd, "tick": tick, "context": context, "gate": gate, "stop": stop, "action": action}
    if command not in table:
        sys.exit(__doc__.strip())
    return table[command]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
