# pwn.watch API and Ecosystem Parsing Reference

## 1. pwn.watch Public Endpoints

`https://pwn.watch/` is a static security incident and supply-chain compromise tracker. All endpoints serve plain files with CORS enabled and require no authentication:

- **All incidents index**: `https://pwn.watch/incidents.json`
  - Top-level fields: `site`, `generatedAt`, `updatedAt`, `live` (list of live slugs), `categories`, `incidents` (list sorted newest-first).
  - Incident summary fields:
    - `slug`: unique identifier used in URLs.
    - `url` / `json`: web page (`https://pwn.watch/i/{slug}`) and full detail JSON (`https://pwn.watch/i/{slug}.json`).
    - `category`: `patch` (vulnerabilities in software or libraries you run), `supply-chain` (malicious package publishes, hijacked releases, stolen signing keys, compromised CA certificates), or `breach` (third-party vendor/service breaches with nothing to patch locally).
    - `status`: `live` (actively tracked front-page incident) or `closed` (archived incident; older repository lockfiles can still resolve to affected versions).
    - `severity`: `critical`, `high`, `medium`, `low`, or `unknown`.
    - `patchStatus`: `patched`, `partial`, `unpatched`, or `no-fix-needed`.
    - `product`: human-readable affected product or package description.
    - `stacks` / `tags`: lowercase ecosystem and vulnerability tags (e.g., `go`, `rust`, `npm`, `node`, `supply-chain`). Note that some multi-ecosystem or Go/npm incidents have an empty `stacks` list and identify packages inside `product` or `affectedVersions`.
    - `cveIds`: list of `CVE-*` or `GHSA-*` identifiers.
    - `affectedVersions` / `fixedVersions`: human-and-agent-readable version range strings (comparators like `>= 1.3.0 < 20.4.2`, prose ranges like `before 36.0.19`, exact compromised versions like `13.3.0`, or multi-branch fix lists).
- **Single incident detail**: `https://pwn.watch/i/{slug}.json` (or Markdown brief `https://pwn.watch/i/{slug}/llms.txt`)
  - Adds `agentNotes` (actionable checklist for coding agents), `agentBrief` (full Markdown remediation brief), `severityNote` (real-world exploitability and preconditions), `notes`, `patchedAt`, `timeline`, and `sources`.
- **Category & tag feeds**:
  - Supply-chain JSON feed: `https://pwn.watch/c/supply-chain/feed.json`
  - Per-tag JSON: `https://pwn.watch/t/{tag}.json` (e.g., `go`, `rust`, `npm`, `node`) and tag index `https://pwn.watch/tags.json`.

## 2. Ecosystem Extraction Rules (`scan_pwn_watch.py`)

`scripts/scan_pwn_watch.py` parses dependency manifests, lockfiles, and runtime version pins statically without invoking package managers or executing repository hooks.

### Go

- **`go.mod`**:
  - Extracts `go` and `toolchain` directives as `toolchain:go`.
  - Extracts `require` directives (`direct=true` for direct dependencies, `direct=false` for `// indirect`).
  - Applies `replace` directives (`go.mod` and `go.work`): local path replacements (`=> ./local`) are skipped as non-registry code; module/version replacements (`=> github.com/fork/pkg v1.2.3`) replace the effective module path and version while recording a `replaces ...` note.
  - Preserves major-version module suffixes (`/v2`, `/v3`, `/v4`) so advisories scoped to `module/v2` do not misclassify `module/v3`.
- **`go.work`**:
  - Extracts workspace `go` / `toolchain` versions and workspace-wide `replace` rules.
- **`go.sum`**:
  - In Go 1.17+, `go.mod` already records the complete transitive module build graph while `go.sum` may retain historical checksum entries. `scan_pwn_watch.py` only adds `go.sum` modules whose module path is absent from the sibling `go.mod` (`kind="go.sum-unlisted"`).

### Rust

- **`Cargo.lock`** (lockfile v1–v4):
  - Parses all `[[package]]` entries that carry an external `source` (crates.io or Git dependencies), skipping local workspace crates that omit `source`.
  - Cross-references workspace and member `Cargo.toml` files to mark direct vs transitive crates, honoring crate renames (`alias = { package = "actual-crate", version = "..." }`).
- **`Cargo.toml`** (fallback when no `Cargo.lock` exists):
  - Emits unlocked version requirements (`locked=false`) from `dependencies`, `dev-dependencies`, `build-dependencies`, `workspace.dependencies`, and `target.*.dependencies`.
  - Extracts `rust-version` (`toolchain:rust`).
- **`rust-toolchain.toml` / `rust-toolchain`**:
  - Extracts pinned numeric Rust toolchain channels (`toolchain:rust`).

### npm and pnpm Family

- **`pnpm-lock.yaml`** (lockfile v5, v6–v8, and v9):
  - Parses resolved packages from `packages:` and `snapshots:`, stripping peer-dependency suffixes such as `1.2.3(react@19.0.0)` or `1.2.3_react@18.2.0` and unwrapping `npm:real-pkg@version` aliases.
- **`package-lock.json` and `npm-shrinkwrap.json`** (lockfileVersion 1, 2, and 3):
  - Parses `packages` (resolving nested `node_modules/.../node_modules/<pkg>` paths and `name` alias overrides, skipping `link: true` workspace symlinks) or falls back to recursive `dependencies` trees in v1 lockfiles.
- **`package.json`** (workspace-aware metadata + unlocked fallback):
  - Classifies `dependencies`, `optionalDependencies`, `peerDependencies`, and `devDependencies` (`direct=true`), unwrapping `npm:` package aliases.
  - Falls back to `package.json` version ranges (`locked=false`) only when neither `pnpm-lock.yaml` nor `package-lock.json`/`npm-shrinkwrap.json` is present.
  - Extracts `packageManager` (`pnpm@...`, `npm@...`), `engines.node` / `engines.pnpm` / `engines.npm`, and `volta.node` / `volta.pnpm`.
- **Runtime version pin files**:
  - `.nvmrc`, `.node-version`, `.tool-versions`, `mise.toml`, and `.mise.toml` for `node`, `pnpm`, `npm`, `go`, and `rust`.

## 3. Remote Repository Cloning Behavior

When given a Git URL (`https://...`, `git@...`, `ssh://...`), a GitHub tree URL (`https://github.com/owner/repo/tree/branch`), or `owner/repo[@ref]` shorthand (when no matching local path exists):

1. Runs `git clone --depth 1 --filter=blob:none --no-checkout` with `GIT_TERMINAL_PROMPT=0` into a temporary directory.
2. Lists tracked paths with `git ls-tree -r -z --name-only` and checks out only matching manifest, lockfile, and version-pin files (skipping `node_modules`, `vendor`, `target`, `dist`, `build`).
3. Falls back to `git clone --depth 1` if the remote server does not support partial blob filtering.
4. Deletes the temporary directory before exiting.
