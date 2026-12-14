# nsh Web Runtime Performance

Use this reference when the target UI runs on **nsh** (`nsh.json`, `import { ... } from "nsh"`).
Standard DOM rules (`PF-01`..`PF-03` in `performance.md`) still hold on the web, because nsh
renders real HTML elements and HTML5 `<canvas>` surfaces at the end of each pump. On top of them,
nsh puts the reactive signal graph, theme table, keymap table, `taffy` flex layout and Markdown
`TextView` inside a Rust WebAssembly module (`nsh.wasm`), which changes what is cheap and what
stalls a frame.

## Contents

1. How the nsh web runtime executes (and the opcode map)
2. `PF-04` Memoize derived JSX props and hoist spreads
3. `PF-05` Cache `token()` lookups in root-owned memos
4. `PF-06` Guard `keymap.bind` effects against high-frequency signals
5. `PF-07` Preserve `===` object identity across polls and patches
6. `PF-08` Coalesce streaming deltas with leading + trailing `setTimeout` (never hidden-iframe `rAF`)
7. `PF-09` Keep `<Canvas>` and `AnimatedNode` budgets tight
8. Profiling JS ↔ WASM bridge cost in headless Chrome
9. Worked examples (`web/console-nsh`)

---

## 1. How the nsh web runtime executes

On the web, nsh runs application JavaScript inside a hidden `<iframe>` (`display: none`) realm—read
viewport and keyboard metrics from `frameElement.ownerDocument.defaultView ?? globalThis` rather
than the iframe's own `0×0` `window`, and **never** rely on `globalThis.requestAnimationFrame` to
flush data in app code because Gecko/Firefox suppresses `requestAnimationFrame` (`0 Hz`) on
`display: none` subframes—while Rust WebAssembly owns reactivity, layout and DOM reconciliation
through `wasm.nsh_browser_call(opcode, args)`:

| Opcode range | Module | What crosses JS ↔ WASM |
| --- | --- | --- |
| `100..114` | `reactive.js` | `signal` (`100`), `sig()` read (`101`), `sig.set` (`102`), `computed` (`103`), `effect` / `renderEffect` (`104`), `batch` (`107`), `untracked` (`108`), `cleanup` (`109`) |
| `206..207` | `components.js` | Native component value/renderer prop updates (`TextView`, `Input`, `Button`, `Sheet`) |
| `300..315` | `dom.js` | `element` (`300`), `text` (`301`), `append` (`302`), `setProp` (`303`), `onEvent` (`305`), `insert` (`308`), `listen` (`309`), `each` (`311`), imperative node method (`314`) |
| `402..406` | `environment.js` | `token(name)` lookup (`402`), `setTheme` (`406`) |
| `450..451` | `keymap.js` | `keymap.label` (`450`), full active shortcut table sync (`451`) |
| `600..605` | `canvas.js` | Canvas 2D display-list commit (`601`), `measureText` (`603`) |
| `700..702` | `gesture.js` | `PanResponder.create` allocation (`700`), gesture step (`701`), GC drop (`702`) |

Every `3xx`, `451`, `601` and `700` call also schedules `requestPump()`, waking WASM to diff
styles, re-run `taffy` layout and patch the host document.

---

## 2. Memoize derived JSX props and hoist spreads

`PF-04` `nsh-memoize-props`

**Why the naive version fails.** In `browser/dom.js`, every reactive JSX prop `prop={expr()}`
compiles to `renderEffect(() => setProp(node, "prop", expr()))`. There is **no** JavaScript `===`
check before `setProp` calls `op 303` across the WASM boundary and schedules a pump. Likewise,
`<View {...factory()} />` runs `spread` inside a `renderEffect` that re-invokes `factory()` and
re-sends every key whenever any signal read inside `factory()` ticks.

