#!/usr/bin/env python3
"""PCAK — Proof-Carrying Agent Kernel (stdlib-only, SQLite WAL + FTS5).

Runtime root resolution:
  Home: --home / --root  ->  $PCAK_HOME  ->  ~/.config/pcak/
  DB:   --db             ->  $PCAK_DB    ->  <PCAK_HOME>/pcak.db
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile

CLI_BINARIES = ("claude", "codex", "grok", "agy")


def _disabled_cpus() -> set[str]:
    raw = os.environ.get("PCAK_DISABLED_CPUS", "")
    return {tok.strip().lower() for tok in re.split(r"[\s,]+", raw) if tok.strip()}
PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

SECRET_FILE_RE = re.compile(
    r"(^|/)\.env(\.[^/]+)?$|(^|/)\.credential$|\.(pem|key|p12)$|(^|/)credentials\.json$",
    re.I,
)
SECRET_PATTERNS = tuple(
    re.compile(p)
    for p in (
        r"sk-[A-Za-z0-9]{20,}",
        r"sk[-]ant-[A-Za-z0-9_-]{20,}",
        r"(?:gh[opsu]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})",
        r"AKIA[0-9A-Z]{16}",
        r"xai-[A-Za-z0-9]{20,}",
        r"AIza[0-9A-Za-z_-]{35}",
        r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE\s+KEY-----",
        r"Bearer\s+[A-Za-z0-9._-]{16,}",
        r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
        r"\b[a-z][a-z0-9-]+\.(?:ts\.net|internal)\b",
    )
)
PRIVATE_IP_RE = re.compile(
    r"(?<![\d.])(?:"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
    r")(?![\d.])"
)
STANDARD_SSH_HOSTS = frozenset({
    "localhost", "github.com", "ssh.github.com", "gist.github.com",
    "gitlab.com", "bitbucket.org", "codeberg.org", "sourcehut.org",
    "git.sr.ht", "sr.ht", "huggingface.co", "hf.co",
    "azure.com", "dev.azure.com", "vs-ssh.visualstudio.com", "heroku.com",
})

ZOMBIE_NULL_PID_MIN = 10
STALE_VERIFIED_WT_MIN = 60
WT_ACTIVE_MIN = 15
_WALK_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", "dist", "build", ".gradle",
    ".build", "target", "__pycache__", ".venv", "venv",
})
EPHEMERAL_DECISION_PREFIX_RE = re.compile(r"^\s*(?:task|run)(?:\s+|[:#])", re.I)
EPHEMERAL_DECISION_TMP_RE = re.compile(r"(?:^|[\s(\[`'\"=:,;])/tmp/[^\s)\]`'\",;]+", re.I)

NON_REPO_KINDS = frozenset({"ops", "http-probe", "chat"})
CHAT_ONLY_KINDS = frozenset({"chat"})
DELIVERY_BADGE_MAP = {"live": "LIVE", "local": "LOCAL READY", "report": "DONE"}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  local_path TEXT NOT NULL,
  repo_kind TEXT NOT NULL DEFAULT 'git',
  default_branch TEXT NOT NULL DEFAULT 'main',
  entry_docs TEXT NOT NULL DEFAULT '',
  rules TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused','archived')),
  git_root TEXT NOT NULL DEFAULT '',
  target_meta TEXT NOT NULL DEFAULT '{}',
  head_sha TEXT,
  branch TEXT,
  dirty_count INTEGER DEFAULT 0,
  extra_wt_count INTEGER DEFAULT 0,
  wt_dirty_count INTEGER DEFAULT 0,
  last_commit_at TEXT,
  last_commit_subject TEXT,
  snapshot_at TEXT,
  probe_state TEXT DEFAULT 'unknown'
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL REFERENCES projects(id),
  verbatim_ask TEXT NOT NULL,
  check_cmd TEXT,
  status TEXT NOT NULL CHECK(status IN ('OPEN','CLAIMED','AWAITING_APPROVAL','VERIFIED','MERGED','CANCELLED')) DEFAULT 'OPEN',
  urgency TEXT NOT NULL CHECK(urgency IN ('normal','urgent')) DEFAULT 'normal',
  triage_kind TEXT CHECK(triage_kind IN ('decision','blocker','accept')),
  cancel_reason TEXT,
  resource_tag TEXT,
  cpu TEXT,
  model TEXT,
  subagent_id TEXT,
  after_id INTEGER REFERENCES tasks(id),
  worktree_path TEXT,
  pid INTEGER,
  base_sha TEXT,
  head_sha TEXT,
  summary TEXT,
  artifact_path TEXT,
  delivery_state TEXT CHECK(delivery_state IN ('live','local','report')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_claimed_resource
  ON tasks(resource_tag) WHERE status='CLAIMED' AND resource_tag IS NOT NULL;
CREATE TABLE IF NOT EXISTS receipts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  check_cmd TEXT NOT NULL,
  exit_code INTEGER NOT NULL,
  head_sha TEXT NOT NULL,
  stdout_digest TEXT NOT NULL,
  stdout_tail TEXT NOT NULL,
  verified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL,
  summary TEXT NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sweeps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ran_at TEXT NOT NULL,
  stalled_count INTEGER NOT NULL,
  reaped_count INTEGER NOT NULL,
  orphan_wt_count INTEGER NOT NULL,
  summary_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5(verbatim_ask, content='tasks', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS tasks_ai AFTER INSERT ON tasks BEGIN
  INSERT INTO tasks_fts(rowid, verbatim_ask) VALUES (new.id, new.verbatim_ask);
END;
CREATE TRIGGER IF NOT EXISTS tasks_ad AFTER DELETE ON tasks BEGIN
  INSERT INTO tasks_fts(tasks_fts, rowid, verbatim_ask) VALUES ('delete', old.id, old.verbatim_ask);
END;
CREATE TRIGGER IF NOT EXISTS tasks_au AFTER UPDATE OF verbatim_ask ON tasks BEGIN
  INSERT INTO tasks_fts(tasks_fts, rowid, verbatim_ask) VALUES ('delete', old.id, old.verbatim_ask);
  INSERT INTO tasks_fts(rowid, verbatim_ask) VALUES (new.id, new.verbatim_ask);
END;
CREATE TABLE IF NOT EXISTS wf_runs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id      TEXT NOT NULL REFERENCES projects(id),
  name            TEXT NOT NULL,
  spec_json       TEXT NOT NULL,
  state_json      TEXT NOT NULL DEFAULT '{}',
  checkpoint_sha  TEXT,
  status          TEXT NOT NULL CHECK(status IN ('RUNNING','INTERRUPTED','COMPLETED','FAILED','CONTINUED')) DEFAULT 'RUNNING',
  interrupt_gate  TEXT,
  parent_run_id   INTEGER REFERENCES wf_runs(id),
  forked_from_seq INTEGER,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wf_steps (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id          INTEGER NOT NULL REFERENCES wf_runs(id),
  step_key        TEXT NOT NULL,
  round           INTEGER NOT NULL DEFAULT 1,
  kind            TEXT NOT NULL CHECK(kind IN ('task','fanin','shell','audit','gate')),
  status          TEXT NOT NULL CHECK(status IN ('PENDING','READY','RUNNING','PASSED','FAILED','INTERRUPTED','SKIPPED')) DEFAULT 'PENDING',
  task_id         INTEGER REFERENCES tasks(id),
  idempotency_key TEXT NOT NULL UNIQUE,
  attempt         INTEGER NOT NULL DEFAULT 0,
  max_attempts    INTEGER NOT NULL DEFAULT 3,
  error_kind      TEXT CHECK(error_kind IN ('retryable','non_retryable')),
  next_retry_at   TEXT,
  input_sha       TEXT,
  output_sha      TEXT,
  result_json     TEXT NOT NULL DEFAULT '{}',
  updated_at      TEXT NOT NULL,
  UNIQUE(run_id, step_key, round)
);
CREATE INDEX IF NOT EXISTS idx_wf_steps_run_status ON wf_steps(run_id, status, next_retry_at);
CREATE TABLE IF NOT EXISTS wf_events (
  seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id              INTEGER NOT NULL REFERENCES wf_runs(id),
  step_key            TEXT,
  round               INTEGER,
  event_type          TEXT NOT NULL,
  git_sha             TEXT,
  payload_json        TEXT NOT NULL DEFAULT '{}',
  state_snapshot_json TEXT,
  ts                  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wf_events_run_seq ON wf_events(run_id, seq);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_pcak_home() -> Path:
    env_home = os.environ.get("PCAK_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".config" / "pcak").resolve()


def resolve_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    raw_home = getattr(args, "home", None) or getattr(args, "root", None) or os.environ.get("PCAK_HOME", "").strip()
    home = Path(raw_home).expanduser().resolve() if raw_home else default_pcak_home()
    raw_db = getattr(args, "db", None) or os.environ.get("PCAK_DB", "").strip()
    db_path = Path(raw_db).expanduser().resolve() if raw_db else (home / "pcak.db")
    return home, db_path


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _extra_bin_paths() -> tuple[str, ...]:
    return (str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin")


def sanitized_env(cpu: str | None = None) -> dict[str, str]:
    strip_prefixes = tuple(
        p.strip()
        for p in os.environ.get("PCAK_STRIP_ENV_PREFIXES", "").split(",")
        if p.strip()
    )
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if strip_prefixes and any(k.startswith(pref) for pref in strip_prefixes):
            continue
        env[k] = v
    if cpu == "agy":
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL"):
            env.pop(k, None)
    if cpu == "claude":
        for k in list(env):
            if "deepseek" in k.lower() or "deepseek" in env[k].lower():
                env.pop(k, None)
    cur = env.get("PATH", "")
    cur_parts = cur.split(":") if cur else []
    extras = [p for p in _extra_bin_paths() if p not in cur_parts and os.path.isdir(p)]
    env["PATH"] = ":".join(cur_parts + extras) if cur_parts else ":".join(extras)
    return env


def err(msg: str) -> int:
    print(f"ERR {msg}", file=sys.stderr)
    return 1


def _write_text_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def is_non_repo_project(proj: sqlite3.Row | dict | None) -> bool:
    if not proj:
        return False
    return str(proj["repo_kind"] or "").strip().lower() in NON_REPO_KINDS


def git_run(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env=sanitized_env(),
    )


def git_head(repo: Path) -> str:
    res = git_run(repo, "rev-parse", "HEAD", check=False)
    return res.stdout.strip() if res.returncode == 0 else "non-git"


def detect_default_branch(repo: Path) -> str:
    if not (repo / ".git").exists():
        return "main"
    sym = git_run(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    if sym.returncode == 0 and "/" in sym.stdout.strip():
        return sym.stdout.strip().split("/", 1)[1]
    cur = git_run(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    if cur.returncode == 0:
        b = cur.stdout.strip()
        if b and b != "HEAD":
            return b
    for candidate in ("main", "master"):
        if git_run(repo, "rev-parse", "--verify", f"refs/heads/{candidate}", check=False).returncode == 0:
            return candidate
    return "main"


def git_root_for(proj: sqlite3.Row | dict) -> Path | None:
    if proj["repo_kind"] == "remote" or is_non_repo_project(proj):
        return None
    gr = (proj["git_root"] if "git_root" in proj.keys() else "") or ""
    if gr:
        p = Path(gr)
        return p if (p / ".git").exists() else None
    lp = (proj["local_path"] or "").strip()
    if not lp:
        return None
    base = Path(lp)
    if proj["repo_kind"] == "worktree-hub" and (base / "main" / ".git").exists():
        return base / "main"
    return base if (base / ".git").exists() else None


def _ensure_wt_git_exclude(groot: Path) -> Path | None:
    """Ensure '.wt/' is ignored in .git/info/exclude (never touching tracked .gitignore)."""
    res = git_run(groot, "rev-parse", "--git-common-dir", check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    common_dir = Path(res.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (groot / common_dir).resolve()
    exclude_file = common_dir / "info" / "exclude"
    try:
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8", errors="replace") if exclude_file.exists() else ""
        lines = {ln.strip() for ln in existing.splitlines()}
        if ".wt/" not in lines and ".wt" not in lines:
            prefix = "" if (not existing or existing.endswith("\n")) else "\n"
            exclude_file.write_text(existing + prefix + ".wt/\n", encoding="utf-8")
        return exclude_file
    except OSError:
        return None


def ensure_worktree(
    groot: Path,
    task_id: int,
    default_branch: str = "main",
    wt_path: Path | None = None,
) -> tuple[Path | None, str | None]:
    """Create or reuse .wt/task-<id> worktree and auto-exclude .wt/ in .git/info/exclude."""
    _ensure_wt_git_exclude(groot)
    target = wt_path or (groot / ".wt" / f"task-{task_id}")
    target.parent.mkdir(parents=True, exist_ok=True)
    branch = f"pcak/task-{task_id}"
    if not target.exists():
        res = git_run(groot, "worktree", "add", "-B", branch, str(target), default_branch, check=False)
        if res.returncode != 0:
            res = git_run(groot, "worktree", "add", "-B", branch, str(target), "HEAD", check=False)
        if res.returncode != 0:
            return None, f"worktree add failed: {res.stderr.strip()}"
    return target, None


def _is_ephemeral_task_worktree(groot: Path, task_id: int, wt_path: Path) -> bool:
    """Return True iff wt_path is strictly an ephemeral `.wt/task-<task_id>` worktree."""
    try:
        wt_res = wt_path.resolve()
        groot_res = groot.resolve()
    except OSError:
        return False
    if wt_res == groot_res:
        return False
    allowed_parents = {
        (groot_res / ".wt").resolve(),
        (groot_res.parent / ".wt").resolve(),
    }
    return wt_res.name == f"task-{task_id}" and wt_res.parent in allowed_parents


def _cleanup_worktree(groot: Path | None, task_id: int, wt_str: str | None) -> bool:
    if not groot or not wt_str:
        return False
    wt_path = Path(wt_str)
    if not wt_path.exists():
        return False
    if not _is_ephemeral_task_worktree(groot, task_id, wt_path):
        return False
    git_run(groot, "worktree", "remove", "--force", str(wt_path), check=False)
    git_run(groot, "worktree", "prune", check=False)
    git_run(groot, "branch", "-D", f"pcak/task-{task_id}", check=False)
    return True


def _assert_git_root(cwd: Path, expected_groot: Path) -> str | None:
    top = git_run(cwd, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0:
        return f"not a git repository: {cwd}"
    top_res, exp_res = Path(top.stdout.strip()).resolve(), expected_groot.resolve()
    if top_res == exp_res:
        return None
    common = git_run(cwd, "rev-parse", "--git-common-dir", check=False)
    if common.returncode == 0:
        cpath = Path(common.stdout.strip())
        cpath = (cwd / cpath).resolve() if not cpath.is_absolute() else cpath.resolve()
        if cpath == (exp_res / ".git").resolve():
            return None
    return f"git root mismatch: toplevel={top_res} expected={exp_res}"


# --- Check-Theater Guard ---

_ENV_ASSIGN_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)+")
_NAV_ONLY_RE = re.compile(r"^(?:cd|export|unset|set|true|echo|printf)\b")
_TMP_TEST_THEATER_RE = re.compile(
    r"^(?:(?:test|\[|\[\[)\s+-[a-zA-Z]+\s+['\"]?/tmp/|(?:stat|wc)\b[^;|&]*\s+['\"]?/tmp/)"
)
_BARE_LIST_SEARCH_RE = re.compile(r"^(?:(?:/[\w./-]+/)?(?:ls|rg|grep|egrep|fgrep|find))\b")


def _split_shell_segments(raw: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 1
                buf.append(raw[i])
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(raw[i + 1])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if raw[i:i + 2] in ("&&", "||"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        if ch in (";", "|"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _check_theater_reason(check_cmd: str | None, proj: sqlite3.Row | dict | None) -> str | None:
    raw = (check_cmd or "").strip()
    if not raw or is_non_repo_project(proj):
        return None
    segments = _split_shell_segments(raw)
    if not segments:
        return None
    has_theater = False
    has_real = False
    for seg in segments:
        body = _ENV_ASSIGN_RE.sub("", seg).lstrip("(! \t").strip()
        if not body:
            continue
        if _TMP_TEST_THEATER_RE.match(body) or _BARE_LIST_SEARCH_RE.match(body):
            has_theater = True
        elif _NAV_ONLY_RE.match(body):
            continue
        else:
            has_real = True
    if has_theater and not has_real:
        return (
            "check_cmd rejected (check-theater on code repo): "
            "cannot rely solely on /tmp/ file checks or bare ls/rg/grep; "
            "provide a real compiler, test, lint, or build command"
        )
    return None


# --- Process & Activity Helpers ---

def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return not isinstance(exc, ProcessLookupError)


def _kill_process_group(proc: subprocess.Popen, term_wait: float = 1.0, kill_wait: float = 0.5) -> None:
    for sig, wait_s in ((signal.SIGTERM, term_wait), (signal.SIGKILL, kill_wait)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            break
        try:
            proc.wait(timeout=wait_s)
            break
        except subprocess.TimeoutExpired:
            continue


def _age_min(iso_str: str | None, now_dt: datetime) -> float:
    if not iso_str:
        return 0.0
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return max(0.0, (now_dt - dt).total_seconds() / 60.0)
    except ValueError:
        return 0.0


def reap_dead_pids(conn: sqlite3.Connection) -> list[int]:
    reaped: list[int] = []
    ts = now_iso()
    for row in conn.execute("SELECT id, pid FROM tasks WHERE status='CLAIMED' AND pid IS NOT NULL").fetchall():
        if not pid_alive(int(row["pid"])):
            conn.execute("UPDATE tasks SET status='OPEN', pid=NULL, updated_at=? WHERE id=? AND status='CLAIMED'", (ts, row["id"]))
            reaped.append(int(row["id"]))
    if reaped:
        conn.commit()
    return reaped


def reap_missing_wt_zombies(conn: sqlite3.Connection, now_dt: datetime, zombie_min: int = ZOMBIE_NULL_PID_MIN) -> list[int]:
    reaped: list[int] = []
    ts = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT id, worktree_path, created_at, updated_at FROM tasks "
        "WHERE status='CLAIMED' AND pid IS NULL AND worktree_path IS NOT NULL AND worktree_path != ''"
    ).fetchall()
    for row in rows:
        age = _age_min(row["updated_at"] or row["created_at"], now_dt)
        wt_str = (row["worktree_path"] or "").strip()
        if age > zombie_min and wt_str and not Path(wt_str).exists():
            conn.execute(
                "UPDATE tasks SET status='OPEN', pid=NULL, worktree_path=NULL, updated_at=? "
                "WHERE id=? AND status='CLAIMED' AND pid IS NULL",
                (ts, row["id"]),
            )
            reaped.append(int(row["id"]))
    if reaped:
        conn.commit()
    return reaped


def _is_exempt_worktree(wt_path: Path) -> bool:
    return wt_path.parent.name == ".wt" and wt_path.name.startswith("preview-")


def _resolve_git_worktree_dir(wt_path: Path) -> Path | None:
    dot_git = wt_path / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            return None
        if first.lower().startswith("gitdir:"):
            raw = first.split(":", 1)[1].strip()
            gd = Path(raw)
            return gd if gd.is_absolute() else (wt_path / gd).resolve()
    return None


def _worktree_recent_activity(wt_path: Path, now_ts: float, active_min: int = WT_ACTIVE_MIN) -> bool:
    if not wt_path.exists():
        return False
    cutoff = now_ts - active_min * 60.0
    try:
        if wt_path.stat().st_mtime >= cutoff:
            return True
    except OSError:
        return False
    gitdir = _resolve_git_worktree_dir(wt_path)
    if gitdir and gitdir.is_dir():
        for rel in ("HEAD", "logs/HEAD"):
            p = gitdir / rel
            try:
                if p.exists() and p.stat().st_mtime >= cutoff:
                    return True
            except OSError:
                pass
    seen = 0
    stack: list[tuple[Path, int]] = [(wt_path, 0)]
    while stack and seen < 400:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen > 400:
                        break
                    if entry.name in _WALK_SKIP_DIRS:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime >= cutoff:
                        return True
                    if depth < 4 and entry.is_dir(follow_symlinks=False):
                        stack.append((Path(entry.path), depth + 1))
        except OSError:
            continue
    return False


# --- Secret & Private-IP Scanning ---

def _load_ssh_host_aliases(ssh_config: Path | None = None) -> tuple[str, ...]:
    cfg_path = ssh_config
    if cfg_path is None:
        env_cfg = os.environ.get("PCAK_SSH_CONFIG", "").strip()
        cfg_path = Path(env_cfg).expanduser() if env_cfg else (Path.home() / ".ssh" / "config")
    try:
        if not cfg_path.is_file():
            return ()
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ()
    aliases: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        m = re.match(r"^Host\s+(.+)$", line, re.I)
        if not m:
            continue
        for tok in m.group(1).split():
            low = tok.strip().lower()
            if not low or low.startswith("!") or "*" in low or "?" in low or len(low) < 3:
                continue
            if low in STANDARD_SSH_HOSTS:
                continue
            try:
                ipaddress.ip_address(low)
                continue
            except ValueError:
                pass
            aliases.add(low)
    return tuple(sorted(aliases))


def _compile_alias_patterns(aliases: tuple[str, ...]) -> tuple[re.Pattern, ...]:
    return tuple(re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(a) + r"(?![A-Za-z0-9_-])", re.I) for a in aliases)


def _find_private_ip(text: str) -> bool:
    for m in PRIVATE_IP_RE.finditer(text or ""):
        parts = m.group(0).split(".")
        if len(parts) == 4 and all(0 <= int(p) <= 255 for p in parts):
            return True
    return False


def _scrub_tracked_text(text: str, alias_pats: tuple[re.Pattern, ...]) -> str:
    out = " ".join(str(text or "").split())
    for pat in SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)

    def _mask_ip(m: re.Match) -> str:
        parts = m.group(0).split(".")
        return "[REDACTED]" if len(parts) == 4 and all(0 <= int(p) <= 255 for p in parts) else m.group(0)

    out = PRIVATE_IP_RE.sub(_mask_ip, out)
    for ap in alias_pats:
        out = ap.sub("[REDACTED]", out)
    return out


def scan_secrets(repo: Path, base_ref: str, head_ref: str, ssh_config: Path | None = None) -> str | None:
    alias_pats = _compile_alias_patterns(_load_ssh_host_aliases(ssh_config))
    diff_range = f"{base_ref}...{head_ref}"
    names_res = git_run(repo, "diff", "--name-only", diff_range, check=False)
    if names_res.returncode != 0:
        diff_range = f"{base_ref}..{head_ref}"
        names_res = git_run(repo, "diff", "--name-only", diff_range, check=False)
    for f in names_res.stdout.splitlines():
        if SECRET_FILE_RE.search(f.strip()):
            return f"forbidden secret file in diff: {f.strip()}"
    log_res = git_run(repo, "log", "--format=%s%n%b", f"{base_ref}..{head_ref}", check=False)
    for line in log_res.stdout.splitlines():
        if not line.strip():
            continue
        if _find_private_ip(line):
            return "private/CGNAT IP matched in commit message"
        for ap in alias_pats:
            if ap.search(line):
                return "configured SSH host alias matched in commit message"
        for pat in SECRET_PATTERNS:
            if pat.search(line):
                return f"secret pattern matched in commit message ({pat.pattern})"
    for line in git_run(repo, "diff", "-U0", diff_range, check=False).stdout.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            if _find_private_ip(line):
                return "private/CGNAT IP matched in diff"
            for ap in alias_pats:
                if ap.search(line):
                    return "configured SSH host alias matched in diff"
            for pat in SECRET_PATTERNS:
                if pat.search(line):
                    return f"secret pattern matched ({pat.pattern})"
    return None


def _sync_decisions_md(conn: sqlite3.Connection, home: Path, ssh_config: Path | None = None) -> Path:
    dec_file = home / "decisions.md"
    alias_pats = _compile_alias_patterns(_load_ssh_host_aliases(ssh_config))
    rows = conn.execute(
        "SELECT id, project_id, summary, rationale, created_at FROM decisions ORDER BY id ASC"
    ).fetchall()
    lines = [
        "# PCAK — Standing Decisions",
        "",
        "> Auto-synced from `pcak.db` (`decisions` table). Record new decisions via `pcak.py decide`.",
        "",
        "## Architectural & Operational Decisions",
        "",
    ]
    for r in rows:
        day = str(r["created_at"] or now_iso())[:10]
        proj_id = str(r["project_id"] or "ops").strip()
        summary = _scrub_tracked_text(r["summary"], alias_pats)
        rationale = _scrub_tracked_text(r["rationale"], alias_pats)
        if rationale:
            lines.append(f"- **{day} [{proj_id}] — {summary}:** {rationale} <!-- id:{int(r['id'])} -->")
        else:
            lines.append(f"- **{day} [{proj_id}] — {summary}** <!-- id:{int(r['id'])} -->")
    _write_text_atomic(dec_file, "\n".join(lines) + "\n")
    return dec_file


# --- Schema & KV Helpers ---

def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)


def _kv_get(conn: sqlite3.Connection, key: str) -> object:
    try:
        row = conn.execute("SELECT value_json FROM kv WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    try:
        return json.loads(row["value_json"])
    except json.JSONDecodeError:
        return None


def _kv_set(conn: sqlite3.Connection, key: str, value: object, ts: str | None = None) -> None:
    conn.execute(
        "INSERT INTO kv (key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
        (key, json.dumps(value), ts or now_iso()),
    )


def _import_wf():
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import pcak_wf
    return pcak_wf


def _maybe_wf_tick(
    conn: sqlite3.Connection,
    *,
    dispatch: bool = False,
    emit: bool = True,
    reaped_task_ids: set[int] | None = None,
) -> dict:
    try:
        has_running = conn.execute("SELECT 1 FROM wf_runs WHERE status='RUNNING' LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return {"ticked": 0, "runs": []}
    if not has_running:
        return {"ticked": 0, "runs": []}
    return _import_wf().wf_tick(conn, dispatch=dispatch, emit=emit, reaped_task_ids=reaped_task_ids)


# --- Project Probing & Brief ---

def _list_worktrees(groot: Path) -> list[tuple[Path, str]]:
    res = git_run(groot, "worktree", "list", "--porcelain", check=False)
    if res.returncode != 0:
        return []
    wts: list[tuple[Path, str]] = []
    cur_path: Path | None = None
    cur_branch = ""
    for line in res.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            cur_path, cur_branch = Path(line[9:].strip()), ""
        elif line.startswith("branch "):
            cur_branch = line[7:].strip().removeprefix("refs/heads/")
        elif line == "detached":
            cur_branch = "(detached)"
        elif not line.strip() and cur_path is not None:
            wts.append((cur_path, cur_branch or "(unknown)"))
            cur_path, cur_branch = None, ""
    return wts


def _probe_project(conn: sqlite3.Connection, proj_id: str) -> dict | None:
    ensure_schema(conn)
    proj = conn.execute("SELECT * FROM projects WHERE id=?", (proj_id,)).fetchone()
    if not proj:
        return None
    ts = now_iso()
    head_sha = branch = last_commit_at = last_commit_subject = None
    dirty_count = extra_wt_count = wt_dirty_count = 0
    extra_wts: list[tuple[Path, str]] = []
    if proj["repo_kind"] == "remote":
        probe_state = "remote"
    elif is_non_repo_project(proj):
        probe_state = "ok"
    else:
        gr_str = (proj["git_root"] if "git_root" in proj.keys() else "") or ""
        target_dir = Path(gr_str) if gr_str else (Path(proj["local_path"]) if proj["local_path"] else None)
        if not target_dir or not target_dir.exists():
            probe_state = "absent"
        else:
            groot = git_root_for(proj)
            if not groot:
                probe_state = "ok"
            else:
                hres = git_run(groot, "rev-parse", "HEAD", check=False)
                if hres.returncode != 0:
                    probe_state = "error"
                else:
                    probe_state = "ok"
                    head_sha = hres.stdout.strip()
                    bres = git_run(groot, "rev-parse", "--abbrev-ref", "HEAD", check=False)
                    b_raw = bres.stdout.strip() if bres.returncode == 0 else ""
                    branch = "(detached)" if b_raw == "HEAD" else (b_raw or None)
                    dlines = [
                        ln for ln in git_run(groot, "status", "--porcelain", check=False).stdout.splitlines()
                        if ln.strip()
                        and ln[3:].rstrip("/") != ".wt"
                        and not ln[3:].startswith(".wt/")
                    ]
                    dirty_count = len(dlines)
                    groot_res = groot.resolve()
                    for wt_p, wt_b in _list_worktrees(groot):
                        if wt_p.resolve() != groot_res:
                            extra_wts.append((wt_p, wt_b))
                            if wt_p.exists():
                                wd = [
                                    ln for ln in git_run(wt_p, "--no-optional-locks", "status", "--porcelain", check=False).stdout.splitlines()
                                    if ln.strip()
                                ]
                                wt_dirty_count += len(wd)
                    extra_wt_count = len(extra_wts)
                    lres = git_run(groot, "log", "-1", "--format=%cI%x00%s", check=False)
                    if lres.returncode == 0 and "\x00" in lres.stdout:
                        c_at, c_subj = lres.stdout.strip().split("\x00", 1)
                        last_commit_at, last_commit_subject = c_at.strip(), c_subj.strip()[:120]
    conn.execute(
        "UPDATE projects SET head_sha=?, branch=?, dirty_count=?, extra_wt_count=?, wt_dirty_count=?, "
        "last_commit_at=?, last_commit_subject=?, snapshot_at=?, probe_state=? WHERE id=?",
        (head_sha, branch, dirty_count, extra_wt_count, wt_dirty_count, last_commit_at, last_commit_subject, ts, probe_state, proj_id),
    )
    conn.commit()
    return {
        "project_id": proj_id,
        "head_sha": head_sha,
        "branch": branch,
        "dirty_count": dirty_count,
        "extra_wt_count": extra_wt_count,
        "wt_dirty_count": wt_dirty_count,
        "last_commit_at": last_commit_at,
        "last_commit_subject": last_commit_subject,
        "snapshot_at": ts,
        "probe_state": probe_state,
        "extra_worktrees": extra_wts,
    }


def _build_brief(conn: sqlite3.Connection, proj_id: str, live: bool = True) -> dict | None:
    ensure_schema(conn)
    if live:
        _probe_project(conn, proj_id)
    proj = conn.execute("SELECT * FROM projects WHERE id=?", (proj_id,)).fetchone()
    if not proj:
        return None
    open_tasks = [
        dict(r) for r in conn.execute(
            "SELECT id, status, urgency, triage_kind, verbatim_ask, check_cmd, worktree_path, updated_at "
            "FROM tasks WHERE project_id=? AND status IN ('OPEN','CLAIMED','AWAITING_APPROVAL') ORDER BY id ASC",
            (proj_id,),
        ).fetchall()
    ]
    decisions = [
        dict(r) for r in conn.execute(
            "SELECT id, summary, rationale, created_at FROM decisions WHERE project_id=? ORDER BY id DESC LIMIT 10",
            (proj_id,),
        ).fetchall()
    ]
    try:
        tmeta = json.loads(proj["target_meta"] or "{}")
    except json.JSONDecodeError:
        tmeta = {}
    groot = git_root_for(proj)
    return {
        "id": proj["id"],
        "status": proj["status"],
        "repo_kind": proj["repo_kind"],
        "local_path": proj["local_path"],
        "git_root": str(groot) if groot else (proj["git_root"] or ""),
        "default_branch": proj["default_branch"],
        "branch": proj["branch"] or proj["default_branch"],
        "entry_docs": [d.strip() for d in (proj["entry_docs"] or "").split(",") if d.strip()],
        "rules": proj["rules"],
        "target_meta": tmeta,
        "head_sha": proj["head_sha"],
        "dirty_count": int(proj["dirty_count"] or 0),
        "extra_wt_count": int(proj["extra_wt_count"] or 0),
        "wt_dirty_count": int(proj["wt_dirty_count"] or 0),
        "probe_state": proj["probe_state"],
        "snapshot_at": proj["snapshot_at"],
        "open_tasks": open_tasks,
        "decisions": decisions,
    }


def _format_brief(b: dict) -> str:
    lines = [
        f"Project: {b['id']} ({b['status']}, {b['repo_kind']}, probe={b['probe_state']})",
        f"Path: {b['local_path'] or '(non-repo)'}" + (f" | Git root: {b['git_root']}" if b["git_root"] else ""),
        f"Branch: {b['branch']} (default={b['default_branch']}) | HEAD: {(b['head_sha'] or 'n/a')[:12]} | "
        f"dirty={b['dirty_count']} extra_wt={b['extra_wt_count']} wt_dirty={b['wt_dirty_count']}",
    ]
    if b["entry_docs"]:
        lines.append("Entry docs: " + ", ".join(b["entry_docs"]))
    if b["rules"]:
        lines.append(f"Rules: {b['rules']}")
    if b["target_meta"]:
        lines.append("Target meta: " + json.dumps(b["target_meta"], sort_keys=True))
    if b["open_tasks"]:
        lines.append(
            f"Open tasks ({len(b['open_tasks'])}): "
            + "; ".join(f"#{t['id']}[{t['status']}] {t['verbatim_ask'][:60]}" for t in b["open_tasks"][:8])
        )
    if b["decisions"]:
        lines.append("Decisions: " + "; ".join(f"{d['summary']}" for d in b["decisions"][:5]))
    return "\n".join(lines)


# --- Commands ---

def cmd_init(args: argparse.Namespace) -> int:
    home, db_path = resolve_paths(args)
    home.mkdir(parents=True, exist_ok=True)
    proj_file = home / "projects.json"
    if not proj_file.exists():
        default_projects = {
            "version": 1,
            "projects": {
                "ops": {
                    "layout": "ops",
                    "status": "active",
                }
            },
        }
        _write_text_atomic(proj_file, json.dumps(default_projects, indent=2) + "\n")

    with closing(connect(db_path)) as conn:
        ensure_schema(conn)
        seeded_proj = 0
        seeded_dec = 0
        proj_cfg = json.loads(proj_file.read_text(encoding="utf-8")).get("projects", {})
        for pid, cfg in proj_cfg.items():
            is_remote = bool(cfg.get("host") and not cfg.get("local_path"))
            lp = cfg.get("local_path") or cfg.get("remote_path") or ""
            rk = "remote" if is_remote else (cfg.get("layout") or "git")
            groot_cfg = cfg.get("git_root") or ""
            tmeta = json.dumps(
                {k: cfg[k] for k in ("host", "remote_hosts", "port", "worktree_script") if cfg.get(k) is not None},
                sort_keys=True,
            )
            cfg_status = cfg.get("status")
            if cfg_status in ("active", "paused", "archived"):
                default_status = cfg_status
            elif is_remote or (rk not in NON_REPO_KINDS and lp and not Path(lp).exists()):
                default_status = "paused"
            else:
                default_status = "active"
            conn.execute(
                "INSERT INTO projects (id, local_path, repo_kind, default_branch, entry_docs, rules, status, git_root, target_meta) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET local_path=excluded.local_path, repo_kind=excluded.repo_kind, "
                "default_branch=excluded.default_branch, entry_docs=excluded.entry_docs, rules=excluded.rules, "
                "git_root=excluded.git_root, target_meta=excluded.target_meta",
                (
                    pid,
                    lp,
                    rk,
                    cfg.get("default_branch", "main"),
                    ", ".join(cfg.get("entry_docs", [])),
                    cfg.get("critical_rule") or cfg.get("rules") or "",
                    default_status,
                    groot_cfg,
                    tmeta,
                ),
            )
            seeded_proj += 1
        if proj_cfg:
            placeholders = ",".join("?" for _ in proj_cfg)
            conn.execute(
                f"UPDATE projects SET status='archived' WHERE id NOT IN ({placeholders}) AND status != 'archived'",
                tuple(proj_cfg.keys()),
            )

        dec_file = home / "decisions.md"
        if dec_file.exists():
            id_comment_re = re.compile(r"\s*<!--\s*id:(\d+)\s*-->\s*$")
            pat = re.compile(r"^- \*\*(?:(\d{4}-\d{2}-\d{2})\s+(?:\[([A-Za-z0-9._-]+)\]\s+)?[—-]\s+)?(.+?)(?::\*\*\s*(.*)|\*\*)$")
            for raw_line in dec_file.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                dm = id_comment_re.search(line)
                dec_id = int(dm.group(1)) if dm else None
                if dm:
                    line = line[:dm.start()].strip()
                m = pat.match(line)
                if not m:
                    continue
                if dec_id is not None and conn.execute("SELECT 1 FROM decisions WHERE id=?", (dec_id,)).fetchone():
                    continue
                proj_id = (m.group(2) or "ops").strip()
                summary = m.group(3).strip()
                rationale = (m.group(4) or "").strip()
                if not conn.execute("SELECT 1 FROM decisions WHERE project_id=? AND summary=?", (proj_id, summary)).fetchone():
                    created = f"{m.group(1)}T00:00:00Z" if m.group(1) else now_iso()
                    conn.execute(
                        "INSERT INTO decisions (project_id, summary, rationale, created_at) VALUES (?, ?, ?, ?)",
                        (proj_id, summary, rationale, created),
                    )
                    seeded_dec += 1
        else:
            _sync_decisions_md(conn, home)
        conn.commit()
    print(f"OK init home={home} db={db_path} projects={seeded_proj} new_decisions={seeded_dec}")
    return 0


def cmd_project(args: argparse.Namespace) -> int:
    home, db_path = resolve_paths(args)
    with closing(connect(db_path)) as conn:
        ensure_schema(conn)
        act = args.project_cmd
        if act in ("activate", "pause", "archive"):
            new_st = {"activate": "active", "pause": "paused", "archive": "archived"}[act]
            cur = conn.execute("UPDATE projects SET status=? WHERE id=?", (new_st, args.id))
            if not cur.rowcount:
                return err(f"unknown project: {args.id}")
            conn.commit()
            proj_file = home / "projects.json"
            if proj_file.exists():
                try:
                    pdata = json.loads(proj_file.read_text(encoding="utf-8"))
                    if isinstance(pdata.get("projects"), dict) and args.id in pdata["projects"]:
                        pdata["projects"][args.id]["status"] = new_st
                        _write_text_atomic(proj_file, json.dumps(pdata, indent=2) + "\n")
                except (OSError, json.JSONDecodeError):
                    pass
            if new_st == "active":
                _probe_project(conn, args.id)
            print(f"OK project {args.id} -> {new_st}")
            return 0

        if act == "add":
            pid = (args.id or "").strip()
            if not PROJECT_ID_RE.match(pid):
                return err(f"invalid project id '{pid}' (must match ^[a-z0-9][a-z0-9._-]{{0,63}}$)")
            kind = args.kind
            raw_path = (args.path or "").strip()
            if kind != "ops" and not raw_path:
                return err(f"project add requires <path> for --kind {kind}")
            path_str = str(Path(raw_path).expanduser().resolve()) if (raw_path and kind not in ("remote", "ops")) else raw_path
            groot_val = args.git_root or (str(Path(path_str) / "main") if kind == "worktree-hub" else "")
            if args.branch:
                branch = args.branch.strip()
            elif kind in ("git", "worktree-hub") and path_str:
                detect_dir = Path(groot_val) if groot_val else Path(path_str)
                branch = detect_default_branch(detect_dir)
            else:
                branch = "main"
            entry_docs = [d.strip() for d in (args.entry_docs or "").split(",") if d.strip()]
            proj_file = home / "projects.json"
            pdata = json.loads(proj_file.read_text(encoding="utf-8")) if proj_file.exists() else {"version": 1, "projects": {}}
            entry: dict[str, object] = {"layout": kind}
            if kind == "remote":
                entry["remote_path"] = path_str
            elif path_str:
                entry["local_path"] = path_str
            if branch and branch != "main":
                entry["default_branch"] = branch
            if groot_val:
                entry["git_root"] = groot_val
            if entry_docs:
                entry["entry_docs"] = entry_docs
            if args.rules:
                entry["rules"] = args.rules
            st = "active" if (kind == "ops" or (kind != "remote" and path_str and Path(path_str).exists())) else "paused"
            entry["status"] = st
            pdata.setdefault("version", 1)
            pdata.setdefault("projects", {})[pid] = entry
            _write_text_atomic(proj_file, json.dumps(pdata, indent=2) + "\n")
            conn.execute(
                "INSERT INTO projects (id, local_path, repo_kind, default_branch, entry_docs, rules, status, git_root, target_meta) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '{}') "
                "ON CONFLICT(id) DO UPDATE SET local_path=excluded.local_path, repo_kind=excluded.repo_kind, "
                "default_branch=excluded.default_branch, entry_docs=excluded.entry_docs, rules=excluded.rules, "
                "status=excluded.status, git_root=excluded.git_root",
                (pid, path_str, kind, branch, ", ".join(entry_docs), args.rules or "", st, groot_val),
            )
            conn.commit()
            _probe_project(conn, pid)
            print(f"OK project added {pid} ({kind}, {st}, branch={branch})")
            return 0

        if act == "remove":
            pid = (args.id or "").strip()
            proj = conn.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
            if not proj:
                return err(f"unknown project: {pid}")
            active_tasks = conn.execute(
                "SELECT id, worktree_path FROM tasks WHERE project_id=? AND status IN ('OPEN','CLAIMED','AWAITING_APPROVAL','VERIFIED')",
                (pid,),
            ).fetchall()
            active_wfs = conn.execute(
                "SELECT id FROM wf_runs WHERE project_id=? AND status IN ('RUNNING','INTERRUPTED')",
                (pid,),
            ).fetchall()
            if (active_tasks or active_wfs) and not getattr(args, "force", False):
                return err(
                    f"project '{pid}' has {len(active_tasks)} active task(s) and {len(active_wfs)} active workflow(s); "
                    "pass --force to cancel and remove"
                )
            ts = now_iso()
            if active_tasks:
                groot = git_root_for(proj)
                for t in active_tasks:
                    _cleanup_worktree(groot, int(t["id"]), t["worktree_path"])
                conn.execute(
                    "UPDATE tasks SET status='CANCELLED', pid=NULL, cancel_reason='project removed', updated_at=? "
                    "WHERE project_id=? AND status IN ('OPEN','CLAIMED','AWAITING_APPROVAL','VERIFIED')",
                    (ts, pid),
                )
            if active_wfs:
                conn.execute(
                    "UPDATE wf_runs SET status='FAILED', interrupt_gate=NULL, updated_at=? "
                    "WHERE project_id=? AND status IN ('RUNNING','INTERRUPTED')",
                    (ts, pid),
                )
            proj_file = home / "projects.json"
            if proj_file.exists():
                try:
                    pdata = json.loads(proj_file.read_text(encoding="utf-8"))
                    if isinstance(pdata.get("projects"), dict) and pid in pdata["projects"]:
                        del pdata["projects"][pid]
                        _write_text_atomic(proj_file, json.dumps(pdata, indent=2) + "\n")
                except (OSError, json.JSONDecodeError):
                    pass
            has_history = (
                conn.execute("SELECT 1 FROM tasks WHERE project_id=? LIMIT 1", (pid,)).fetchone() is not None
                or conn.execute("SELECT 1 FROM wf_runs WHERE project_id=? LIMIT 1", (pid,)).fetchone() is not None
            )
            if has_history:
                conn.execute("UPDATE projects SET status='archived' WHERE id=?", (pid,))
                outcome = "archived"
            else:
                conn.execute("DELETE FROM projects WHERE id=?", (pid,))
                outcome = "deleted"
            conn.commit()
            print(f"OK project removed {pid} ({outcome})")
            return 0

        if act == "status":
            pr = _probe_project(conn, args.id)
            if not pr:
                return err(f"unknown project: {args.id}")
            proj = dict(conn.execute("SELECT * FROM projects WHERE id=?", (args.id,)).fetchone())
            tasks = [
                dict(r) for r in conn.execute(
                    "SELECT id, status, urgency, triage_kind, verbatim_ask, updated_at FROM tasks "
                    "WHERE project_id=? AND status IN ('OPEN','CLAIMED','AWAITING_APPROVAL') ORDER BY id ASC",
                    (args.id,),
                ).fetchall()
            ]
            receipts = [
                dict(r) for r in conn.execute(
                    "SELECT r.id, r.task_id, r.exit_code, r.head_sha, r.verified_at, t.verbatim_ask "
                    "FROM receipts r JOIN tasks t ON t.id = r.task_id WHERE t.project_id=? ORDER BY r.id DESC LIMIT 5",
                    (args.id,),
                ).fetchall()
            ]
            decisions = [
                dict(r) for r in conn.execute(
                    "SELECT id, summary, rationale, created_at FROM decisions WHERE project_id=? ORDER BY id DESC LIMIT 5",
                    (args.id,),
                ).fetchall()
            ]
            payload = {"project": proj, "tasks": tasks, "receipts": receipts, "decisions": decisions}
            if args.json:
                print(json.dumps(payload, indent=2))
                return 0
            lines = [
                f"{proj['id']} [{proj['status']}] kind={proj['repo_kind']} probe={proj['probe_state']}",
                f"  branch={proj['branch'] or proj['default_branch']} HEAD={(proj['head_sha'] or 'n/a')[:12]} "
                f"dirty={proj['dirty_count']} extra_wt={proj['extra_wt_count']} wt_dirty={proj['wt_dirty_count']}",
            ]
            if proj.get("last_commit_subject"):
                lines.append(f"  last_commit: {proj['last_commit_at']} — {proj['last_commit_subject']}")
            lines.append(f"  tasks={len(tasks)} receipts={len(receipts)} decisions={len(decisions)}")
            for t in tasks[:8]:
                lines.append(f"    task #{t['id']} [{t['status']}] {t['verbatim_ask'][:80]}")
            for r in receipts[:5]:
                lines.append(f"    receipt #{r['id']} task=#{r['task_id']} exit={r['exit_code']} sha={(r['head_sha'] or '')[:8]}")
            for d in decisions[:5]:
                lines.append(f"    decision #{d['id']}: {d['summary']}")
            print("\n".join(lines))
            return 0

        # list
        clauses = [] if args.all else ["status != 'archived'"]
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT id, status, repo_kind, branch, default_branch, dirty_count, extra_wt_count, wt_dirty_count, probe_state "
            f"FROM projects {where} ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, id ASC"
        ).fetchall()
        if args.json:
            print(json.dumps([dict(r) for r in rows], indent=2))
            return 0
        for r in rows:
            br = r["branch"] or r["default_branch"]
            print(
                f"{r['id']:26} [{r['status']:8}] {r['repo_kind']:12} {br:14} "
                f"dirty={r['dirty_count']} wt={r['extra_wt_count']}({r['wt_dirty_count']}) probe={r['probe_state']}"
            )
        return 0


def cmd_brief(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        brief = _build_brief(conn, args.id, live=True)
    if not brief:
        return err(f"unknown project: {args.id}")
    if args.json:
        print(json.dumps(brief, indent=2))
    else:
        print(_format_brief(brief))
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        proj = conn.execute("SELECT status, repo_kind FROM projects WHERE id=?", (args.project,)).fetchone()
        if not proj:
            return err(f"unknown project: {args.project}")
        if proj["status"] == "archived":
            return err(f"project {args.project} is archived")
        if str(proj["repo_kind"] or "").strip().lower() in CHAT_ONLY_KINDS:
            return err(f"project '{args.project}' is conversational only (layout=chat) — do not log PCAK tasks")
        if theater_err := _check_theater_reason(args.check, proj):
            return err(theater_err)
        after_id = getattr(args, "after", None)
        if after_id is not None:
            if not conn.execute("SELECT id FROM tasks WHERE id=?", (after_id,)).fetchone():
                return err(f"after_id task #{after_id} not found")
        ts = now_iso()
        cur = conn.execute(
            "INSERT INTO tasks (project_id, verbatim_ask, check_cmd, status, urgency, triage_kind, resource_tag, after_id, created_at, updated_at) "
            "VALUES (?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?)",
            (
                args.project,
                args.ask,
                args.check,
                "urgent" if args.urgent else "normal",
                getattr(args, "kind", None),
                args.resource,
                after_id,
                ts,
                ts,
            ),
        )
        conn.commit()
        print(f"#{cur.lastrowid}")
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        reaped = reap_dead_pids(conn)
        _maybe_wf_tick(conn, emit=not args.json, reaped_task_ids=set(reaped))
        clauses = [] if args.all else ["status NOT IN ('MERGED', 'CANCELLED')"]
        params: list[object] = []
        if args.project:
            clauses.append("project_id = ?")
            params.append(args.project)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM tasks {where} ORDER BY CASE urgency WHEN 'urgent' THEN 0 ELSE 1 END, id ASC",
            params,
        ).fetchall()
        wf_lines = [] if args.json else _import_wf().format_inbox_workflows(conn, args.project)
    if args.json:
        print(json.dumps([dict(r) for r in rows], indent=2))
        return 0
    if not rows and not wf_lines:
        print("(inbox empty)")
        return 0
    for r in rows:
        urg = "[URGENT] " if r["urgency"] == "urgent" else ""
        res = f" @{r['resource_tag']}" if r["resource_tag"] else ""
        sub_id = (r["subagent_id"] if "subagent_id" in r.keys() else None) or ""
        sub_txt = f" subagent={sub_id}" if sub_id else ""
        print(f"#{r['id']} [{r['status']}] {urg}{r['project_id']}{res}{sub_txt}: {r['verbatim_ask']}")
    for wl in wf_lines:
        print(wl)
    return 0


def _atomic_claim(
    conn: sqlite3.Connection,
    task_id: int,
    cpu: str | None,
    pid: int | None,
    wt: str | None,
    subagent_id: str | None = None,
) -> tuple[bool, str]:
    ensure_schema(conn)
    reap_dead_pids(conn)
    row = conn.execute(
        "SELECT t.id, t.status, t.resource_tag, t.project_id, p.status AS project_status, "
        "p.repo_kind AS repo_kind, p.local_path AS local_path, p.git_root AS git_root "
        "FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id=?",
        (task_id,),
    ).fetchone()
    if not row:
        return False, f"task #{task_id} not found"
    if row["project_status"] == "archived":
        return False, f"project {row['project_id']} is archived"
    if wt and is_non_repo_project(row):
        return False, f"non-repo project '{row['project_id']}' must not use a git worktree"
    if row["status"] != "OPEN":
        return False, f"task #{task_id} is {row['status']} (expected OPEN)"
    clean_sub = (subagent_id or "").strip() or None
    try:
        cur = conn.execute(
            "UPDATE tasks SET status='CLAIMED', cpu=COALESCE(?, cpu), pid=COALESCE(?, pid), "
            "worktree_path=COALESCE(?, worktree_path), subagent_id=COALESCE(?, subagent_id), "
            "updated_at=? WHERE id=? AND status='OPEN'",
            (cpu, pid, wt, clean_sub, now_iso(), task_id),
        )
        conn.commit()
        if cur.rowcount:
            if wt and ".wt" in Path(wt).parts:
                groot = git_root_for(row)
                if groot:
                    _ensure_wt_git_exclude(groot)
            return True, "ok"
        return False, f"task #{task_id} claim race lost"
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, f"resource_tag '{row['resource_tag']}' is already CLAIMED"


def cmd_claim(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ok, msg = _atomic_claim(conn, args.id, args.cpu, args.pid, args.worktree, getattr(args, "subagent", None))
    if not ok:
        return err(msg)
    print(f"OK claimed #{args.id}")
    return 0


def build_run_cmd(
    cpu: str | None,
    prompt: str,
    *,
    role: str | None = None,
    model: str | None = None,
    cmd_template: str | None = None,
) -> list[str]:
    if cmd_template:
        raw_tokens = shlex.split(cmd_template)
        if not raw_tokens:
            raise ValueError("empty --cmd template")
        if "{prompt}" in raw_tokens[0]:
            raise ValueError("custom --cmd executable cannot contain {prompt}")
        return [t.replace("{prompt}", prompt) if i > 0 else t for i, t in enumerate(raw_tokens)]
    m = (model or "").strip() or None
    r = (role or "").strip() or None
    if cpu == "claude":
        return ["claude"] + (["--model", m] if m else []) + (["--agent", r] if r else []) + ["-p", prompt]
    if cpu == "codex":
        return ["codex", "exec"] + (["-m", m] if m else []) + [prompt]
    if cpu == "grok":
        return ["grok", "-p", "--always-approve"] + (["--model", m] if m else []) + (["--agent", r] if r else []) + [prompt]
    if cpu == "agy":
        return ["agy", "agent", "-p", prompt]
    raise ValueError(f"unsupported cpu: {cpu!r}")


def _format_cmd_preview(cmd: list[str], prompt_max: int = 80) -> str:
    preview: list[str] = []
    for arg in cmd:
        if len(arg) > prompt_max:
            preview.append(arg[:prompt_max] + "...")
        else:
            preview.append(arg)
    return shlex.join(preview)


def _effective_launch_path(path_str: str, cwd: Path | str | None) -> str:
    cwd_path = Path(cwd) if cwd else Path.cwd()
    if not path_str:
        return str(cwd_path)
    parts: list[str] = []
    for entry in path_str.split(":"):
        if not entry:
            parts.append(str(cwd_path))
        elif not Path(entry).is_absolute():
            parts.append(str((cwd_path / entry).resolve()))
        else:
            parts.append(entry)
    return ":".join(parts)


def _disabled_cmd_match(
    cmd_parts: list[str],
    disabled: set[str],
    path_str: str = "",
    cwd: Path | str | None = None,
) -> str | None:
    if not cmd_parts or not disabled:
        return None
    cwd_path = Path(cwd) if cwd else Path.cwd()
    effective_path = _effective_launch_path(path_str, cwd_path)
    disabled_targets: set[Path] = set()
    disabled_stats: list[os.stat_result] = []
    for d in disabled:
        found_paths: list[str] = []
        if effective_path:
            if w := shutil.which(d, path=effective_path):
                found_paths.append(w)
            for entry in effective_path.split(os.pathsep):
                cand = Path(entry or str(cwd_path)) / d
                try:
                    if cand.is_file() and os.access(cand, os.X_OK):
                        found_paths.append(str(cand))
                except OSError:
                    pass
        for resolved_d in found_paths:
            try:
                rp = Path(resolved_d).resolve()
                disabled_targets.add(rp)
                disabled_stats.append(rp.stat())
            except OSError:
                pass
    for tok in cmd_parts:
        if not tok:
            continue
        exe = tok
        candidates: list[str] = [exe]
        if not Path(exe).is_absolute():
            try:
                rel = cwd_path / exe
                if rel.exists():
                    candidates.append(str(rel))
                    candidates.append(str(rel.resolve()))
            except OSError:
                pass
        resolved = shutil.which(exe, path=effective_path) if effective_path else None
        if resolved:
            candidates.append(resolved)
            try:
                candidates.append(str(Path(resolved).resolve()))
            except OSError:
                pass
        else:
            try:
                candidates.append(str(Path(exe).resolve()))
            except OSError:
                pass
        for cand in candidates:
            base = Path(cand).name.lower()
            if base.endswith(".exe"):
                base = base[:-4]
            if base in disabled:
                return base
            try:
                cp = Path(cand).resolve()
                if cp in disabled_targets:
                    return base
                if disabled_stats:
                    cst = cp.stat()
                    if any(os.path.samestat(cst, dst) for dst in disabled_stats):
                        return base
            except OSError:
                pass
    return None


def cmd_run(args: argparse.Namespace) -> int:
    cpu = getattr(args, "cpu", None)
    cmd_template = (getattr(args, "cmd_template", None) or "").strip() or None
    if not cpu and not cmd_template:
        return err("specify --cpu <claude|codex|grok|agy> or --cmd \"<template>\"")
    disabled = _disabled_cpus()
    if cpu and cpu.lower() in disabled:
        return err(f"cpu '{cpu}' is disabled via PCAK_DISABLED_CPUS")
    model = (getattr(args, "model", None) or "").strip() or None
    cpu_label = cpu or "custom"
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        if proj["status"] == "archived":
            return err(f"project {proj['id']} is archived")
        groot = git_root_for(proj)
        wt_path = (groot / ".wt" / f"task-{args.id}") if groot else None
        launch_cwd = wt_path or groot or proj["local_path"] or Path.home()
        if cmd_template:
            raw_tokens = shlex.split(cmd_template)
            if not raw_tokens or "{prompt}" in raw_tokens[0]:
                return err("invalid --cmd template: executable cannot be empty or {prompt}")
            if disabled and any("{prompt}" in t and t != "{prompt}" for t in raw_tokens):
                return err("invalid --cmd template: {prompt} must be a standalone argument when PCAK_DISABLED_CPUS is set")
            check_tokens = [t for t in raw_tokens if t != "{prompt}"]
            if blocked := _disabled_cmd_match(check_tokens, disabled, sanitized_env(cpu).get("PATH", ""), cwd=launch_cwd):
                return err(f"command '{blocked}' is disabled via PCAK_DISABLED_CPUS")
        if getattr(args, "dry_run", False):
            brief = _build_brief(conn, proj["id"], live=False)
            brief_txt = _format_brief(brief) if brief else ""
            prompt = f"Task #{args.id} ({proj['id']}): {task['verbatim_ask']}" + (f"\n\n{brief_txt}" if brief_txt else "")
            run_cmd = build_run_cmd(cpu, prompt, role=args.role, model=model, cmd_template=cmd_template)
            cwd_str = str(launch_cwd)
            print(f"DRY-RUN task=#{args.id} project={proj['id']} cpu={cpu_label} model={model or 'default'}")
            print(f"Cwd: {cwd_str}")
            print(f"Cmd: {_format_cmd_preview(run_cmd)}")
            return 0
        base_sha = git_head(groot) if groot else None
        ok, msg = _atomic_claim(conn, args.id, cpu_label, os.getpid(), str(wt_path) if wt_path else None)
        if not ok:
            return err(msg)
        if model:
            conn.execute("UPDATE tasks SET model=?, updated_at=? WHERE id=?", (model, now_iso(), args.id))
            conn.commit()
        if groot and wt_path:
            _, wt_err = ensure_worktree(groot, args.id, proj["default_branch"], wt_path=wt_path)
            if wt_err:
                conn.execute("UPDATE tasks SET status='OPEN', pid=NULL, worktree_path=NULL, updated_at=? WHERE id=?", (now_iso(), args.id))
                conn.commit()
                return err(wt_err)
            conn.execute("UPDATE tasks SET base_sha=?, updated_at=? WHERE id=?", (base_sha, now_iso(), args.id))
            conn.commit()
        brief = _build_brief(conn, proj["id"], live=True)
        brief_txt = _format_brief(brief) if brief else ""
        prompt = f"Task #{args.id} ({proj['id']}): {task['verbatim_ask']}" + (f"\n\n{brief_txt}" if brief_txt else "")
        run_cmd = build_run_cmd(cpu, prompt, role=args.role, model=model, cmd_template=cmd_template)
        run_env = sanitized_env(cpu)
        if cmd_template:
            raw_tokens = shlex.split(cmd_template)
            check_parts = [tok for tok, raw in zip(run_cmd, raw_tokens) if raw != "{prompt}"]
        else:
            check_parts = run_cmd[:1]
        if blocked := _disabled_cmd_match(check_parts, disabled, run_env.get("PATH", ""), cwd=launch_cwd):
            conn.execute("UPDATE tasks SET status='OPEN', pid=NULL, worktree_path=NULL, updated_at=? WHERE id=?", (now_iso(), args.id))
            conn.commit()
            return err(f"command '{blocked}' is disabled via PCAK_DISABLED_CPUS")
        try:
            proc = subprocess.Popen(
                run_cmd,
                cwd=str(launch_cwd),
                env=run_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            conn.execute("UPDATE tasks SET status='OPEN', pid=NULL, worktree_path=NULL, updated_at=? WHERE id=?", (now_iso(), args.id))
            conn.commit()
            return err(f"launch failed: {exc}")
        conn.execute("UPDATE tasks SET pid=?, model=?, updated_at=? WHERE id=?", (proc.pid, model, now_iso(), args.id))
        conn.commit()
        try:
            out, _ = proc.communicate(timeout=args.timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            if proc.poll() is None:
                proc.kill()
            out, _ = proc.communicate()
            rc = 124
        head_sha = git_head(wt_path or groot) if groot else None
        conn.execute(
            "UPDATE tasks SET status=?, pid=NULL, head_sha=?, updated_at=? WHERE id=?",
            ("CLAIMED" if rc == 0 else "OPEN", head_sha, now_iso(), args.id),
        )
        conn.commit()
        _probe_project(conn, proj["id"])
    print(f"EXIT {rc} task=#{args.id} cpu={cpu_label} model={model or 'default'} head={head_sha or 'n/a'}\n" + "\n".join((out or "").splitlines()[-40:]))
    return rc


def _resolve_task_cwd(conn: sqlite3.Connection, task: sqlite3.Row) -> tuple[sqlite3.Row | None, Path | None, Path | None]:
    proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
    if not proj:
        return None, None, None
    groot = git_root_for(proj)
    wt = Path(task["worktree_path"]) if task["worktree_path"] and Path(task["worktree_path"]).exists() else None
    lp = (proj["local_path"] or "").strip()
    cwd = wt or groot or (Path(lp) if lp else (Path.home() if is_non_repo_project(proj) else None))
    return proj, groot, cwd


def cmd_verify(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        if task["status"] in ("MERGED", "CANCELLED"):
            return err(f"task #{args.id} is already {task['status']}")
        proof = (getattr(args, "proof", None) or "").strip()
        kind = getattr(args, "kind", None)
        if not (task["check_cmd"] or "").strip():
            if proof:
                if kind == "blocker" or task["triage_kind"] == "blocker":
                    return err(f"verify refused #{args.id}: blocker task cannot be marked VERIFIED with --proof")
                proj, groot, cwd = _resolve_task_cwd(conn, task)
                if groot and cwd and (mismatch := _assert_git_root(cwd, groot)):
                    return err(f"verify refused #{args.id}: {mismatch}")
                head_sha = git_head(cwd) if (cwd and groot) else "non-git"
                if groot and head_sha == "non-git":
                    return err(f"verify refused #{args.id}: unable to resolve head_sha for {proj['id']}")
                ts = now_iso()
                digest = hashlib.sha256(f"0\n{head_sha}\n{proof}".encode("utf-8", errors="replace")).hexdigest()
                conn.execute(
                    "INSERT INTO receipts (task_id, check_cmd, exit_code, head_sha, stdout_digest, stdout_tail, verified_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (args.id, "manual:proof", 0, head_sha, digest, proof[-4000:], ts),
                )
                conn.execute("UPDATE tasks SET status='VERIFIED', head_sha=?, pid=NULL, updated_at=? WHERE id=?", (head_sha, ts, args.id))
                conn.commit()
                print(f"VERIFIED #{args.id} sha={head_sha[:12]} digest={digest[:12]} (proof)")
                _maybe_wf_tick(conn, emit=True)
                return 0
            conn.execute(
                "UPDATE tasks SET status='AWAITING_APPROVAL', pid=NULL, triage_kind=COALESCE(?, triage_kind), updated_at=? WHERE id=?",
                (kind, now_iso(), args.id),
            )
            conn.commit()
            print(f"AWAITING_APPROVAL #{args.id}")
            return 0
        proj, groot, cwd = _resolve_task_cwd(conn, task)
        allow_trivial = bool(getattr(args, "allow_trivial_check", False))
        if not allow_trivial and (theater_err := _check_theater_reason(task["check_cmd"], proj)):
            return err(f"verify refused #{args.id}: {theater_err}")
        if groot and cwd and (mismatch := _assert_git_root(cwd, groot)):
            return err(f"verify refused #{args.id}: {mismatch}")
        head_sha = git_head(cwd) if (cwd and groot) else "non-git"
        if groot and head_sha == "non-git":
            return err(f"verify refused #{args.id}: unable to resolve head_sha for {proj['id']}")
        res = subprocess.run(task["check_cmd"], shell=True, cwd=str(cwd or Path.home()), env=sanitized_env(), capture_output=True, text=True)
        combined = (res.stdout or "") + (res.stderr or "")
        digest = hashlib.sha256(f"{res.returncode}\n{head_sha}\n{combined}".encode("utf-8", errors="replace")).hexdigest()
        ts = now_iso()
        conn.execute(
            "INSERT INTO receipts (task_id, check_cmd, exit_code, head_sha, stdout_digest, stdout_tail, verified_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (args.id, task["check_cmd"], res.returncode, head_sha, digest, combined[-4000:], ts),
        )
        if res.returncode == 0:
            conn.execute("UPDATE tasks SET status='VERIFIED', head_sha=?, pid=NULL, updated_at=? WHERE id=?", (head_sha, ts, args.id))
            conn.commit()
            print(f"VERIFIED #{args.id} sha={head_sha[:12]} digest={digest[:12]}")
            _maybe_wf_tick(conn, emit=True)
            return 0
        conn.execute(
            "UPDATE tasks SET status=CASE WHEN status='VERIFIED' THEN 'OPEN' ELSE status END, head_sha=?, updated_at=? WHERE id=?",
            (head_sha, ts, args.id),
        )
        conn.commit()
        _maybe_wf_tick(conn, emit=True)
    return err(f"verify failed #{args.id} exit={res.returncode} sha={head_sha[:12]}")


def cmd_accept(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        is_ops = is_non_repo_project(proj)
        if task["status"] == "VERIFIED" and is_ops and not (task["worktree_path"] or "").strip():
            ts = now_iso()
            conn.execute(
                "UPDATE tasks SET status='MERGED', head_sha=COALESCE(head_sha, 'non-git'), pid=NULL, updated_at=? WHERE id=?",
                (ts, args.id),
            )
            conn.commit()
            print(f"OK accepted #{args.id} -> MERGED (non-repo)")
            return 0
        if task["status"] != "AWAITING_APPROVAL":
            return err(f"task #{args.id} status is {task['status']} (expected AWAITING_APPROVAL)")
        ts = now_iso()
        new_status = "VERIFIED" if (task["worktree_path"] and not is_ops) else "MERGED"
        head_sha = task["head_sha"] or ("non-git" if is_ops else None)
        if new_status == "VERIFIED":
            existing = conn.execute("SELECT 1 FROM receipts WHERE task_id=? AND exit_code=0 LIMIT 1", (args.id,)).fetchone()
            if not existing:
                _, groot, cwd = _resolve_task_cwd(conn, task)
                head_sha = git_head(cwd) if (cwd and groot) else "non-git"
                digest = hashlib.sha256(f"0\n{head_sha}\napprover-accept".encode("utf-8")).hexdigest()
                conn.execute(
                    "INSERT INTO receipts (task_id, check_cmd, exit_code, head_sha, stdout_digest, stdout_tail, verified_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (args.id, "manual:accept", 0, head_sha, digest, "Accepted by approver", ts),
                )
        conn.execute(
            "UPDATE tasks SET status=?, head_sha=COALESCE(?, head_sha), pid=NULL, updated_at=? WHERE id=?",
            (new_status, head_sha, ts, args.id),
        )
        conn.commit()
    print(f"OK accepted #{args.id} -> {new_status}")
    return 0


def _emit_next_ready(conn: sqlite3.Connection, closed_task_id: int) -> list[dict]:
    rows = conn.execute(
        "SELECT id, project_id, verbatim_ask FROM tasks WHERE after_id=? AND status='OPEN' ORDER BY id ASC",
        (closed_task_id,),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        ask = " ".join(str(r["verbatim_ask"] or "").split())[:160]
        print(f"NEXT_READY: #{r['id']} [{r['project_id']}] {ask}")
        out.append({"id": int(r["id"]), "project_id": r["project_id"], "verbatim_ask": ask})
    return out


def cmd_urgent(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        row = conn.execute("SELECT id, status, urgency FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not row:
            return err(f"task #{args.id} not found")
        if row["status"] in ("MERGED", "CANCELLED"):
            return err(f"task #{args.id} is already {row['status']}")
        explicit = getattr(args, "set", None)
        next_urg = explicit if explicit in ("normal", "urgent") else ("normal" if row["urgency"] == "urgent" else "urgent")
        conn.execute("UPDATE tasks SET urgency=?, updated_at=? WHERE id=?", (next_urg, now_iso(), args.id))
        conn.commit()
    print(f"OK urgency #{args.id} -> {next_urg}")
    return 0


def _delivery_meta_from_args(args: argparse.Namespace, default_state: str) -> tuple[str | None, str | None, str]:
    summary_raw = (getattr(args, "summary", None) or "").strip()
    artifact_raw = (getattr(args, "artifact", None) or "").strip()
    delivery_raw = (getattr(args, "delivery", None) or "").strip().lower()
    delivery = delivery_raw if delivery_raw in ("live", "local", "report") else default_state
    return (summary_raw or None), (artifact_raw or None), delivery


def cmd_done(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        if task["status"] in ("MERGED", "CANCELLED"):
            return err(f"task #{args.id} is already {task['status']}")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        if not is_non_repo_project(proj):
            return err(f"done is only for non-repo ops projects (use verify + merge for '{task['project_id']}')")
        if (task["worktree_path"] or "").strip():
            return err(f"task #{args.id} has a worktree_path; clear/prune worktree before closing")
        proof = (getattr(args, "proof", None) or "").strip()
        summary_val, artifact_val, delivery_val = _delivery_meta_from_args(args, "report")
        ts = now_iso()
        if task["status"] in ("OPEN", "CLAIMED"):
            if (task["check_cmd"] or "").strip():
                return err(f"task #{args.id} has check_cmd; run 'pcak.py verify {args.id}' first")
            if not proof:
                return err(f"task #{args.id} is {task['status']}; pass --proof \"...\" or run verify first")
            digest = hashlib.sha256(f"0\nnon-git\n{proof}".encode("utf-8", errors="replace")).hexdigest()
            conn.execute(
                "INSERT INTO receipts (task_id, check_cmd, exit_code, head_sha, stdout_digest, stdout_tail, verified_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (args.id, "manual:proof", 0, "non-git", digest, proof[-4000:], ts),
            )
        conn.execute(
            "UPDATE tasks SET status='MERGED', head_sha=COALESCE(head_sha, 'non-git'), pid=NULL, worktree_path=NULL, "
            "summary=COALESCE(?, summary), artifact_path=COALESCE(?, artifact_path), delivery_state=?, updated_at=? WHERE id=?",
            (summary_val, artifact_val, delivery_val, ts, args.id),
        )
        conn.commit()
        print(f"OK done #{args.id} -> MERGED (non-repo)")
        _emit_next_ready(conn, args.id)
        _maybe_wf_tick(conn, emit=True)
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    summary_val, artifact_val, delivery_val = _delivery_meta_from_args(args, "local")
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        if task["status"] in ("MERGED", "CANCELLED"):
            return err(f"task #{args.id} is already {task['status']}")
        receipt = conn.execute("SELECT * FROM receipts WHERE task_id=? ORDER BY id DESC LIMIT 1", (args.id,)).fetchone()
        if not receipt or receipt["exit_code"] != 0:
            return err(f"task #{args.id} has no passing receipt")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        if is_non_repo_project(proj) and not (task["worktree_path"] or "").strip():
            conn.execute(
                "UPDATE tasks SET status='MERGED', head_sha=?, pid=NULL, worktree_path=NULL, "
                "summary=COALESCE(?, summary), artifact_path=COALESCE(?, artifact_path), delivery_state=?, updated_at=? WHERE id=?",
                (receipt["head_sha"] or "non-git", summary_val, artifact_val, delivery_val, now_iso(), args.id),
            )
            conn.commit()
            print(f"MERGED #{args.id} -> {proj['id']} (non-repo complete)")
            _emit_next_ready(conn, args.id)
            _maybe_wf_tick(conn, emit=True)
            return 0
        groot = git_root_for(proj)
        if not groot:
            return err(f"project {proj['id']} has no local git root")
        target_branch = (getattr(args, "into", None) or "").strip() or proj["default_branch"]
        if git_run(groot, "rev-parse", "--verify", f"refs/heads/{target_branch}", check=False).returncode != 0:
            return err(f"target branch '{target_branch}' not found")
        wt_str = (task["worktree_path"] or "").strip()
        wt_missing = bool(wt_str and not Path(wt_str).exists())
        wt_is_groot = bool(wt_str and Path(wt_str).exists() and Path(wt_str).resolve() == groot.resolve())
        if not wt_str or wt_missing or wt_is_groot:
            anc = git_run(groot, "merge-base", "--is-ancestor", receipt["head_sha"], target_branch, check=False)
            if anc.returncode == 0:
                conn.execute(
                    "UPDATE tasks SET status='MERGED', head_sha=?, pid=NULL, worktree_path=NULL, "
                    "summary=COALESCE(?, summary), artifact_path=COALESCE(?, artifact_path), delivery_state=?, updated_at=? WHERE id=?",
                    (receipt["head_sha"], summary_val, artifact_val, delivery_val, now_iso(), args.id),
                )
                conn.commit()
                _probe_project(conn, proj["id"])
                print(f"MERGED #{args.id} -> {target_branch} @ {receipt['head_sha'][:12]} (already ancestor)")
                _emit_next_ready(conn, args.id)
                _maybe_wf_tick(conn, emit=True)
                return 0
            if wt_missing:
                return err(f"worktree missing and {receipt['head_sha'][:12]} is not an ancestor of {target_branch}")
        wt = Path(wt_str) if wt_str else groot
        if mismatch := _assert_git_root(wt, groot):
            return err(f"merge refused #{args.id}: {mismatch}")
        cur_sha = git_head(wt)
        if cur_sha != receipt["head_sha"]:
            return err(f"SHA drift: receipt={receipt['head_sha'][:12]} current={cur_sha[:12]}")
        if git_run(wt, "status", "--porcelain", check=False).stdout.strip():
            return err("worktree has uncommitted changes")
        if leak := scan_secrets(wt, task["base_sha"] or target_branch, cur_sha):
            return err(f"secret scan failed: {leak}")
        if git_run(groot, "merge-base", "--is-ancestor", cur_sha, target_branch, check=False).returncode == 0:
            _cleanup_worktree(groot, args.id, task["worktree_path"])
            conn.execute(
                "UPDATE tasks SET status='MERGED', head_sha=?, pid=NULL, worktree_path=NULL, "
                "summary=COALESCE(?, summary), artifact_path=COALESCE(?, artifact_path), delivery_state=?, updated_at=? WHERE id=?",
                (cur_sha, summary_val, artifact_val, delivery_val, now_iso(), args.id),
            )
            conn.commit()
            _probe_project(conn, proj["id"])
            print(f"MERGED #{args.id} -> {target_branch} @ {cur_sha[:12]} (already ancestor)")
            _emit_next_ready(conn, args.id)
            _maybe_wf_tick(conn, emit=True)
            return 0
        if wt != groot and any(
            ln[3:].rstrip("/") != ".wt" and not ln[3:].startswith(".wt/")
            for ln in git_run(groot, "status", "--porcelain", check=False).stdout.splitlines()
        ):
            return err("default repo has uncommitted changes")
        orig_branch_res = git_run(groot, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        orig_branch = orig_branch_res.stdout.strip() if orig_branch_res.returncode == 0 else ""
        git_run(groot, "checkout", target_branch)
        mres = git_run(groot, "merge", "--no-edit", cur_sha, check=False)
        if mres.returncode != 0:
            git_run(groot, "merge", "--abort", check=False)
            if orig_branch and orig_branch != "HEAD" and orig_branch != target_branch:
                git_run(groot, "checkout", orig_branch, check=False)
            return err(f"git merge failed: {mres.stderr.strip()}")
        new_head = git_head(groot)
        if orig_branch and orig_branch != "HEAD" and orig_branch != target_branch and target_branch != proj["default_branch"]:
            git_run(groot, "checkout", orig_branch, check=False)
        _cleanup_worktree(groot, args.id, task["worktree_path"])
        conn.execute(
            "UPDATE tasks SET status='MERGED', head_sha=?, pid=NULL, worktree_path=NULL, "
            "summary=COALESCE(?, summary), artifact_path=COALESCE(?, artifact_path), delivery_state=?, updated_at=? WHERE id=?",
            (new_head, summary_val, artifact_val, delivery_val, now_iso(), args.id),
        )
        conn.commit()
        _probe_project(conn, proj["id"])
        print(f"MERGED #{args.id} -> {target_branch} @ {new_head[:12]}")
        _emit_next_ready(conn, args.id)
        _maybe_wf_tick(conn, emit=True)
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        if task["status"] in ("MERGED", "CANCELLED"):
            return err(f"task #{args.id} is already {task['status']}")
        receipt = conn.execute("SELECT * FROM receipts WHERE task_id=? ORDER BY id DESC LIMIT 1", (args.id,)).fetchone()
        if not receipt or receipt["exit_code"] != 0:
            return err(f"task #{args.id} has no passing receipt")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        if is_non_repo_project(proj) and not (task["worktree_path"] or "").strip():
            conn.execute(
                "UPDATE tasks SET status='MERGED', head_sha=?, pid=NULL, worktree_path=NULL, updated_at=? WHERE id=?",
                (receipt["head_sha"] or "non-git", now_iso(), args.id),
            )
            conn.commit()
            print(f"CLOSED #{args.id} -> MERGED (non-repo)")
            return 0
        groot = git_root_for(proj)
        if not groot:
            return err(f"project {proj['id']} has no local git root")
        landed = (getattr(args, "landed", None) or "").strip() or (receipt["head_sha"] or "").strip()
        if not landed:
            return err(f"task #{args.id} requires --landed <sha>")
        rev = git_run(groot, "rev-parse", "--verify", f"{landed}^{{commit}}", check=False)
        if rev.returncode != 0:
            return err(f"landed commit '{landed}' not found in {proj['id']}")
        resolved_sha = rev.stdout.strip()
        branch = (getattr(args, "branch", None) or "").strip()
        if branch:
            if git_run(groot, "rev-parse", "--verify", f"refs/heads/{branch}", check=False).returncode != 0:
                return err(f"branch '{branch}' not found in {proj['id']}")
            if git_run(groot, "merge-base", "--is-ancestor", resolved_sha, branch, check=False).returncode != 0:
                return err(f"commit {resolved_sha[:12]} is not an ancestor of {branch}")
        wt_str = (task["worktree_path"] or "").strip()
        if wt_str and Path(wt_str).exists() and Path(wt_str).resolve() != groot.resolve():
            if git_run(Path(wt_str), "status", "--porcelain", check=False).stdout.strip():
                return err("worktree has uncommitted changes")
            _cleanup_worktree(groot, args.id, wt_str)
        conn.execute(
            "UPDATE tasks SET status='MERGED', head_sha=?, pid=NULL, worktree_path=NULL, updated_at=? WHERE id=?",
            (resolved_sha, now_iso(), args.id),
        )
        conn.commit()
        _probe_project(conn, proj["id"])
    branch_lbl = f" ({branch})" if branch else ""
    print(f"CLOSED #{args.id} -> MERGED @ {resolved_sha[:12]}{branch_lbl}")
    return 0


def _shipped_cutoff_iso(window: str, now_utc: datetime | None = None) -> str | None:
    w = (window or "all").strip().lower()
    now_dt = now_utc or datetime.now(timezone.utc)
    if w == "today":
        local_now = now_dt.astimezone()
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return local_midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if w == "24h":
        return (now_dt - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if w == "7d":
        return (now_dt - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def cmd_shipped(args: argparse.Namespace) -> int:
    window = (getattr(args, "window", None) or "all").strip().lower()
    project = (getattr(args, "project", None) or "").strip()
    limit = max(1, min(500, int(getattr(args, "limit", 200) or 200)))
    cutoff_iso = _shipped_cutoff_iso(window)

    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        t_clauses = ["t.status = 'MERGED'"]
        t_params: list[object] = []
        if project:
            t_clauses.append("lower(t.project_id) = lower(?)")
            t_params.append(project)
        if cutoff_iso:
            t_clauses.append("t.updated_at >= ?")
            t_params.append(cutoff_iso)
        t_params.append(limit)
        task_rows = conn.execute(
            "SELECT t.id, t.project_id, t.verbatim_ask, t.status, t.head_sha, t.summary, t.artifact_path, t.delivery_state, "
            "t.updated_at, p.repo_kind, "
            "r.stdout_digest AS receipt_digest, r.exit_code AS receipt_exit_code, r.head_sha AS receipt_head_sha, "
            "r.check_cmd AS receipt_check_cmd, r.verified_at AS verified_at "
            "FROM tasks t "
            "LEFT JOIN projects p ON p.id = t.project_id "
            "LEFT JOIN receipts r ON r.id = (SELECT MAX(id) FROM receipts WHERE task_id = t.id) "
            f"WHERE {' AND '.join(t_clauses)} "
            "ORDER BY t.updated_at DESC, t.id DESC LIMIT ?",
            t_params,
        ).fetchall()

        w_clauses = ["status IN ('COMPLETED','INTERRUPTED')"]
        w_params: list[object] = []
        if project:
            w_clauses.append("lower(project_id) = lower(?)")
            w_params.append(project)
        if cutoff_iso:
            w_clauses.append("updated_at >= ?")
            w_params.append(cutoff_iso)
        w_params.append(limit)
        wf_rows = conn.execute(
            "SELECT id, project_id, name, status, checkpoint_sha, interrupt_gate, state_json, updated_at "
            f"FROM wf_runs WHERE {' AND '.join(w_clauses)} ORDER BY updated_at DESC, id DESC LIMIT ?",
            w_params,
        ).fetchall()

        items: list[dict] = []
        for r in task_rows:
            non_repo = str(r["repo_kind"] or "").strip().lower() in NON_REPO_KINDS
            raw_sha = (r["head_sha"] or r["receipt_head_sha"] or "").strip()
            default_deliv = "report" if (non_repo or raw_sha == "non-git" or not raw_sha) else "local"
            dstate = (r["delivery_state"] or default_deliv).strip().lower()
            if dstate not in DELIVERY_BADGE_MAP:
                dstate = default_deliv
            summary_txt = (r["summary"] or "").strip()
            items.append({
                "kind": "task",
                "id": int(r["id"]),
                "project_id": r["project_id"],
                "title": r["verbatim_ask"],
                "summary": summary_txt or r["verbatim_ask"],
                "delivery_state": dstate,
                "delivery_badge": DELIVERY_BADGE_MAP[dstate],
                "head_sha": "" if raw_sha == "non-git" else raw_sha,
                "receipt_digest": r["receipt_digest"],
                "receipt_exit_code": int(r["receipt_exit_code"]) if r["receipt_exit_code"] is not None else None,
                "artifact_path": (r["artifact_path"] or "").strip() or None,
                "finished_at": r["updated_at"],
            })

        for w in wf_rows:
            wf_st = str(w["status"] or "")
            gate = (w["interrupt_gate"] or "").strip() or None
            dstate = "local" if wf_st == "INTERRUPTED" else "report"
            if wf_st == "COMPLETED":
                try:
                    st_obj = json.loads(w["state_json"] or "{}")
                except json.JSONDecodeError:
                    st_obj = {}
                approved = st_obj.get("_approved_gates") if isinstance(st_obj, dict) else None
                if isinstance(approved, dict) and any(
                    str(k).startswith(("git_push:", "prod_deploy:")) for k in approved.keys()
                ):
                    dstate = "live"
            sha = (w["checkpoint_sha"] or "").strip()
            wf_summary = (
                f"Workflow {w['name']} ready — awaiting {gate} approval"
                if wf_st == "INTERRUPTED" and gate
                else f"Workflow {w['name']} completed"
            )
            items.append({
                "kind": "workflow",
                "id": int(w["id"]),
                "project_id": w["project_id"],
                "title": w["name"],
                "summary": wf_summary,
                "delivery_state": dstate,
                "delivery_badge": DELIVERY_BADGE_MAP[dstate],
                "head_sha": "" if sha == "non-git" else sha,
                "receipt_digest": None,
                "receipt_exit_code": None,
                "artifact_path": None,
                "wf_status": wf_st,
                "interrupt_gate": gate,
                "finished_at": w["updated_at"],
            })

    items.sort(key=lambda x: (str(x.get("finished_at") or ""), int(x.get("id") or 0)), reverse=True)
    items = items[:limit]
    counts = {
        "live": sum(1 for it in items if it["delivery_state"] == "live"),
        "local": sum(1 for it in items if it["delivery_state"] == "local"),
        "report": sum(1 for it in items if it["delivery_state"] == "report"),
        "workflows": sum(1 for it in items if it["kind"] == "workflow"),
    }
    payload = {
        "ok": True,
        "window": window,
        "project": project,
        "count": len(items),
        "counts": counts,
        "items": items,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
        return 0
    if not items:
        print(f"(no shipped items in window={window}" + (f" project={project}" if project else "") + ")")
        return 0
    for it in items:
        prefix = f"WF #{it['id']}" if it["kind"] == "workflow" else f"#{it['id']}"
        sha_txt = f" {it['head_sha'][:8]}" if it["head_sha"] else ""
        dig_txt = f" rcpt={it['receipt_digest'][:8]}" if it.get("receipt_digest") else ""
        art_txt = f" artifact={it['artifact_path']}" if it.get("artifact_path") else ""
        print(f"{prefix} [{it['delivery_badge']}] {it['project_id']}{sha_txt}{dig_txt} ({it['finished_at']}): {it['summary'][:120]}{art_txt}")
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (args.id,)).fetchone()
        if not task:
            return err(f"task #{args.id} not found")
        proj = conn.execute("SELECT * FROM projects WHERE id=?", (task["project_id"],)).fetchone()
        _cleanup_worktree(git_root_for(proj) if proj else None, args.id, task["worktree_path"])
        conn.execute(
            "UPDATE tasks SET status='CANCELLED', pid=NULL, cancel_reason=COALESCE(?, cancel_reason), updated_at=? WHERE id=?",
            (args.reason, now_iso(), args.id),
        )
        conn.commit()
        if proj:
            _probe_project(conn, proj["id"])
    print(f"CANCELLED #{args.id}" + (f" ({args.reason})" if args.reason else ""))
    return 0


def _normalize_decision_text(text: str) -> str:
    return " ".join(str(text or "").split())


def _validate_decision_text(summary: str, rationale: str) -> str | None:
    norm_summary = _normalize_decision_text(summary)
    norm_rationale = _normalize_decision_text(rationale)
    if not norm_summary:
        return "decision summary cannot be empty"
    if EPHEMERAL_DECISION_PREFIX_RE.match(norm_summary):
        return "decision rejected: summary looks like an ephemeral worker brief (starts with 'Task ' or 'Run ')"
    if EPHEMERAL_DECISION_TMP_RE.search(norm_summary) or EPHEMERAL_DECISION_TMP_RE.search(norm_rationale):
        return "decision rejected: ephemeral /tmp/ path belongs in task receipts, not standing decisions"
    return None


def cmd_decide(args: argparse.Namespace) -> int:
    home, db_path = resolve_paths(args)
    if reason := _validate_decision_text(args.summary, args.rationale or ""):
        return err(reason)
    norm_summary = _normalize_decision_text(args.summary)
    norm_rationale = _normalize_decision_text(args.rationale or "")
    with closing(connect(db_path)) as conn:
        ensure_schema(conn)
        for existing in conn.execute(
            "SELECT id, summary FROM decisions WHERE project_id=? ORDER BY id ASC",
            (args.project,),
        ).fetchall():
            if _normalize_decision_text(existing["summary"]).lower() == norm_summary.lower():
                _sync_decisions_md(conn, home)
                print(f"OK decision #{existing['id']} (duplicate)")
                return 0
        cur = conn.execute(
            "INSERT INTO decisions (project_id, summary, rationale, created_at) VALUES (?, ?, ?, ?)",
            (args.project, norm_summary, norm_rationale, now_iso()),
        )
        conn.commit()
        did = cur.lastrowid
        _sync_decisions_md(conn, home)
    print(f"OK decision #{did}")
    return 0


def _stale_verified_wt_reason(
    task: sqlite3.Row,
    groot: Path | None,
    default_branch: str,
    now_dt: datetime,
    verified_sla_min: int = STALE_VERIFIED_WT_MIN,
) -> str | None:
    if task["status"] != "VERIFIED":
        return None
    age = _age_min(task["updated_at"] or task["created_at"], now_dt)
    if age > verified_sla_min:
        return f"verified {round(age, 1)}m > {verified_sla_min}m"
    head_sha = (task["head_sha"] or "").strip()
    if groot and head_sha and head_sha != "non-git":
        anc = git_run(groot, "merge-base", "--is-ancestor", head_sha, default_branch, check=False)
        if anc.returncode == 0:
            return f"already merged into {default_branch}"
    return None


def cmd_doctor(args: argparse.Namespace) -> int:
    home, db_path = resolve_paths(args)
    failures: list[str] = []
    warnings: list[str] = []
    conn: sqlite3.Connection | None = None
    now_dt = datetime.now(timezone.utc)
    try:
        if not db_path.exists():
            failures.append(f"db missing: {db_path}")
        else:
            conn = connect(db_path)
            if (mode := str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()) != "wal":
                failures.append(f"journal_mode={mode} (expected wal)")
            if (ic := str(conn.execute("PRAGMA integrity_check;").fetchone()[0]).lower()) != "ok":
                failures.append(f"integrity_check={ic}")
        active_tasks = {
            int(r["id"]): r
            for r in conn.execute(
                "SELECT id, project_id, status, cpu, pid, subagent_id, head_sha, worktree_path, verbatim_ask, created_at, updated_at "
                "FROM tasks WHERE status NOT IN ('MERGED','CANCELLED')"
            )
        } if conn else {}
        proj_map: dict[str, tuple[Path | None, str]] = {}
        non_repo_proj_ids: set[str] = set()
        roots: set[Path] = set()
        if conn:
            for p in conn.execute("SELECT * FROM projects").fetchall():
                if is_non_repo_project(p):
                    non_repo_proj_ids.add(p["id"])
                gr = git_root_for(p)
                proj_map[p["id"]] = (gr, p["default_branch"] or "main")
                if gr:
                    roots.add(gr)
        flagged_stale_verified_ids: set[int] = set()
        for rpath in roots:
            if (rpath / ".wt").is_dir():
                for entry in (rpath / ".wt").glob("task-*"):
                    m = re.fullmatch(r"task-(\d+)", entry.name)
                    if not m or int(m.group(1)) not in active_tasks:
                        failures.append(f"orphaned worktree: {entry}")
                    else:
                        task = active_tasks[int(m.group(1))]
                        p_groot, p_branch = proj_map.get(task["project_id"], (rpath, "main"))
                        if reason := _stale_verified_wt_reason(task, p_groot or rpath, p_branch, now_dt):
                            flagged_stale_verified_ids.add(int(task["id"]))
                            failures.append(f"stale verified worktree (task #{task['id']}, {reason}): {entry}")
        for task in active_tasks.values():
            if task["status"] == "CLAIMED" and task["pid"] is None:
                age = _age_min(task["updated_at"] or task["created_at"], now_dt)
                if age > ZOMBIE_NULL_PID_MIN:
                    wt_str = (task["worktree_path"] or "").strip()
                    if not (wt_str and _worktree_recent_activity(Path(wt_str), now_dt.timestamp())):
                        failures.append(f"zombie claim (task #{task['id']}, {task['project_id']}, pid=None, {round(age, 1)}m)")
            elif task["status"] == "VERIFIED" and int(task["id"]) not in flagged_stale_verified_ids:
                if task["project_id"] in non_repo_proj_ids and not (task["worktree_path"] or "").strip():
                    continue
                age = _age_min(task["updated_at"] or task["created_at"], now_dt)
                if age > STALE_VERIFIED_WT_MIN:
                    failures.append(
                        f"stale verified task (task #{task['id']}, {task['project_id']}, verified {round(age, 1)}m > {STALE_VERIFIED_WT_MIN}m)"
                    )
        proj_file = home / "projects.json"
        total_proj = 0
        absent_local = 0
        if not proj_file.exists():
            failures.append(f"projects.json missing: {proj_file}")
        else:
            try:
                proj_data = json.loads(proj_file.read_text(encoding="utf-8")).get("projects", {})
            except json.JSONDecodeError as exc:
                failures.append(f"projects.json invalid JSON: {exc}")
                proj_data = {}
            total_proj = len(proj_data)
            for pid, cfg in proj_data.items():
                if not isinstance(cfg, dict):
                    failures.append(f"projects.json entry '{pid}' must be an object")
                    continue
                lp = (cfg.get("local_path") or "").strip()
                if lp and not Path(lp).exists():
                    absent_local += 1
        env_path = sanitized_env().get("PATH", "")
        disabled = _disabled_cpus()
        enabled_clis = [b for b in CLI_BINARIES if b not in disabled]
        found_clis = [b for b in enabled_clis if shutil.which(b, path=env_path)]
        if not found_clis:
            cli_list = ", ".join(enabled_clis) if enabled_clis else "none"
            warnings.append(f"no supported AI CLIs found on PATH ({cli_list})")
    finally:
        if conn is not None:
            conn.close()

    if failures:
        for f in failures:
            print(f"FAIL doctor: {f}", file=sys.stderr)
        print(f"SUMMARY doctor: failures={len(failures)} warnings={len(warnings)}")
        return 1
    for w in warnings:
        print(f"WARN doctor: {w}", file=sys.stderr)
    cli_csv = ",".join(found_clis) if found_clis else "none"
    print(
        f"OK doctor: sqlite_wal=ok integrity=ok orphans=0 "
        f"projects={total_proj}(local={total_proj - absent_local},absent={absent_local}) cli={cli_csv}"
    )
    return 0


def _run_sweep(conn: sqlite3.Connection, open_sla: int, claimed_sla: int, include_paused: bool = False) -> dict:
    now_dt = datetime.now(timezone.utc)
    ts = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    ensure_schema(conn)
    reaped = reap_dead_pids(conn) + reap_missing_wt_zombies(conn, now_dt)
    unstarted: list[dict] = []
    stalled: list[dict] = []
    for r in conn.execute(
        "SELECT id, project_id, status, cpu, pid, worktree_path, verbatim_ask, created_at, updated_at "
        "FROM tasks WHERE status IN ('OPEN','CLAIMED') ORDER BY id ASC"
    ):
        age = _age_min(r["updated_at"] or r["created_at"], now_dt)
        if r["status"] == "OPEN" and age > open_sla:
            unstarted.append({"id": int(r["id"]), "project_id": r["project_id"], "age_min": round(age, 1), "ask": r["verbatim_ask"][:80]})
        elif r["status"] == "CLAIMED" and (age > claimed_sla or (r["pid"] is None and age > ZOMBIE_NULL_PID_MIN)):
            wt_str = (r["worktree_path"] or "").strip()
            if r["pid"] is None and wt_str and _worktree_recent_activity(Path(wt_str), now_dt.timestamp()):
                continue
            stalled.append({
                "id": int(r["id"]),
                "project_id": r["project_id"],
                "age_min": round(age, 1),
                "pid": r["pid"],
                "no_pid": r["pid"] is None,
                "zombie": r["pid"] is None and age > ZOMBIE_NULL_PID_MIN,
                "ask": r["verbatim_ask"][:80],
            })
    active_task_rows = conn.execute(
        "SELECT id, project_id, status, head_sha, worktree_path, verbatim_ask, created_at, updated_at "
        "FROM tasks WHERE status NOT IN ('MERGED','CANCELLED') ORDER BY id ASC"
    ).fetchall()
    non_repo_proj_ids = {
        p["id"] for p in conn.execute("SELECT id, repo_kind FROM projects").fetchall() if is_non_repo_project(p)
    }
    active_wt_tasks: dict[str, sqlite3.Row] = {}
    active_tasks_by_id: dict[int, sqlite3.Row] = {}
    stale_verified: list[dict] = []
    for r in active_task_rows:
        active_tasks_by_id[int(r["id"])] = r
        if r["worktree_path"]:
            active_wt_tasks[str(Path(r["worktree_path"]).resolve())] = r
        if r["status"] == "VERIFIED":
            if r["project_id"] in non_repo_proj_ids and not (r["worktree_path"] or "").strip():
                continue
            age = _age_min(r["updated_at"] or r["created_at"], now_dt)
            if age > STALE_VERIFIED_WT_MIN:
                stale_verified.append({
                    "id": int(r["id"]),
                    "project_id": r["project_id"],
                    "age_min": round(age, 1),
                    "worktree_path": r["worktree_path"],
                    "reason": f"verified {round(age, 1)}m > {STALE_VERIFIED_WT_MIN}m",
                    "ask": (r["verbatim_ask"] or "")[:80],
                })
    orphan_wts: list[dict] = []
    dirty_repos: list[dict] = []
    seen_roots: set[Path] = set()
    statuses = ("active", "paused") if include_paused else ("active",)
    placeholders = ",".join("?" for _ in statuses)
    for p in conn.execute(f"SELECT * FROM projects WHERE status IN ({placeholders}) ORDER BY id ASC", statuses).fetchall():
        pr = _probe_project(conn, p["id"])
        groot = git_root_for(p)
        if not pr or not groot or not groot.exists():
            continue
        groot_res = groot.resolve()
        if groot_res in seen_roots:
            continue
        seen_roots.add(groot_res)
        for wt_path, branch in pr["extra_worktrees"]:
            wt_res = wt_path.resolve()
            if wt_res == groot_res or _is_exempt_worktree(wt_path):
                continue
            task = active_wt_tasks.get(str(wt_res))
            if task is None and wt_path.parent.name == ".wt":
                m = re.fullmatch(r"task-(\d+)", wt_path.name)
                if m:
                    task = active_tasks_by_id.get(int(m.group(1)))
            if task is None:
                orphan_wts.append({"project_id": p["id"], "path": str(wt_path), "branch": branch})
            elif reason := _stale_verified_wt_reason(task, groot, p["default_branch"] or "main", now_dt):
                orphan_wts.append({
                    "project_id": p["id"],
                    "path": str(wt_path),
                    "branch": branch,
                    "task_id": int(task["id"]),
                    "reason": reason,
                })
        if pr["dirty_count"] > 0:
            dirty_repos.append({"project_id": p["id"], "path": str(groot), "count": pr["dirty_count"]})
    stalled_count = len(stalled) + len(unstarted) + len(stale_verified)
    reaped_count = len(reaped)
    orphan_wt_count = len(orphan_wts)
    summary = {
        "ran_at": ts,
        "stalled_count": stalled_count,
        "reaped_count": reaped_count,
        "orphan_wt_count": orphan_wt_count,
        "active_stalled_count": len(stalled),
        "unstarted_count": len(unstarted),
        "stale_verified_count": len(stale_verified),
        "reaped": reaped,
        "stalled": stalled,
        "unstarted": unstarted,
        "stale_verified": stale_verified,
        "orphan_worktrees": orphan_wts,
        "dirty_repos": dirty_repos,
    }
    conn.execute(
        "INSERT INTO sweeps (ran_at, stalled_count, reaped_count, orphan_wt_count, summary_json) VALUES (?, ?, ?, ?, ?)",
        (ts, stalled_count, reaped_count, orphan_wt_count, json.dumps(summary)),
    )
    conn.execute("DELETE FROM sweeps WHERE id NOT IN (SELECT id FROM sweeps ORDER BY id DESC LIMIT 48)")
    conn.commit()
    return summary


def _format_sweep_lines(summary: dict) -> list[str]:
    lines = [
        f"SWEEP stalled={summary['stalled_count']} reaped={summary['reaped_count']} "
        f"orphan_wt={summary['orphan_wt_count']} dirty={len(summary['dirty_repos'])}"
    ]
    if summary["reaped"]:
        lines.append("  reaped: " + ", ".join(f"#{i}" for i in summary["reaped"]))
    for s in summary["stalled"]:
        pid_lbl = "none" if s.get("pid") is None else str(s["pid"])
        lines.append(f"  stalled #{s['id']} ({s['project_id']}, {s['age_min']}m, pid={pid_lbl}): {s['ask']}")
    for u in summary["unstarted"]:
        lines.append(f"  unstarted #{u['id']} ({u['project_id']}, {u['age_min']}m): {u['ask']}")
    for sv in summary.get("stale_verified", []):
        lines.append(f"  stale_verified #{sv['id']} ({sv['project_id']}, {sv['age_min']}m): {sv['ask']}")
    for w in summary["orphan_worktrees"]:
        why = f" [{w['reason']}]" if w.get("reason") else ""
        lines.append(f"  orphan_wt ({w['project_id']}, {w['branch']}){why}: {w['path']}")
    for d in summary["dirty_repos"]:
        lines.append(f"  dirty ({d['project_id']}, {d['count']} files): {d['path']}")
    return lines


def cmd_sweep(args: argparse.Namespace) -> int:
    fast_tick = bool(getattr(args, "fast_tick", False))
    heavy_interval = int(getattr(args, "heavy_interval", 3600) or 3600)
    now_dt = datetime.now(timezone.utc)
    ts = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    with closing(connect(resolve_paths(args)[1])) as conn:
        ensure_schema(conn)
        if fast_tick:
            last_heavy_raw = _kv_get(conn, "last_heavy_sweep_at")
            elapsed_s: float | None = None
            if isinstance(last_heavy_raw, str):
                try:
                    last_dt = datetime.fromisoformat(last_heavy_raw.replace("Z", "+00:00"))
                    elapsed_s = (now_dt - last_dt).total_seconds()
                except ValueError:
                    elapsed_s = None
            if elapsed_s is not None and elapsed_s < heavy_interval:
                reaped_fast = reap_dead_pids(conn)
                wf_res = _maybe_wf_tick(conn, emit=not args.json, reaped_task_ids=set(reaped_fast))
                fast_summary = {
                    "fast_tick": True,
                    "heavy_sweep_ran": False,
                    "heavy_interval_s": heavy_interval,
                    "seconds_since_heavy": round(elapsed_s, 1),
                    "reaped_count": len(reaped_fast),
                    "wf_tick": wf_res,
                }
                if args.json:
                    print(json.dumps(fast_summary, indent=2))
                else:
                    print(
                        f"OK fast-tick wf_runs={wf_res['ticked']} reaped={len(reaped_fast)} "
                        f"(heavy sweep throttled {int(elapsed_s)}s/{heavy_interval}s)"
                    )
                return 0

        summary = _run_sweep(conn, args.open_sla, args.claimed_sla, include_paused=getattr(args, "all", False))
        wf_res = _maybe_wf_tick(conn, emit=not args.json, reaped_task_ids=set(summary.get("reaped", [])))
        summary["wf_tick"] = wf_res
        summary["heavy_sweep_ran"] = True
        if fast_tick:
            summary["fast_tick"] = True
        _kv_set(conn, "last_heavy_sweep_at", ts, ts)
        conn.commit()

    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    if summary["stalled_count"] == 0 and summary["reaped_count"] == 0 and summary["orphan_wt_count"] == 0 and not summary["dirty_repos"]:
        print("OK: 0 forgotten items")
        return 0
    print("\n".join(_format_sweep_lines(summary)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pcak.py", description="PCAK — Proof-Carrying Agent Kernel")
    p.add_argument("--home", "--root", dest="home", default=None, help="PCAK runtime home directory (default: $PCAK_HOME or ~/.config/pcak)")
    p.add_argument("--db", default=None, help="SQLite database path (default: $PCAK_DB or <home>/pcak.db)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize PCAK runtime home, SQLite database, and default ops project").set_defaults(fn=cmd_init)

    sp = sub.add_parser("project", help="Manage registered projects")
    sp.set_defaults(fn=cmd_project)
    psub = sp.add_subparsers(dest="project_cmd", required=True)
    for act in ("activate", "pause", "archive"):
        pa = psub.add_parser(act)
        pa.add_argument("id")
    pa = psub.add_parser("add")
    pa.add_argument("id")
    pa.add_argument("path", nargs="?", default="")
    pa.add_argument("--kind", choices=("git", "worktree-hub", "remote", "ops"), default="git")
    pa.add_argument("--branch", default=None)
    pa.add_argument("--git-root", default=None)
    pa.add_argument("--entry-docs", default="")
    pa.add_argument("--rules", default="")
    pa = psub.add_parser("remove")
    pa.add_argument("id")
    pa.add_argument("--force", action="store_true")
    pa = psub.add_parser("status")
    pa.add_argument("id")
    pa.add_argument("--json", action="store_true")
    pa = psub.add_parser("list")
    pa.add_argument("--all", action="store_true")
    pa.add_argument("--json", action="store_true")

    s = sub.add_parser("brief", help="Print live project status, open tasks, and recent decisions")
    s.add_argument("id")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("ask", help="Log a new task")
    s.add_argument("project")
    s.add_argument("ask")
    s.add_argument("--check", default=None)
    s.add_argument("--urgent", action="store_true")
    s.add_argument("--kind", choices=("decision", "blocker", "accept"), default=None)
    s.add_argument("--resource", default=None)
    s.add_argument("--after", type=int, default=None)
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("inbox", help="List active tasks and workflows")
    s.add_argument("--project", default=None)
    s.add_argument("--all", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_inbox)

    s = sub.add_parser("claim", help="Atomically claim an OPEN task")
    s.add_argument("id", type=int)
    s.add_argument("--cpu", default=None)
    s.add_argument("--pid", type=int, default=None)
    s.add_argument("--worktree", default=None)
    s.add_argument("--subagent", default=None)
    s.set_defaults(fn=cmd_claim)

    s = sub.add_parser("run", help="Run a task in an isolated .wt/task-<id> worktree")
    s.add_argument("id", type=int)
    s.add_argument("--cpu", choices=CLI_BINARIES, default=None)
    s.add_argument("--cmd", dest="cmd_template", default=None, help="Custom command template (use {prompt} placeholder)")
    s.add_argument("--model", default=None)
    s.add_argument("--role", default=None)
    s.add_argument("--timeout", type=int, default=900)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("verify", help="Run check_cmd and record a SHA-256 verification receipt")
    s.add_argument("id", type=int)
    s.add_argument("--kind", choices=("decision", "blocker", "accept"), default=None)
    s.add_argument("--proof", default=None)
    s.add_argument("--allow-trivial-check", action="store_true")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("accept", help="Approve an AWAITING_APPROVAL task")
    s.add_argument("id", type=int)
    s.set_defaults(fn=cmd_accept)

    s = sub.add_parser("done", help="Close a verified non-repo ops task")
    s.add_argument("id", type=int)
    s.add_argument("--proof", default=None)
    s.add_argument("--summary", default=None)
    s.add_argument("--artifact", default=None)
    s.add_argument("--delivery", choices=("live", "local", "report"), default=None)
    s.set_defaults(fn=cmd_done)

    s = sub.add_parser("merge", help="Receipt-gated merge of a verified task into target branch")
    s.add_argument("id", type=int)
    s.add_argument("--into", default=None)
    s.add_argument("--summary", default=None)
    s.add_argument("--artifact", default=None)
    s.add_argument("--delivery", choices=("live", "local", "report"), default=None)
    s.set_defaults(fn=cmd_merge)

    s = sub.add_parser("close", help="Close a verified task whose commit is already landed")
    s.add_argument("id", type=int)
    s.add_argument("--landed", default=None)
    s.add_argument("--branch", default=None)
    s.set_defaults(fn=cmd_close)

    s = sub.add_parser("shipped", help="List completed tasks and workflows")
    s.add_argument("--project", default=None)
    s.add_argument("--window", choices=("today", "24h", "7d", "all"), default="all")
    s.add_argument("--limit", type=int, default=200)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_shipped)

    s = sub.add_parser("cancel", help="Cancel a task and prune its ephemeral worktree")
    s.add_argument("id", type=int)
    s.add_argument("--reason", default=None)
    s.set_defaults(fn=cmd_cancel)

    s = sub.add_parser("urgent", help="Toggle or set task urgency")
    s.add_argument("id", type=int)
    s.add_argument("--set", choices=("normal", "urgent"), default=None)
    s.set_defaults(fn=cmd_urgent)

    s = sub.add_parser("decide", help="Record a durable decision and sync decisions.md")
    s.add_argument("project")
    s.add_argument("summary")
    s.add_argument("--rationale", default="")
    s.set_defaults(fn=cmd_decide)

    sub.add_parser("doctor", help="Check SQLite WAL, integrity, worktrees, and registry health").set_defaults(fn=cmd_doctor)

    s = sub.add_parser("sweep", help="Reap dead PIDs, tick workflows, and detect forgotten work")
    s.add_argument("--open-sla", type=int, default=30)
    s.add_argument("--claimed-sla", type=int, default=60)
    s.add_argument("--all", action="store_true")
    s.add_argument("--json", action="store_true")
    s.add_argument("--fast-tick", action="store_true")
    s.add_argument("--heavy-interval", type=int, default=3600)
    s.set_defaults(fn=cmd_sweep)

    wf_p = sub.add_parser("wf", help="Durable workflow engine")
    wf_p.set_defaults(fn=lambda a: _import_wf().cmd_wf(a))
    wsub = wf_p.add_subparsers(dest="wf_cmd", required=True)
    ws = wsub.add_parser("start")
    ws.add_argument("project")
    ws.add_argument("spec")
    ws.add_argument("--dispatch", action="store_true")
    ws.add_argument("--json", action="store_true")
    ws = wsub.add_parser("attach")
    ws.add_argument("run_id", type=int)
    ws.add_argument("step_key")
    ws.add_argument("task_id", type=int)
    ws.add_argument("--round", type=int, default=None)
    ws.add_argument("--dispatch", action="store_true")
    ws.add_argument("--json", action="store_true")
    ws = wsub.add_parser("tick")
    ws.add_argument("run_id", nargs="?", type=int, default=None)
    ws.add_argument("--dispatch", action="store_true")
    ws.add_argument("--json", action="store_true")
    ws = wsub.add_parser("status")
    ws.add_argument("run_id", nargs="?", type=int, default=None)
    ws.add_argument("--all", action="store_true")
    ws.add_argument("--json", action="store_true")
    ws = wsub.add_parser("resume")
    ws.add_argument("run_id", type=int)
    ws.add_argument("--approve", default=None)
    ws.add_argument("--sha", default=None)
    ws.add_argument("--signal", default=None)
    ws.add_argument("--payload", default=None)
    ws.add_argument("--dispatch", action="store_true")
    ws.add_argument("--json", action="store_true")
    ws = wsub.add_parser("fork")
    ws.add_argument("run_id", type=int)
    ws.add_argument("--at-seq", type=int, required=True)
    ws.add_argument("--json", action="store_true")
    ws = wsub.add_parser("continue")
    ws.add_argument("run_id", type=int)
    ws.add_argument("--spec", default=None)
    ws.add_argument("--json", action="store_true")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
