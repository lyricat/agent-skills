# Stack Playbooks for Test Optimization

Concrete profiling commands, optimization recipes, and runtime traps by technology stack.

---

## 1. Go & PostgreSQL (`go test`, `pgtest`)

### Profiling Commands

```bash
# Uncached per-package wall-clock timing, sorted slowest first
go test ./... -count=1 | awk '/^ok/ {print $3 "\t" $2}' | sort -rh | head -n 20

# Slowest individual tests inside a slow package
go test -v ./internal/httpd -count=1 | awk '/--- PASS:/ {print $4 "\t" $3}' | sort -rh | head -n 20
```

### Recipes

1. **Injectable Timeouts for Error/Fallback Tests**
   - *Symptom*: One package takes `4.3s` while 30 others take `<0.3s`, caused by a single test hitting an unreachable `httptest` port or stalled handler and waiting for a `3s` production `http.Client.Timeout`.
   - *Fix*: Add a non-breaking builder/option such as `func (f *Fetcher) WithTimeout(d time.Duration) *Fetcher` returning a shallow copy with `client.Timeout = d`. Pass `50 * time.Millisecond` in timeout/refusal tests while keeping a separate fast assertion that the default constructor sets the production timeout.

2. **PostgreSQL Template Database Cloning (`CREATE DATABASE ... TEMPLATE ...`)**
   - *Symptom*: 70+ database tests each create a throwaway database and run 50+ migrations (`3,500+` DDL migration executions per `go test ./...`).
   - *Fix*:
     - Compute a short SHA-256 hex prefix over all ordered `(version, name, up_sql)` migration entries: `tmpl_<16hex>`.
     - Acquire a session-level PostgreSQL advisory lock (`SELECT pg_advisory_lock($1)`) keyed on the hash before checking `pg_database`.
     - If `tmpl_<16hex>` does not exist, create it, run `MigrateUp` once (forcing `timezone=UTC` on the connection), terminate other backends if needed, and mark it as a template with `ALTER DATABASE tmpl_<16hex> WITH is_template TRUE ALLOW_CONNECTIONS FALSE`.
     - Release the advisory lock (`pg_advisory_unlock`).
     - Per test, run `CREATE DATABASE test_<random> TEMPLATE tmpl_<16hex>` and drop `test_<random>` in `t.Cleanup`. Cloning an already-migrated PostgreSQL template takes milliseconds instead of re-executing all DDL files.

---

## 2. Frontend & NSH (`nsh test`, `nsh check`, `nsh build`)

Applies to web/UI test runners (Vitest, Playwright, Jest) and specifically to NSH (`nsh.json`) TSX apps.

### Profiling Commands

```bash
# Wall + CPU utilization to check core saturation
/usr/bin/time -p bash -c 'HOME=$(mktemp -d) nsh test'

# Per-file timing to spot serial stragglers
HOME=$(mktemp -d) nsh test 2>&1 | sort -k2 -rh | head -n 25
```

### Recipes

1. **Default `reducedMotion: true` in Test Harnesses**
   - *Symptom*: Every dialog, sheet, select, drawer, or toast close pays `150–350ms` of real wall-clock animation settle time across hundreds of tests.
   - *Fix*: In shared `openWeb` / `openApp` test helpers, default `reducedMotion: options.reducedMotion ?? true`. Tests that explicitly verify slide/fade motion pass `reducedMotion: false`.

2. **Virtual Clocks (`clock: {}`) vs. Host-Call Turn Timeouts**
   - *Recipe*: Enable NSH's virtual `clock: {}` (or fake timers) on tests with artificial network delays (`setTimeout` / `later(ms)`) so `300ms` loading-skeleton or debounce thresholds advance instantaneously.
   - *NSH Trap*: In NSH 0.8+, when an app action awaits an unresolved `host.call` Promise (e.g., `camera.scan` or `turnstile.token`), `app.press` blocks until NSH's fixed `2.0s` step-turn yield expires. Resolving that Promise synchronously *after* `await pressed` deadlocks for `30s`; if a timer must fire after the `2.0s` yield, schedule it just past the yield (`~2250–2300ms` instead of `8000ms`) and avoid duplicating that slow race across multiple near-identical tests.

3. **Splitting Serial Straggler `.test.tsx` Files**
   - *Symptom*: `nsh test` parallelizes across files (`-j N`), but runs `test(...)` blocks within one file serially. Five 60-test files taking `9–12s` each hold up 5 cores long after the other 11 cores finish.
   - *Fix*: Split files >`6s` in half across two files. Keep top-level fixture data and helper functions available to both halves, and verify with `nsh check` (`tsc`) before running `nsh test` so no mid-file helper declaration is left behind.
   - *Module Import Trap*: Do not import runtime UI component modules (`nsh/base`, screen registries) directly at the top level of a test runner file outside `open("../App.tsx")`; pure `0ms` route-inventory tests should import framework-free router modules only.

4. **Concurrent `check.sh` With Fast `--release` Build Default**
   - *Symptom*: `check.sh` runs static scripts → `nsh check` → `nsh test` → `nsh package --target web` sequentially (`~90s`), where `nsh package --target web` spends `20+s` Brotli-compressing `.wasm.br` assets that `build.sh` already checks at release time.
   - *Fix*:
     - Run three background tracks concurrently, each with its own throwaway `HOME="$tmp/<track>"` and shared read-only `NSH_TSC`:
       1. Fast static checks (`help-docs`, `grapheme-data`, `tsc` / `nsh check`) — abort immediately if this track fails!
       2. `nsh test`
       3. `nsh build App.tsx -o "$tmp/bundle" --release` (verifies release bundling and QuickJS bytecode compilation in ~1–2s without Brotli asset archiving), switching to full `nsh package --target web` when `--package` is passed.

---

## 3. Python / Node Static & Codegen Verification Scripts

### Recipes

1. **Vectorize Large Table Scans**
   - *Symptom*: A `--check` script loops over `0x110000` (`1,114,112`) Unicode code points in Python calling `compiled_regex.match(chr(cp))` 19 million times (`6+ seconds`).
   - *Fix*: Build the target string once lazily and run a single C-level `compiled_regex.finditer(all_chars)` pass (`~0.15s`, 40x faster). Always compare generated output byte-for-byte (`diff -u`) against the existing committed table before replacing the algorithm.

2. **Clean Up Temporary Artifacts**
   - Prevent Python verification scripts or ad-hoc runs from dirtying `git status` with `__pycache__` (`PYTHONDONTWRITEBYTECODE=1` or `.gitignore`) and trap `rm -rf "$tmp"` on `EXIT` in shell check scripts.
