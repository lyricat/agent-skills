// Run with node --test factory/tests/workspace.test.cjs. No browser or packages required.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const manifest = require("../.morph-plugin/plugin.json");
const html = readFileSync(join(__dirname, "..", manifest.canvas.entry), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const morph = "Team/Morph", gym = "Team/Gym-Coach", other = "Else/Morph";
const boards = [other, gym, morph];
const state = (names) => ({
  at: Math.floor(Date.now() / 1000),
  repos: names.map((repo) => ({ repo, name: repo.split("/")[1], rev: "1", line: repo })),
});
const context = (repo, session = "console:a", host = "github.com") => ({
  session, workspace: repo ? { dir: "/work", git: { host, repo, branch: "main" } } : null,
});

// Execute the whole page script. Drive only its bridge and DOM listeners, and observe
// the board HTML and outgoing messages. Timers never start real background work.
function page() {
  const messages = [], clicks = [], elements = new Map();
  let receive;
  const noop = () => {};
  function element() {
    const classes = new Set();
    return {
      dataset: {}, hidden: true, style: { setProperty: noop },
      classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) },
      setAttribute: noop, addEventListener: noop, focus: noop,
      querySelectorAll: () => [], getBoundingClientRect: () => ({ left: 0, bottom: 0 }),
    };
  }
  function get(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }
  const document = {
    documentElement: element(), visibilityState: "visible", getElementById: get,
    querySelectorAll: () => [], addEventListener(type, fn) { if (type === "click") clicks.push(fn); },
  };
  vm.runInNewContext(script, {
    document, devicePixelRatio: 1, innerWidth: 800, scrollTo: noop, matchMedia: element,
    setTimeout: noop, clearTimeout: noop, setInterval: noop, requestAnimationFrame: (fn) => fn(),
    window: { nsh: { postMessage: (data) => messages.push(JSON.parse(data)) } },
    addEventListener(type, fn) { if (type === "message") receive = fn; },
  });
  assert.deepEqual(messages.shift(), { type: "ready" });
  const send = (data) => receive({ data });
  function click(selector, props = {}) {
    const target = { ...props, closest: (s) => s === selector ? target : null };
    for (const fn of clicks) fn({ target, preventDefault: noop });
  }
  return {
    messages, send, get, click,
    init: (extra) => send({ type: "init", actions: ["refresh", "build", "clean"],
      state: state(boards), ui_state: { repo: gym }, ...extra }),
    switchTo: (value) => send(JSON.stringify({ type: "workspace", ...value })),
    refresh: (names) => send({ type: "state", state: state(names) }),
    select: (repo) => click(".ropt", { dataset: { repo } }),
    action: (act) => click("button[data-act]", { dataset: { act } }),
    shows: (repo) => assert.equal(get("line").innerHTML || "", repo),
    openThread() {
      const thread = get("thread");
      thread.classList.add("detail");
      thread.querySelector = () => get("drawer");
      click("a", { matches: (s) => s === ".item a.t", getAttribute: () => "#thread" });
      assert.ok(thread.classList.contains("open"));
      return thread;
    },
  };
}

test("root opt-in, case-insensitive full match, round trip and detach without side effects", () => {
  assert.deepEqual(manifest.capabilities, ["workspace"]);
  const p = page();
  p.init(context("TEAM/morph", "console:a", "GitHub.com"));
  p.shows(morph);
  p.switchTo(context(gym, "console:b"));
  p.shows(gym);
  p.switchTo(context(morph));
  p.shows(morph);
  p.switchTo(context(null, ""));
  p.shows(gym);
  assert.doesNotMatch(p.get("drawn").innerHTML, /data-act=clean/);
  p.switchTo(context(morph));
  p.shows(morph);
  assert.match(p.get("drawn").innerHTML, /data-act=clean/);
  assert.deepEqual(p.messages, []);
});

test("legacy host, absent Git, incompatible host, wrong owner and duplicate boards fall back", () => {
  const p = page();
  p.init({ chat: true });
  p.shows(gym);
  assert.match(p.get("drawn").innerHTML, /data-act=clean/);
  for (const event of [context(null), { session: "console:a", workspace: { dir: "/work" } },
    context(morph, "console:a", "gitlab.com"), context(morph, "console:a", ""),
    context("Third/Morph"), context("Morph")]) {
    p.switchTo(context(morph));
    p.shows(morph);
    p.switchTo(event);
    p.shows(gym);
  }
  p.switchTo(context(morph));
  p.refresh([...boards, morph.toLowerCase()]);
  p.shows(gym);
  p.refresh([other, morph, morph]);
  p.shows(other);
  p.refresh([]);
  p.shows("");
  assert.match(p.get("idle").textContent, /No factory run folders/);
  assert.deepEqual(p.messages, []);
});

