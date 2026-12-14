---
name: optimize-tests
description: "Profile, accelerate, and right-size slow test suites and check scripts without sacrificing critical behavioral, security, or data-integrity coverage. Use when asked to speed up slow tests, reduce CI or local check runtime, profile test bottlenecks, parallelize check scripts, eliminate test sleeps or repeated database migrations, or prune redundant/visual/low-value tests. Do not use to silence failing tests, weaken assertions around broken code, or bypass required repository checks."
---

# Optimize Tests

## Objective

Make the repository's inner-loop test and verification suite as fast as hardware allows while preserving confidence in real contracts: domain logic, authorization, session/tenant isolation, state transitions, money/data integrity, and public APIs.

Treat test runtime as an engineering budget:

1. **Tier 1 (Zero-Loss Acceleration)**: Remove artificial waits, repeated setup, serial pipeline stages, worker stragglers, and inner-loop release compression without reducing behavioral coverage.
2. **Tier 2 (Value-Based Pruning)**: Identify tests whose runtime cost far exceeds their defect-detection value (pixel/color assertions, cut-over scaffolding loops, duplicate slow-race permutations), report measured savings per group, and remove them once the user approves (or immediately when the user explicitly asks to prune tests).

Never speed up a suite by disabling required static checks, hiding race conditions, or weakening assertions on preserved contracts.

## Step 1: Measure and Classify Before Editing

Do not guess where time goes. Measure wall-clock (`real`) and CPU (`user + sys`) time across every stage of the check command and per package or test file:

- Time each top-level stage separately (vet/lint, typecheck, codegen/doc sync checks, unit tests, integration tests, build/packaging).
- List the slowest individual packages, test files, and test cases.
- Compare total CPU seconds (`user + sys`) against `real * cpu_cores`:
  - **`user + sys << real` (Wait / Serial Bound)**: Tests are sleeping on timers, timeouts, animations, locks, sequential I/O, or a single-core straggler tail.
  - **`(user + sys) / cpu_cores ≈ real` (CPU Saturated)**: All cores are busy doing real work (e.g., per-file bundling, VM cold boots, heavy crypto/compression). Further wall-clock gains require reducing total CPU work per run, not adding concurrency flags.

Classify every hotspot into one of four buckets:

1. **Idle Waiting**: fixed sleeps, production network/retry timeouts, UI enter/exit animations, debounce delays, polling loops.
2. **Repeated Setup**: running full SQL migration chains per test, cold-booting an app VM dozens of times in one loop, or scanning large tables in pure interpreted loops.
3. **Serial Pipeline & Stragglers**: running independent check stages sequentially, or letting 2–3 huge test files run for 15s on single cores after the remaining cores finish at 5s.
4. **Redundant or Non-Inner-Loop Work**: Brotli/archive release compression on every check run, headless pixel/color layout checks, migration-era route-mount loops, or duplicate multi-second race permutations.

For stack-specific diagnosis commands and patterns (Go, PostgreSQL, Web/NSH UI, Python/Node check scripts), read [`references/stack-playbooks.md`](references/stack-playbooks.md).

## Step 2: Apply Tier 1 — Zero-Loss Acceleration

Apply all sound Tier 1 optimizations first:

### 1. Eliminate Idle Waiting

- **Inject short timeouts for failure tests**: Never let a unit test wait 3–10s on a production HTTP, RPC, or backoff timeout to prove fallback behavior. Add an option or constructor seam (e.g., `WithTimeout(50 * time.Millisecond)`) while keeping the production default unchanged.
- **Disable UI animations by default in functional tests**: Default test harnesses to `reducedMotion: true` (or zero transition durations) so modal, drawer, select, and toast close transitions finish in `0ms` instead of `150–350ms` per interaction. Keep motion enabled only in dedicated animation tests.
- **Use virtual clocks or condition signals**: Replace `sleep` delays for debounce, loading indicators, and token expiry with virtual/fake timers or deterministic barriers. Watch for runtime constraints where unresolved host Promises block a test turn—verify that virtual clocks do not deadlock real host turn timers before converting all tests blindly.

### 2. Amortize Expensive Setup

