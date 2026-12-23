#!/usr/bin/env python3
"""The board page of the factory's Mister Morph plugin.

    canvas.py refresh                  read every repository's board and write the page's state
    canvas.py status                   update active runs in state.json from local locks (no network)
    canvas.py observe                  bind the caller's session to a freshly touched local run
    canvas.py mark REPO RUN [ID...]    record which item(s) and session an active run works on
    canvas.py page                     copy board.py's styles into canvas/index.html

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
import signal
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
# The Console reads a state of at most 256 KB; threads are left out to stay under this.
BUDGET = 236 * 1024
RUNS = ("build", "review", "ship")
LOCK_FRESH = 600  # a run touches its lock at each step; one older than this is abandoned
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
ITEM_ID = re.compile(r"^(?:[A-Z]+\d+|\d{4})$")
BUILD_DIR = re.compile(r"^([A-Z]+\d+|\d{4})-[a-z0-9]+(?:-[a-z0-9]+)*$")
REVIEW_DIR = re.compile(r"^review-([A-Z]+\d+|\d{4})$")
# Only the board reader can opt in, via its local proxy-repos file.
GITHUB_ALL = "github.com/*"
GITHUB_PREFIX = re.compile(
    r"(?:https://github\.com(?::443)?/|git@github\.com:|ssh://git@(?:github\.com(?::22)?|ssh\.github\.com:443)/)",
    re.IGNORECASE | re.ASCII,
)
# git asks gh for the token, for this command only, as the skill's own runs do.
CREDENTIALS = ["-c", "credential.useHttpPath=true", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
MARK = ("/* board.py:CSS */", "/* end board.py:CSS */")


def plugin_data():
    data = os.environ.get("MORPH_PLUGIN_DATA") or os.environ.get("FACTORY_BOARD_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data:
        sys.exit("canvas.py: MORPH_PLUGIN_DATA is not set; this runs as the factory plugin of Mister Morph")
    return data


def factory_root():
    return os.path.expanduser(os.environ.get("FACTORY_ROOT") or "~/.factory")


def display_root(root):
    home = os.path.expanduser("~")
    return "~" + root[len(home):] if root == home or root.startswith(home + os.sep) else root


def run_root(root, rec):
    custom = isinstance(rec, dict) and str(rec.get("root") or "").strip()
    return os.path.expanduser(custom) if custom else root


def current_session():
    """The host's opaque session identifier, kept as given without inspecting its format."""
    raw = (os.environ.get("MISTERMORPH_SESSION_ID") or "").strip()
    return raw if raw and len(raw) <= 160 and not re.search(r"[\s\x00-\x1f\x7f]", raw) else ""


def run(args, timeout=60, *, proxied=False):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if proxied:
        # A board explicitly opted into a proxy must not silently bypass it.
        env["NO_PROXY"] = env["no_proxy"] = ""
    try:
        # git can leave git-remote-https running after the parent times out.
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              errors="replace", env=env, start_new_session=True) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
                return False, f"took more than {timeout}s"
    except OSError as err:
        return False, str(err)
    return proc.returncode == 0, (stdout if proc.returncode == 0 else stderr or stdout).strip()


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


def proxy_repos(data):
    """Exact OWNER/REPO entries or github.com/* for current and future GitHub boards."""
    try:
        with open(os.path.join(data, "proxy-repos"), encoding="utf-8") as f:
            rules = (line.strip() for line in f)
            return {rule.lower() for rule in rules if rule == GITHUB_ALL or NAME.fullmatch(rule)}
    except FileNotFoundError:
        return set()


def fetch_problem(output):
    """Classify errors without copying raw Git output (possibly a URL with credentials) to the page."""
    text = output.lower()
    if "couldn't find remote ref" in text:
        return "stop", f"No {board.BOARD_BRANCH} branch."
    if any(s in text for s in ("authentication failed", "could not read username", "repository not found",
                               "permission denied", "returned error: 401", "returned error: 403")):
        return "stop", "Check access to this repository."
    if any(s in text for s in ("timed out", "took more than", "timeout")):
        return "retry", "The board fetch timed out."
    if any(s in text for s in ("could not resolve", "failed to connect", "connection reset", "early eof",
                               "ssl_error_syscall", "empty reply", "unexpected disconnect", "http/2 stream",
                               "returned error: 50", "connection refused", "network is unreachable")):
        return "retry", "The connection failed."
    return "offline", "Git could not refresh the board."


