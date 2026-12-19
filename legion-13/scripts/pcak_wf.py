#!/usr/bin/env python3
"""PCAK Durable Workflow Engine (stdlib-only, SQLite WAL).

Implements 7 core durable execution primitives in 3 additive SQLite tables
(`wf_runs`, `wf_steps`, `wf_events`) with zero external dependencies:
  1. Append-only event log & deterministic crash resume (`wf_events`)
  2. Idempotent steps (`idempotency_key`) + retryable/non-retryable backoff
  3. Declarative `all_of` fan-in barriers, external signals & durable timers
  4. `Continue-As-New` state compaction (`wf continue`)
  5. Bounded cyclic `Audit -> Fix -> Gate` loops (`loop_to`/`loop_if`/`max_rounds`)
  6. Git-SHA-paired superstep state checkpoints & time-travel fork (`wf fork`)
  7. First-class kernel-enforced `interrupt_before` approval gates (`wf resume`)
"""

from __future__ import annotations

import ast
from collections import deque
from datetime import datetime, timedelta, timezone
import json
import operator
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any, Callable

WF_SCHEMA_SQL = """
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

VALID_KINDS = frozenset({"task", "fanin", "shell", "audit", "gate"})
STEP_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RETRY_BACKOFF_SECS = (30, 120, 600)
MAX_ALLOWED_ROUNDS = 20
MAX_ALLOWED_ATTEMPTS = 10

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_CMP_OPS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


def now_dt_utc(override: datetime | None = None) -> datetime:
    if override is not None:
        return override if override.tzinfo else override.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None


def ensure_wf_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(WF_SCHEMA_SQL)


def _begin_immediate(conn: sqlite3.Connection) -> bool:
    """Start a BEGIN IMMEDIATE transaction if not already in one; returns True if started here."""
    if conn.in_transaction:
        return False
    conn.execute("BEGIN IMMEDIATE")
    return True


# --- Safe AST Expression Evaluator (ZERO eval/exec/call) ---

def _validate_ast_node(node: ast.AST) -> None:
    if isinstance(node, ast.Expression):
        _validate_ast_node(node.body)
        return
    if isinstance(node, ast.Constant):
        if not isinstance(node.value, (int, float, bool, str, type(None))):
            raise ValueError(f"Unsupported constant type: {type(node.value).__name__}")
        return
    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise ValueError(f"Disallowed identifier: {node.id}")
        return
    if isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise ValueError(f"Disallowed boolean operator: {type(node.op).__name__}")
        for v in node.values:
            _validate_ast_node(v)
        return
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.Not, ast.UAdd, ast.USub)):
            raise ValueError(f"Disallowed unary operator: {type(node.op).__name__}")
        _validate_ast_node(node.operand)
        return
    if isinstance(node, ast.BinOp):
        if type(node.op) not in _BIN_OPS:
            raise ValueError(f"Disallowed binary operator: {type(node.op).__name__}")
        _validate_ast_node(node.left)
        _validate_ast_node(node.right)
        return
    if isinstance(node, ast.Compare):
        _validate_ast_node(node.left)
        for op, comp in zip(node.ops, node.comparators):
            if type(op) not in _CMP_OPS:
                raise ValueError(f"Disallowed comparison operator: {type(op).__name__}")
            _validate_ast_node(comp)
        return
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise ValueError(f"Disallowed private attribute: {node.attr}")
        _validate_ast_node(node.value)
        return
    if isinstance(node, ast.Subscript):
        _validate_ast_node(node.value)
        if not isinstance(node.slice, ast.Constant) or not isinstance(node.slice.value, (str, int)):
            raise ValueError("Subscript key must be a string or integer constant")
        if isinstance(node.slice.value, str) and node.slice.value.startswith("_"):
            raise ValueError(f"Disallowed private subscript key: {node.slice.value}")
        return
    if isinstance(node, (ast.List, ast.Tuple)):
        for elt in node.elts:
            _validate_ast_node(elt)
        return
    raise ValueError(f"Disallowed expression construct: {type(node).__name__}")


def validate_expr(expr: str) -> ast.Expression:
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("Expression must be a non-empty string")
    if len(expr) > 512:
        raise ValueError("Expression exceeds 512 characters")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid expression syntax {expr!r}: {exc.msg}") from exc
    _validate_ast_node(tree)
    return tree


def _eval_node(node: ast.AST, ctx: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, ctx)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return ctx.get(node.id, 0)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            res: Any = True
            for v in node.values:
                res = _eval_node(v, ctx)
                if not res:
                    return res
            return res
        res = False
        for v in node.values:
            res = _eval_node(v, ctx)
            if res:
                return res
        return res
    if isinstance(node, ast.UnaryOp):
        val = _eval_node(node.operand, ctx)
        if isinstance(node.op, ast.Not):
            return not val
        if isinstance(node.op, ast.UAdd):
            return +val
        return -val
    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, ctx)
        right = _eval_node(node.right, ctx)
        return _BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, ctx)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node(comp, ctx)
            if not _CMP_OPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Attribute):
        base = _eval_node(node.value, ctx)
        return base.get(node.attr, 0) if isinstance(base, dict) else None
    if isinstance(node, ast.Subscript):
        base = _eval_node(node.value, ctx)
        if not isinstance(node.slice, ast.Constant):
            return None
        key = node.slice.value
        if isinstance(base, dict):
            return base.get(key, 0)
        if isinstance(base, (list, tuple)) and isinstance(key, int) and -len(base) <= key < len(base):
            return base[key]
        return None
    if isinstance(node, ast.List):
        return [_eval_node(e, ctx) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(e, ctx) for e in node.elts)
    raise ValueError(f"Unsupported AST node: {type(node).__name__}")


def eval_condition(expr: str, state: dict[str, Any], round_num: int = 1) -> bool:
    tree = validate_expr(expr)
    ctx: dict[str, Any] = {k: v for k, v in state.items() if not str(k).startswith("_")}
    ctx["round"] = round_num
    ctx["state"] = dict(ctx)
    return bool(_eval_node(tree, ctx))


# --- Spec Validation & Graph Helpers ---

def validate_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise ValueError("Workflow spec must be a JSON object")
    name = str(spec.get("name") or "").strip()
    if not name:
        raise ValueError("Workflow spec missing non-empty 'name'")
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("Workflow spec must include a non-empty 'steps' list")

    by_key: dict[str, dict[str, Any]] = {}
    for idx, st in enumerate(steps):
        if not isinstance(st, dict):
            raise ValueError(f"Step #{idx} must be an object")
        key = str(st.get("key") or "").strip()
        if not key or not STEP_KEY_RE.match(key):
            raise ValueError(f"Step #{idx} has invalid key: {key!r}")
        if key in by_key:
            raise ValueError(f"Duplicate step key: {key!r}")
        kind = str(st.get("kind") or "").strip()
        if kind not in VALID_KINDS:
            raise ValueError(f"Step {key!r} has invalid kind {kind!r} (expected one of {sorted(VALID_KINDS)})")
        if "max_attempts" in st:
            ma = st["max_attempts"]
            if not isinstance(ma, int) or ma < 1 or ma > MAX_ALLOWED_ATTEMPTS:
                raise ValueError(f"Step {key!r} max_attempts must be 1..{MAX_ALLOWED_ATTEMPTS}")
        if st.get("interrupt_before"):
            gate = str(st.get("gate") or "").strip()
            if not gate:
                raise ValueError(f"Step {key!r} has interrupt_before=true without non-empty 'gate'")
        if "when" in st and st["when"] is not None:
            validate_expr(st["when"])
        if "loop_if" in st and st["loop_if"] is not None:
            validate_expr(st["loop_if"])
        by_key[key] = st

    # Validate dependency references and loop targets
    for key, st in by_key.items():
        after = st.get("after") or []
        if not isinstance(after, list):
            raise ValueError(f"Step {key!r} 'after' must be a list of step keys")
        for dep in after:
            if dep not in by_key:
                raise ValueError(f"Step {key!r} depends on unknown step {dep!r}")
            if dep == key:
                raise ValueError(f"Step {key!r} cannot depend on itself in 'after'")
        if "loop_to" in st and st["loop_to"] is not None:
            lt = str(st["loop_to"]).strip()
            if lt not in by_key:
                raise ValueError(f"Step {key!r} loop_to unknown step {lt!r}")
            mr = st.get("max_rounds", 3)
            if not isinstance(mr, int) or mr < 1 or mr > MAX_ALLOWED_ROUNDS:
                raise ValueError(f"Step {key!r} max_rounds must be 1..{MAX_ALLOWED_ROUNDS}")

    # Verify `after` graph is acyclic (cycles must use explicit bounded `loop_to`)
    indeg = {k: len(by_key[k].get("after") or []) for k in by_key}
    children: dict[str, list[str]] = {k: [] for k in by_key}
    for k, st in by_key.items():
        for dep in st.get("after") or []:
            children[dep].append(k)
    q = deque(k for k, d in indeg.items() if d == 0)
    visited = 0
    while q:
        cur = q.popleft()
        visited += 1
        for nxt in children[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    if visited != len(by_key):
        raise ValueError("Workflow 'after' dependencies contain a cycle; declare cycles with bounded 'loop_to' + 'max_rounds'")

    return spec


def _loop_subgraph(spec: dict[str, Any], loop_to: str) -> list[str]:
    """Return ordered list of step keys reachable forward from `loop_to` via `after` edges."""
    order = [s["key"] for s in spec["steps"]]
    children: dict[str, list[str]] = {k: [] for k in order}
    for st in spec["steps"]:
        for dep in st.get("after") or []:
            children[dep].append(st["key"])
    reachable: set[str] = {loop_to}
    q = deque([loop_to])
    while q:
        cur = q.popleft()
        for nxt in children.get(cur, []):
            if nxt not in reachable:
                reachable.add(nxt)
                q.append(nxt)
    return [k for k in order if k in reachable]


def _append_event(
    conn: sqlite3.Connection,
    run_id: int,
    event_type: str,
    *,
    step_key: str | None = None,
    round_num: int | None = None,
    git_sha: str | None = None,
    payload: dict[str, Any] | None = None,
    state_snapshot: dict[str, Any] | None = None,
    ts: str,
) -> int:
    cur = conn.execute(
        "INSERT INTO wf_events (run_id, step_key, round, event_type, git_sha, payload_json, state_snapshot_json, ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            step_key,
            round_num,
            event_type,
            git_sha,
            json.dumps(payload or {}, sort_keys=True),
            json.dumps(state_snapshot, sort_keys=True) if state_snapshot is not None else None,
            ts,
        ),
    )
    return int(cur.lastrowid)


def _resolve_project_head(conn: sqlite3.Connection, project_id: str) -> tuple[str, Path | None]:
    import pcak
    proj = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if not proj:
        return "non-git", None
    groot = pcak.git_root_for(proj)
    if groot and groot.exists():
        return pcak.git_head(groot), groot
    lp = (proj["local_path"] or "").strip()
    return "non-git", (Path(lp) if lp and Path(lp).exists() else None)


def _extract_json_tail(text: str) -> dict[str, Any]:
    """Extract a trailing JSON object from receipt stdout if present (e.g. audit {p0,p1,notes})."""
    if not text:
        return {}
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    for ln in reversed(lines[-10:]):
        if ln.startswith("{") and ln.endswith("}"):
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue
    return {}


def _classify_receipt_failure(exit_code: int, stdout_tail: str) -> str:
    low = (stdout_tail or "").lower()
    if "secret scan failed" in low or ("schema" in low and "invalid" in low):
        return "non_retryable"
    if exit_code == 124 or "429" in low or "rate limit" in low or "sigterm" in low or "timed out" in low:
        return "retryable"
    return "non_retryable"


def _step_map_by_key(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["key"]: s for s in spec["steps"]}


def _latest_dep_step(
    conn: sqlite3.Connection,
    run_id: int,
    dep_key: str,
    max_round: int,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM wf_steps WHERE run_id=? AND step_key=? AND round<=? ORDER BY round DESC LIMIT 1",
        (run_id, dep_key, max_round),
    ).fetchone()


# --- Public Workflow Operations ---

def wf_start(
    conn: sqlite3.Connection,
    project_id: str,
    spec: dict[str, Any],
    *,
    now_dt: datetime | None = None,
    dispatch: bool = False,
    runner: Callable[..., Any] | None = None,
    emit: bool = False,
) -> dict[str, Any]:
    ensure_wf_schema(conn)
    validate_spec(spec)
    proj = conn.execute("SELECT id, status, repo_kind FROM projects WHERE id=?", (project_id,)).fetchone()
    if not proj:
        raise ValueError(f"unknown project: {project_id}")
    if proj["status"] == "archived":
        raise ValueError(f"project {project_id} is archived")

    dt = now_dt_utc(now_dt)
    ts = fmt_iso(dt)
    head_sha, _ = _resolve_project_head(conn, project_id)
    initial_state: dict[str, Any] = dict(spec.get("initial_state") or {})
    spec_text = json.dumps(spec, sort_keys=True)

    started_tx = _begin_immediate(conn)
    try:
        cur = conn.execute(
            "INSERT INTO wf_runs (project_id, name, spec_json, state_json, checkpoint_sha, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, ?)",
            (project_id, spec["name"], spec_text, json.dumps(initial_state, sort_keys=True), head_sha, ts, ts),
        )
        run_id = int(cur.lastrowid)
        for st in spec["steps"]:
            key = st["key"]
            max_att = int(st.get("max_attempts", 3))
            conn.execute(
                "INSERT INTO wf_steps (run_id, step_key, round, kind, status, idempotency_key, max_attempts, updated_at) "
                "VALUES (?, ?, 1, ?, 'PENDING', ?, ?, ?)",
                (run_id, key, st["kind"], f"{run_id}:{key}:r1", max_att, ts),
            )
        _append_event(
            conn,
            run_id,
            "RUN_STARTED",
            git_sha=head_sha,
            payload={"project_id": project_id, "name": spec["name"], "step_count": len(spec["steps"])},
            state_snapshot=initial_state,
            ts=ts,
        )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

    tick_res = wf_tick(conn, run_id=run_id, dispatch=dispatch, now_dt=dt, runner=runner, emit=emit)
    run_row = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
    ready = [
        r["step_key"]
        for r in conn.execute("SELECT step_key FROM wf_steps WHERE run_id=? AND status='READY' ORDER BY id ASC", (run_id,)).fetchall()
    ]
    return {
        "run_id": run_id,
        "name": run_row["name"],
        "project_id": project_id,
        "status": run_row["status"],
        "checkpoint_sha": run_row["checkpoint_sha"],
        "ready": ready,
        "tick": tick_res,
    }


def _schedule_retry_or_fail(
    conn: sqlite3.Connection,
    run_id: int,
    step: sqlite3.Row,
    state: dict[str, Any],
    checkpoint_sha: str | None,
    *,
    error_kind: str,
    reason: str,
    dt: datetime,
    ts: str,
) -> bool:
    """Schedule exponential backoff retry or fail closed. Returns True if run failed."""
    attempt = int(step["attempt"] or 0)
    max_attempts = int(step["max_attempts"] or 3)
    if error_kind == "retryable" and attempt < max_attempts:
        backoff_idx = min(max(attempt - 1, 0), len(RETRY_BACKOFF_SECS) - 1)
        delay_s = RETRY_BACKOFF_SECS[backoff_idx]
        next_retry = fmt_iso(dt + timedelta(seconds=delay_s))
        conn.execute(
            "UPDATE wf_steps SET status='PENDING', error_kind='retryable', next_retry_at=?, updated_at=? WHERE id=?",
            (next_retry, ts, step["id"]),
        )
        _append_event(
            conn,
            run_id,
            "RETRY_SCHEDULED",
            step_key=step["step_key"],
            round_num=step["round"],
            git_sha=checkpoint_sha,
            payload={
                "task_id": step["task_id"],
                "idempotency_key": step["idempotency_key"],
                "attempt": attempt,
                "max_attempts": max_attempts,
                "delay_seconds": delay_s,
                "next_retry_at": next_retry,
                "reason": reason,
            },
            ts=ts,
        )
        return False

    fail_result = {
        "reason": reason,
        "error_kind": "non_retryable" if error_kind != "retryable" else "retryable",
        "attempt": attempt,
        "max_attempts": max_attempts,
    }
    conn.execute(
        "UPDATE wf_steps SET status='FAILED', error_kind=?, next_retry_at=NULL, result_json=?, updated_at=? WHERE id=?",
        (
            "non_retryable" if error_kind != "retryable" else "retryable",
            json.dumps(fail_result, sort_keys=True),
            ts,
            step["id"],
        ),
    )
    _append_event(
        conn,
        run_id,
        "STEP_FAILED",
        step_key=step["step_key"],
        round_num=step["round"],
        git_sha=checkpoint_sha,
        payload=fail_result,
        state_snapshot=state,
        ts=ts,
    )
    conn.execute("UPDATE wf_runs SET status='FAILED', updated_at=? WHERE id=?", (ts, run_id))
    _append_event(
        conn,
        run_id,
        "RUN_FAILED",
        step_key=step["step_key"],
        round_num=step["round"],
        git_sha=checkpoint_sha,
        payload={"failed_step": step["step_key"], "round": step["round"], "reason": reason},
        state_snapshot=state,
        ts=ts,
    )
    return True


def _handle_step_passed(
    conn: sqlite3.Connection,
    run_id: int,
    spec: dict[str, Any],
    step: sqlite3.Row,
    step_spec: dict[str, Any],
    state: dict[str, Any],
    checkpoint_sha: str | None,
    *,
    output_sha: str | None,
    result_obj: dict[str, Any],
    ts: str,
) -> tuple[dict[str, Any], str | None, bool]:
    """Mark step PASSED, update state/checkpoint_sha, and handle bounded loop_to. Returns (state, sha, run_failed)."""
    next_sha = output_sha if (output_sha and output_sha != "non-git") else checkpoint_sha
    for k, v in result_obj.items():
        if k in ("p0", "p1", "findings", "notes") or (not k.startswith("_") and k not in ("task_id", "receipt_id", "head_sha")):
            if isinstance(v, (int, float, bool, str, list, dict)):
                state[k] = v

    conn.execute(
        "UPDATE wf_steps SET status='PASSED', error_kind=NULL, next_retry_at=NULL, output_sha=?, result_json=?, updated_at=? WHERE id=?",
        (output_sha, json.dumps(result_obj, sort_keys=True), ts, step["id"]),
    )
    conn.execute(
        "UPDATE wf_runs SET state_json=?, checkpoint_sha=?, updated_at=? WHERE id=?",
        (json.dumps(state, sort_keys=True), next_sha, ts, run_id),
    )
    _append_event(
        conn,
        run_id,
        "STEP_PASSED",
        step_key=step["step_key"],
        round_num=step["round"],
        git_sha=next_sha,
        payload=result_obj,
        state_snapshot=state,
        ts=ts,
    )

    loop_to = step_spec.get("loop_to")
    if not loop_to:
        return state, next_sha, False

    loop_if = step_spec.get("loop_if")
    should_loop = True if loop_if is None else eval_condition(loop_if, state, round_num=int(step["round"]))
    if not should_loop:
        return state, next_sha, False

    max_rounds = int(step_spec.get("max_rounds", 3))
    cur_round = int(step["round"])
    if cur_round >= max_rounds:
        exhausted_payload = {
            "reason": "max_rounds_exhausted",
            "round": cur_round,
            "max_rounds": max_rounds,
            "on_exhausted": step_spec.get("on_exhausted", "escalate_approver"),
        }
        conn.execute(
            "UPDATE wf_steps SET status='FAILED', error_kind='non_retryable', result_json=?, updated_at=? WHERE id=?",
            (json.dumps(exhausted_payload, sort_keys=True), ts, step["id"]),
        )
        _append_event(
            conn,
            run_id,
            "STEP_FAILED",
            step_key=step["step_key"],
            round_num=cur_round,
            git_sha=next_sha,
            payload=exhausted_payload,
            state_snapshot=state,
            ts=ts,
        )
        conn.execute("UPDATE wf_runs SET status='FAILED', updated_at=? WHERE id=?", (ts, run_id))
        _append_event(
            conn,
            run_id,
            "RUN_FAILED",
            step_key=step["step_key"],
            round_num=cur_round,
            git_sha=next_sha,
            payload=exhausted_payload,
            state_snapshot=state,
            ts=ts,
        )
        return state, next_sha, True

    next_round = cur_round + 1
    by_key = _step_map_by_key(spec)
    subgraph = _loop_subgraph(spec, loop_to)
    for k in subgraph:
        st_def = by_key[k]
        conn.execute(
            "INSERT OR IGNORE INTO wf_steps (run_id, step_key, round, kind, status, idempotency_key, max_attempts, updated_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?)",
            (run_id, k, next_round, st_def["kind"], f"{run_id}:{k}:r{next_round}", int(st_def.get("max_attempts", 3)), ts),
        )
    state["round"] = next_round
    conn.execute(
        "UPDATE wf_runs SET state_json=?, checkpoint_sha=?, updated_at=? WHERE id=?",
        (json.dumps(state, sort_keys=True), next_sha, ts, run_id),
    )
    _append_event(
        conn,
        run_id,
        "CYCLE_ADVANCED",
        step_key=step["step_key"],
        round_num=next_round,
        git_sha=next_sha,
        payload={"from": step["step_key"], "to": loop_to, "round": next_round, "max_rounds": max_rounds, "steps": subgraph},
        state_snapshot=state,
        ts=ts,
    )
    return state, next_sha, False


def _execute_fanin(
    conn: sqlite3.Connection,
    run: sqlite3.Row,
    step: sqlite3.Row,
    step_spec: dict[str, Any],
    deps: list[sqlite3.Row],
) -> tuple[dict[str, Any], str | None]:
    reduce_kind = str(step_spec.get("reduce") or "").strip()
    action = str(step_spec.get("action") or "").strip()
    latest_sha = run["checkpoint_sha"]
    for d in deps:
        if d["output_sha"] and d["output_sha"] != "non-git":
            latest_sha = d["output_sha"]

    if reduce_kind == "sum_p0_p1":
        p0 = 0
        p1 = 0
        findings: list[Any] = []
        for d in deps:
            try:
                res = json.loads(d["result_json"] or "{}")
            except json.JSONDecodeError:
                res = {}
            p0 += int(res.get("p0", 0) or 0)
            p1 += int(res.get("p1", 0) or 0)
            if isinstance(res.get("findings"), list):
                findings.extend(res["findings"])
            elif res.get("notes"):
                findings.append({"step": d["step_key"], "notes": res["notes"]})
        return {"p0": p0, "p1": p1, "findings": findings}, latest_sha

    if action == "merge_all_into_main":
        head_sha, _ = _resolve_project_head(conn, run["project_id"])
        if head_sha and head_sha != "non-git":
            latest_sha = head_sha
        return {
            "action": action,
            "merged_steps": [d["step_key"] for d in deps],
            "task_ids": [int(d["task_id"]) for d in deps if d["task_id"] is not None],
            "head_sha": latest_sha,
        }, latest_sha

    joined: dict[str, Any] = {}
    for d in deps:
        try:
            joined[d["step_key"]] = json.loads(d["result_json"] or "{}")
        except json.JSONDecodeError:
            joined[d["step_key"]] = {}
    return {"joined": joined}, latest_sha


def _tick_single_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    dispatch: bool,
    dt: datetime,
    runner: Callable[..., Any] | None,
    emit: bool,
    reaped_task_ids: set[int] | None = None,
) -> dict[str, Any]:
    import pcak

    reaped_set = reaped_task_ids or set()
    ts = fmt_iso(dt)
    run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["status"] != "RUNNING":
        return {"run_id": run_id, "status": run["status"] if run else "MISSING", "ready": [], "changed": False}

    spec = json.loads(run["spec_json"])
    by_key = _step_map_by_key(spec)
    state: dict[str, Any] = json.loads(run["state_json"] or "{}")
    checkpoint_sha: str | None = run["checkpoint_sha"]
    changed = False

    # 1. Sync RUNNING steps with linked tasks / dead PIDs / receipts
    running_steps = conn.execute(
        "SELECT * FROM wf_steps WHERE run_id=? AND status='RUNNING' ORDER BY id ASC",
        (run_id,),
    ).fetchall()
    for step in running_steps:
        tid = step["task_id"]
        if tid is None:
            continue
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            changed = True
            if _schedule_retry_or_fail(conn, run_id, step, state, checkpoint_sha, error_kind="non_retryable", reason="linked_task_missing", dt=dt, ts=ts):
                return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
            continue

        dead_reaped = int(tid) in reaped_set
        if task["status"] == "CLAIMED" and task["pid"] is not None and not pcak.pid_alive(int(task["pid"])):
            conn.execute("UPDATE tasks SET status='OPEN', pid=NULL, updated_at=? WHERE id=? AND status='CLAIMED'", (ts, tid))
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            dead_reaped = True

        if task["status"] == "CANCELLED":
            changed = True
            if _schedule_retry_or_fail(
                conn, run_id, step, state, checkpoint_sha,
                error_kind="non_retryable", reason=f"task_cancelled:{task['cancel_reason'] or 'cancelled'}", dt=dt, ts=ts,
            ):
                return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
            continue

        receipt = conn.execute("SELECT * FROM receipts WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()

        if task["status"] in ("VERIFIED", "MERGED"):
            if task["status"] == "MERGED" or (receipt and int(receipt["exit_code"]) == 0):
                changed = True
                out_sha = task["head_sha"] or (receipt["head_sha"] if receipt else None) or checkpoint_sha
                res_obj: dict[str, Any] = {"task_id": int(tid), "head_sha": out_sha}
                if receipt:
                    res_obj["receipt_id"] = int(receipt["id"])
                    parsed_tail = _extract_json_tail(receipt["stdout_tail"] or "")
                    res_obj.update(parsed_tail)
                try:
                    existing_res = json.loads(step["result_json"] or "{}")
                    if isinstance(existing_res, dict):
                        for ek, ev in existing_res.items():
                            res_obj.setdefault(ek, ev)
                except json.JSONDecodeError:
                    pass
                state, checkpoint_sha, failed = _handle_step_passed(
                    conn, run_id, spec, step, by_key[step["step_key"]], state, checkpoint_sha,
                    output_sha=out_sha, result_obj=res_obj, ts=ts,
                )
                if failed:
                    return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
                continue

        if dead_reaped:
            changed = True
            if _schedule_retry_or_fail(conn, run_id, step, state, checkpoint_sha, error_kind="retryable", reason="dead_pid_reaped", dt=dt, ts=ts):
                return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
            continue

        if receipt and int(receipt["exit_code"]) != 0 and task["status"] == "OPEN":
            changed = True
            err_kind = _classify_receipt_failure(int(receipt["exit_code"]), receipt["stdout_tail"] or "")
            reason = f"receipt_exit_{receipt['exit_code']}"
            if _schedule_retry_or_fail(conn, run_id, step, state, checkpoint_sha, error_kind=err_kind, reason=reason, dt=dt, ts=ts):
                return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}

    # 2. Fixpoint advancement of PENDING steps (timers, all_of barriers, when, fanin, interrupt_before)
    for _ in range(len(spec["steps"]) * 4 + 4):
        progressed = False
        run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
        if run["status"] != "RUNNING":
            break

        pending_steps = conn.execute(
            "SELECT * FROM wf_steps WHERE run_id=? AND status='PENDING' ORDER BY round ASC, id ASC",
            (run_id,),
        ).fetchall()
        for step in pending_steps:
            st_def = by_key[step["step_key"]]
            if step["next_retry_at"]:
                retry_dt = parse_iso(step["next_retry_at"])
                if retry_dt and dt < retry_dt:
                    continue
                conn.execute(
                    "UPDATE wf_steps SET status='READY', next_retry_at=NULL, updated_at=? WHERE id=?",
                    (ts, step["id"]),
                )
                _append_event(
                    conn,
                    run_id,
                    "STEP_READY",
                    step_key=step["step_key"],
                    round_num=step["round"],
                    git_sha=checkpoint_sha,
                    payload={"idempotency_key": step["idempotency_key"], "task_id": step["task_id"], "retry": True},
                    ts=ts,
                )
                changed = progressed = True
                continue

            dep_keys = st_def.get("after") or []
            deps: list[sqlite3.Row] = []
            blocked = False
            any_skipped = False
            for dk in dep_keys:
                drow = _latest_dep_step(conn, run_id, dk, int(step["round"]))
                if not drow:
                    blocked = True
                    break
                if drow["status"] == "SKIPPED":
                    any_skipped = True
                elif drow["status"] != "PASSED":
                    blocked = True
                    break
                deps.append(drow)
            if blocked:
                continue

            if any_skipped:
                conn.execute("UPDATE wf_steps SET status='SKIPPED', updated_at=? WHERE id=?", (ts, step["id"]))
                _append_event(
                    conn,
                    run_id,
                    "STEP_SKIPPED",
                    step_key=step["step_key"],
                    round_num=step["round"],
                    git_sha=checkpoint_sha,
                    payload={"reason": "upstream_skipped"},
                    state_snapshot=state,
                    ts=ts,
                )
                changed = progressed = True
                continue

            when_expr = st_def.get("when")
            if when_expr is not None and not eval_condition(when_expr, state, round_num=int(step["round"])):
                conn.execute("UPDATE wf_steps SET status='SKIPPED', updated_at=? WHERE id=?", (ts, step["id"]))
                _append_event(
                    conn,
                    run_id,
                    "STEP_SKIPPED",
                    step_key=step["step_key"],
                    round_num=step["round"],
                    git_sha=checkpoint_sha,
                    payload={"when": when_expr, "matched": False},
                    state_snapshot=state,
                    ts=ts,
                )
                changed = progressed = True
                continue

            # First-class `interrupt_before` approver gate
            if st_def.get("interrupt_before"):
                gate_name = str(st_def["gate"])
                approved_gates = state.get("_approved_gates") or {}
                gate_token = f"{gate_name}:r{step['round']}"
                if approved_gates.get(gate_token) != checkpoint_sha:
                    conn.execute("UPDATE wf_steps SET status='INTERRUPTED', updated_at=? WHERE id=?", (ts, step["id"]))
                    conn.execute(
                        "UPDATE wf_runs SET status='INTERRUPTED', interrupt_gate=?, checkpoint_sha=?, state_json=?, updated_at=? WHERE id=?",
                        (gate_name, checkpoint_sha, json.dumps(state, sort_keys=True), ts, run_id),
                    )
                    _append_event(
                        conn,
                        run_id,
                        "INTERRUPT_HIT",
                        step_key=step["step_key"],
                        round_num=step["round"],
                        git_sha=checkpoint_sha,
                        payload={"gate": gate_name, "step_key": step["step_key"], "round": step["round"], "checkpoint_sha": checkpoint_sha},
                        state_snapshot=state,
                        ts=ts,
                    )
                    changed = progressed = True
                    break

            if step["kind"] == "fanin":
                res_obj, out_sha = _execute_fanin(conn, run, step, st_def, deps)
                state, checkpoint_sha, failed = _handle_step_passed(
                    conn, run_id, spec, step, st_def, state, checkpoint_sha,
                    output_sha=out_sha, result_obj=res_obj, ts=ts,
                )
                changed = progressed = True
                if failed:
                    return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
                continue

            conn.execute("UPDATE wf_steps SET status='READY', input_sha=?, updated_at=? WHERE id=?", (checkpoint_sha, ts, step["id"]))
            _append_event(
                conn,
                run_id,
                "STEP_READY",
                step_key=step["step_key"],
                round_num=step["round"],
                git_sha=checkpoint_sha,
                payload={"idempotency_key": step["idempotency_key"], "kind": step["kind"]},
                ts=ts,
            )
            changed = progressed = True

        # Optional dispatch of READY steps when requested
        if dispatch and conn.execute("SELECT status FROM wf_runs WHERE id=?", (run_id,)).fetchone()["status"] == "RUNNING":
            ready_steps = conn.execute(
                "SELECT * FROM wf_steps WHERE run_id=? AND status='READY' ORDER BY round ASC, id ASC",
                (run_id,),
            ).fetchall()
            for step in ready_steps:
                st_def = by_key[step["step_key"]]
                new_attempt = int(step["attempt"] or 0) + 1
                tid = step["task_id"]
                if step["kind"] in ("task", "audit") and tid is None:
                    cur = conn.execute(
                        "INSERT INTO tasks (project_id, verbatim_ask, check_cmd, status, urgency, cpu, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'OPEN', 'normal', ?, ?, ?)",
                        (run["project_id"], st_def.get("ask") or step["step_key"], st_def.get("check"), st_def.get("cpu"), ts, ts),
                    )
                    tid = int(cur.lastrowid)
                conn.execute(
                    "UPDATE wf_steps SET status='RUNNING', task_id=?, attempt=?, input_sha=?, error_kind=NULL, next_retry_at=NULL, updated_at=? WHERE id=?",
                    (tid, new_attempt, checkpoint_sha, ts, step["id"]),
                )
                _append_event(
                    conn,
                    run_id,
                    "STEP_RUNNING",
                    step_key=step["step_key"],
                    round_num=step["round"],
                    git_sha=checkpoint_sha,
                    payload={"task_id": tid, "attempt": new_attempt, "idempotency_key": step["idempotency_key"]},
                    ts=ts,
                )
                changed = progressed = True

                step_fresh = conn.execute("SELECT * FROM wf_steps WHERE id=?", (step["id"],)).fetchone()
                if runner is not None:
                    out = runner(conn, run, step_fresh, st_def)
                    if isinstance(out, dict):
                        if out.get("ok"):
                            state, checkpoint_sha, failed = _handle_step_passed(
                                conn, run_id, spec, step_fresh, st_def, state, checkpoint_sha,
                                output_sha=out.get("output_sha") or checkpoint_sha,
                                result_obj=dict(out.get("result") or {}),
                                ts=ts,
                            )
                            if failed:
                                return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
                        elif out.get("ok") is False:
                            if _schedule_retry_or_fail(
                                conn, run_id, step_fresh, state, checkpoint_sha,
                                error_kind=out.get("error_kind", "non_retryable"),
                                reason=str(out.get("reason") or "runner_failed"),
                                dt=dt, ts=ts,
                            ):
                                return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
                elif step["kind"] in ("shell", "gate") and st_def.get("cmd"):
                    _, cwd = _resolve_project_head(conn, run["project_id"])
                    res = subprocess.run(
                        st_def["cmd"],
                        shell=True,
                        cwd=str(cwd or Path.home()),
                        env=pcak.sanitized_env(),
                        capture_output=True,
                        text=True,
                    )
                    combined = ((res.stdout or "") + (res.stderr or ""))[-4000:]
                    if res.returncode == 0:
                        head_after, _ = _resolve_project_head(conn, run["project_id"])
                        res_obj = {"exit_code": 0, **_extract_json_tail(combined)}
                        state, checkpoint_sha, failed = _handle_step_passed(
                            conn, run_id, spec, step_fresh, st_def, state, checkpoint_sha,
                            output_sha=head_after if head_after != "non-git" else checkpoint_sha,
                            result_obj=res_obj, ts=ts,
                        )
                        if failed:
                            return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}
                    else:
                        err_kind = _classify_receipt_failure(res.returncode, combined)
                        if _schedule_retry_or_fail(
                            conn, run_id, step_fresh, state, checkpoint_sha,
                            error_kind=err_kind, reason=f"shell_exit_{res.returncode}", dt=dt, ts=ts,
                        ):
                            return {"run_id": run_id, "status": "FAILED", "ready": [], "changed": True}

        if not progressed:
            break

    # 3. Check if run has completed cleanly
    run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
    if run["status"] == "RUNNING":
        unfinished = conn.execute(
            "SELECT COUNT(*) FROM wf_steps WHERE run_id=? AND status IN ('PENDING','READY','RUNNING','INTERRUPTED','FAILED')",
            (run_id,),
        ).fetchone()[0]
        if unfinished == 0:
            conn.execute(
                "UPDATE wf_runs SET status='COMPLETED', state_json=?, checkpoint_sha=?, updated_at=? WHERE id=?",
                (json.dumps(state, sort_keys=True), checkpoint_sha, ts, run_id),
            )
            _append_event(
                conn,
                run_id,
                "RUN_COMPLETED",
                git_sha=checkpoint_sha,
                payload={"name": run["name"]},
                state_snapshot=state,
                ts=ts,
            )
            changed = True

    run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
    ready_rows = conn.execute(
        "SELECT step_key, round FROM wf_steps WHERE run_id=? AND status='READY' ORDER BY round ASC, id ASC",
        (run_id,),
    ).fetchall()
    ready_list = [{"step_key": r["step_key"], "round": int(r["round"])} for r in ready_rows]
    if emit:
        for rr in ready_list:
            print(f"WF_READY: run=#{run_id} step={rr['step_key']} r{rr['round']}")
        if run["status"] == "INTERRUPTED" and run["interrupt_gate"]:
            print(f"WF_INTERRUPTED: run=#{run_id} gate={run['interrupt_gate']} sha={(run['checkpoint_sha'] or '')[:12]}")
    return {
        "run_id": run_id,
        "status": run["status"],
        "checkpoint_sha": run["checkpoint_sha"],
        "interrupt_gate": run["interrupt_gate"],
        "ready": ready_list,
        "changed": changed,
    }


def wf_attach(
    conn: sqlite3.Connection,
    run_id: int,
    step_key: str,
    task_id: int,
    *,
    round_num: int | None = None,
    dispatch: bool = False,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Attach an existing PCAK task to a workflow task/audit step and tick the workflow."""
    ensure_wf_schema(conn)
    dt = now_dt or datetime.now(timezone.utc)
    ts = fmt_iso(dt)
    clean_key = (step_key or "").strip()
    if not clean_key:
        raise ValueError("step_key cannot be empty")

    started_tx = _begin_immediate(conn)
    try:
        run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise ValueError(f"workflow run #{run_id} not found")
        if run["status"] not in ("RUNNING", "INTERRUPTED"):
            raise ValueError(f"workflow run #{run_id} is {run['status']} (must be RUNNING or INTERRUPTED)")

        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise ValueError(f"task #{task_id} not found")
        if str(task["project_id"] or "").lower() != str(run["project_id"] or "").lower():
            raise ValueError(
                f"project mismatch: task #{task_id} belongs to '{task['project_id']}', "
                f"workflow #{run_id} belongs to '{run['project_id']}'"
            )

        if round_num is not None:
            step = conn.execute(
                "SELECT * FROM wf_steps WHERE run_id=? AND step_key=? AND round=?",
                (run_id, clean_key, int(round_num)),
            ).fetchone()
        else:
            step = conn.execute(
                "SELECT * FROM wf_steps WHERE run_id=? AND step_key=? ORDER BY round DESC, id DESC LIMIT 1",
                (run_id, clean_key),
            ).fetchone()
        if not step:
            raise ValueError(f"step {clean_key!r} not found in workflow run #{run_id}")
        if step["kind"] not in ("task", "audit"):
            raise ValueError(f"step {clean_key!r} has kind={step['kind']!r} (only 'task' or 'audit' steps accept task attachment)")
        if step["status"] not in ("PENDING", "READY", "RUNNING"):
            raise ValueError(f"step {clean_key!r} r{step['round']} is {step['status']} (cannot attach task)")
        existing_tid = step["task_id"]
        if existing_tid is not None and int(existing_tid) != int(task_id):
            raise ValueError(f"step {clean_key!r} r{step['round']} is already attached to task #{existing_tid}")

        attempt = max(1, int(step["attempt"] or 0))
        conn.execute(
            "UPDATE wf_steps SET task_id=?, status='RUNNING', attempt=?, error_kind=NULL, next_retry_at=NULL, updated_at=? WHERE id=?",
            (int(task_id), attempt, ts, step["id"]),
        )
        _append_event(
            conn,
            run_id,
            "STEP_ATTACHED",
            step_key=step["step_key"],
            round_num=int(step["round"]),
            git_sha=run["checkpoint_sha"],
            payload={
                "task_id": int(task_id),
                "task_status": task["status"],
                "idempotency_key": step["idempotency_key"],
            },
            ts=ts,
        )
        attached_round = int(step["round"])
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

    tick_res = wf_tick(conn, run_id=run_id, dispatch=dispatch, now_dt=dt, emit=False)
    updated_run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
    updated_step = conn.execute(
        "SELECT status, output_sha FROM wf_steps WHERE run_id=? AND step_key=? AND round=?",
        (run_id, clean_key, attached_round),
    ).fetchone()
    return {
        "run_id": int(run_id),
        "step_key": clean_key,
        "round": attached_round,
        "task_id": int(task_id),
        "step_status": updated_step["status"] if updated_step else "RUNNING",
        "output_sha": updated_step["output_sha"] if updated_step else None,
        "status": updated_run["status"],
        "checkpoint_sha": updated_run["checkpoint_sha"],
        "tick": tick_res,
    }


