#!/usr/bin/env python3
"""The board page of the factory's Mister Morph plugin.

    canvas.py refresh   read every repository's board and write the page's state
    canvas.py page      copy board.py's styles into canvas/index.html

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
# The Console reads a state of at most 256 KB; threads are left out to stay under this.
BUDGET = 236 * 1024
RUNS = ("build", "review", "ship")
LOCK_FRESH = 600  # a run touches its lock at each step; one older than this is abandoned
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
# git asks gh for the token, for this command only, as the skill's own runs do.
CREDENTIALS = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
MARK = ("/* board.py:CSS */", "/* end board.py:CSS */")


def run(args, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, f"took more than {timeout}s"
    except OSError as err:
        return False, str(err)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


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


def running(root, repo):
    now = time.time()
    out = []
    for r in RUNS:
        try:
            if now - os.stat(os.path.join(root, repo, r, "lock")).st_mtime < LOCK_FRESH:
                out.append(r)
        except OSError:
            pass
    return out


def draw(root, repo, clone, problem, stale):
    entry = {"repo": repo, "name": repo.split("/", 1)[1], "running": running(root, repo)}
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
    parts["name"] = entry["name"]  # the clone's own folder is not the repository's name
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


def refresh():
    data = os.environ.get("MORPH_PLUGIN_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
    if not data:
        sys.exit("canvas.py: MORPH_PLUGIN_DATA is not set; this runs as the factory plugin of Mister Morph")
    root = os.path.expanduser(os.environ.get("FACTORY_ROOT") or "~/.factory")
    os.makedirs(os.path.join(data, "boards"), exist_ok=True)
    with open(os.path.join(data, "boards", ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one refresh at a time: they share the clones
        repos = repositories(root, data)
        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = list(pool.map(lambda r: fetch(root, data, r), repos))
        entries = [draw(root, r, *f) for r, f in zip(repos, fetched)]
        # What waits for the owner comes first; boards that do not read go last.
        entries.sort(key=lambda e: ("problem" in e, -e.get("yours", 0), e["repo"].lower()))
        state = {"version": 1, "at": int(time.time()), "root": root.replace(os.path.expanduser("~"), "~", 1), "repos": entries}
        fit(state)
        for e in entries:
            body = json.dumps([e.get("line"), e.get("details"), e.get("threads"), e.get("problem")], ensure_ascii=False)
            e["rev"] = hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]
        fd, tmp = tempfile.mkstemp(dir=data, prefix=".state-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, os.path.join(data, STATE))
    if not entries:
        print(f"No factory run folders under {state['root']}.")
    for e in entries:
        text = e.get("problem") or e.get("sum_tip") or re.sub(r"<[^>]+>", "", e["sum"])
        print(f"{e['repo']}: {text}")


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
    elif what == "page":
        page()
    else:
        sys.exit(__doc__.strip())