- Wrap derived booleans, variant names, class strings and labels that read high-frequency signals
  (draft text, scroll offset, streaming items) in `computed(...)`. WASM then stops dependency
  propagation when the derived value does not change:

  ```ts
  // Bad: calls op 303 on every character typed, even though sendEmpty stays false from char 2..N.
  const sendEmpty = () => value().trim() === "";

  // Good: flips once between empty and non-empty; typing further characters triggers 0 prop writes.
  const trimmedEmpty = computed(() => value().trim() === "");
  const sendEmpty = computed(() => trimmedEmpty() && files().length === 0);
  ```

- **`computed(fn)` evaluates `fn()` eagerly on creation.** Unlike lazy memos in some JS frameworks,
  WASM `op 103` runs `fn()` synchronously when `computed(fn)` is called. Declare every `signal` and
  helper `computed` **above** any `computed` that reads it, or initialization throws a Temporal
  Dead Zone `ReferenceError`.
- **Hoist gesture and handler factories out of JSX spreads.** Inside a row factory `rowView(row)`,
  `<View {...drag.handlers(row)}>` re-runs `PanResponder.create` (`op 700`) and re-binds 16 touch
  listeners (`op 309`) per row whenever `row()` updates. Bind `const dragHandlers = drag.handlers(row)`
  once in the row body and pass `{...dragHandlers}` (have the handler callbacks read `untracked(row)`
  when a gesture starts).
- **Memoize conditional JSX subtrees passed as props.** `tooltip={label() ? <Tip text={label()} /> : undefined}`
  inside a row rebuilds and disposes the `<Tooltip>` element tree (`op 300`/`309`) every time the
  outer `row()` signal fires. Memoize `const label = computed(...)` and
  `const tipNode = computed(() => label() ? <Tip text={label()} /> : undefined)`.
- **Call multi-prop style helpers once per component.** Writing `style={styles(v).style}` and
  `hoverStyle={styles(v).hoverStyle}` across five state props evaluates `styles(v)` five times on
  every spread pass; bind `const s = computed(() => styles(props.variant))` once.

---

## 3. Cache `token()` lookups in root-owned memos

`PF-05` `nsh-cache-tokens`

**Why the naive version fails.** `token(name)` (`browser/environment.js`) does **not** cache in JS:
each call performs two `op 101` signal reads (theme epoch and `colorScheme`) plus one `op 402`
WASM call that marshals the token name and returns its `#rrggbbaa` string. A single solid button
computing rest, hover, focus and active box-shadows across a prop spread can fire 45–50 `op 402`
calls per keystroke.

- Pre-build one `computed(() => String(token(name)))` per theme token **at module top-level** (where
  `getOwner()` is `null`, so the memo is root-owned and never disposed when a component unmounts):

  ```ts
  const TOKEN_MEMOS = new Map<TokenName, () => string>();
  for (const name of Object.keys(theme.cssVars.light) as TokenName[]) {
    TOKEN_MEMOS.set(name, computed(() => String(token(name))));
  }
  export function cachedToken(name: TokenName): string {
    const memo = TOKEN_MEMOS.get(name);
    return memo ? memo() : String(token(name));
  }
  ```

- Because `token(name)` reads nsh's internal theme-epoch and `colorScheme` signals, each root memo
  still invalidates automatically on `setTheme()` and `setColorScheme()`, while repeat reads cost a
  single cached `op 101` read and zero `op 402` lookups.
- Never populate a shared global cache with `computed()` lazily inside a component render or
  effect: nsh attaches that `computed` to the current component owner and disposes it when that
  component unmounts.

---

## 4. Guard `keymap.bind` effects against high-frequency signals

`PF-06` `nsh-guard-keymaps`

**Why the naive version fails.** Every `keymap.bind(...)` call and every cleanup function it returns
invokes `op 451`, serializing and rebuilding the entire active shortcut table inside WASM. If an
`effect` that calls `keymap.bind` reads raw input text `value()` or an unmemoized history array
derived from `chatHistoryItems()`, every keystroke or streamed token tears down and rebuilds the
global shortcut table twice.

- Derive minimal boolean `computed` memos (`canStepHistoryUp`, `browsingHistory`) and read only
  those booleans inside the `keymap.bind` effect.
- Give derived arrays (such as sent-message input history) an element-wise `equals` comparator on
  their `computed(..., { equals })` so streaming an agent reply does not invalidate the array.