def fetch(root, data, repo, rules=()):
    """Bring the plugin's clone of the board up to date. Returns (clone, problem, stale)."""
    clone = os.path.join(data, "boards", repo)
    local = run_clone(root, repo)
    github_url = f"https://github.com/{repo}.git"
    url = github_url
    if local:
        # Check opted-in remotes before insteadOf rewrites; leave other runs on their usual transport.
        source = ["config", "--get", "remote.origin.url"] if rules else ["remote", "get-url", "origin"]
        ok, out = run(["git", "-C", local, *source])
        if ok and out:
            url = out
        elif rules:
            return clone, "Could not read the run's repository URL.", ""
    match = GITHUB_PREFIX.match(url)
    proxied = repo.lower() in rules or (GITHUB_ALL in rules and match is not None)
    if proxied:
        path = url[match.end():].removesuffix("/").lower() if match else ""
        if path not in (repo.lower(), repo.lower() + ".git"):
            return clone, "The GitHub remote does not match this board.", ""
        url = github_url

    git = ["git", "-C", clone]
    if not os.path.isdir(os.path.join(clone, ".git")):
        os.makedirs(clone, exist_ok=True)
        run(["git", "init", "--quiet", clone])
        ok, _ = run([*git, "remote", "add", "origin", url])
    else:
        ok, _ = run([*git, "remote", "set-url", "origin", url])
    if not ok:
        return clone, "Could not set the board's remote.", ""
    target = f"refs/remotes/origin/{board.BOARD_BRANCH}"
    ref = f"+refs/heads/{board.BOARD_BRANCH}:{target}"
    warm, _ = run([*git, "show-ref", "--verify", "--quiet", target])
    options = []
    if proxied:
        ok, effective = run([*git, "remote", "get-url", "--all", "origin"])
        if not ok or effective != github_url:
            return clone, "Could not verify the board's GitHub HTTPS destination.", ""
        # Keep the proxy out of the clone's config, the command line and all other Git commands.
        options = ["--config-env=remote.origin.proxy=FACTORY_BOARD_PROXY"]
    cmd = [*git, *CREDENTIALS, *options, "fetch", "--quiet", "--no-tags", "origin", ref]
    if proxied and not os.environ.get("FACTORY_BOARD_PROXY", "").strip():
        problem = "The board proxy is not configured."
    else:
        for attempt in range(2):
            ok, out = run(cmd, timeout=8 if warm else 20, proxied=proxied)
            if ok:
                problem = ""
                break
            kind, problem = fetch_problem(out)
            if kind == "stop":
                return clone, problem, ""
            if kind != "retry" or attempt:
                break
            time.sleep(0.4)

    stale = ""
    if problem:
        # A run's tracking ref can be much older. It must never replace the board's origin ref.
        if warm:
            stale = problem + " Showing the last synced board."
        elif local:
            fallback = "refs/factory/offline"
            ok, _ = run([*git, "fetch", "--quiet", "--no-tags", local, f"+{target}:{fallback}"], timeout=4)
            if not ok:
                return clone, problem, ""
            target = fallback
            stale = problem + " Showing an unverified local run."
        else:
            return clone, problem, ""
    ok, _ = run([*git, "checkout", "--quiet", "--force", "--detach", target])
    if not ok:
        return clone, "Could not check the board out.", ""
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


