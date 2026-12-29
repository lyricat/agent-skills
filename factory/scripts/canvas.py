#!/usr/bin/env python3
"""The board page of the factory's Mister Morph plugin.

    canvas.py refresh                  read every repository's board and write the page's state
    canvas.py status                   update active runs in state.json from local locks (no network)
    canvas.py observe                  bind the caller's session to a freshly touched local run
    canvas.py turn-end                 record TurnEnd waiting summary, usage, and completion state
    canvas.py launch                   spawn a dedicated Console conversation for build/review/ship/clean
    canvas.py mark REPO RUN [ID...]    record which item(s) and session an active run works on

The page (canvas/index.html) shows the file state.json in the plugin's data folder
($MORPH_PLUGIN_DATA). `refresh` writes it: for each repository with run folders under
the factory's root (~/.factory, or $FACTORY_ROOT), and each OWNER/REPO line of the
file `repos` in the data folder, it fetches the factory_board branch into a clone of
its own in the data folder and draws it with board.py. It never touches a run's clone
beyond reading from it, and takes no lock of the factory's.

Standard library only; needs git, and gh for private repositories.
"""
import base64
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zlib
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import board  # noqa: E402

STATE = "state.json"
RUNS_FILE = "runs.json"
# The Console reads a state of at most 1 MB; threads are packed or left out to stay under this.
BUDGET = 950 * 1024
RUNS = ("build", "review", "ship")
LAUNCH_ACTIONS = ("build", "review", "ship", "clean")
LOCK_FRESH = 600   # a run touches its lock at each step; one older than this is abandoned
LAUNCH_GRACE = 90  # seconds a newly spawned topic stays visible before creating its run lock
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
ITEM_ID = re.compile(r"^(?:[A-Z]+\d+|\d{4})$")
BUILD_DIR = re.compile(r"^([A-Z]+\d+|\d{4})-[a-z0-9]+(?:-[a-z0-9]+)*$")
REVIEW_DIR = re.compile(r"^review-([A-Z]+\d+|\d{4})$")
# git asks gh for the token, for this command only, as the skill's own runs do.
CREDENTIALS = ["-c", "credential.useHttpPath=true", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]