- Short-circuit before reading high-frequency signals: check `if (historyIndex() < 0) return;`
  *before* reading `value()` in any effect that only watches edits while browsing history.
- When updating paired signals that an effect observes together (e.g. `historyIndex` and the draft
  text in `applyHistory`), set the guard flag *before* mutating either signal and wrap both writes
  in `batch(() => { ... })` so no effect runs on a half-updated state.

---

## 5. Preserve `===` object identity across polls and patches

`PF-07` `nsh-reference-stability`

**Why the naive version fails.** Both virtualized `<List>` (`browser/list.js`) and keyed `<Each>`
(`op 311`) keep existing row views by key, but update each row's item signal whenever the item
reference is not `===` to the previous one. A 5-second background poll that runs
`topics.set(topics().map(merge))` allocates a new array every tick even when zero topics changed,
waking all downstream `computed`s and row wrappers while the app sits idle.

- **Skip no-op poll writes.** Track `let changed = false` when merging polled metadata into a list
  signal; if every merged entry is `===` to the existing entry, do not call `.set(...)`. When
  reloading a full page of items, reuse the previous object reference for any item whose fields and
  tags are unchanged.
- **No-op patch short-circuit.** Before cloning a row or slicing a history array for a patch, check
  `Object.keys(patch).every((k) => current[k] === patch[k])` and return the original array when
  nothing changed.
- **Never scan the full list inside per-row effects.** If every user message row checks whether it
  can be edited by calling a helper that scans `chatHistoryItems()` for an active task, every
  streamed chunk triggers $O(N^2)$ scans across all mounted rows. Hoist `activeTaskItem` and
  `messageEditBlocked` into shared controller-level `computed` memos; rows then subscribe to one
  boolean.
- **Bound per-cell polling in virtualized lists.** Cells in `<List>` mount and unmount as the user
  scrolls. If each cell polls an endpoint (such as `GET /tasks/{id}/processes`), cache terminal
  empty states (e.g. `supported: false`, or `known: false` once a task is finished) in a bounded
  map outside the active watcher set so idle ticks and return scrolls fire zero network requests,
  and coalesce concurrent read-only OS scans on the server with a short (~200 ms) TTL.

---

## 6. Coalesce streaming deltas with leading + trailing `setTimeout` (never hidden-iframe `rAF`)

`PF-08` `nsh-coalesce-streams`

**Why the naive version fails—and why `requestAnimationFrame` breaks Firefox.** A task WebSocket can
deliver 100+ token deltas per second. Because Markdown rendering (`TextView`) parses and lays out
inside WASM, synchronously committing every packet runs 100+ full Markdown parses and `taffy` layout
passes per second. However, reaching for `globalThis.requestAnimationFrame` inside nsh app code has
a severe browser trap: nsh executes app JS inside an `<iframe hidden>` (`display: none`), and in
Gecko/Firefox a `display: none` subframe has no refresh driver, so `requestAnimationFrame` inside
that realm **never fires (`0 Hz`)**, freezing live streaming completely until the final `done`
packet arrives!

- **Use a leading + trailing `setTimeout` window (~32 ms, ~30 Hz).** Track `lastFlushAt = -Infinity`
  and `flushTimer`:
  - When `flushTimer === undefined` and `Date.now() - lastFlushAt >= 32` (the first token, and any
    stream already throttled to >=32 ms by the server), flush **synchronously (`0 ms` added
    latency)**.
  - When bursts arrive within `< 32 ms`, queue them and schedule
    `setTimeout(flush, Math.max(1, 32 - elapsed))` so all deltas in that window fold into a single
    list `.set(...)` commit (one Markdown parse and one WASM layout pass).