def active_runs(root, repo, runs=None, prefix="FT", fallback_root=""):
    """Return (running_kinds, active_entries) for fresh locks under root/repo."""
    now = time.time()
    kinds, active = [], []
    runs = runs or {}
    base_root = fallback_root if fallback_root and not os.path.isdir(os.path.join(root, repo)) and os.path.isdir(os.path.join(fallback_root, repo)) else root
    for r in RUNS:
        raw_rec = runs.get(f"{repo}:{r}")
        run_dir = os.path.join(run_root(base_root, raw_rec), repo, r)
        try:
            mtime = os.stat(os.path.join(run_dir, "lock")).st_mtime
        except OSError:
            continue
        if not (-60 <= now - mtime < LOCK_FRESH):
            continue
        kinds.append(r)
        rec = raw_rec if isinstance(raw_rec, dict) and raw_rec.get("at", 0) >= mtime - LOCK_FRESH else {}
        items = [normalize_item_id(str(x), prefix) for x in rec.get("items", []) if ITEM_ID.match(str(x))]
        if not items:
            items = detect_run_items(run_dir, r, now, prefix)
        session = str(rec.get("session") or "").strip()
        since = int(rec.get("at") or mtime)
        item_entry = {"run": r, "items": items, "since": since}
        if session:
            item_entry["session"] = session
        active.append(item_entry)
    return kinds, active


def prune_runs(root, runs):
    now = time.time()
    kept = {}
    for key, val in runs.items():
        repo, sep, kind = key.partition(":")
        if not sep or kind not in RUNS or not NAME.match(repo):
            continue
        try:
            if -60 <= now - os.stat(os.path.join(run_root(root, val), repo, kind, "lock")).st_mtime < LOCK_FRESH:
                kept[key] = val
        except OSError:
            pass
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
        runs = prune_runs(root, load_runs(data))
        save_runs(data, runs)
        repos = repositories(root, data)
        rules = proxy_repos(data)
        try:
            with open(os.path.join(data, STATE), encoding="utf-8") as f:
                synced = {r["repo"]: r.get("synced", 0) for r in json.load(f)["repos"]}
        except (OSError, KeyError, ValueError, TypeError):
            synced = {}
        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = list(pool.map(lambda r: fetch(root, data, r, rules), repos))
        entries = [draw(root, r, *f, runs=runs) for r, f in zip(repos, fetched)]
        for entry in entries:
            failed = entry.get("note") or entry.get("problem")
            entry["synced"] = synced.get(entry["repo"], 0) if failed else int(time.time())
        # What waits for the owner comes first; boards that do not read go last.
        entries.sort(key=lambda e: ("problem" in e, -e.get("yours", 0), e["repo"].lower()))
        state = {"version": 1, "at": int(time.time()), "root": display_root(root), "repos": entries}
        fit(state)
        for e in entries:
            body = json.dumps([e.get("line"), e.get("details"), e.get("threads"), e.get("problem")], ensure_ascii=False)
            e["rev"] = hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]
        write_state(data, state)
    if not entries:
        print(f"No factory run folders under {state['root']}.")
    for e in entries:
        text = e.get("problem") or e.get("sum_tip") or re.sub(r"<[^>]+>", "", e["sum"])
        if e.get("note"):
            text += " — " + e["note"]
        print(f"{e['repo']}: {text}")


def sync_status_locked(root, data, runs):
    path = os.path.join(data, STATE)
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return False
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
    if changed:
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
    if sys.stdin.isatty():
        return None
    try:
        raw = sys.stdin.read(4 * 1024 * 1024)
    except OSError:
        return None
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(obj, dict):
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
                        runs[key] = rec
                        dirty = True
        if dirty:
            save_runs(data, runs)
        sync_status_locked(root, data, runs)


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
        rec = {"items": list(dict.fromkeys(ids)), "at": int(time.time()), "root": root}
        session = current_session()
        if session:
            rec["session"] = session
        runs[f"{repo}:{kind}"] = rec
        save_runs(data, runs)
        sync_status_locked(root, data, runs)


def page():
    """Keep the page's copy of the board's styles in step with board.py."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "canvas", "index.html")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    a, b = text.find(MARK[0]), text.find(MARK[1])
    if a < 0 or b < a:
        sys.exit(f"canvas.py: {path} has no {MARK[0]} … {MARK[1]} block")
    new = text[:a] + MARK[0] + board.CSS + text[b:]
    if new != text:
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)
        print("canvas/index.html: styles updated")


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else ""
    if what == "refresh":
        refresh()
    elif what == "status":
        status()
    elif what == "observe":
        observe()
    elif what == "mark":
        mark(sys.argv[2:])
    elif what == "page":
        page()
    else:
        sys.exit(__doc__.strip())