def plugin_data():
    data = os.environ.get("MORPH_PLUGIN_DATA") or os.environ.get("FACTORY_BOARD_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data:
        sys.exit("canvas.py: MORPH_PLUGIN_DATA is not set; this runs as the factory plugin of Mister Morph")
    return data


def plugin_root():
    return os.environ.get("MORPH_PLUGIN_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def plugin_name():
    return (os.environ.get("MORPH_PLUGIN_NAME") or "factory").strip() or "factory"


def factory_root():
    return os.path.expanduser(os.environ.get("FACTORY_ROOT") or "~/.factory")


def display_root(root):
    home = os.path.expanduser("~")
    return "~" + root[len(home):] if root == home or root.startswith(home + os.sep) else root


def run_root(root, rec):
    custom = isinstance(rec, dict) and str(rec.get("root") or "").strip()
    return os.path.expanduser(custom) if custom else root


def clean_session_id(value):
    raw = str(value or "").strip()
    return raw if raw and len(raw) <= 160 and not re.search(r"[\s\x00-\x1f\x7f]", raw) else ""


def current_session(fallback=""):
    """The host's opaque session identifier, kept as given without inspecting its format."""
    return clean_session_id(os.environ.get("MISTERMORPH_SESSION_ID")) or clean_session_id(fallback)


def read_stdin_json(limit=4 * 1024 * 1024):
    if sys.stdin.isatty():
        return None
    try:
        raw = sys.stdin.read(limit)
    except OSError:
        return None
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def run(args, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, f"took more than {timeout}s"
    except OSError as err:
        return False, str(err)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def run_stdout(args, timeout=25):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, "", f"took more than {timeout}s"
    except OSError as err:
        return False, "", str(err)
    return r.returncode == 0, (r.stdout or "").strip(), (r.stderr or r.stdout or "").strip()


def repositories(root, data):
    """OWNER/REPO of every repository to show: those with run folders, then those listed."""
    found = []
    if os.path.isdir(root):
        for owner in sorted(os.listdir(root)):
            if not os.path.isdir(os.path.join(root, owner)):
                continue
            for repo in sorted(os.listdir(os.path.join(root, owner))):
                if any(os.path.isdir(os.path.join(root, owner, repo, r, "clone")) for r in RUNS):
                    found.append(f"{owner}/{repo}")
    try:
        with open(os.path.join(data, "repos"), encoding="utf-8") as f:
            found += [line.strip() for line in f if line.strip() and not line.startswith("#")]
    except OSError:
        pass
    return [r for r in dict.fromkeys(found) if NAME.match(r)]


def run_clone(root, repo):
    """A run's own clone of the repository, if this machine has one."""
    for r in RUNS:
        path = os.path.join(root, repo, r, "clone")
        if os.path.isdir(os.path.join(path, ".git")):
            return path
    return ""


def fetch(root, data, repo):
    """Bring the plugin's clone of the board up to date. Returns (clone, problem, stale)."""
    clone = os.path.join(data, "boards", repo)
    local = run_clone(root, repo)
    url = f"https://github.com/{repo}.git"
    if local:
        ok, out = run(["git", "-C", local, "remote", "get-url", "origin"])
        if ok and out:
            url = out
    if not os.path.isdir(os.path.join(clone, ".git")):
        os.makedirs(clone, exist_ok=True)
        run(["git", "init", "--quiet", clone])
        run(["git", "-C", clone, "remote", "add", "origin", url])
    else:
        run(["git", "-C", clone, "remote", "set-url", "origin", url])
    ref = f"+refs/heads/{board.BOARD_BRANCH}:refs/remotes/origin/{board.BOARD_BRANCH}"
    ok, out = run(["git", "-C", clone, *CREDENTIALS, "fetch", "--quiet", "--no-tags", "origin", ref])
    stale = ""
    if not ok:
        missing = "couldn't find remote ref" in out
        # Without the network, show what the last run fetched.
        if not missing and local:
            ok, _ = run(["git", "-C", clone, "fetch", "--quiet", "--no-tags", local,
                         f"+refs/remotes/origin/{board.BOARD_BRANCH}:refs/remotes/origin/{board.BOARD_BRANCH}"])
            if ok:
                stale = "GitHub could not be reached: this is the board as the last run left it."
        if not ok:
            if missing:
                return clone, f"No {board.BOARD_BRANCH} branch.", ""
            last = out.splitlines()[-1] if out else "the fetch failed"
            return clone, f"Could not read the board: {last[:200]}", ""
    ok, out = run(["git", "-C", clone, "checkout", "--quiet", "--force", "--detach", f"origin/{board.BOARD_BRANCH}"])
    if not ok:
        return clone, f"Could not check the board out: {out[:200]}", ""
    return clone, "", stale


def normalize_item_id(token, prefix="FT"):
    if len(token) == 4 and token.isdigit() and prefix:
        return f"{prefix}{int(token)}"
    return token


def extract_item_id(kind, dirname, prefix="FT"):
    if kind == "build":
        m = BUILD_DIR.match(dirname)
        return normalize_item_id(m.group(1), prefix) if m else ""
    if kind == "review":
        m = REVIEW_DIR.match(dirname)
        return normalize_item_id(m.group(1), prefix) if m else ""
    return ""


def recent_activity(path, now, check_sub=False):
    latest = 0.0
    for p in (path, os.path.join(path, "factory") if check_sub else "", os.path.join(path, ".git")):
        if not p:
            continue
        try:
            latest = max(latest, os.stat(p).st_mtime)
        except OSError:
            pass
    sub = os.path.join(path, "factory") if check_sub else path
    try:
        for ent in os.scandir(sub):
            try:
                latest = max(latest, ent.stat().st_mtime)
            except OSError:
                pass
    except OSError:
        pass
    return latest, bool(latest and -60 <= now - latest < LOCK_FRESH)


def detect_run_items(run_dir, kind, now, prefix="FT"):
    """Find which item(s) an active build or review directory is working on."""
    if kind not in ("build", "review"):
        return []
    for base, check_sub in ((os.path.join(run_dir, "tmp"), True), (run_dir, False)):
        found = []
        all_candidates = []
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for ent in entries:
            if not ent.is_dir():
                continue
            item_id = extract_item_id(kind, ent.name, prefix)
            if not item_id:
                continue
            all_candidates.append(item_id)
            ts, fresh = recent_activity(ent.path, now, check_sub=check_sub)
            if fresh:
                found.append((ts, item_id))
        if found:
            found.sort(reverse=True)
            return list(dict.fromkeys(item for _, item in found))
        if not check_sub and kind == "review" and len(all_candidates) == 1:
            return all_candidates
    return []


def load_runs(data):
    try:
        with open(os.path.join(data, RUNS_FILE), encoding="utf-8") as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def save_runs(data, runs):
    fd, tmp = tempfile.mkstemp(dir=data, prefix=".runs-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(runs, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(data, RUNS_FILE))


def load_state_or_seed(data, root):
    for path in (os.path.join(data, STATE), os.path.join(plugin_root(), "canvas", STATE)):
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
                if isinstance(obj, dict) and isinstance(obj.get("repos"), list):
                    return obj
        except (OSError, ValueError):
            pass
    return {"version": 1, "at": 0, "root": display_root(root), "repos": []}


def lock_or_launch_state(run_dir, raw_rec, now):
    """Return (is_live, mtime_or_launched, has_lock) for a run directory and its metadata record."""
    try:
        mtime = os.stat(os.path.join(run_dir, "lock")).st_mtime
        if -60 <= now - mtime < LOCK_FRESH:
            return True, mtime, True
    except OSError:
        pass
    if isinstance(raw_rec, dict) and not raw_rec.get("locked") and not raw_rec.get("ended"):
        launched = raw_rec.get("launched")
        if isinstance(launched, (int, float)) and -5 <= now - launched < LAUNCH_GRACE:
            return True, float(launched), False
    return False, 0.0, False


def clean_usage(raw):
    if not isinstance(raw, dict):
        return None
    tokens = int(raw.get("total_tokens") or 0)
    try:
        cost = float(raw.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    if tokens <= 0 and cost <= 0:
        return None
    out = {"total_tokens": max(0, tokens)}
    if cost > 0:
        out["cost_usd"] = round(cost, 6)
    return out


def active_runs(root, repo, runs=None, prefix="FT", fallback_root=""):
    """Return (running_kinds, active_entries) for fresh locks or newly spawned runs under root/repo."""
    now = time.time()
    kinds, active = [], []
    runs = runs or {}
    base_root = fallback_root if fallback_root and not os.path.isdir(os.path.join(root, repo)) and os.path.isdir(os.path.join(fallback_root, repo)) else root
    for r in RUNS:
        raw_rec = runs.get(f"{repo}:{r}")
        run_dir = os.path.join(run_root(base_root, raw_rec), repo, r)
        is_live, ts, has_lock = lock_or_launch_state(run_dir, raw_rec, now)
        if not is_live:
            continue
        kinds.append(r)
        rec = raw_rec if isinstance(raw_rec, dict) and raw_rec.get("at", 0) >= ts - LOCK_FRESH else {}
        items = [normalize_item_id(str(x), prefix) for x in rec.get("items", []) if ITEM_ID.match(str(x))]
        if not items and has_lock:
            items = detect_run_items(run_dir, r, now, prefix)
        session = clean_session_id(rec.get("session"))
        since = int(rec.get("at") or ts)
        item_entry = {"run": r, "items": items, "since": since}
        if session:
            item_entry["session"] = session
        waiting_kind = str(rec.get("waiting_kind") or "").strip()
        if waiting_kind in ("approval", "question"):
            item_entry["waiting_kind"] = waiting_kind
        ask_summary = str(rec.get("ask_summary") or "").strip()
        if ask_summary:
            item_entry["ask_summary"] = ask_summary[:240]
        usage = clean_usage(rec.get("usage"))
        if usage:
            item_entry["usage"] = usage
        active.append(item_entry)
    return kinds, active


def prune_runs(root, runs):
    now = time.time()
    kept = {}
    for key, val in runs.items():
        repo, sep, kind = key.partition(":")
        if not sep or kind not in RUNS or not NAME.match(repo):
            continue
        run_dir = os.path.join(run_root(root, val), repo, kind)
        is_live, _, has_lock = lock_or_launch_state(run_dir, val, now)
        if not is_live:
            continue
        if isinstance(val, dict) and has_lock and not val.get("locked"):
            val = dict(val)
            val["locked"] = True
            val.pop("launched", None)
        kept[key] = val
    return kept


def draw(root, repo, clone, problem, stale, runs=None):
    kinds, active = active_runs(root, repo, runs)
    entry = {"repo": repo, "name": repo.split("/", 1)[1], "running": kinds, "active": active}
    if not problem and not os.path.isfile(os.path.join(clone, ".factory", "factory.toml")):
        problem = "The board has no .factory/factory.toml."
    if problem:
        entry["problem"] = problem
        return entry
    board.TZ = None  # load() sets it from each board's own timezone
    try:
        cfg, name, items = board.load(clone)
        parts = board.render_parts(cfg, name, items)
    except (SystemExit, Exception) as err:  # a board that does not read must not hide the others
        entry["problem"] = f"The board does not read: {err}"[:300]
        return entry
    prefix = cfg.get("prefix", "FT")
    if prefix != "FT":
        entry["running"], entry["active"] = active_runs(root, repo, runs, prefix)
    parts["name"] = entry["name"]  # the clone's own folder is not the repository's name
    entry["prefix"] = prefix
    entry.update(parts)
    if stale:
        entry["note"] = stale
    return entry


def packed(details):
    """Threads as the page unpacks them: JSON, zlib, base64."""
    raw = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(zlib.compress(raw, 9)).decode("ascii")


def fit(state):
    """Make the state fit. Threads stay as they are while everything fits; past that each
    repository's are packed, and past that some are left out: done items first, then the
    backlog, the longest first."""
    def size():
        return len(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if size() <= BUDGET:
        return
    repos = [r for r in state["repos"] if r.get("details")]
    full = {r["repo"]: r.pop("details") for r in repos}
    order = [(r["repo"], d["id"]) for r in repos for d in full[r["repo"]]]
    weight = {(r["repo"], d["id"]): (d["folder"] != "done", d["folder"] != "backlog", -len(d["html"]))
              for r in repos for d in full[r["repo"]]}
    order.sort(key=weight.get)

    def pack(dropped):
        gone = set(order[:dropped])
        for r in repos:
            kept = [d for d in full[r["repo"]] if (r["repo"], d["id"]) not in gone]
            r["threads"] = packed(kept) if kept else ""
            r.pop("left_out", None)
            if len(kept) < len(full[r["repo"]]):
                r["left_out"] = len(full[r["repo"]]) - len(kept)
        return size() <= BUDGET

    low, high = 0, len(order)  # the fewest threads to leave out
    while low < high:
        mid = (low + high) // 2
        if pack(mid):
            high = mid
        else:
            low = mid + 1
    pack(low)


def write_state(data, state):
    fd, tmp = tempfile.mkstemp(dir=data, prefix=".state-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, os.path.join(data, STATE))


def refresh():
    data = plugin_data()
    root = factory_root()
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one refresh at a time: they share the clones
        prev = load_state_or_seed(data, root)
        runs = prune_runs(root, load_runs(data))
        save_runs(data, runs)
        repos = repositories(root, data)
        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = list(pool.map(lambda r: fetch(root, data, r), repos))
        entries = [draw(root, r, *f, runs=runs) for r, f in zip(repos, fetched)]
        # What waits for the owner comes first; boards that do not read go last.
        entries.sort(key=lambda e: ("problem" in e, -e.get("yours", 0), e["repo"].lower()))
        state = {"version": 1, "at": int(time.time()), "root": display_root(root), "repos": entries}
        last_launched = prev.get("last_launched")
        if isinstance(last_launched, dict) and time.time() - float(last_launched.get("at") or 0) < 300:
            state["last_launched"] = last_launched
        fit(state)
        for e in entries:
            body = json.dumps([e.get("line"), e.get("details"), e.get("threads"), e.get("problem")], ensure_ascii=False)
            e["rev"] = hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]
        write_state(data, state)
    if not entries:
        print(f"No factory run folders under {state['root']}.")
    for e in entries:
        text = e.get("problem") or e.get("sum_tip") or re.sub(r"<[^>]+>", "", e["sum"])
        print(f"{e['repo']}: {text}")


def apply_runs_to_state(state, root, runs):
    if not isinstance(state, dict) or not isinstance(state.get("repos"), list):
        return False
    state_root = os.path.expanduser(str(state.get("root") or "").strip())
    changed = False
    for entry in state["repos"]:
        repo = entry.get("repo", "")
        if not NAME.match(repo):
            continue
        kinds, active = active_runs(root, repo, runs, entry.get("prefix") or "FT", fallback_root=state_root)
        if entry.get("running") != kinds or entry.get("active") != active:
            entry["running"] = kinds
            entry["active"] = active
            changed = True
    return changed


def sync_status_locked(root, data, runs, force_write=False, extra_fields=None):
    path = os.path.join(data, STATE)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            if not force_write:
                return False
            state = load_state_or_seed(data, root)
    else:
        if not force_write:
            return False
        state = load_state_or_seed(data, root)
    if not isinstance(state, dict) or not isinstance(state.get("repos"), list):
        if not force_write:
            return False
        state = {"version": 1, "at": 0, "root": display_root(root), "repos": []}
    changed = apply_runs_to_state(state, root, runs)
    if extra_fields:
        for k, v in extra_fields.items():
            if state.get(k) != v:
                state[k] = v
                changed = True
    if changed or force_write:
        write_state(data, state)
    return changed


def status():
    """Update active runs in state.json from local locks and worktrees without touching GitHub."""
    data = plugin_data()
    root = factory_root()
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = load_runs(data)
        runs = prune_runs(root, old)
        if runs != old:
            save_runs(data, runs)
        sync_status_locked(root, data, runs)


def hook_command_text():
    """Command and working directory from a PostToolUse hook JSON on stdin, or None without stdin."""
    obj = read_stdin_json()
    if obj is None:
        return None
    if not obj:
        return ""
    parts = [str(obj.get("cwd") or "")]
    ti = obj.get("tool_input")
    if isinstance(ti, dict):
        for k in ("cmd", "command", "cwd"):
            if ti.get(k):
                parts.append(str(ti[k]))
    return "\n".join(parts)


def command_touches_run(hay, root, repo, kind):
    """Whether a Bash tool call references this factory run directory rather than unrelated work."""
    if hay is None:
        return True
    if not hay:
        return False
    owner, _, name = repo.partition("/")
    if repo not in hay and not (owner and name and owner in hay and name in hay):
        return False
    if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(kind)}(?![A-Za-z0-9_-])", hay):
        return False
    root_base = os.path.basename(root.rstrip(os.sep))
    return root in hay or (bool(root_base) and root_base in hay) or "FACTORY_ROOT" in hay


def observe():
    """Bind the caller's opaque session to a newly touched local run lock, if any."""
    root = factory_root()
    if not os.path.isdir(root):
        return
    data = plugin_data()
    if not os.path.isfile(os.path.join(data, STATE)):
        return
    hay = hook_command_text()
    session = current_session()
    now = time.time()
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(os.path.join(data, STATE), encoding="utf-8") as f:
                state_repos = [e.get("repo", "") for e in (json.load(f).get("repos") or []) if isinstance(e, dict)]
        except (OSError, ValueError):
            state_repos = []
        known = [r for r in dict.fromkeys(state_repos + repositories(root, data)) if NAME.match(r)]
        old = load_runs(data)
        runs = prune_runs(root, old)
        dirty = runs != old
        if session:
            for repo in known:
                for kind in RUNS:
                    if not command_touches_run(hay, root, repo, kind):
                        continue
                    key = f"{repo}:{kind}"
                    try:
                        mtime = os.stat(os.path.join(root, repo, kind, "lock")).st_mtime
                    except OSError:
                        continue
                    # Only claim a lock touched just now that has no session bound yet.
                    if -5 <= now - mtime < 45 and not (runs.get(key) or {}).get("session"):
                        rec = dict(runs.get(key) or {})
                        rec.setdefault("items", [])
                        rec["session"] = session
                        rec["at"] = int(mtime)
                        rec["locked"] = True
                        runs[key] = rec
                        dirty = True
        if dirty:
            save_runs(data, runs)
        sync_status_locked(root, data, runs)


def turn_end():
    """Update waiting summary, cumulative usage, and completion status on TurnEnd."""
    data = plugin_data()
    if not os.path.isfile(os.path.join(data, STATE)):
        return
    obj = read_stdin_json() or {}
    session = current_session(obj.get("session_id"))
    outcome = str(obj.get("outcome") or "").strip()
    waiting_kind = str(obj.get("waiting_kind") or "").strip()
    ask_summary = re.sub(r"\s+", " ", str(obj.get("ask_summary") or "")).strip()[:240]
    turn_usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    root = factory_root()
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = load_runs(data)
        updated = dict(old)
        dirty = False
        if session:
            for key, raw_rec in list(updated.items()):
                if not isinstance(raw_rec, dict) or raw_rec.get("session") != session:
                    continue
                repo, sep, kind = key.partition(":")
                if not sep or kind not in RUNS:
                    continue
                rec = dict(raw_rec)
                if turn_usage:
                    prev_u = rec.get("usage") if isinstance(rec.get("usage"), dict) else {}
                    in_tok = int(prev_u.get("input_tokens") or 0) + max(0, int(turn_usage.get("input_tokens") or 0))
                    out_tok = int(prev_u.get("output_tokens") or 0) + max(0, int(turn_usage.get("output_tokens") or 0))
                    tot_tok = int(prev_u.get("total_tokens") or 0) + max(0, int(turn_usage.get("total_tokens") or 0))
                    try:
                        cost = float(prev_u.get("cost_usd") or 0.0) + max(0.0, float(turn_usage.get("cost_usd") or 0.0))
                    except (TypeError, ValueError):
                        cost = float(prev_u.get("cost_usd") or 0.0)
                    rec["usage"] = {
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "total_tokens": tot_tok,
                        "cost_usd": round(cost, 6),
                    }
                if outcome == "waiting":
                    if waiting_kind in ("approval", "question"):
                        rec["waiting_kind"] = waiting_kind
                    else:
                        rec.pop("waiting_kind", None)
                    if ask_summary:
                        rec["ask_summary"] = ask_summary
                    else:
                        rec.pop("ask_summary", None)
                elif outcome in ("done", "error", "cancelled"):
                    rec.pop("waiting_kind", None)
                    rec.pop("ask_summary", None)
                    run_dir = os.path.join(run_root(root, rec), repo, kind)
                    if not os.path.isdir(os.path.join(run_dir, "lock")):
                        rec["ended"] = True
                if rec != raw_rec:
                    updated[key] = rec
                    dirty = True
        runs = prune_runs(root, updated)
        if dirty or runs != old:
            save_runs(data, runs)
        sync_status_locked(root, data, runs)


def build_launch_prompt(pname, action, repo, items, root):
    skill_ref = f"${pname}:factory"
    shown_root = display_root(root)
    if action == "build":
        title = f"Factory build · {repo}"
        task = (
            f"Run one factory build with {skill_ref}. Read that skill first and follow it as written.\n"
            f"RUN: build\n"
            f"REPO: {repo}\n"
            f"ROOT: {shown_root}\n"
        )
        return title, task
    if action == "review":
        title = f"Factory review · {repo}"
        task = (
            f"Run one factory review with {skill_ref}. Read that skill first and follow it as written.\n"
            f"RUN: review\n"
            f"REPO: {repo}\n"
            f"ROOT: {shown_root}\n"
        )
        return title, task
    if action == "ship":
        joined = ", ".join(items)
        suffix = joined if len(joined) <= 36 else f"{len(items)} items"
        title = f"Factory ship · {repo} ({suffix})"
        task = (
            f"Run one factory ship with {skill_ref}. Read that skill first and follow it as written.\n"
            f"RUN: ship\n"
            f"REPO: {repo}\n"
            f"ROOT: {shown_root}\n"
            f"ITEMS: {joined}\n\n"
            f"The owner ticked and confirmed exactly these items on the Factory board: {joined}. "
            f"Ship them and leave every other item in ready/ where it is. Skip any item that is not in ready/ now and say so.\n"
        )
        return title, task
    title = f"Factory clean · {repo}" if repo else "Factory clean"
    lines = [
        f"Run factory clean with {skill_ref}. Read that skill first and follow it as written: list what can go and delete nothing until confirmed in this chat.",
        "RUN: clean",
    ]
    if repo:
        lines.append(f"REPO: {repo}")
    lines.append(f"ROOT: {shown_root}")
    return title, "\n".join(lines) + "\n"


def launch():
    """Spawn a dedicated Console topic for a build, review, ship, or clean Canvas action."""
    payload = read_stdin_json()
    if not isinstance(payload, dict):
        sys.exit("launch expects action JSON on standard input")
    action = str(payload.get("action") or os.environ.get("MORPH_CANVAS_ACTION") or "").strip()
    if action not in LAUNCH_ACTIONS:
        sys.exit(f"unsupported factory action: {action or '(empty)'}")
    args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
    repo = str(args.get("repo") or "").strip()
    if action in RUNS and not NAME.match(repo):
        sys.exit("valid OWNER/REPO is required")
    if repo and not NAME.match(repo):
        sys.exit("invalid repository name")
    items = []
    if action == "ship":
        raw_items = args.get("items")
        if not isinstance(raw_items, list):
            sys.exit("ship requires a non-empty items list")
        items = list(dict.fromkeys(str(x).strip() for x in raw_items if ITEM_ID.match(str(x).strip())))
        if not items:
            sys.exit("ship requires at least one valid item ID")

    bin_path = (os.environ.get("MISTERMORPH_BIN") or "").strip()
    if not bin_path:
        sys.exit("MISTERMORPH_BIN is not set; launch requires the Mister Morph Console runtime")

    data = plugin_data()
    root = factory_root()
    pname = plugin_name()

    # Guard against launching a duplicate build/review/ship when a fresh local lock already exists.
    if action in RUNS:
        os.makedirs(os.path.join(data, "boards"), exist_ok=True)
        with open(os.path.join(data, "boards", ".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            runs = prune_runs(root, load_runs(data))
            run_dir = os.path.join(run_root(root, runs.get(f"{repo}:{action}")), repo, action)
            is_live, _, has_lock = lock_or_launch_state(run_dir, runs.get(f"{repo}:{action}"), time.time())
            if is_live and has_lock:
                sys.exit(f"{action} is already running for {repo}")

    title, task = build_launch_prompt(pname, action, repo, items, root)
    ok, stdout, detail = run_stdout([
        bin_path, "plugins", "topic", "create",
        "--plugin", pname,
        "--title", title,
        "--attach-plugin", pname,
        "--task", task,
    ])
    if not ok:
        last = detail.splitlines()[-1] if detail else "topic creation failed"
        sys.exit(last[:300])
    try:
        created = json.loads(stdout)
    except ValueError:
        sys.exit("Console returned invalid JSON for topic creation")
    session = clean_session_id(created.get("session_id"))
    if not session:
        topic_id = str(created.get("topic_id") or "").strip()
        if topic_id:
            session = clean_session_id(f"console:{topic_id}")
    if not session:
        sys.exit("Console topic creation returned no session_id")

    now_int = int(time.time())
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        runs = prune_runs(root, load_runs(data))
        if action in RUNS:
            runs[f"{repo}:{action}"] = {
                "items": items,
                "at": now_int,
                "launched": now_int,
                "locked": False,
                "root": root,
                "session": session,
            }
        save_runs(data, runs)
        launched_meta = {
            "action": action,
            "repo": repo,
            "items": items,
            "session": session,
            "at": now_int,
        }
        sync_status_locked(root, data, runs, force_write=True, extra_fields={"last_launched": launched_meta})


def mark(argv):
    """Record the item(s) and opaque session an active run is working on, then patch state.json."""
    if len(argv) < 2 or not NAME.match(argv[0]) or argv[1] not in RUNS:
        sys.exit("usage: canvas.py mark OWNER/REPO build|review|ship [ID...]")
    repo, kind = argv[0], argv[1]
    ids = [x.strip() for x in argv[2:] if ITEM_ID.match(x.strip())]
    data = plugin_data()
    root = factory_root()
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        runs = prune_runs(root, load_runs(data))
        prev = runs.get(f"{repo}:{kind}")
        prev_dict = prev if isinstance(prev, dict) else {}
        rec = {
            "items": list(dict.fromkeys(ids)),
            "at": int(time.time()),
            "locked": True,
            "root": root,
        }
        session = current_session(prev_dict.get("session"))
        if session:
            rec["session"] = session
        if isinstance(prev_dict.get("usage"), dict):
            rec["usage"] = prev_dict["usage"]
        runs[f"{repo}:{kind}"] = rec
        save_runs(data, runs)
        sync_status_locked(root, data, runs)


def page():
    """canvas/index.html carries its own Mister Morph visual design styles."""
    print("canvas/index.html uses Mister Morph's visual system directly (independent of board.py CSS)")


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what == "refresh":
        refresh()
    elif what == "status":
        status()
    elif what == "observe":
        observe()
    elif what == "turn-end":
        turn_end()
    elif what == "launch":
        launch()
    elif what == "mark":
        mark(sys.argv[2:])
    elif what == "page":
        page()
    else:
        sys.exit(__doc__.strip())