- **Adaptive ~45 Hz text pacer for bursty LLM streams.** Upstream SSE/WebSocket snapshots often
  arrive in uneven multi-token bursts every 40–150 ms; dumping each burst whole makes multi-word
  blocks and wrapped lines jump at 8–10 Hz. Separate `targetText` (latest network snapshot) from
  `shownText` (rendered prefix): reveal an immediate leading slice at `0 ms` TTFT (paired with a
  `180 ms` compositor `opacity` + `3pt translateY` reveal when leaving the awaiting cursor), then
  advance `shownText` on a `22 ms` `setTimeout` ticker (`step = Math.max(1, Math.ceil(remaining * 0.24))`
  in Unicode code points, keeping Markdown delimiter runs and opening ```` ```lang ```` fence headers
  whole, with a fast ~110 ms tail drain on `done` and an immediate bypass when `reduceMotion()` is
  true).
- **Flush control and terminal packets synchronously.** Whenever a frame carries `done`,
  `clear_text`, `error`, `questions`, `elevations`, `attachments` or `user_reaction`, clear any
  pending timer and flush the queue immediately. On remote `socket.onclose`, flush any remaining
  queued frames before deleting the stream entry; on manual abort/topic switch, clear the timer and
  drop pending frames.

---

## 7. Keep `<Canvas>` and `AnimatedNode` budgets tight

`PF-09` `nsh-canvas-budget`

**Why the naive version fails.** Three web-specific costs hit `<Canvas>` and `AnimatedValue`s hard:

1. **Idle `<Canvas>` elements in list cells**: Mounting an `opacity: 0` `<Canvas>` inside every
   row (for example, a copy button's animated checkmark) allocates a backing store and runs WASM
   `op 601` display-list commits on every recycled cell, even though almost no rows are ever copied.
2. **Canvas 2D `ctx.shadowBlur` in 60 fps loops**: Stroking 14 dashed `roundRect` slices per frame
   with `ctx.shadowBlur = 3` (a border beam) forces Chromium's 2D canvas to rasterize and Gaussian-blur
   14 offscreen masks per frame (~840 software/mask blurs per second on a DPR-scaled composer).
3. **Quadratic derived `AnimatedNode` creation**: In `browser/animation.js`, creating any derived
   animated node (`.interpolate()`, `.add()`, `.mul()`) walks every living derived node in the app
   to deduplicate IDs. Thousands of derived nodes (e.g. one per point of a waveform path) stall the
   main thread for 0.3–1.2 s on mount.

- **Lazy-mount transient canvases.** Gate row-level confirmation or status canvases behind
  `<If when={mounted()}>`, flipping `mounted` to `true` on first activation so idle rows carry zero
  `<canvas>` elements.
- **Replace `ctx.shadowBlur` with layered `Path2D` halo strokes.** Build the geometry once in a
  `new Path2D()`, then stroke wide low-alpha passes before the crisp core pass (e.g.
  `lineWidth = 4.5, globalAlpha = 0.09` → `lineWidth = 2.5, globalAlpha = 0.18` →
  `lineWidth = 1, globalAlpha = 1`). Pure GPU stroke tessellation produces the same soft halo with
  zero blur masks.
- **Cap derived `AnimatedNode`s to tens per view.** For visualizations with hundreds of moving
  vertices, drive a single signal or plain JS state from `requestAnimationFrame` and redraw from
  plain numbers inside `draw(cx, size)`.

---

## 8. Profiling JS ↔ WASM bridge cost in headless Chrome

Before and after optimizing an nsh web view, count real bridge calls and WASM CPU time in headless
Chrome against a production bundle (`nsh package` / `build-web.sh`):

1. Inject a `<script>` at the top of `<head>` in the test server's `index.html` response that wraps
   `WebAssembly.instantiate` and `WebAssembly.instantiateStreaming`:

   ```js
   window.__perf = { wasmCalls: 0, wasmByOp: {}, wasmMs: 0 };
   function wrapWasm(res) {
     const inst = res.instance || res;
     const orig = inst?.exports?.nsh_browser_call;
     if (!orig || orig.__wrapped) return res;
     const wrapped = function (op, arg) {
       window.__perf.wasmCalls++;
       window.__perf.wasmByOp[op] = (window.__perf.wasmByOp[op] || 0) + 1;
       const t0 = performance.now();
       try { return orig.call(this, op, arg); }
       finally { window.__perf.wasmMs += performance.now() - t0; }
     };
     wrapped.__wrapped = true;
     // Clone exports into a plain object: WebAssembly.Instance.exports properties are
     // read-only and non-configurable, so a Proxy returning a wrapper throws a TypeError.
     const exportsClone = { ...inst.exports, nsh_browser_call: wrapped };
     const instProxy = new Proxy(inst, {
       get(target, prop) {
         if (prop === "exports") return exportsClone;
         const v = Reflect.get(target, prop, target);
         return typeof v === "function" ? v.bind(target) : v;
       },
     });
     return res.instance ? { module: res.module, instance: instProxy } : instProxy;
   }
   ```

2. Sample five scenarios: **boot**, **idle over one poll interval** (should be `< 50` WASM calls and
   `< 1 ms` WASM CPU), **typing 40+ characters**, **streaming 100+ chunks at ~8 ms intervals**
   (while recording `requestAnimationFrame` deltas—pass condition: `0` frames over `20 ms`), and
   **scrolling a long list end-to-end**.
3. Diagnose spikes directly from `wasmByOp`:
   - `402` spike → uncached `token()` reads in render/style helpers (`PF-05`).
   - `451` spike → `keymap.bind` subscribed to draft text or history list (`PF-06`).
   - `300` / `309` / `700` spike while idle or streaming → unstable poll references (`PF-07`) or
     inline `<Tip>` / `{...handlers()}` spreads in rows (`PF-04`).
   - `303` spike per keystroke → unmemoized derived props reading input text (`PF-04`).

---

## 9. Worked examples (`web/console-nsh`)

Repo-relative paths in the mistermorph Console (the nsh TSX port):

| Rule | Files | What it does |
| --- | --- | --- |
| `PF-04` `nsh-memoize-props` | `components/chat/ChatComposer.tsx`, `pages/chat/TopicSidebar.tsx`, `components/ui.tsx` | Memoizes `isEmpty`, `trimmedEmpty`, `sendEmpty`, `sendVariant`, `sendTone`, `sendLook`, `suggestionsVisible`; hoists `drag.handlers(row)` and `tipNode` per topic row; evaluates `solidStateStyles` once in `CircleButton` |
| `PF-05` `nsh-cache-tokens` | `components/solidLook.ts`, `components/ui.tsx` | Root-owned `TOKEN_MEMOS` (`cachedToken`) and `SOLID_STATE_STYLES` memos for all theme tokens |
| `PF-06` `nsh-guard-keymaps` | `components/chat/ChatComposer.tsx`, `pages/chat/chatController.ts` | Gates Up/Down keymaps behind `canStepHistoryUp` & `browsingHistory`, array-equals `composerInputHistory`, and `batch`es `applyHistory` |
| `PF-07` `nsh-reference-stability` | `lib/core/topic-metadata.js`, `pages/chat/chatController.ts`, `components/chat/taskProcesses.ts`, `internal/proctrack/proctrack.go` | Skips no-op 5 s `topics.set`, reuses unchanged topic objects in `loadTopics`, hoists `activeTaskItem` / `messageEditBlocked`, caches settled dead process readings, and coalesces Go `/proc` / `sysctl` snapshots for 200 ms |
| `PF-08` `nsh-coalesce-streams` | `pages/chat/chatController.ts`, `lib/core/stream-smoother.js`, `components/chat/ChatHistoryItem.tsx` | Coalesces WebSocket bursts via `setTimeout` (32 ms, avoiding Firefox's 0 Hz hidden-`<iframe>` `rAF`), paces reply text smoothly at ~45 Hz with Unicode/fence-safe adaptive steps, and eases first words in on the compositor |
| `PF-09` `nsh-canvas-budget` | `components/chat/ChatHistoryItem.tsx`, `components/motion/BorderBeam.tsx`, `components/frame/VoiceVisuals.tsx` | Lazy-mounts `CopyButton` checkmark `<Canvas>`, replaces 14-slice `shadowBlur` with `Path2D` halo passes, and draws high-vertex voice scopes from plain per-frame numbers |