def wf_tick(
    conn: sqlite3.Connection,
    run_id: int | None = None,
    *,
    dispatch: bool = False,
    now_dt: datetime | None = None,
    runner: Callable[..., Any] | None = None,
    emit: bool = False,
    reaped_task_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Idempotent workflow advance. Fast <1ms no-op when no RUNNING workflows exist."""
    try:
        if run_id is not None:
            run_ids = [int(r["id"]) for r in conn.execute("SELECT id FROM wf_runs WHERE id=? AND status='RUNNING'", (run_id,)).fetchall()]
        else:
            run_ids = [int(r["id"]) for r in conn.execute("SELECT id FROM wf_runs WHERE status='RUNNING' ORDER BY id ASC").fetchall()]
    except sqlite3.OperationalError:
        ensure_wf_schema(conn)
        run_ids = []

    if not run_ids:
        return {"ticked": 0, "runs": []}

    dt = now_dt_utc(now_dt)
    results: list[dict[str, Any]] = []
    started_tx = _begin_immediate(conn)
    try:
        for rid in run_ids:
            results.append(
                _tick_single_run(
                    conn,
                    rid,
                    dispatch=dispatch,
                    dt=dt,
                    runner=runner,
                    emit=emit,
                    reaped_task_ids=reaped_task_ids,
                )
            )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    return {"ticked": len(results), "runs": results}


def wf_resume(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    approve_gate: str | None = None,
    sha: str | None = None,
    signal_name: str | None = None,
    signal_payload: dict[str, Any] | None = None,
    dispatch: bool = False,
    now_dt: datetime | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    ensure_wf_schema(conn)
    if not approve_gate and not signal_name:
        raise ValueError("Specify --approve <gate> or --signal <name>")

    dt = now_dt_utc(now_dt)
    ts = fmt_iso(dt)
    started_tx = _begin_immediate(conn)
    try:
        run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise ValueError(f"workflow run #{run_id} not found")
        state: dict[str, Any] = json.loads(run["state_json"] or "{}")
        checkpoint_sha = run["checkpoint_sha"]

        if approve_gate:
            if run["status"] != "INTERRUPTED":
                raise ValueError(f"workflow run #{run_id} is {run['status']}, not INTERRUPTED")
            if run["interrupt_gate"] != approve_gate:
                raise ValueError(
                    f"workflow run #{run_id} is gated on {run['interrupt_gate']!r}, not {approve_gate!r}"
                )
            if not sha or sha.strip() != (checkpoint_sha or ""):
                raise ValueError(
                    f"SHA mismatch for gate {approve_gate!r}: provided={sha!r} expected={checkpoint_sha!r}"
                )
            int_step = conn.execute(
                "SELECT * FROM wf_steps WHERE run_id=? AND status='INTERRUPTED' ORDER BY round DESC, id ASC LIMIT 1",
                (run_id,),
            ).fetchone()
            if not int_step:
                raise ValueError(f"workflow run #{run_id} has no INTERRUPTED step")
            approved = dict(state.get("_approved_gates") or {})
            approved[f"{approve_gate}:r{int_step['round']}"] = checkpoint_sha
            state["_approved_gates"] = approved
            conn.execute(
                "UPDATE wf_steps SET status='READY', input_sha=?, updated_at=? WHERE id=?",
                (checkpoint_sha, ts, int_step["id"]),
            )
            conn.execute(
                "UPDATE wf_runs SET status='RUNNING', interrupt_gate=NULL, state_json=?, updated_at=? WHERE id=?",
                (json.dumps(state, sort_keys=True), ts, run_id),
            )
            _append_event(
                conn,
                run_id,
                "SIGNAL_RECEIVED",
                step_key=int_step["step_key"],
                round_num=int_step["round"],
                git_sha=checkpoint_sha,
                payload={"approve": approve_gate, "sha": checkpoint_sha},
                state_snapshot=state,
                ts=ts,
            )
        else:
            assert signal_name is not None
            signals = dict(state.get("signals") or {})
            signals[signal_name] = signal_payload if signal_payload is not None else True
            state["signals"] = signals
            if run["status"] == "INTERRUPTED" and run["interrupt_gate"] == signal_name:
                if sha is not None and sha.strip() != (checkpoint_sha or ""):
                    raise ValueError(
                        f"SHA mismatch for signal {signal_name!r}: provided={sha!r} expected={checkpoint_sha!r}"
                    )
                int_step = conn.execute(
                    "SELECT * FROM wf_steps WHERE run_id=? AND status='INTERRUPTED' ORDER BY round DESC, id ASC LIMIT 1",
                    (run_id,),
                ).fetchone()
                if int_step:
                    approved = dict(state.get("_approved_gates") or {})
                    approved[f"{signal_name}:r{int_step['round']}"] = checkpoint_sha
                    state["_approved_gates"] = approved
                    conn.execute("UPDATE wf_steps SET status='READY', updated_at=? WHERE id=?", (ts, int_step["id"]))
                conn.execute(
                    "UPDATE wf_runs SET status='RUNNING', interrupt_gate=NULL, state_json=?, updated_at=? WHERE id=?",
                    (json.dumps(state, sort_keys=True), ts, run_id),
                )
            else:
                conn.execute(
                    "UPDATE wf_runs SET state_json=?, updated_at=? WHERE id=?",
                    (json.dumps(state, sort_keys=True), ts, run_id),
                )
            _append_event(
                conn,
                run_id,
                "SIGNAL_RECEIVED",
                git_sha=checkpoint_sha,
                payload={"signal": signal_name, "data": signal_payload or {}},
                state_snapshot=state,
                ts=ts,
            )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

    tick_res = wf_tick(conn, run_id=run_id, dispatch=dispatch, now_dt=dt, runner=runner)
    run_after = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
    return {
        "run_id": run_id,
        "status": run_after["status"],
        "checkpoint_sha": run_after["checkpoint_sha"],
        "interrupt_gate": run_after["interrupt_gate"],
        "tick": tick_res,
    }


def wf_fork(
    conn: sqlite3.Connection,
    run_id: int,
    at_seq: int,
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    ensure_wf_schema(conn)
    dt = now_dt_utc(now_dt)
    ts = fmt_iso(dt)

    started_tx = _begin_immediate(conn)
    try:
        orig = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
        if not orig:
            raise ValueError(f"workflow run #{run_id} not found")
        ev = conn.execute("SELECT * FROM wf_events WHERE run_id=? AND seq=?", (run_id, at_seq)).fetchone()
        if not ev:
            raise ValueError(f"event seq={at_seq} not found on workflow run #{run_id}")

        snap_row = ev if ev["state_snapshot_json"] is not None else conn.execute(
            "SELECT * FROM wf_events WHERE run_id=? AND seq<=? AND state_snapshot_json IS NOT NULL ORDER BY seq DESC LIMIT 1",
            (run_id, at_seq),
        ).fetchone()
        snap_state_str = snap_row["state_snapshot_json"] if snap_row else "{}"
        snap_state = json.loads(snap_state_str)
        git_sha = ev["git_sha"] or (snap_row["git_sha"] if snap_row else None) or orig["checkpoint_sha"]
        spec = json.loads(orig["spec_json"])
        by_key = _step_map_by_key(spec)

        cur = conn.execute(
            "INSERT INTO wf_runs (project_id, name, spec_json, state_json, checkpoint_sha, status, parent_run_id, forked_from_seq, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?)",
            (orig["project_id"], orig["name"], orig["spec_json"], snap_state_str, git_sha, run_id, at_seq, ts, ts),
        )
        new_run_id = int(cur.lastrowid)

        step_states: dict[tuple[str, int], tuple[str, str, str | None]] = {
            (st["key"], 1): ("PENDING", "{}", None) for st in spec["steps"]
        }
        prior_events = conn.execute(
            "SELECT * FROM wf_events WHERE run_id=? AND seq<=? ORDER BY seq ASC",
            (run_id, at_seq),
        ).fetchall()
        for pe in prior_events:
            et = pe["event_type"]
            sk = pe["step_key"]
            rn = int(pe["round"] or 1)
            if et == "CYCLE_ADVANCED":
                pl = json.loads(pe["payload_json"] or "{}")
                for k in pl.get("steps") or []:
                    if k in by_key:
                        step_states.setdefault((k, rn), ("PENDING", "{}", None))
            elif et == "STEP_PASSED" and sk:
                step_states[(sk, rn)] = ("PASSED", pe["payload_json"] or "{}", pe["git_sha"])
            elif et == "STEP_SKIPPED" and sk:
                step_states[(sk, rn)] = ("SKIPPED", pe["payload_json"] or "{}", pe["git_sha"])

        for (sk, rn), (st_status, res_json, out_sha) in sorted(step_states.items(), key=lambda x: (x[0][1], x[0][0])):
            st_def = by_key[sk]
            conn.execute(
                "INSERT INTO wf_steps (run_id, step_key, round, kind, status, idempotency_key, max_attempts, output_sha, result_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_run_id, sk, rn, st_def["kind"], st_status, f"{new_run_id}:{sk}:r{rn}", int(st_def.get("max_attempts", 3)), out_sha, res_json, ts),
            )

        _append_event(
            conn,
            new_run_id,
            "FORKED",
            git_sha=git_sha,
            payload={"source_run_id": run_id, "at_seq": at_seq},
            state_snapshot=snap_state,
            ts=ts,
        )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

    tick_res = wf_tick(conn, run_id=new_run_id, now_dt=dt)
    return {
        "run_id": new_run_id,
        "parent_run_id": run_id,
        "forked_from_seq": at_seq,
        "checkpoint_sha": git_sha,
        "state": snap_state,
        "tick": tick_res,
    }


def wf_continue(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    new_spec: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Continue-As-New: freeze old run as CONTINUED and start a compact successor run."""
    ensure_wf_schema(conn)
    dt = now_dt_utc(now_dt)
    ts = fmt_iso(dt)

    started_tx = _begin_immediate(conn)
    try:
        old = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
        if not old:
            raise ValueError(f"workflow run #{run_id} not found")
        if old["status"] == "CONTINUED":
            raise ValueError(f"workflow run #{run_id} is already CONTINUED")

        spec = validate_spec(new_spec) if new_spec is not None else json.loads(old["spec_json"])
        old_state = json.loads(old["state_json"] or "{}")
        distilled: dict[str, Any] = {
            k: v for k, v in old_state.items()
            if not str(k).startswith("_")
        }
        distilled["continued_from_run_id"] = run_id
        distilled.pop("round", None)
        sha = old["checkpoint_sha"]

        cur = conn.execute(
            "INSERT INTO wf_runs (project_id, name, spec_json, state_json, checkpoint_sha, status, parent_run_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?)",
            (
                old["project_id"],
                spec["name"],
                json.dumps(spec, sort_keys=True),
                json.dumps(distilled, sort_keys=True),
                sha,
                run_id,
                ts,
                ts,
            ),
        )
        new_run_id = int(cur.lastrowid)
        for st in spec["steps"]:
            k = st["key"]
            conn.execute(
                "INSERT INTO wf_steps (run_id, step_key, round, kind, status, idempotency_key, max_attempts, updated_at) "
                "VALUES (?, ?, 1, ?, 'PENDING', ?, ?, ?)",
                (new_run_id, k, st["kind"], f"{new_run_id}:{k}:r1", int(st.get("max_attempts", 3)), ts),
            )

        conn.execute(
            "UPDATE wf_runs SET status='CONTINUED', interrupt_gate=NULL, updated_at=? WHERE id=?",
            (ts, run_id),
        )
        _append_event(
            conn,
            run_id,
            "CONTINUED_AS_NEW",
            git_sha=sha,
            payload={"successor_run_id": new_run_id},
            state_snapshot=distilled,
            ts=ts,
        )
        _append_event(
            conn,
            new_run_id,
            "RUN_STARTED",
            git_sha=sha,
            payload={"continued_from_run_id": run_id, "name": spec["name"]},
            state_snapshot=distilled,
            ts=ts,
        )
        if started_tx:
            conn.commit()
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

    tick_res = wf_tick(conn, run_id=new_run_id, now_dt=dt)
    return {
        "old_run_id": run_id,
        "new_run_id": new_run_id,
        "checkpoint_sha": sha,
        "state": distilled,
        "tick": tick_res,
    }


# --- Compact Frontier Status & Inbox Formatting ---

def wf_status_data(conn: sqlite3.Connection, run_id: int | None = None, include_all: bool = False) -> dict[str, Any]:
    ensure_wf_schema(conn)
    if run_id is not None:
        run = conn.execute("SELECT * FROM wf_runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            raise ValueError(f"workflow run #{run_id} not found")
        runs = [run]
    else:
        where = "" if include_all else "WHERE status IN ('RUNNING','INTERRUPTED')"
        runs = conn.execute(f"SELECT * FROM wf_runs {where} ORDER BY id DESC LIMIT 10").fetchall()

    out_runs: list[dict[str, Any]] = []
    for r in runs:
        steps = [
            dict(s)
            for s in conn.execute(
                "SELECT step_key, round, kind, status, task_id, attempt, max_attempts, error_kind, next_retry_at, output_sha, result_json "
                "FROM wf_steps WHERE run_id=? ORDER BY round ASC, id ASC",
                (r["id"],),
            ).fetchall()
        ]
        max_round = max((int(s["round"]) for s in steps), default=1)
        last_ev = conn.execute(
            "SELECT seq, event_type, ts FROM wf_events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
            (r["id"],),
        ).fetchone()
        out_runs.append({
            "id": int(r["id"]),
            "project_id": r["project_id"],
            "name": r["name"],
            "status": r["status"],
            "round": max_round,
            "checkpoint_sha": r["checkpoint_sha"],
            "interrupt_gate": r["interrupt_gate"],
            "parent_run_id": r["parent_run_id"],
            "forked_from_seq": r["forked_from_seq"],
            "state": json.loads(r["state_json"] or "{}"),
            "last_seq": int(last_ev["seq"]) if last_ev else 0,
            "steps": steps,
        })
    return {"runs": out_runs}


def format_wf_status(data: dict[str, Any]) -> str:
    runs = data.get("runs") or []
    if not runs:
        return "(no active workflows)"
    lines: list[str] = []
    for r in runs:
        sha = (r["checkpoint_sha"] or "n/a")[:12]
        gate = f" gate={r['interrupt_gate']}" if r.get("interrupt_gate") else ""
        parent = f" parent=#{r['parent_run_id']}" if r.get("parent_run_id") else ""
        fork = f"@seq={r['forked_from_seq']}" if r.get("forked_from_seq") else ""
        lines.append(
            f"WF #{r['id']} [{r['status']}] {r['name']} ({r['project_id']}) r{r['round']} sha={sha}{gate}{parent}{fork} seq={r['last_seq']}"
        )
        latest_by_key: dict[str, dict[str, Any]] = {}
        for s in r["steps"]:
            latest_by_key[s["step_key"]] = s
        by_status: dict[str, list[str]] = {}
        for k, s in latest_by_key.items():
            tag = f"{k}:r{s['round']}"
            if s["task_id"]:
                tag += f"(#{s['task_id']})"
            if s["next_retry_at"]:
                tag += f"[retry@{s['next_retry_at']}]"
            by_status.setdefault(s["status"], []).append(tag)
        for st in ("INTERRUPTED", "FAILED", "RUNNING", "READY", "PENDING", "PASSED", "SKIPPED"):
            if st in by_status:
                lines.append(f"  {st}: {', '.join(by_status[st][:8])}")
        if len(lines) >= 12 and len(runs) == 1:
            break
    return "\n".join(lines[:12] if len(runs) == 1 else lines)


def format_inbox_workflows(conn: sqlite3.Connection, project_id: str | None = None) -> list[str]:
    try:
        clauses = ["status IN ('RUNNING','INTERRUPTED')"]
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        rows = conn.execute(
            f"SELECT id, project_id, name, status, checkpoint_sha, interrupt_gate FROM wf_runs "
            f"WHERE {' AND '.join(clauses)} ORDER BY id ASC LIMIT 5",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    if not rows:
        return []
    lines = ["--- active workflows ---"]
    for r in rows:
        steps = conn.execute(
            "SELECT step_key, round, status FROM wf_steps WHERE run_id=? ORDER BY round ASC, id ASC",
            (r["id"],),
        ).fetchall()
        frontier = [f"{s['step_key']}[{s['status']}]" for s in steps if s["status"] in ("READY", "RUNNING", "INTERRUPTED")]
        sha = (r["checkpoint_sha"] or "n/a")[:12]
        gate = f" gate={r['interrupt_gate']}" if r["interrupt_gate"] else ""
        front_txt = ", ".join(frontier[:4]) or "idle"
        lines.append(f"WF #{r['id']} [{r['status']}] {r['project_id']}/{r['name']} sha={sha}{gate} | {front_txt}")
    return lines


# --- CLI Dispatch Entry Point ---

def cmd_wf(args: Any) -> int:
    import pcak

    _, db_path = pcak.resolve_paths(args)
    sub = args.wf_cmd
    with pcak.closing(pcak.connect(db_path)) as conn:
        pcak.ensure_schema(conn)
        try:
            if sub == "start":
                raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
                spec = json.loads(raw)
                res = wf_start(conn, args.project, spec, dispatch=getattr(args, "dispatch", False))
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(
                        f"OK wf start #{res['run_id']} name={res['name']} project={res['project_id']} "
                        f"status={res['status']} sha={(res['checkpoint_sha'] or '')[:12]} ready={','.join(res['ready']) or 'none'}"
                    )
                return 0

            if sub == "attach":
                res = wf_attach(
                    conn,
                    args.run_id,
                    args.step_key,
                    args.task_id,
                    round_num=getattr(args, "round", None),
                    dispatch=getattr(args, "dispatch", False),
                )
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(
                        f"OK wf attach #{res['run_id']} {res['step_key']}:r{res['round']} <- #{res['task_id']} "
                        f"step={res['step_status']} run={res['status']} sha={(res['checkpoint_sha'] or '')[:12]}"
                    )
                return 0

            if sub == "tick":
                res = wf_tick(
                    conn,
                    run_id=getattr(args, "run_id", None),
                    dispatch=getattr(args, "dispatch", False),
                    emit=not getattr(args, "json", False),
                )
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(f"OK wf tick runs={res['ticked']}")
                return 0

            if sub == "status":
                data = wf_status_data(
                    conn,
                    run_id=getattr(args, "run_id", None),
                    include_all=getattr(args, "all", False),
                )
                if getattr(args, "json", False):
                    print(json.dumps(data, indent=2))
                else:
                    print(format_wf_status(data))
                return 0

            if sub == "resume":
                sig_payload = json.loads(args.payload) if getattr(args, "payload", None) else None
                res = wf_resume(
                    conn,
                    args.run_id,
                    approve_gate=getattr(args, "approve", None),
                    sha=getattr(args, "sha", None),
                    signal_name=getattr(args, "signal", None),
                    signal_payload=sig_payload,
                    dispatch=getattr(args, "dispatch", False),
                )
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(
                        f"OK wf resume #{res['run_id']} status={res['status']} "
                        f"sha={(res['checkpoint_sha'] or '')[:12]}"
                    )
                return 0

            if sub == "fork":
                res = wf_fork(conn, args.run_id, args.at_seq)
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(
                        f"OK wf fork #{res['run_id']} from=#{res['parent_run_id']}@seq={res['forked_from_seq']} "
                        f"sha={(res['checkpoint_sha'] or '')[:12]}"
                    )
                return 0

            if sub == "continue":
                new_spec = None
                if getattr(args, "spec", None):
                    raw = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
                    new_spec = json.loads(raw)
                res = wf_continue(conn, args.run_id, new_spec=new_spec)
                if getattr(args, "json", False):
                    print(json.dumps(res, indent=2))
                else:
                    print(
                        f"OK wf continue #{res['old_run_id']} -> #{res['new_run_id']} "
                        f"sha={(res['checkpoint_sha'] or '')[:12]}"
                    )
                return 0

            return pcak.err(f"unknown wf subcommand: {sub}")
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            return pcak.err(f"wf {sub}: {exc}")
