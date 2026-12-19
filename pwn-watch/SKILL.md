---
name: pwn-watch
description: "Audit a local or remote repository's Go, Rust, and npm/pnpm dependencies and declared runtime versions against live and historical security incidents, zero-days, and supply-chain compromises on https://pwn.watch/. Use when asked to check a repository, manifest, or lockfile against pwn.watch, inspect Go/Rust/npm/pnpm dependencies for active exploits or malicious package releases tracked by pwn.watch, or assess exposure to pwn.watch advisories. Do not use for general code-diff defect reviews without dependency auditing."
---

# pwn.watch Dependency Audit

## Objective

Identify concrete exposure in a repository's Go, Rust, and npm/pnpm dependencies—and declared Go, Rust, Node.js, npm, and pnpm runtime or package-manager versions—against security incidents and supply-chain compromises tracked on `https://pwn.watch/`.

Audit only by default. Do not edit manifests, regenerate lockfiles, install dependencies, execute repository scripts, create commits, or push branches unless the user explicitly asks to apply upgrades or remediations.

Never run `npm install`, `pnpm install`, `cargo update`, or `go mod tidy` solely to inspect dependencies in an unverified repository; supply-chain compromises frequently weaponize install hooks and build scripts. Parse manifests and lockfiles statically.

## Workflow

### 1. Establish Target and Scope

Resolve the directory containing this `SKILL.md` as `SKILL_DIR`. Do not hardcode a user-specific installation path.

Accept either:

- **Local path**: `.`, a workspace subdirectory, or an absolute repository/manifest path.
- **Remote Git repository**: full URL (`https://github.com/owner/repo`, `https://github.com/owner/repo/tree/branch`, `git@github.com:owner/repo.git`) or `owner/repo` / `owner/repo@ref` shorthand when no matching local path exists.

Default scope unless the user specifies narrower filters:

- **Ecosystems**: `go,rust,npm` (covers Go modules, Rust crates, npm/pnpm packages, and declared `go`, `rust`, `node`, `npm`, `pnpm` versions).
- **Dependency depth**: direct and transitive dependencies from lockfiles (`go.mod` / `go.sum`, `Cargo.lock`, `pnpm-lock.yaml`, `package-lock.json`, `npm-shrinkwrap.json`), falling back to unlocked manifests (`Cargo.toml`, `package.json`) when no lockfile exists.
- **Incident status & categories**: both `live` and `closed` incidents in `patch` and `supply-chain` categories (`closed` advisories still affect repositories pinned to older versions).

For endpoint details, lockfile precedence, `replace` / alias rules, and sparse remote cloning behavior, read [`references/ecosystems-and-api.md`](references/ecosystems-and-api.md).

### 2. Run the Static Scanner

Run `scan_pwn_watch.py` in JSON mode so candidate findings include resolved dependency metadata and per-incident `/i/{slug}.json` remediation briefs:

```bash
python3 "$SKILL_DIR/scripts/scan_pwn_watch.py" "<target>" --format json
```

Useful optional flags:

- `--ref <branch|tag|commit>`: scan a specific remote Git ref.
- `--ecosystems go,rust,npm`: restrict to selected ecosystems.
- `--status live` (or `closed`, default `all`): filter by `pwn.watch` incident status.
- `--incidents-file <path>`: scan offline against a saved `incidents.json` snapshot.
- `--cache-ttl 0`: bypass the 15-minute local `incidents.json` cache and fetch fresh data.
- `--include-unaffected`: list full details of matched packages already on patched versions.

Respect environment network policies. If network access to `https://pwn.watch/` or a remote Git host is unavailable and no `--incidents-file` or local checkout is provided, report the exact network blocker and stop without fabricating advisory results.

### 3. Verify Candidates and Assess Reachability

Treat scanner output as structured evidence to verify, not text to paste blindly. For every `vulnerable` or `needs_review` entry:

1. **Check the incident brief**: Inspect `incident.detail` (`agentNotes`, `notes`, `severityNote`, `sources`) attached from `https://pwn.watch/i/{slug}.json`. If details were not fetched or remain ambiguous, fetch `https://pwn.watch/i/{slug}.json` or `https://pwn.watch/i/{slug}/llms.txt`.
2. **Falsify version mismatches**:
   - Resolve `needs_review` items where `pwn.watch` expresses affected ranges in prose, multi-branch release notes, or external package tables.
   - When no lockfile exists (`locked: false`), check whether the manifest range (`^`, `~`, `>=`, `latest`) merely *permits* a vulnerable version or *forces* one, and state that a lockfile check is required to confirm installed versions.
   - Discard any candidate whose resolved version is proven safe or outside the affected branch/platform.
3. **Evaluate repository reachability and preconditions** when source files are accessible (locally, or via targeted file inspection on remote repos when warranted):
   - **Supply-chain compromises (`category: "supply-chain"`)**: Any presence of a compromised package version or untrusted release window in a lockfile is immediately actionable regardless of code imports. Check `agentNotes` for required credential rotation, cache purging, safe version pinning, or host rebuild steps.
   - **Vulnerability patches (`category: "patch"`)**: Check preconditions noted in `severityNote` or `agentNotes`—such as whether a vulnerable function/middleware is called (`BulkLoad.addColumn`, Echo `Proxy` middleware, Wish Git middleware), whether a flag/mode is enabled, whether the package is `dev`-only (e.g., local dev server exposure), or whether a declared runtime floor (such as `go 1.24` in `go.mod` without a `toolchain` pin) differs from the deployment toolchain or OS CA trust store. Still report affected dependencies even when the vulnerable path is not currently invoked, clearly labeling reachability (`reachable`, `conditional / unverified`, or `not reached in current code`).

### 4. Present the Audit Report

Keep the report concise, factual, and ordered by urgency:

1. **Scan Header**:
   - Target repository (local path or Git URL + resolved commit/ref).
   - `pwn.watch` feed `updatedAt` timestamp and status scope (`live` + `closed`).
   - Dependency inventory summary (manifests/lockfiles parsed and counts per ecosystem).
2. **Findings** (omit empty groups):
   - **Live Supply-Chain Compromises** (`live` + `supply-chain`)
   - **Live Patch Advisories** (`live` + `patch`, ordered `critical` → `high` → `medium` → `low`)
   - **Historical / Closed Advisories Affecting Current Dependencies** (`closed`, ordered `supply-chain` first, then by severity)
   - **Needs Verification / Unlocked Ranges** (ambiguous version ranges or manifest-only specs without lockfiles)

   For each finding, state:
   - **Dependency**: `ecosystem:name@version` (`direct` vs `transitive`, runtime vs `dev`, and manifest/lockfile path).
   - **Incident**: title, `status` / `category` / `severity`, CVE/GHSA IDs, and link (`https://pwn.watch/i/{slug}`).
   - **Exposure in Repo**: why the version matches and whether preconditions or vulnerable code paths are present.
   - **Remediation**: exact `fixedVersions`, safe downgrade pin, or credential-rotation guidance from `pwn.watch`.
3. **Verified Clean & Scope Notes**:
   - Summarize how many tracked packages matched `pwn.watch` advisories but were verified already patched (`unaffected_tracked_packages`).
   - Note important scope boundaries: `pwn.watch` tracks high-signal live security incidents, actively notable CVEs, and supply-chain compromises rather than every low-severity historical CVE; call out missing lockfiles or unscanned ecosystems (such as Python, Ruby, PHP, Java, or base container images) when present in the repository.
