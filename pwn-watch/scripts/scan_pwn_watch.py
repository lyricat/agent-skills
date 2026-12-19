#!/usr/bin/env python3
"""Scan Go, Rust, and npm/pnpm repository dependencies against https://pwn.watch/."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PWN_WATCH_INCIDENTS_URL = "https://pwn.watch/incidents.json"
PWN_WATCH_INCIDENT_URL_TMPL = "https://pwn.watch/i/{slug}.json"
USER_AGENT = "pwn-watch-skill/1.0 (+https://pwn.watch)"

SKIP_DIRS = {
    ".git",
    "node_modules",
    "vendor",
    "target",
    "dist",
    "build",
    ".next",
    ".nuxt",
    ".turbo",
    ".pnpm-store",
    "__pycache__",
    ".venv",
    "venv",
}

OTHER_ECOSYSTEM_FILES = {
    "pyproject.toml": "python",
    "requirements.txt": "python",
    "uv.lock": "python",
    "poetry.lock": "python",
    "Pipfile.lock": "python",
    "Gemfile": "ruby",
    "Gemfile.lock": "ruby",
    "composer.json": "php",
    "composer.lock": "php",
    "pom.xml": "java",
    "build.gradle": "java",
    "build.gradle.kts": "java",
    "mix.exs": "elixir",
    "mix.lock": "elixir",
}

MANIFEST_FILENAMES = {
    "go.mod",
    "go.sum",
    "go.work",
    "Cargo.toml",
    "Cargo.lock",
    "rust-toolchain",
    "rust-toolchain.toml",
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    ".nvmrc",
    ".node-version",
    ".tool-versions",
    "mise.toml",
    ".mise.toml",
}

NON_PACKAGE_PROSE_WORDS = {
    "python",
    "typescript",
    "javascript",
    "golang",
    "java",
    "dotnet",
    "ruby",
    "perl",
    "swift",
    "kotlin",
    "linux",
    "windows",
    "macos",
    "android",
    "docker",
    "kubernetes",
    "self-hosted",
    "open-source",
    "supply-chain",
    "zero-day",
    "pre-auth",
}

# Product title prefixes in pwn.watch where affectedVersions sometimes omits the package name.
PRODUCT_ALIASES: list[tuple[re.Pattern[str], list[tuple[str, str]], list[str]]] = [
    (re.compile(r"^Next\.js\b", re.I), [("npm", "next")], ["next.js"]),
    (re.compile(r"^Node\.js\b", re.I), [("toolchain", "node")], ["node.js"]),
    (re.compile(r"^pnpm\b", re.I), [("npm", "pnpm"), ("toolchain", "pnpm")], ["pnpm"]),
    (re.compile(r"^Mongoose\b", re.I), [("npm", "mongoose")], ["mongoose"]),
    (re.compile(r"^JQuery\b", re.I), [("npm", "jquery")], ["jquery"]),
    (re.compile(r"^Vite\b", re.I), [("npm", "vite")], ["vite"]),
    (re.compile(r"^Storybook\b", re.I), [("npm", "storybook")], ["storybook"]),
    (re.compile(r"^Wasmtime\b", re.I), [("rust", "wasmtime")], ["wasmtime"]),
    (re.compile(r".*\bRingRTC\b", re.I), [("rust", "ringrtc"), ("npm", "@signalapp/ringrtc")], ["ringrtc"]),
    (
        re.compile(r"^React Server Components\b", re.I),
        [
            ("npm", "react-server-dom-webpack"),
            ("npm", "react-server-dom-parcel"),
            ("npm", "react-server-dom-turbopack"),
        ],
        ["react", "rsc packages"],
    ),
]


@dataclass
class Dependency:
    ecosystem: str  # "go", "rust", "npm", "toolchain"
    name: str
    version: str
    locked: bool
    direct: bool
    source_file: str
    dep_kind: str = "runtime"  # runtime, dev, optional, peer, build, indirect, go.sum-unlisted, toolchain
    note: str = ""


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int
    extra: tuple[int, ...] = ()
    is_stable: bool = True  # False < True so prereleases sort before final release
    prerelease: tuple[tuple[int, int | str], ...] = ()


SEMVER_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9._/])v?(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?(?![A-Za-z0-9._])"
)


def parse_semver(raw: str) -> SemVer | None:
    s = raw.strip()
    if not s:
        return None
    if s.startswith(("v", "V")) and len(s) > 1 and s[1].isdigit():
        s = s[1:]
    s = s.split("+", 1)[0]
    m = re.fullmatch(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?", s)
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    extra = (int(m.group(4)),) if m.group(4) is not None else ()
    pre_raw = m.group(5)
    if not pre_raw:
        return SemVer(major, minor, patch, extra, True, ())
    parts: list[tuple[int, int | str]] = []
    for part in pre_raw.split("."):
        if part.isdigit():
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return SemVer(major, minor, patch, extra, False, tuple(parts))


@dataclass
class Bound:
    op: str  # ">=", ">", "<=", "<", "=="
    ver: SemVer
    raw: str

    def matches(self, v: SemVer) -> bool:
        if self.op == "==":
            return v == self.ver
        if self.op == ">=":
            return v >= self.ver
        if self.op == ">":
            return v > self.ver
        if self.op == "<=":
            return v <= self.ver
        if self.op == "<":
            return v < self.ver
        return False


@dataclass
class RangeInterval:
    bounds: list[Bound]
    raw: str

    def matches(self, v: SemVer) -> bool:
        return bool(self.bounds) and all(b.matches(v) for b in self.bounds)


def extract_unlocked_floor_or_exact(spec: str) -> tuple[SemVer | None, bool]:
    """Extract a representative SemVer from a manifest range like ^1.2.3, ~1.2.3, =1.2.3, 1.2.3."""
    s = spec.strip()
    if not s or s in ("*", "latest", "workspace:*", "workspace:^", "workspace:~"):
        return None, False
    exact = parse_semver(s.lstrip("=").strip())
    if exact and not any(ch in s for ch in ("^", "~", ">", "<", "*", "|", " ")):
        return exact, True
    m = SEMVER_TOKEN_RE.search(s)
    if not m:
        return None, False
    tok = m.group(0)
    return parse_semver(tok), False


# ---------------------------------------------------------------------------
# Remote and Local Repository Discovery
# ---------------------------------------------------------------------------


def normalize_remote_target(target: str, explicit_ref: str | None) -> tuple[str | None, str | None]:
    """Return (git_url, ref) if target refers to a remote repository, else (None, explicit_ref)."""
    local_path = Path(target).expanduser()
    if local_path.exists():
        return None, explicit_ref

    ref = explicit_ref
    t = target.strip()

    # Handle https://github.com/owner/repo/tree/<branch>[/...]
    m_gh_tree = re.match(r"^(https?://github\.com/[^/]+/[^/]+?)(?:\.git)?/tree/([^/]+)(?:/.*)?$", t)
    if m_gh_tree:
        url = m_gh_tree.group(1) + ".git"
        if not ref:
            ref = m_gh_tree.group(2)
        return url, ref

    if t.startswith(("https://", "http://", "ssh://", "git@")):
        return t, ref

    # github.com/owner/repo[@ref] or gitlab.com/owner/repo[@ref]
    m_host = re.match(r"^((?:github|gitlab|bitbucket|codeberg)\.[a-z]+/[^@\s]+)(?:@([^\s]+))?$", t)
    if m_host:
        if not ref and m_host.group(2):
            ref = m_host.group(2)
        return f"https://{m_host.group(1)}.git", ref

    # owner/repo[@ref] shorthand
    m_short = re.match(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)(?:@([^\s]+))?$", t)
    if m_short and not t.startswith((".", "/")):
        if not ref and m_short.group(2):
            ref = m_short.group(2)
        return f"https://github.com/{m_short.group(1)}.git", ref

    return None, explicit_ref


def run_git(args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def should_scan_relpath(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return False
    for part in rel_parts[:-1]:
        if part in SKIP_DIRS:
            return False
    return rel_parts[-1] in MANIFEST_FILENAMES or rel_parts[-1] in OTHER_ECOSYSTEM_FILES


def clone_remote_manifests(git_url: str, ref: str | None, tmp_dir: str) -> dict[str, Any]:
    """Fetch only manifest/lockfile/toolchain files from a remote Git repository."""
    clone_args = ["clone", "--depth", "1", "--filter=blob:none", "--no-checkout"]
    if ref:
        clone_args.extend(["--branch", ref])
    clone_args.extend([git_url, tmp_dir])

    res = run_git(clone_args)
    if res.returncode != 0 and ref:
        # Ref might be a commit SHA not accepted by --branch; try init + fetch.
        shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(tmp_dir, exist_ok=True)
        run_git(["init"], cwd=tmp_dir)
        run_git(["remote", "add", "origin", git_url], cwd=tmp_dir)
        f_res = run_git(["fetch", "--depth", "1", "--filter=blob:none", "origin", ref], cwd=tmp_dir)
        if f_res.returncode == 0:
            res = f_res
            head_ref = "FETCH_HEAD"
        else:
            head_ref = "HEAD"
    else:
        head_ref = "HEAD"

    if res.returncode == 0:
        ls_res = run_git(["ls-tree", "-r", "-z", "--name-only", head_ref], cwd=tmp_dir)
        if ls_res.returncode == 0:
            all_files = [p for p in ls_res.stdout.split("\0") if p]
            wanted = [p for p in all_files if should_scan_relpath(Path(p).parts)]
            for i in range(0, len(wanted), 50):
                batch = wanted[i : i + 50]
                co = run_git(["checkout", head_ref, "--", *batch], cwd=tmp_dir)
                if co.returncode != 0:
                    raise RuntimeError(f"git checkout failed: {co.stderr.strip()}")
            rev = run_git(["rev-parse", head_ref], cwd=tmp_dir).stdout.strip()
            return {"mode": "blobless-sparse", "commit": rev, "files_checked_out": len(wanted)}

    # Fallback: shallow full clone
    shutil.rmtree(tmp_dir, ignore_errors=True)
    os.makedirs(tmp_dir, exist_ok=True)
    fb_args = ["clone", "--depth", "1"]
    if ref:
        fb_args.extend(["--branch", ref])
    fb_args.extend([git_url, tmp_dir])
    fb = run_git(fb_args)
    if fb.returncode != 0:
        raise RuntimeError(f"Failed to clone {git_url}: {fb.stderr.strip() or res.stderr.strip()}")
    rev = run_git(["rev-parse", "HEAD"], cwd=tmp_dir).stdout.strip()
    return {"mode": "shallow-clone", "commit": rev}


def discover_manifest_files(root: Path) -> tuple[list[Path], dict[str, list[str]]]:
    found: list[Path] = []
    other: dict[str, list[str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            if fname in MANIFEST_FILENAMES:
                found.append(full)
            elif fname in OTHER_ECOSYSTEM_FILES:
                eco = OTHER_ECOSYSTEM_FILES[fname]
                other.setdefault(eco, []).append(str(full.relative_to(root)))
    return found, other


# ---------------------------------------------------------------------------
# Ecosystem Dependency Parsers
# ---------------------------------------------------------------------------


def parse_go_files(root: Path, files: list[Path]) -> list[Dependency]:
    deps: list[Dependency] = []
    global_replaces: dict[tuple[str, str | None], tuple[str | None, str | None]] = {}

    # Parse go.work first for workspace-level go/toolchain versions and replaces.
    for path in files:
        if path.name != "go.work":
            continue
        rel = str(path.relative_to(root))
        in_replace = False
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.split("//", 1)[0].strip()
            if not line:
                continue
            if line == ")":
                in_replace = False
                continue
            if line.startswith("replace ("):
                in_replace = True
                continue
            m_go = re.match(r"^go\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)$", line)
            if m_go:
                deps.append(Dependency("toolchain", "go", m_go.group(1), True, True, rel, "toolchain"))
                continue
            m_tc = re.match(r"^toolchain\s+go([0-9]+\.[0-9]+(?:\.[0-9]+)?)", line)
            if m_tc:
                deps.append(Dependency("toolchain", "go", m_tc.group(1), True, True, rel, "toolchain"))
                continue
            if in_replace or line.startswith("replace "):
                body = line[len("replace ") :].strip() if line.startswith("replace ") else line
                _record_go_replace(body, global_replaces)

    go_mod_dirs_modules: dict[Path, set[str]] = {}

    for path in files:
        if path.name != "go.mod":
            continue
        rel = str(path.relative_to(root))
        mod_replaces = dict(global_replaces)
        raw_requires: list[tuple[str, str, bool]] = []
        in_block: str | None = None

        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            code, _, comment = raw_line.partition("//")
            indirect = "indirect" in comment
            line = code.strip()
            if not line:
                continue
            if line == ")":
                in_block = None
                continue
            m_block = re.match(r"^(require|replace|exclude|retract)\s*\($", line)
            if m_block:
                in_block = m_block.group(1)
                continue

            m_go = re.match(r"^go\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)$", line)
            if m_go:
                deps.append(Dependency("toolchain", "go", m_go.group(1), True, True, rel, "toolchain"))
                continue
            m_tc = re.match(r"^toolchain\s+go([0-9]+\.[0-9]+(?:\.[0-9]+)?)", line)
            if m_tc:
                deps.append(Dependency("toolchain", "go", m_tc.group(1), True, True, rel, "toolchain"))
                continue

            if in_block == "require" or line.startswith("require "):
                body = line[len("require ") :].strip() if line.startswith("require ") else line
                parts = body.split()
                if len(parts) >= 2:
                    mod_name = parts[0].strip('"')
                    mod_ver = parts[1].lstrip("v")
                    raw_requires.append((mod_name, mod_ver, not indirect))
            elif in_block == "replace" or line.startswith("replace "):
                body = line[len("replace ") :].strip() if line.startswith("replace ") else line
                _record_go_replace(body, mod_replaces)

        seen_mods: set[str] = set()
        for mod_name, mod_ver, is_direct in raw_requires:
            seen_mods.add(mod_name)
            rep = mod_replaces.get((mod_name, mod_ver)) or mod_replaces.get((mod_name, None))
            if rep:
                new_mod, new_ver = rep
                if new_mod is None or new_ver is None:
                    # Replaced with a local filesystem path
                    continue
                seen_mods.add(new_mod)
                deps.append(
                    Dependency(
                        "go",
                        new_mod,
                        new_ver.lstrip("v"),
                        True,
                        is_direct,
                        rel,
                        "runtime" if is_direct else "indirect",
                        note=f"replaces {mod_name}@{mod_ver}",
                    )
                )
            else:
                deps.append(
                    Dependency(
                        "go",
                        mod_name,
                        mod_ver,
                        True,
                        is_direct,
                        rel,
                        "runtime" if is_direct else "indirect",
                    )
                )
        go_mod_dirs_modules[path.parent] = seen_mods

    # Fallback for pre-1.17 go.sum modules not listed in the sibling go.mod.
    for path in files:
        if path.name != "go.sum":
            continue
        rel = str(path.relative_to(root))
        known = go_mod_dirs_modules.get(path.parent, set())
        highest: dict[str, tuple[SemVer | None, str]] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            mod_name = parts[0]
            if mod_name in known:
                continue
            ver = parts[1].removesuffix("/go.mod").lstrip("v")
            sv = parse_semver(ver)
            prev = highest.get(mod_name)
            if prev is None or (sv is not None and (prev[0] is None or sv > prev[0])):
                highest[mod_name] = (sv, ver)
        for mod_name, (_, ver) in sorted(highest.items()):
            deps.append(Dependency("go", mod_name, ver, True, False, rel, "go.sum-unlisted"))

    return deps


def _record_go_replace(
    body: str, replaces: dict[tuple[str, str | None], tuple[str | None, str | None]]
) -> None:
    if "=>" not in body:
        return
    left, right = [s.strip() for s in body.split("=>", 1)]
    l_parts = left.split()
    r_parts = right.split()
    if not l_parts or not r_parts:
        return
    old_mod = l_parts[0]
    old_ver = l_parts[1].lstrip("v") if len(l_parts) >= 2 else None
    if r_parts[0].startswith((".", "/")) or len(r_parts) == 1:
        replaces[(old_mod, old_ver)] = (None, None)
    else:
        replaces[(old_mod, old_ver)] = (r_parts[0], r_parts[1].lstrip("v"))


def parse_rust_files(root: Path, files: list[Path]) -> list[Dependency]:
    deps: list[Dependency] = []
    cargo_tomls = [f for f in files if f.name == "Cargo.toml"]
    cargo_locks = [f for f in files if f.name == "Cargo.lock"]

    direct_crates: set[str] = set()
    toml_fallback_deps: list[Dependency] = []

    for path in cargo_tomls:
        rel = str(path.relative_to(root))
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
        except tomllib.TOMLDecodeError:
            continue

        for pkg_tbl in (data.get("package"), data.get("workspace", {}).get("package")):
            if isinstance(pkg_tbl, dict) and isinstance(pkg_tbl.get("rust-version"), str):
                deps.append(
                    Dependency("toolchain", "rust", pkg_tbl["rust-version"], False, True, rel, "toolchain")
                )

        sections: list[tuple[dict[str, Any], str]] = [
            (data.get("dependencies", {}), "runtime"),
            (data.get("dev-dependencies", {}), "dev"),
            (data.get("build-dependencies", {}), "build"),
            (data.get("workspace", {}).get("dependencies", {}), "runtime"),
        ]
        targets = data.get("target", {})
        if isinstance(targets, dict):
            for t_cfg in targets.values():
                if isinstance(t_cfg, dict):
                    sections.append((t_cfg.get("dependencies", {}), "runtime"))
                    sections.append((t_cfg.get("dev-dependencies", {}), "dev"))
                    sections.append((t_cfg.get("build-dependencies", {}), "build"))

        for tbl, kind in sections:
            if not isinstance(tbl, dict):
                continue
            for key, val in tbl.items():
                crate_name = key
                ver_spec = ""
                if isinstance(val, str):
                    ver_spec = val
                elif isinstance(val, dict):
                    if isinstance(val.get("package"), str):
                        crate_name = val["package"]
                    if isinstance(val.get("version"), str):
                        ver_spec = val["version"]
                    elif val.get("path") and not val.get("version"):
                        continue
                direct_crates.add(crate_name)
                if ver_spec:
                    toml_fallback_deps.append(
                        Dependency("rust", crate_name, ver_spec, False, True, rel, kind)
                    )

    if cargo_locks:
        for path in cargo_locks:
            rel = str(path.relative_to(root))
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
            except tomllib.TOMLDecodeError:
                continue
            for pkg in data.get("package", []):
                if not isinstance(pkg, dict):
                    continue
                name = pkg.get("name")
                ver = pkg.get("version")
                source = pkg.get("source")
                # Local workspace crates have no registry/git source.
                if not name or not ver or not source:
                    continue
                is_direct = name in direct_crates
                deps.append(
                    Dependency(
                        "rust",
                        str(name),
                        str(ver),
                        True,
                        is_direct,
                        rel,
                        "runtime" if is_direct else "indirect",
                    )
                )
    else:
        deps.extend(toml_fallback_deps)

    for path in files:
        rel = str(path.relative_to(root))
        if path.name == "rust-toolchain.toml":
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
                ch = data.get("toolchain", {}).get("channel")
                if isinstance(ch, str) and parse_semver(ch):
                    deps.append(Dependency("toolchain", "rust", ch, True, True, rel, "toolchain"))
            except tomllib.TOMLDecodeError:
                pass
        elif path.name == "rust-toolchain":
            txt = path.read_text(encoding="utf-8", errors="replace").strip()
            if parse_semver(txt):
                deps.append(Dependency("toolchain", "rust", txt, True, True, rel, "toolchain"))

    return deps


def parse_npm_pnpm_files(root: Path, files: list[Path]) -> list[Dependency]:
    deps: list[Dependency] = []
    pkg_jsons = [f for f in files if f.name == "package.json"]
    npm_locks = [f for f in files if f.name in ("package-lock.json", "npm-shrinkwrap.json")]
    pnpm_locks = [f for f in files if f.name == "pnpm-lock.yaml"]

    direct_names: dict[str, str] = {}  # pkg_name -> kind
    manifest_fallback: list[Dependency] = []

    for path in pkg_jsons:
        rel = str(path.relative_to(root))
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue

        pm = data.get("packageManager")
        if isinstance(pm, str):
            m_pm = re.match(r"^(pnpm|npm|yarn|bun)@([^+\s]+)", pm.strip())
            if m_pm and m_pm.group(1) in ("pnpm", "npm"):
                deps.append(
                    Dependency("toolchain", m_pm.group(1), m_pm.group(2), True, True, rel, "toolchain")
                )

        for field_name in ("engines", "volta"):
            blk = data.get(field_name)
            if isinstance(blk, dict):
                for tool in ("node", "pnpm", "npm"):
                    val = blk.get(tool)
                    if isinstance(val, str) and val.strip():
                        locked = field_name == "volta" or parse_semver(val.strip()) is not None
                        deps.append(Dependency("toolchain", tool, val.strip(), locked, True, rel, "toolchain"))

        sections = [
            ("dependencies", "runtime"),
            ("optionalDependencies", "optional"),
            ("peerDependencies", "peer"),
            ("devDependencies", "dev"),
        ]
        for sec, kind in sections:
            blk = data.get(sec)
            if not isinstance(blk, dict):
                continue
            for raw_name, raw_spec in blk.items():
                if not isinstance(raw_spec, str):
                    continue
                name, spec = _unwrap_npm_alias(raw_name, raw_spec)
                if spec.startswith(("workspace:", "file:", "link:", "portal:")):
                    continue
                if name not in direct_names or direct_names[name] == "dev":
                    direct_names[name] = kind
                manifest_fallback.append(Dependency("npm", name, spec, False, True, rel, kind))

    has_lockfile = False

    for path in npm_locks:
        rel = str(path.relative_to(root))
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        has_lockfile = True
        packages = data.get("packages")
        if isinstance(packages, dict):
            for key, info in packages.items():
                if not key or not isinstance(info, dict):
                    continue
                if info.get("link") is True:
                    continue
                ver = info.get("version")
                if not isinstance(ver, str) or not ver:
                    continue
                if isinstance(info.get("name"), str) and info["name"]:
                    pkg_name = info["name"]
                elif "node_modules/" in key:
                    pkg_name = key.rsplit("node_modules/", 1)[-1]
                else:
                    continue
                is_direct = pkg_name in direct_names
                kind = "dev" if info.get("dev") else direct_names.get(pkg_name, "runtime")
                deps.append(Dependency("npm", pkg_name, ver, True, is_direct, rel, kind))
        elif isinstance(data.get("dependencies"), dict):
            _walk_npm_v1_deps(data["dependencies"], direct_names, rel, deps)

    for path in pnpm_locks:
        has_lockfile = True
        rel = str(path.relative_to(root))
        deps.extend(_parse_pnpm_lockfile(path, rel, direct_names))

    if not has_lockfile:
        deps.extend(manifest_fallback)

    return deps


def _unwrap_npm_alias(name: str, spec: str) -> tuple[str, str]:
    s = spec.strip()
    if s.startswith("npm:"):
        rest = s[4:]
        if rest.startswith("@"):
            idx = rest.find("@", 1)
        else:
            idx = rest.find("@")
        if idx != -1:
            return rest[:idx], rest[idx + 1 :]
        return rest, "*"
    return name, s


def _walk_npm_v1_deps(
    tree: dict[str, Any],
    direct_names: dict[str, str],
    rel: str,
    out: list[Dependency],
) -> None:
    for raw_name, info in tree.items():
        if not isinstance(info, dict):
            continue
        ver = info.get("version")
        if isinstance(ver, str) and ver and not ver.startswith(("file:", "link:")):
            name, clean_ver = _unwrap_npm_alias(raw_name, ver)
            is_direct = name in direct_names
            kind = "dev" if info.get("dev") else direct_names.get(name, "runtime")
            out.append(Dependency("npm", name, clean_ver, True, is_direct, rel, kind))
        nested = info.get("dependencies")
        if isinstance(nested, dict):
            _walk_npm_v1_deps(nested, direct_names, rel, out)


def _parse_pnpm_lockfile(path: Path, rel: str, direct_names: dict[str, str]) -> list[Dependency]:
    """Fast stdlib parser for pnpm-lock.yaml v5, v6/v7/v8, and v9."""
    out: list[Dependency] = []
    seen: set[tuple[str, str]] = set()
    section: str | None = None
    cur_name: str | None = None
    cur_ver: str | None = None
    cur_dev = False

    def flush_current() -> None:
        nonlocal cur_name, cur_ver, cur_dev
        if cur_name and cur_ver and not cur_ver.startswith(("file:", "link:", "portal:")):
            key = (cur_name, cur_ver)
            if key not in seen:
                seen.add(key)
                is_direct = cur_name in direct_names
                kind = "dev" if cur_dev else direct_names.get(cur_name, "runtime")
                out.append(Dependency("npm", cur_name, cur_ver, True, is_direct, rel, kind))
        cur_name = None
        cur_ver = None
        cur_dev = False

    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        if indent == 0 and stripped.endswith(":"):
            flush_current()
            section = stripped[:-1]
            continue

        if section not in ("packages", "snapshots"):
            continue

        if indent == 2 and stripped.endswith(":"):
            flush_current()
            raw_key = stripped[:-1].strip()
            if len(raw_key) >= 2 and raw_key[0] == raw_key[-1] and raw_key[0] in ("'", '"'):
                raw_key = raw_key[1:-1]
            cur_name, cur_ver = _split_pnpm_pkg_key(raw_key)
        elif indent == 4 and (cur_name is not None or section == "packages"):
            if stripped.startswith("name:"):
                cur_name = stripped.split(":", 1)[1].strip().strip("'\"")
            elif stripped.startswith("version:"):
                cur_ver = stripped.split(":", 1)[1].strip().strip("'\"")
                cur_ver = re.split(r"[(_]", cur_ver, maxsplit=1)[0]
            elif stripped == "dev: true":
                cur_dev = True

    flush_current()
    return out


def _split_pnpm_pkg_key(raw_key: str) -> tuple[str | None, str | None]:
    k = raw_key.lstrip("/")
    if not k or k.startswith(("file:", "link:", "portal:")):
        return None, None

    # pnpm v6/v9: @scope/pkg@1.2.3(...) or pkg@1.2.3(...)
    m_at = re.match(r"^(@[^/@]+/[^/@]+|[^/@]+)@([^(@_]+)", k)
    if m_at:
        name, ver = m_at.group(1), m_at.group(2)
        if ver.startswith("npm:"):
            return _unwrap_npm_alias(name, ver)
        if parse_semver(ver):
            return name, ver

    # pnpm v5: @scope/pkg/1.2.3_peer or pkg/1.2.3_peer
    m_slash = re.match(r"^(@[^/]+/[^/]+|[^/]+)/([^(_/]+)", k)
    if m_slash and parse_semver(m_slash.group(2)):
        return m_slash.group(1), m_slash.group(2)

    return None, None


def parse_version_pin_files(root: Path, files: list[Path], enabled: set[str]) -> list[Dependency]:
    deps: list[Dependency] = []
    tool_map = {
        "nodejs": ("npm", "node"),
        "node": ("npm", "node"),
        "pnpm": ("npm", "pnpm"),
        "npm": ("npm", "npm"),
        "golang": ("go", "go"),
        "go": ("go", "go"),
        "rust": ("rust", "rust"),
    }
    for path in files:
        rel = str(path.relative_to(root))
        if path.name in (".nvmrc", ".node-version") and "npm" in enabled:
            txt = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            if txt:
                ver = txt[0].strip().lstrip("v")
                if parse_semver(ver):
                    deps.append(Dependency("toolchain", "node", ver, True, True, rel, "toolchain"))
        elif path.name == ".tool-versions":
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.split("#", 1)[0].strip()
                parts = line.split()
                if len(parts) >= 2 and parts[0] in tool_map:
                    eco, canonical = tool_map[parts[0]]
                    if eco in enabled and parse_semver(parts[1]):
                        deps.append(Dependency("toolchain", canonical, parts[1].lstrip("v"), True, True, rel, "toolchain"))
        elif path.name in ("mise.toml", ".mise.toml"):
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
            except tomllib.TOMLDecodeError:
                continue
            tools = data.get("tools")
            if isinstance(tools, dict):
                for k, v in tools.items():
                    if k in tool_map:
                        eco, canonical = tool_map[k]
                        ver = v if isinstance(v, str) else (v[0] if isinstance(v, list) and v and isinstance(v[0], str) else "")
                        if eco in enabled and isinstance(ver, str) and parse_semver(ver):
                            deps.append(Dependency("toolchain", canonical, ver.lstrip("v"), True, True, rel, "toolchain"))
    return deps


def deduplicate_dependencies(deps: list[Dependency]) -> list[Dependency]:
    by_key: dict[tuple[str, str, str, bool], Dependency] = {}
    for d in deps:
        key = (d.ecosystem, d.name, d.version, d.locked)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = d
        else:
            if d.direct and not existing.direct:
                existing.direct = True
                if d.dep_kind != "indirect":
                    existing.dep_kind = d.dep_kind
            if d.source_file not in existing.source_file.split(", "):
                existing.source_file = f"{existing.source_file}, {d.source_file}"
    return sorted(by_key.values(), key=lambda x: (x.ecosystem, x.name, x.version))


# ---------------------------------------------------------------------------
# pwn.watch Feed Fetching and Incident Matching
# ---------------------------------------------------------------------------


def default_cache_path() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".cache")
    candidate = base / "pwn-watch"
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate / "incidents.json"
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "pwn-watch-cache"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback / "incidents.json"


def fetch_json_url(url: str, timeout: int = 20) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_incidents(incidents_file: str | None, cache_ttl: int) -> tuple[dict[str, Any], str]:
    if incidents_file:
        p = Path(incidents_file).expanduser()
        return json.loads(p.read_text(encoding="utf-8")), f"file:{p}"

    cache_path = default_cache_path()
    if cache_ttl > 0 and cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age <= cache_ttl:
            try:
                return json.loads(cache_path.read_text(encoding="utf-8")), f"cache:{cache_path}"
            except json.JSONDecodeError:
                pass

    data = fetch_json_url(PWN_WATCH_INCIDENTS_URL)
    try:
        cache_path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    return data, PWN_WATCH_INCIDENTS_URL


def fetch_incident_detail(slug: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        return None
    url = PWN_WATCH_INCIDENT_URL_TMPL.format(slug=slug)
    try:
        return fetch_json_url(url, timeout=12)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def go_base_module(mod: str) -> str:
    return re.sub(r"/v\d+$", "", mod)


def incident_ecosystems(inc: dict[str, Any]) -> set[str]:
    st = {s.lower() for s in inc.get("stacks", [])} | {t.lower() for t in inc.get("tags", [])}
    ecos: set[str] = set()
    if st & {"go", "golang"}:
        ecos.add("go")
    if st & {"rust", "cargo", "crates"}:
        ecos.add("rust")
    if st & {"npm", "node", "nodejs", "pnpm", "javascript", "typescript"}:
        ecos.add("npm")

    blob = " ".join(
        [
            inc.get("product", ""),
            " ".join(inc.get("affectedVersions", [])),
            " ".join(inc.get("fixedVersions", [])),
        ]
    )
    if re.search(r"\b(?:github\.com|golang\.org|gopkg\.in|charm\.land)/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+|\bGo\s+1\.\d+", blob):
        ecos.add("go")
    if re.search(r"\b(?:npm|pnpm|Node\.js)\b|@[a-z0-9._-]+/[a-z0-9._-]+", blob):
        ecos.add("npm")
    if re.search(r"\b(?:crates\.io|Cargo|rustls|wasmtime|quiche)\b", blob, re.I):
        ecos.add("rust")
    return ecos


def expand_clause_subjects(text: str) -> str:
    """Expand shorthand like 'react-server-dom-webpack / -parcel / -turbopack'."""
    m = re.search(r"\b([a-z0-9._-]+-)[a-z0-9._-]+(?:\s*/\s*-[a-z0-9._-]+)+", text, re.I)
    if not m:
        return text
    prefix = m.group(1)
    expanded = re.sub(r"/\s*-([a-z0-9._-]+)", lambda x: f"/ {prefix}{x.group(1)}", m.group(0))
    return text.replace(m.group(0), expanded)


def dependency_matches_incident(
    dep: Dependency, inc: dict[str, Any], inc_ecos: set[str]
) -> tuple[list[str], list[str]]:
    """Return (matched_affected_clauses, matched_fixed_clauses) if dep is named in inc."""
    if dep.ecosystem == "toolchain":
        return _toolchain_matches_incident(dep, inc, inc_ecos)

    if dep.ecosystem not in inc_ecos:
        return [], []

    product = inc.get("product", "") or ""
    aff_list = [expand_clause_subjects(a) for a in inc.get("affectedVersions", []) if isinstance(a, str)]
    fix_list = [expand_clause_subjects(f) for f in inc.get("fixedVersions", []) if isinstance(f, str)]

    name = dep.name
    name_low = name.lower()

    alias_tokens: list[str] = []
    aliased_product = False
    for pat, targets, extra_names in PRODUCT_ALIASES:
        if pat.search(product) and (dep.ecosystem, name_low) in targets:
            aliased_product = True
            alias_tokens.extend(extra_names)

    if dep.ecosystem == "go":
        return _match_go_dep(dep, product, aff_list, fix_list)

    # Rust & npm matching
    candidates = [name_low, *alias_tokens]
    if dep.ecosystem == "npm" and name_low.startswith("@"):
        # pwn.watch occasionally writes 'nuxt/content' for '@nuxt/content'
        candidates.append(name_low[1:])
    candidates = list(dict.fromkeys(candidates))

    # Single-word unhyphenated/unscoped names (e.g. 'open', 'is', 'react', 'typescript', 'swarm')
    # easily collide with English prose; require strict package-version context for them.
    requires_strict_context = ("/" not in name_low and "-" not in name_low) or name_low in NON_PACKAGE_PROSE_WORDS

    matched_aff: list[str] = []
    matched_fix: list[str] = []
    named_anywhere = aliased_product

    # Wildcard campaign checks in product or affectedVersions (e.g. "@subql/*", "*-testmetest")
    if dep.ecosystem == "npm":
        if name_low.startswith("@"):
            scope = name_low.split("/", 1)[0]
            pat_scope_wc = re.compile(re.escape(scope) + r"/\*", re.I)
            for cl in aff_list:
                if pat_scope_wc.search(cl):
                    matched_aff.append(cl)
                    named_anywhere = True
            if pat_scope_wc.search(product):
                named_anywhere = True
        if name_low.endswith("-testmetest") and "*-testmetest" in product.lower():
            named_anywhere = True

    for cand in candidates:
        cand_strict = requires_strict_context or ("/" not in cand and "-" not in cand) or cand in NON_PACKAGE_PROSE_WORDS
        # For language/platform prose words or 'react' (distinct from react-server-dom-*), require exact lowercase match unless explicitly aliased.
        case_flags = 0 if (cand in NON_PACKAGE_PROSE_WORDS or cand == "react") and cand not in alias_tokens else re.I
        esc = re.escape(cand)
        strict_clause_re = re.compile(
            rf"(?:^|(?:npm|pnpm|cargo|crate|package|Cloudflare)\s+|/\s*){esc}(?=\s*(?:/|,|\band\b|>=|<=|>|<|==|=|\bbefore\b|\bthrough\b|\bup\s+to\b|\bafter\b|v?\d+\.\d+))",
            case_flags,
        )
        loose_token_re = re.compile(rf"(?<![A-Za-z0-9_./@-]){esc}(?![A-Za-z0-9_./-])", case_flags)
        prod_strict_re = re.compile(
            rf"(?:^|\((?:[A-Za-z0-9_./@-]+,\s*)*|\bnpm:?\s+(?:[A-Za-z0-9_./@-]+,\s*)*){esc}(?:\s*\((?:npm|rust|crates\.io)\)|\s*,|\s*\)|$)",
            case_flags,
        )

        for cl in aff_list:
            if strict_clause_re.search(cl) or (not cand_strict and loose_token_re.search(cl)):
                if cl not in matched_aff:
                    matched_aff.append(cl)
                named_anywhere = True

        for cl in fix_list:
            if strict_clause_re.search(cl) or (not cand_strict and loose_token_re.search(cl)):
                if cl not in matched_fix:
                    matched_fix.append(cl)
                named_anywhere = True

        if prod_strict_re.search(product) or (not cand_strict and loose_token_re.search(product)):
            named_anywhere = True

    if not named_anywhere:
        return [], []

    if aliased_product and not matched_fix:
        matched_fix = [cl for cl in fix_list if not _clause_clearly_for_other_pkg(cl, candidates)]

    if matched_aff:
        return matched_aff, matched_fix

    if matched_fix and not aliased_product:
        # Matched via fixedVersions or multi-product advisory where affectedVersions didn't name this package directly.
        return ["<see-fixed-versions>"], matched_fix

    # Product matched (e.g. "Next.js", "@solana/web3.js (npm)"), so clauses without an explicit other package belong to it.
    unscoped_clauses = [cl for cl in aff_list if not _clause_clearly_for_other_pkg(cl, candidates)]
    return (unscoped_clauses or ["<product-match>"]), matched_fix


def _match_go_dep(
    dep: Dependency, product: str, aff_list: list[str], fix_list: list[str]
) -> tuple[list[str], list[str]]:
    mod = dep.name
    base = go_base_module(mod)
    last_seg = base.rsplit("/", 1)[-1].lower()
    m_maj = re.search(r"/v(\d+)$", mod)
    dep_major = int(m_maj.group(1)) if m_maj else None

    base_re = re.compile(rf"(?<![A-Za-z0-9_.-]){re.escape(base)}(?:/v(\d+))?(?![A-Za-z0-9_./-])", re.I)

    named_in_product = bool(base_re.search(product))
    distinctive_slug = len(last_seg) >= 5 and last_seg not in NON_PACKAGE_PROSE_WORDS and (
        "-" in last_seg or last_seg.endswith("gw") or last_seg.startswith("go")
    )
    slug_re = re.compile(
        rf"(?:^|\(|\s){re.escape(last_seg)}(?=\s*(?:\)|>=|<=|>|<|\bbefore\b|\bthrough\b|\breleases\b|v?\d+\.\d+))",
        re.I,
    )

    matched_aff: list[str] = []
    matched_fix: list[str] = []
    saw_any_module_hit = named_in_product
    saw_other_major_hit = False

    for cl in aff_list:
        m = base_re.search(cl)
        if m:
            saw_any_module_hit = True
            cl_major = int(m.group(1)) if m.group(1) else None
            if cl_major is not None and dep_major != cl_major:
                saw_other_major_hit = True
                continue
            if cl_major is None and dep_major is not None and dep_major >= 2:
                first_ver = SEMVER_TOKEN_RE.search(cl)
                if first_ver and int(first_ver.group(1)) != dep_major:
                    saw_other_major_hit = True
                    continue
            matched_aff.append(cl)
        elif (named_in_product or distinctive_slug) and slug_re.search(cl):
            saw_any_module_hit = True
            matched_aff.append(cl)

    for cl in fix_list:
        if base_re.search(cl) or (distinctive_slug and slug_re.search(cl)):
            saw_any_module_hit = True
            matched_fix.append(cl)

    if not saw_any_module_hit:
        return [], []
    if matched_aff:
        return matched_aff, matched_fix
    if saw_other_major_hit:
        return ["<other-go-major-only>"], matched_fix
    if matched_fix:
        return ["<see-fixed-versions>"], matched_fix
    return (aff_list or ["<product-match>"]), matched_fix


def _toolchain_matches_incident(
    dep: Dependency, inc: dict[str, Any], inc_ecos: set[str]
) -> tuple[list[str], list[str]]:
    tool = dep.name.lower()
    product = inc.get("product", "") or ""
    aff_list = [a for a in inc.get("affectedVersions", []) if isinstance(a, str)]
    fix_list = [f for f in inc.get("fixedVersions", []) if isinstance(f, str)]

    if tool == "go":
        matched_aff = [a for a in aff_list if re.search(r"(?:^|[;,(]\s*)Go\s+(?:before|>=|<=|>|<|1\.\d+)", a)]
        matched_fix = [f for f in fix_list if re.search(r"(?:^|[;,(/]\s*)Go\s+1\.\d+", f)]
        if matched_aff or re.match(r"^Go(?:\s+programming\s+language|\s+runtime|\s+stdlib|\s+1\.\d+|\s*$)", product, re.I):
            return (matched_aff or aff_list or ["<product-match>"]), matched_fix
        return [], []

    if tool == "node":
        is_node_prod = bool(re.match(r"^Node\.js\b", product, re.I))
        matched_aff = [
            a
            for a in aff_list
            if re.search(r"\bNode\.js\s+(?:before|>=|<=|>|<|\d+\.)", a, re.I)
            or (is_node_prod and re.match(r"^(?:\d+\.x\b|End-of-life\s+lines\b)", a, re.I))
        ]
        matched_fix = [
            f
            for f in fix_list
            if re.search(r"\bNode\.js\s+v?\d+\.\d+", f, re.I)
            or (is_node_prod and re.match(r"^v?\d+\.\d+", f))
        ]
        return matched_aff, matched_fix

    if tool in ("pnpm", "npm"):
        is_prod = bool(re.match(rf"^{re.escape(tool)}\b", product, re.I))
        matched_aff = [
            a
            for a in aff_list
            if re.match(rf"^{re.escape(tool)}\s+(?:>=|<=|>|<|before|v?\d+\.\d+)", a, re.I)
            or (is_prod and re.match(r"^(?:>=|<=|>|<|v?\d+\.\d+)", a))
        ]
        matched_fix = [
            f
            for f in fix_list
            if re.match(rf"^{re.escape(tool)}\s+v?\d+\.\d+", f, re.I)
            or (is_prod and re.match(r"^v?\d+\.\d+", f))
        ]
        return matched_aff, matched_fix

    if tool == "rust":
        is_rust_prod = bool(re.match(r"^Rust(?:\s+compiler|\s+standard\s+library|\s+toolchain|\s+1\.\d+|\s*$)", product, re.I))
        matched_aff = [a for a in aff_list if re.search(r"\bRust\s+(?:before|>=|<=|>|<|1\.\d+)", a)]
        matched_fix = [f for f in fix_list if re.search(r"\bRust\s+1\.\d+", f)]
        if matched_aff or is_rust_prod:
            return (matched_aff or aff_list or ["<product-match>"]), matched_fix
        return [], []

    return [], []


def _clause_clearly_for_other_pkg(clause: str, own_names: list[str]) -> bool:
    """Detect whether an affectedVersions item starts with a different package/product name."""
    c = clause.strip()
    if re.match(r"^(?:v?\d+\.\d+|>=|<=|>|<|Releases\s+before\b|All\s+versions\b)", c, re.I):
        return False
    m_lead = re.match(r"^(@[a-z0-9._-]+/[a-z0-9._-]+|[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?)\s+(?:>=|<=|>|<|before\b|up\s+to\b|through\b|v?\d+\.\d+)", c, re.I)
    if not m_lead:
        return False
    lead = m_lead.group(1).lower()
    if lead in ("releases", "versions", "npm", "pnpm", "rust", "go"):
        return False
    return lead not in own_names


# ---------------------------------------------------------------------------
# Version Clause Evaluation
# ---------------------------------------------------------------------------


def parse_clause_intervals(clause: str, dep: Dependency) -> list[RangeInterval]:
    """Parse pwn.watch human+machine version range strings into SemVer intervals."""
    if clause in ("<product-match>", "<other-go-major-only>", "<see-fixed-versions>"):
        return []

    # Narrow multi-product semicolon clauses (e.g., "...; Go before 1.27.3 / 1.26.10; Electron before ...")
    segments = [s.strip() for s in clause.split(";")] if ";" in clause else [clause.strip()]
    relevant_segments: list[str] = []
    for seg in segments:
        if len(segments) == 1:
            relevant_segments.append(seg)
            continue
        if dep.ecosystem == "toolchain":
            if dep.name == "go" and re.search(r"\bGo\b", seg):
                relevant_segments.append(seg)
            elif dep.name == "node" and re.search(r"\bNode\.js\b", seg, re.I):
                relevant_segments.append(seg)
            elif dep.name in ("pnpm", "npm", "rust") and re.search(rf"\b{re.escape(dep.name)}\b", seg, re.I):
                relevant_segments.append(seg)
        else:
            last_seg = go_base_module(dep.name).rsplit("/", 1)[-1].lower() if dep.ecosystem == "go" else dep.name.lower()
            if dep.name.lower() in seg.lower() or (len(last_seg) >= 4 and last_seg in seg.lower()):
                relevant_segments.append(seg)

    if not relevant_segments:
        return []

    intervals: list[RangeInterval] = []
    branch_granularity = "minor" if (dep.ecosystem == "toolchain" and dep.name == "go") else "major"

    for seg in relevant_segments:
        # Remove parenthetical commentary like "(CVE-2026-..., with -allowbindmountfrom enabled)"
        cleaned = re.sub(r"\([^)]*\)", " ", seg)
        cleaned = " ".join(cleaned.split())
        intervals.extend(_parse_cleaned_segment(cleaned, branch_granularity))

    return intervals


def parse_fixed_upper_bounds(fixed_clauses: list[str], dep: Dependency) -> list[RangeInterval]:
    """Derive (< fixed_version) intervals when affectedVersions is prose but fixedVersions names exact upgrades."""
    if not fixed_clauses:
        return []
    branch_granularity = "minor" if (dep.ecosystem == "toolchain" and dep.name == "go") else "major"
    fix_vers: list[tuple[SemVer, str]] = []

    target_names = [dep.name.lower()]
    if dep.ecosystem == "go":
        base = go_base_module(dep.name)
        target_names.extend([base.lower(), base.rsplit("/", 1)[-1].lower()])
    elif dep.ecosystem == "toolchain" and dep.name == "node":
        target_names.append("node.js")
    else:
        for _, targets, extra in PRODUCT_ALIASES:
            if (dep.ecosystem, dep.name.lower()) in targets:
                target_names.extend(extra)

    for cl in fixed_clauses:
        if re.search(r"\b(?:pin\b|safe\s+pin|removed|unpublished|no\s+patch|no\s+fix|do\s+not\s+install)", cl, re.I):
            continue
        cleaned = re.sub(r"\([^)]*\)", " ", cl)
        # When slash separates distinct packages ("rustls-webpki 0.103.16 / webpki-roots 1.0.10"), isolate the sub-item for dep.
        slash_parts = [p.strip() for p in cleaned.split("/")]
        has_named_subparts = any(re.search(r"[A-Za-z]{3,}", p) for p in slash_parts[1:])
        parts_to_scan = (
            [p for p in slash_parts if any(tn in p.lower() for tn in target_names)]
            if (len(slash_parts) > 1 and has_named_subparts)
            else [cleaned]
        )
        for p in parts_to_scan:
            for m in SEMVER_TOKEN_RE.finditer(p):
                raw_v = m.group(0)
                sv = parse_semver(raw_v)
                if sv:
                    fix_vers.append((sv, raw_v))

    unique_sorted = sorted({sv: rv for sv, rv in fix_vers}.items(), key=lambda x: x[0])
    if not unique_sorted:
        return []

    intervals: list[RangeInterval] = []
    for idx, (sv, rv) in enumerate(unique_sorted):
        if idx == 0:
            intervals.append(RangeInterval([Bound("<", sv, f"<{rv} (from fixedVersions)")], rv))
        else:
            floor = SemVer(sv.major, sv.minor, 0) if branch_granularity == "minor" else SemVer(sv.major, 0, 0)
            intervals.append(
                RangeInterval(
                    [
                        Bound(">=", floor, f">={floor.major}.{floor.minor}.0"),
                        Bound("<", sv, f"<{rv} (from fixedVersions)"),
                    ],
                    rv,
                )
            )
    return intervals


def _parse_cleaned_segment(text: str, branch_granularity: str) -> list[RangeInterval]:
    out: list[RangeInterval] = []

    # 1. Node-style branch lines: "22.x before 22.23.4, 24.x before 24.22.1" or "End-of-life lines 20.x, 23.x, 25.x and older"
    branch_befores = re.findall(r"\b(\d+)\.x\s+before\s+v?(\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)", text, re.I)
    if branch_befores:
        for maj_s, ver_s in branch_befores:
            sv = parse_semver(ver_s)
            if sv:
                floor = SemVer(int(maj_s), 0, 0)
                out.append(RangeInterval([Bound(">=", floor, f">={maj_s}.0.0"), Bound("<", sv, f"<{ver_s}")], text))
        return out

    m_eol = re.search(r"End-of-life\s+lines\s+((?:\d+\.x(?:\s*,\s*|\s+and\s+)?)+)\s+and\s+older", text, re.I)
    if m_eol:
        majors = [int(x) for x in re.findall(r"(\d+)\.x", m_eol.group(1))]
        if majors:
            min_maj = min(majors)
            out.append(RangeInterval([Bound("<", SemVer(min_maj + 1, 0, 0), f"<{min_maj + 1}.0.0")], text))
            for mj in majors:
                if mj > min_maj:
                    out.append(
                        RangeInterval(
                            [Bound(">=", SemVer(mj, 0, 0), f">={mj}.0.0"), Bound("<", SemVer(mj + 1, 0, 0), f"<{mj + 1}.0.0")],
                            text,
                        )
                    )
            return out

    # 2. Multi-branch "before v1, v2, v3 [and v4] [on their branches]" or "before 1.27.3 / 1.26.10"
    m_multi_before = re.search(
        r"\bbefore\s+(v?\d+\.\d+(?:\.\d+)?(?:\s*(?:/|,|\band\b)\s*v?\d+\.\d+(?:\.\d+)?)+)",
        text,
        re.I,
    )
    if m_multi_before and " to before " not in text.lower():
        raw_vers = re.findall(r"v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?", m_multi_before.group(1))
        parsed = sorted((sv, rv) for rv in raw_vers if (sv := parse_semver(rv)) is not None)
        if len(parsed) >= 2:
            for idx, (sv, rv) in enumerate(parsed):
                if idx == 0:
                    out.append(RangeInterval([Bound("<", sv, f"<{rv}")], text))
                else:
                    floor = SemVer(sv.major, sv.minor, 0) if branch_granularity == "minor" else SemVer(sv.major, 0, 0)
                    out.append(RangeInterval([Bound(">=", floor, f">={floor.major}.{floor.minor}.0"), Bound("<", sv, f"<{rv}")], text))
            return out

    # Split coordinated sub-ranges on " and " when the right side starts a new comparator or range
    subparts = re.split(
        r",?\s+and\s+(?=(?:>=|<=|>|<|\bbefore\b|v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?\s+(?:to|through|up\s+to|–|-)))",
        text,
        flags=re.I,
    )
    for part in subparts:
        out.extend(_parse_atomic_range(part.strip()))

    return out


def _parse_atomic_range(part: str) -> list[RangeInterval]:
    # Explicit comparator pairs/lists: ">= 1.3.0, < 20.4.2" or ">= 4.0.0 <= 6.4.5" or "< 3.8.52"
    comp_matches = re.findall(r"(>=|<=|>|<|==|=)\s*(v?\d+\.\d+(?:\.\d+)?(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)", part)
    if comp_matches:
        bounds: list[Bound] = []
        for op, ver_s in comp_matches:
            sv = parse_semver(ver_s)
            if sv:
                norm_op = "==" if op == "=" else op
                bounds.append(Bound(norm_op, sv, f"{norm_op}{ver_s}"))
        if bounds:
            return [RangeInterval(bounds, part)]

    # "<v1> to before <v2>" or "<v1> up to (not including) <v2>" or "<v1> before <v2>"
    m_to_before = re.search(
        r"(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)\s+(?:to\s+before|up\s+to\s+not\s+including|before)\s+(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)",
        part,
        re.I,
    )
    if m_to_before:
        v1, v2 = parse_semver(m_to_before.group(1)), parse_semver(m_to_before.group(2))
        if v1 and v2:
            return [RangeInterval([Bound(">=", v1, f">={m_to_before.group(1)}"), Bound("<", v2, f"<{m_to_before.group(2)}")], part)]

    # "<v1> through <v2>" / "<v1> to <v2>" / "<v1> up to <v2>" / "<v1>–<v2>" / "<v1>-<v2>"
    m_span = re.findall(
        r"(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)\s*(?:through|up\s+to|to|–|—|-)\s*(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)",
        part,
        re.I,
    )
    if m_span:
        res: list[RangeInterval] = []
        for s1, s2 in m_span:
            v1, v2 = parse_semver(s1), parse_semver(s2)
            if v1 and v2:
                res.append(RangeInterval([Bound(">=", v1, f">={s1}"), Bound("<=", v2, f"<={s2}")], part))
        if res:
            return res

    # "before <v>"
    m_before = re.search(r"\bbefore\s+(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)", part, re.I)
    if m_before:
        sv = parse_semver(m_before.group(1))
        if sv:
            return [RangeInterval([Bound("<", sv, f"<{m_before.group(1)}")], part)]

    # "through <v>" / "<v> and earlier" / "up to <v>"
    m_le = re.search(
        r"(?:\b(?:through|up\s+to)\s+(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)|(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)\s+and\s+earlier\b)",
        part,
        re.I,
    )
    if m_le:
        raw_v = m_le.group(1) or m_le.group(2)
        sv = parse_semver(raw_v)
        if sv:
            return [RangeInterval([Bound("<=", sv, f"<={raw_v}")], part)]

    # "after <v>" (e.g. supply-chain compromise on releases published after v1.3.22)
    m_after = re.search(r"\bafter\s+(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?)", part, re.I)
    if m_after:
        sv = parse_semver(m_after.group(1))
        if sv:
            return [RangeInterval([Bound(">", sv, f">{m_after.group(1)}")], part)]

    # Exact version list (e.g. "chalk 5.6.1", "eslint-config-prettier 8.10.1, 9.1.1, 10.1.6", "1.95.6")
    # Guard against matching dates like "2026-12-01" or "Oct 21 2026" without real semver.
    if not re.search(r"\b(?:see\s+|unknown|not\s+disclosed|published\s+~)", part, re.I):
        exact_tokens = [m.group(0) for m in SEMVER_TOKEN_RE.finditer(part)]
        if exact_tokens:
            res_exact: list[RangeInterval] = []
            for tok in exact_tokens:
                sv = parse_semver(tok)
                if sv:
                    res_exact.append(RangeInterval([Bound("==", sv, f"=={tok}")], part))
            if res_exact:
                return res_exact

    return []


def evaluate_match(
    dep: Dependency, matched_clauses: list[str], matched_fixed: list[str]
) -> tuple[str, str]:
    """Classify match into ('vulnerable' | 'needs_review' | 'unaffected', explanation)."""
    if matched_clauses == ["<other-go-major-only>"]:
        return "unaffected", "Advisory applies to a different Go major module path"

    dep_sv = parse_semver(dep.version) if dep.locked else None
    unlocked_sv, is_exact_spec = (None, False)
    if dep_sv is None:
        unlocked_sv, is_exact_spec = extract_unlocked_floor_or_exact(dep.version)
        if is_exact_spec and unlocked_sv is not None:
            dep_sv = unlocked_sv

    all_intervals: list[RangeInterval] = []
    unparsed_clauses: list[str] = []
    for cl in matched_clauses:
        ivs = parse_clause_intervals(cl, dep)
        if ivs:
            all_intervals.extend(ivs)
        else:
            unparsed_clauses.append(cl)

    if not all_intervals and matched_fixed:
        derived = parse_fixed_upper_bounds(matched_fixed, dep)
        if derived:
            all_intervals.extend(derived)
            unparsed_clauses.clear()

    if dep_sv is not None:
        for iv in all_intervals:
            if iv.matches(dep_sv):
                bounds_str = ", ".join(b.raw for b in iv.bounds)
                return "vulnerable", f"Resolved version {dep.version} satisfies affected range ({bounds_str})"
        if all_intervals and not unparsed_clauses:
            return "unaffected", f"Resolved version {dep.version} is outside parsed affected range(s)"
        return "needs_review", f"Package matched, but version applicability requires manual check ({'; '.join(unparsed_clauses)})"

    # Unlocked manifest specification (no lockfile present)
    if unlocked_sv is not None and all_intervals:
        for iv in all_intervals:
            if iv.matches(unlocked_sv):
                bounds_str = ", ".join(b.raw for b in iv.bounds)
                return (
                    "needs_review",
                    f"Unlocked spec '{dep.version}' (floor {unlocked_sv.major}.{unlocked_sv.minor}.{unlocked_sv.patch}) overlaps affected range ({bounds_str}); verify resolved lockfile/install",
                )
        # Check if ^ / ~ / >= spec could resolve upward into an affected range (e.g. supply-chain compromise on newer patch)
        if dep.version.strip().startswith(("^", "~", ">")):
            for iv in all_intervals:
                for b in iv.bounds:
                    if b.op in ("==", ">=", ">") and b.ver.major == unlocked_sv.major and b.ver >= unlocked_sv:
                        return (
                            "needs_review",
                            f"Unlocked range '{dep.version}' can resolve to affected version ({b.raw}); check lockfile or installed version",
                        )
        if not unparsed_clauses:
            return "unaffected", f"Manifest range '{dep.version}' is above/outside affected range(s)"

    return "needs_review", f"Unlocked spec '{dep.version}' matched incident; verify against advisory details"


# ---------------------------------------------------------------------------
# Main Scan Driver & Output Formatting
# ---------------------------------------------------------------------------


def severity_rank(sev: str | None) -> int:
    return {"critical": 0, "high": 1, "medium": 2, "unknown": 3, "low": 4}.get((sev or "unknown").lower(), 3)


def scan_repository(args: argparse.Namespace) -> dict[str, Any]:
    enabled_ecos = {e.strip().lower() for e in args.ecosystems.split(",") if e.strip()}
    unknown = enabled_ecos - {"go", "rust", "npm"}
    if unknown:
        raise ValueError(f"Unsupported ecosystem(s): {', '.join(sorted(unknown))}. Supported: go, rust, npm")

    git_url, ref = normalize_remote_target(args.target, args.ref)
    temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    repo_meta: dict[str, Any] = {"target": args.target}

    try:
        if git_url:
            temp_ctx = tempfile.TemporaryDirectory(prefix="pwn-watch-repo-")
            clone_info = clone_remote_manifests(git_url, ref, temp_ctx.name)
            scan_root = Path(temp_ctx.name)
            repo_meta.update({"source_type": "remote", "git_url": git_url, "ref": ref, **clone_info})
        else:
            scan_root = Path(args.target).expanduser().resolve()
            if not scan_root.exists():
                raise FileNotFoundError(f"Target path does not exist: {args.target}")
            repo_meta.update({"source_type": "local", "path": str(scan_root)})

        if scan_root.is_file():
            manifest_files, other_ecosystems = [scan_root], {}
        else:
            manifest_files, other_ecosystems = discover_manifest_files(scan_root)
        base_root = scan_root.parent if scan_root.is_file() else scan_root

        raw_deps: list[Dependency] = []
        if "go" in enabled_ecos:
            raw_deps.extend(parse_go_files(base_root, manifest_files))
        if "rust" in enabled_ecos:
            raw_deps.extend(parse_rust_files(base_root, manifest_files))
        if "npm" in enabled_ecos:
            raw_deps.extend(parse_npm_pnpm_files(base_root, manifest_files))
        raw_deps.extend(parse_version_pin_files(base_root, manifest_files, enabled_ecos))

        deps = deduplicate_dependencies(raw_deps)
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()

    feed_data, feed_source = load_incidents(args.incidents_file, args.cache_ttl)
    all_incidents: list[dict[str, Any]] = feed_data.get("incidents", [])

    allowed_categories = {"patch", "supply-chain"}
    if args.include_breach:
        allowed_categories.add("breach")

    filtered_incidents: list[tuple[dict[str, Any], set[str]]] = []
    for inc in all_incidents:
        if inc.get("isExample"):
            continue
        if inc.get("category") not in allowed_categories:
            continue
        if args.status != "all" and inc.get("status") != args.status:
            continue
        ecos = incident_ecosystems(inc)
        if ecos & enabled_ecos:
            filtered_incidents.append((inc, ecos))

    findings_by_slug_dep: list[dict[str, Any]] = []
    unaffected_matches: list[dict[str, Any]] = []

    for dep in deps:
        for inc, inc_ecos in filtered_incidents:
            matched_clauses, matched_fixed = dependency_matches_incident(dep, inc, inc_ecos)
            if not matched_clauses:
                continue
            verdict, reason = evaluate_match(dep, matched_clauses, matched_fixed)
            record = {
                "verdict": verdict,
                "reason": reason,
                "dependency": {
                    "ecosystem": dep.ecosystem,
                    "name": dep.name,
                    "version": dep.version,
                    "locked": dep.locked,
                    "direct": dep.direct,
                    "kind": dep.dep_kind,
                    "source_file": dep.source_file,
                    **({"note": dep.note} if dep.note else {}),
                },
                "matched_clauses": matched_clauses,
                "incident": {
                    "slug": inc.get("slug"),
                    "title": inc.get("title"),
                    "url": inc.get("url"),
                    "json": inc.get("json"),
                    "category": inc.get("category"),
                    "status": inc.get("status"),
                    "severity": inc.get("severity"),
                    "patchStatus": inc.get("patchStatus"),
                    "product": inc.get("product"),
                    "cveIds": inc.get("cveIds", []),
                    "affectedVersions": inc.get("affectedVersions", []),
                    "fixedVersions": inc.get("fixedVersions", []),
                    "startedAt": inc.get("startedAt"),
                    "closedAt": inc.get("closedAt"),
                    "updatedAt": inc.get("updatedAt"),
                    "summary": inc.get("summary"),
                },
            }
            if verdict == "unaffected":
                unaffected_matches.append(record)
            else:
                findings_by_slug_dep.append(record)

    # Sort findings: live before closed, supply-chain & critical first, vulnerable before needs_review, direct before transitive.
    findings_by_slug_dep.sort(
        key=lambda r: (
            0 if r["verdict"] == "vulnerable" else 1,
            0 if r["incident"]["status"] == "live" else 1,
            0 if r["incident"]["category"] == "supply-chain" else 1,
            severity_rank(r["incident"]["severity"]),
            0 if r["dependency"]["direct"] else 1,
            r["dependency"]["ecosystem"],
            r["dependency"]["name"],
        )
    )

    # Enrich matched slugs with /i/{slug}.json remediation briefs when online.
    if args.fetch_details and not args.incidents_file and findings_by_slug_dep:
        unique_slugs: list[str] = []
        for item in findings_by_slug_dep:
            sl = item["incident"].get("slug")
            if isinstance(sl, str) and sl not in unique_slugs:
                unique_slugs.append(sl)
        details_map: dict[str, dict[str, Any]] = {}
        for sl in unique_slugs[:25]:
            det = fetch_incident_detail(sl)
            if det:
                details_map[sl] = {
                    "severityNote": det.get("severityNote"),
                    "patchedAt": det.get("patchedAt"),
                    "notes": det.get("notes"),
                    "agentNotes": det.get("agentNotes"),
                    "sources": det.get("sources", [])[:5],
                }
        for item in findings_by_slug_dep:
            sl = item["incident"].get("slug")
            if sl in details_map:
                item["incident"]["detail"] = details_map[sl]

    dep_counts: dict[str, int] = {}
    for d in deps:
        dep_counts[d.ecosystem] = dep_counts.get(d.ecosystem, 0) + 1

    vuln_count = sum(1 for f in findings_by_slug_dep if f["verdict"] == "vulnerable")
    review_count = sum(1 for f in findings_by_slug_dep if f["verdict"] == "needs_review")

    result: dict[str, Any] = {
        "repository": repo_meta,
        "feed": {
            "source": feed_source,
            "generatedAt": feed_data.get("generatedAt"),
            "updatedAt": feed_data.get("updatedAt"),
            "total_incidents": len(all_incidents),
            "scanned_incidents": len(filtered_incidents),
            "status_filter": args.status,
        },
        "inventory": {
            "manifests_found": [str(f.relative_to(base_root)) for f in manifest_files],
            "total_dependencies": len(deps),
            "by_ecosystem": dep_counts,
            **({"unscanned_ecosystems_detected": other_ecosystems} if other_ecosystems else {}),
        },
        "summary": {
            "vulnerable": vuln_count,
            "needs_review": review_count,
            "unaffected_tracked_packages": len(unaffected_matches),
        },
        "findings": findings_by_slug_dep,
    }
    if args.include_unaffected:
        result["unaffected"] = unaffected_matches
    else:
        result["unaffected_preview"] = [
            {
                "dependency": f"{u['dependency']['ecosystem']}:{u['dependency']['name']}@{u['dependency']['version']}",
                "incident_slug": u["incident"]["slug"],
                "reason": u["reason"],
            }
            for u in unaffected_matches[:20]
        ]
    return result


def format_text_report(res: dict[str, Any]) -> str:
    lines: list[str] = []
    repo = res["repository"]
    inv = res["inventory"]
    summ = res["summary"]
    feed = res["feed"]

    lines.append(f"Target: {repo.get('git_url') or repo.get('path') or repo.get('target')}")
    lines.append(
        f"pwn.watch feed: updatedAt={feed.get('updatedAt')} (scanned {feed['scanned_incidents']}/{feed['total_incidents']} incidents, status={feed['status_filter']})"
    )
    eco_str = ", ".join(f"{k}={v}" for k, v in sorted(inv["by_ecosystem"].items())) or "none"
    lines.append(f"Dependencies scanned: {inv['total_dependencies']} ({eco_str}) across {len(inv['manifests_found'])} file(s)")
    if inv.get("unscanned_ecosystems_detected"):
        unscanned = ", ".join(
            f"{k} ({len(v)} file(s))" for k, v in sorted(inv["unscanned_ecosystems_detected"].items())
        )
        lines.append(f"Other ecosystems detected (not scanned): {unscanned}")
    lines.append(
        f"Summary: {summ['vulnerable']} vulnerable, {summ['needs_review']} needs_review, {summ['unaffected_tracked_packages']} already-patched/unaffected"
    )

    if not res["findings"]:
        lines.append("\nNo vulnerable or review-needed dependencies matched pwn.watch.")
        return "\n".join(lines)

    lines.append("\nFindings:")
    for idx, f in enumerate(res["findings"], 1):
        dep = f["dependency"]
        inc = f["incident"]
        scope = "direct" if dep["direct"] else f"transitive ({dep['kind']})"
        cves = ", ".join(inc.get("cveIds") or []) or "no-CVE"
        lines.append(
            f"\n{idx}. [{f['verdict'].upper()}] [{inc['status'].upper()} / {inc['category']} / {inc['severity']}] "
            f"{dep['ecosystem']}:{dep['name']}@{dep['version']} ({scope}, {dep['source_file']})"
        )
        lines.append(f"   Incident: {inc['title']} ({cves})")
        lines.append(f"   URL:      {inc['url']}")
        lines.append(f"   Reason:   {f['reason']}")
        if inc.get("fixedVersions"):
            lines.append(f"   Fix:      {'; '.join(inc['fixedVersions'][:4])}")
        det = inc.get("detail") or {}
        if det.get("agentNotes"):
            first_note = det["agentNotes"].strip().splitlines()[0]
            lines.append(f"   Note:     {first_note}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Check Go, Rust, and npm/pnpm dependencies against pwn.watch.")
    p.add_argument("target", nargs="?", default=".", help="Local repo path, Git URL, or owner/repo shorthand")
    p.add_argument("--ref", help="Git branch, tag, or commit when scanning a remote repository")
    p.add_argument("--ecosystems", default="go,rust,npm", help="Comma-separated ecosystems: go,rust,npm (default: go,rust,npm)")
    p.add_argument("--status", choices=["all", "live", "closed"], default="all", help="Filter pwn.watch incident status (default: all)")
    p.add_argument("--include-breach", action="store_true", help="Also scan 'breach' category (default scans 'patch' and 'supply-chain')")
    p.add_argument("--incidents-file", help="Path to a local incidents.json snapshot (offline mode)")
    p.add_argument("--cache-ttl", type=int, default=900, help="Cache TTL in seconds for incidents.json (default: 900; 0 to bypass)")
    p.add_argument("--no-fetch-details", dest="fetch_details", action="store_false", help="Skip fetching /i/{slug}.json details for matched findings")
    p.set_defaults(fetch_details=True)
    p.add_argument("--include-unaffected", action="store_true", help="Include full records for matched packages verified safe/patched")
    p.add_argument("--format", choices=["json", "text"], default="json", help="Output format (default: json)")
    return p


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        res = scan_repository(args)
    except Exception as exc:  # noqa: BLE001
        err = {"error": str(exc), "target": args.target}
        if args.format == "json":
            print(json.dumps(err, indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.format == "json":
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(format_text_report(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