test("old host without chat restores a missing saved board when it arrives", () => {
  const p = page();
  p.init({ chat: false, state: state([other, morph]) });
  p.shows(other);
  p.refresh(boards);
  p.shows(gym);
  assert.doesNotMatch(p.get("drawn").innerHTML, /data-act=clean/);
  assert.deepEqual(p.messages, []);
});

test("manual choice survives refresh, duplicate init and reordered workspace fields", () => {
  const p = page();
  p.init(context(morph));
  p.select(other);
  p.refresh([]);
  p.refresh(boards);
  p.shows(other);
  p.init(context(morph));
  p.switchTo({ session: "console:a", workspace: { git: { branch: "main", repo: morph, host: "github.com" }, dir: "/work" } });
  p.shows(other);
  p.switchTo(context(morph, "console:b"));
  p.shows(morph);
  p.switchTo(context(null, "console:b"));
  p.shows(other);
  p.switchTo(context(morph, "console:b"));
  p.shows(morph);
  p.select(gym);
  const moved = context(morph, "console:b");
  moved.workspace.dir = "/second";
  p.switchTo(moved);
  p.shows(morph);
  assert.deepEqual(p.messages, [other, gym].map((repo) => ({ type: "ui_state", value: { repo } })));
});

test("delayed boards follow the latest workspace unless the user picked even the current fallback", () => {
  const p = page();
  p.init({ ...context(gym), state: state([]) });
  p.switchTo(context(morph));
  p.refresh([other, gym]);
  p.shows(gym);
  p.refresh(boards);
  p.shows(morph);
  p.refresh([other, gym]);
  p.shows(gym);
  p.select(gym);
  p.refresh(boards);
  p.shows(gym);
  assert.deepEqual(p.messages, [{ type: "ui_state", value: { repo: gym } }]);
});

test("a switch closes stale threads and menus even while a redraw is deferred", () => {
  const p = page();
  p.init(context(morph));
  const thread = p.openThread();
  p.refresh(boards);
  p.switchTo(context(morph));
  assert.ok(thread.classList.contains("open"));
  p.switchTo(context(gym));
  assert.ok(!thread.classList.contains("open"));
  p.shows(gym);
  p.click("#repo-btn");
  assert.equal(p.get("repo-menu").hidden, false);
  p.switchTo(context(morph));
  assert.equal(p.get("repo-menu").hidden, true);
  p.refresh([gym, other]);
  p.openThread();
  p.refresh(boards);
  assert.ok(!thread.classList.contains("open"));
  p.shows(morph);
  assert.deepEqual(p.messages, []);
});

test("a switch drops queued clicks and releases pending prompts, duplicates preserve them", () => {
  const p = page();
  p.init(context(morph));
  p.action("refresh");
  p.action("build");
  p.switchTo(context(gym));
  p.send({ type: "action", action: "refresh", ok: true });
  assert.deepEqual(p.messages, [{ action: "refresh", args: {} }]);
  p.action("build");
  p.switchTo(context(gym));
  assert.match(p.get("drawn").innerHTML, /data-act=refresh[^>]*disabled/);
  p.switchTo(context(morph));
  assert.doesNotMatch(p.get("drawn").innerHTML, /data-act=refresh[^>]*disabled/);
  p.send({ type: "action", action: "build", ok: false, error: "stale" });
  assert.equal(p.get("toast").hidden, true);
  p.action("build");
  assert.deepEqual(p.messages.slice(1), [gym, morph].map((repo) => ({ action: "build", args: { repo } })));
  p.send({ type: "action", action: "build", ok: true, session: "run" });
  p.send({ type: "sessions", sessions: { run: "waiting" } });
  p.switchTo(context(gym));
  p.click("button[data-session]", { dataset: { session: "run" } });
  assert.deepEqual(p.messages.slice(3), [{ type: "watch", sessions: ["run"] }, { type: "open_session", session: "run" }]);
});

test("initial refresh and a queued user action still run once across duplicate delivery", () => {
  const p = page();
  const init = { ...context(morph), state: { ...state(boards), at: 0 } };
  p.init(init);
  p.action("build");
  p.switchTo(context(morph));
  p.send({ type: "action", action: "refresh", ok: true });
  p.send({ type: "action", action: "build", ok: false, code: "cancelled" });
  p.init(init);
  p.switchTo(context(gym));
  assert.deepEqual(p.messages, [{ action: "refresh", args: {} }, { action: "build", args: { repo: morph } }]);
});

test("a refresh finishing in another chat releases controls without replaying an old click", () => {
  const p = page();
  p.init(context(morph));
  p.action("refresh");
  p.action("build");
  p.switchTo(context(gym, "console:b"));
  p.send({ type: "action", action: "refresh", ok: false, code: "context_changed" });
  p.shows(gym);
  assert.equal(p.get("toast").hidden, true);
  assert.deepEqual(p.messages, [{ action: "refresh", args: {} }]);
  p.action("build");
  assert.deepEqual(p.messages[1], { action: "build", args: { repo: gym } });
});