- **Template database cloning**: When integration tests each create and migrate a fresh database, migrate one hash-named template database once per migration version under an advisory lock, mark it as a read-only template, and clone per-test databases from it (`CREATE DATABASE ... TEMPLATE ...`).
- **Vectorize data/codegen verification scripts**: Replace million-iteration interpreted loops (e.g., per-codepoint regex matching in Python) with single-pass native/C iterators (`finditer`, batch set operations), and verify byte-for-byte identical output before committing.
- **Handle older local optional toolchains gracefully**: When a check script validates pre-generated tables (e.g., Unicode tables) and the developer machine has an older optional library version than the recorded header, emit a clear stderr skip notice rather than failing the entire local check suite.

### 3. Parallelize Pipelines and Split Straggler Files

- **Run independent check stages concurrently**: Overlap static/doc checks, typechecking, unit tests, and build verification in parallel background jobs with isolated temporary `HOME`/cache directories so parallel tools never corrupt shared lockfiles or caches. Fail fast when fast static checks or typechecks fail.
- **Split oversized serial test files**: Many test runners parallelize across files (`-j N`) while running tests inside one file sequentially. When a single test file takes a large fraction of the total suite wall time, split its `test(...)` blocks across 2–3 balanced files (preserving shared helpers) so all CPU cores stay fed until the end of the run.

### 4. Decouple Release Compression from Inner-Loop Checks

- When a check script runs full release packaging (such as high-effort Brotli `.wasm.br` / `.js.br` compression or full installer archiving) on every run, switch the default check path to a fast `--release` compile/bundle check that still verifies production bundling and tree-shaking.
- Keep full packaging behind an explicit `--package` flag and inside actual release build scripts (`build.sh` / CI release workflows).

## Step 3: Apply Tier 2 — Value-Based Test Pruning

When the suite remains CPU-bound after Tier 1—or when the user asks to trim tests for faster iteration—audit tests by **cost vs. contract protection**:

### High-Priority Candidates to Prune or Consolidate

1. **Headless Visual Coordinates and Raw Colors**:
   - Assertions on exact pixel `x`/`y` offsets, element heights, or hex color codes in full-app tests when pure layout/color logic is already unit-tested in `lib/*.test.*` (or only meaningful in a real browser/visual review).
   - Keep fixture components if typecheck or browser-only hit-testing tests still import them.
2. **Cold-Boot Inventory / Cut-Over Loops**:
   - Tests that cold-boot the entire app runtime 30–100 times in a `for` loop merely to check that routes parse or mount a screen. Replace with a `0ms` exhaustive type-checked route table + `parseRoute` unit test, keeping full-app tests focused on real user workflows.
3. **Duplicate Slow-Race Permutations**:
   - Multi-second host/network cancellation tests that repeat the exact same cancellation mechanism across 3–5 minor variations (e.g., unmount vs. route change vs. session end). Keep the 1–2 canonical boundary tests that exercise the mechanism end-to-end and delete redundant permutations.
4. **Dev-Only Showcase / Gallery Mount Tests**:
   - Full-app tests mounting internal component galleries or demo pages that serve no production user flow, provided component contracts are covered by actual feature screens.

### Protected Coverage — Never Prune

- Authentication, authorization, role boundaries, and session/account-switch isolation.
- Tenant scoping, SQL predicates, row locking (`FOR UPDATE`), migrations, and idempotency.
- Billing, refunds, quotas, currency rounding, and state-machine transitions.
- Public API contracts, webhook verification, security headers, and input validation.

Unless the user has already authorized test deletion, present Tier 2 candidates grouped by category with their measured runtime savings and ask for confirmation before deleting.

## Step 4: Verify and Report

After applying optimizations:

1. Run static checks, typechecks, and cache-bypassing test runs (e.g., `go test ./... -count=1`) to prove no hidden order dependency, race condition, or broken import was introduced.
2. Run `go test -race` on modified concurrent Go packages (such as database test helpers or concurrent runners).
3. Update repository documentation (`AGENTS.md`, `README.md`, script comments/usage) if check script flags or referenced test files changed, and remove temporary artifacts (`__pycache__`, throwaway build dirs).
4. Run `git diff --check` to ensure clean whitespace.
5. Report a concise before/after timing breakdown table (`Stage | Before | After`), explain whether the remaining time is CPU-saturated across cores, and state explicitly which optional environment checks (live DB server, Redis, headless browser, mobile device targets) were or were not run.
